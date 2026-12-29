"""Exercise the installed SDK's wire format against an in-memory Valkey substitute."""
from __future__ import annotations

import json
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from bigqmt_signal_trader.adapters import vk_common
from bigqmt_signal_trader.rpc_codec import decode_rpc_request_payload
from pydantic import ValidationError

from src.broker_contracts import OrderDisabled
from src.datahub import DataRequest, ProviderPermissionError, ProviderUnavailable
from src.datahub.providers.qmt_bridge import BridgeProfile
from src.trading.deployment import Manifest, open_instance_bridge
from src.trading.market import live_quotes

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy/trading/instances.example.toml"
NOW = datetime(2026, 12, 23, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
STAMP = int(NOW.timestamp() * 1000)
SYMBOL = "000001.SZ"
TICK = {"time": STAMP, "lastPrice": 10., "openInt": 13}
REQUEST = DataRequest(symbols=(SYMBOL,), frequency="tick", adjust="none")


class Wire:
    def __init__(self, private):
        self.identity = {k: private[k] for k in ("environment", "channel", "qmt_host")}
        self.account = private["account_id"]
        self.pong = dict(account_id=self.account, account_type="STOCK", pong=True,
                         allow_order_methods=False, sim_enabled=False)
        self.data = {
            "ping": self.pong, "get_full_tick": {SYMBOL: TICK.copy()},
            "get_trading_calendar": ["20261223"],
            "get_instrument_detail": {"UpStopPrice": 11., "DownStopPrice": 9., "PriceTick": .01},
            "query_stock_asset": {"cash": 5000., "total_asset": 5000.},
            "query_stock_orders": [], "query_stock_positions": [], "query_stock_trades": [],
        }
        self.requests = []
        self.overrides = {}
        self.closed = False

    def rpush(self, key, payload):
        assert not self.closed
        assert key == f"bigqmt:rpc:queue:{self.account}"
        request = json.loads(decode_rpc_request_payload(payload))
        self.requests.append(request)
        assert request["account_id"] == self.account

    def expire(self, *args):
        pass

    def get(self, key):
        request = self.requests[-1]
        assert key == f"bigqmt:rpc:resp:{self.account}:{request['request_id']}"
        response = dict(ok=True, request_id=request["request_id"], method=request["method"],
                        account_id=self.account, bridge_identity=self.identity, sim_dispatch_v1=True,
                        data=self.data[request["method"]])
        response.update(self.overrides)
        return json.dumps(response)

    def close(self):
        self.closed = True


@pytest.fixture
def manifest():
    raw = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    raw["instances"][1]["mode"] = "observe"
    return Manifest.model_validate(raw)


def credentials(manifest, env):
    return dict(**getattr(manifest, env).model_dump(), environment=env, account_id=f"fake-{env}",
                username="mock-user", password="dummy-credential")


@pytest.fixture
def wires(monkeypatch, manifest):
    wires = {env: Wire(credentials(manifest, env)) for env in ("sim", "live")}

    def build(config, *, environ):
        assert environ == {}
        assert set(config) == {"host", "port", "db", "username", "password", "protocol"}
        assert config["host"] == "127.0.0.1" and config["db"] == 5
        assert config["username"] == "mock-user" and config["password"] == "dummy-credential"
        return wires[{6379: "sim", 6380: "live"}[config["port"]]]

    monkeypatch.setattr(vk_common, "build_vk_client", build)
    monkeypatch.setenv("BIGQMT_VK_URL", "valkey://invalid.example:1234")
    monkeypatch.setenv("BIGQMT_ACCOUNT_ID", "wrong")
    monkeypatch.setenv("BIGQMT_ACCOUNT_CACHE_FALLBACK", "1")
    monkeypatch.setenv("BIGQMT_FORMULA_ENABLED", "1")
    return wires


def session(manifest, env="sim"):
    return open_instance_bridge(manifest, f"{env}-small", credentials(manifest, env), clock=lambda: NOW)


def test_isolated_account_and_market_data(manifest, wires):
    with session(manifest) as (sim, sim_data), session(manifest, "live") as (live, live_data):
        for env, broker, service in (("sim", sim, sim_data), ("live", live, live_data)):
            assert broker.snapshot()["cash"] == 5000.
            assert not broker.trader.account_cache_fallback
            assert broker.poll() == []
            assert broker.account_id == f"fake-{env}"
            assert not broker.enable_orders
            with pytest.raises(OrderDisabled):
                broker.submit(None)
            with pytest.raises(OrderDisabled):
                broker.cancel(None, "broker-id")
            with pytest.raises(ProviderPermissionError):
                broker.trader.client.call("submit_order")
            with pytest.raises(ProviderPermissionError):
                broker.trader.client.call("query_stock_asset", {"account_id": "other"})
            assert set(service.router.providers) == {"xtquant"}
            assert service.cache is None and service.repository is None
            quote = live_quotes(service, [SYMBOL], NOW)[SYMBOL]
            assert quote.source == "xtquant" and quote.price == 10 and quote.timestamp == NOW
            assert [r["method"] for r in wires[env].requests][-3:] == [
                "get_trading_calendar", "get_full_tick", "get_instrument_detail"]
    assert all(w.closed for w in wires.values())
    with pytest.raises(ProviderUnavailable):
        sim_data.get_realtime(REQUEST)


@pytest.mark.parametrize("changes", [
    {"environment": "live"}, {"channel": "live-vk"}, {"qmt_host": "192.168.0.200"},
    {"account_alias": "other"}, {"valkey_port": 6380}, {"valkey_db": 0}, {"username": ""},
    {"account_id": ""}, {"password": "  "}, {"url": "valkey://unconfigured"}, {"valkey_port": True},
])
def test_invalid_profile_before_connection(changes, manifest, monkeypatch):
    monkeypatch.setattr(vk_common, "build_vk_client", lambda *a, **kw: pytest.fail("connected"))
    with pytest.raises(ValueError):
        with open_instance_bridge(manifest, "sim-small", {**credentials(manifest, "sim"), **changes}):
            pytest.fail("opened")


def test_disabled_and_missing_secrets(manifest):
    private = credentials(manifest, "live")
    profile = BridgeProfile.model_validate(private)
    for secret in ("username", "password", "account_id"):
        assert private[secret] not in repr(profile) + profile.model_dump_json()
        with pytest.raises(ValidationError):
            open_instance_bridge(manifest, "live-small", {k: v for k, v in private.items() if k != secret})
    with pytest.raises(ValueError, match="disabled"):
        open_instance_bridge(manifest, "live-husky", private)


@pytest.mark.parametrize("field,bad", [
    ("account_id", "wrong"), ("account_type", "CREDIT"), ("pong", 1),
    ("allow_order_methods", True), ("sim_enabled", True),
])
def test_bad_ping_fails_closed(manifest, wires, field, bad):
    wire = wires["live"]
    wire.pong[field] = bad
    with pytest.raises(ProviderPermissionError):
        with session(manifest, "live"):
            pytest.fail("bad handshake accepted")
    assert wire.closed and len(wire.requests) == 1


@pytest.mark.parametrize("changes", [
    {"qmt_host": "192.168.0.200"}, {"channel": "live-vk"}, {"environment": "live"},
])
def test_wrong_peer_even_with_matching_account(manifest, wires, changes):
    wires["sim"].identity.update(changes)
    with pytest.raises(ProviderPermissionError):
        with session(manifest):
            pytest.fail("wrong peer accepted")


@pytest.mark.parametrize("changes", [
    {"bridge_identity": None}, {"account_id": "other"}, {"method": "different"}, {"request_id": "old"},
])
def test_identity_drift_poison_session(manifest, wires, changes):
    wire = wires["sim"]
    with session(manifest) as (broker, service):
        wire.overrides.update(changes)
        with pytest.raises(ProviderUnavailable):
            service.get_realtime(REQUEST)
        wire.overrides.clear()
        with pytest.raises(ProviderUnavailable):
            broker.health()
        assert len(wire.requests) == 2


@pytest.mark.parametrize("stamp", [STAMP - 30001, STAMP + 2001, None, "bad", True])
def test_stale_missing_future_and_bad_ticks(manifest, wires, stamp):
    wire = wires["sim"]
    with session(manifest) as (_, service):
        assert service.get_realtime(REQUEST).iloc[0]["close"] == 10.
        wire.data["get_full_tick"][SYMBOL]["time"] = stamp
        with pytest.raises(ProviderUnavailable):
            service.get_realtime(REQUEST)
        with pytest.raises(ProviderUnavailable):
            service.get_whole_tick(["SZ"])
        assert len(wire.requests) == 4


def test_no_partial_or_fallback(manifest, wires):
    wire = wires["sim"]
    with session(manifest) as (broker, service):
        with pytest.raises(ProviderUnavailable):
            service.get_realtime(DataRequest(symbols=(SYMBOL, "600000.SH"), frequency="tick"))
        wire.overrides["ok"] = False
        with pytest.raises(ProviderUnavailable):
            broker.snapshot()
        assert [r["method"] for r in wire.requests] == ["ping", "get_full_tick", "query_stock_asset"]


@pytest.mark.parametrize("method,data", [
    ("query_stock_asset", {"account_id": "wrong", "cash": 100.}),
    ("query_stock_positions", [{"m_strAccountID": "wrong"}]),
    ("query_stock_orders", [{"accountID": "wrong"}]),
])
def test_catch_mismatched_row_before_sdk_relabels_it(manifest, wires, method, data):
    wires["sim"].data[method] = data
    with session(manifest) as (broker, _):
        with pytest.raises(ProviderPermissionError):
            broker.snapshot()


def test_push_isolation_age_and_unsubscribe(manifest, wires, monkeypatch):
    from bigqmt_signal_trader.compat import xtdata
    from bigqmt_signal_trader.quote_push_channel import VkQuotePushChannel
    from bigqmt_signal_trader.whole_quote_session import WholeQuoteClientSession

    wire = wires["sim"]
    wire.data.update(subscribe_whole_quote={"topic": "sz"}, unsubscribe_whole_quote=True)
    events, listeners = [], []

    def listen(channel, topics, on_msg):
        assert channel.vk is wire and topics == ["sz"]
        assert channel._channel("sz") == "bigqmt:quote_push:fake-sim:sz"
        listeners.append(on_msg)

    monkeypatch.setattr(xtdata, "_quote_client_id", lambda: "only-in-memory")
    monkeypatch.setattr(WholeQuoteClientSession, "start", lambda self: None)
    monkeypatch.setattr(VkQuotePushChannel, "start_subscriber", listen)
    with session(manifest) as (_, service):
        service.subscribe_whole_quote(["SZ"], events.append)
        push = listeners[0]
        push("sz", {SYMBOL: {**TICK, "time": STAMP - 30001}})
        push("sz", {"600000.SH": TICK})
        push("other-topic", {SYMBOL: TICK})
        push("sz", {SYMBOL: {**TICK, "lastPrice": 11.}})
        assert [msg[SYMBOL]["lastPrice"] for msg in events] == [10., 11.]
    assert wire.requests[-1]["method"] == "unsubscribe_whole_quote"
    push("sz", {SYMBOL: TICK})
    assert len(events) == 2 and wire.closed


def test_legacy_bridge_cannot_enter(manifest, wires):
    wire = wires["sim"]
    wire.identity = None
    with pytest.raises(ProviderPermissionError):
        with session(manifest):
            pytest.fail("accepted unlabelled bridge")
    assert wire.closed


@pytest.fixture
def runner(monkeypatch):
    from scripts import trading_instance
    from src.datahub.providers import qmt_bridge

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(trading_instance, "datetime", Clock)
    monkeypatch.setattr(qmt_bridge, "datetime", Clock)
    return trading_instance


def snapshot_tree(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in root.rglob("*")}


def targets(state):
    state.mkdir(parents=True, exist_ok=True)
    (state / "targets_20261223.csv").write_text(
        "strategy_id,signal_date,trade_date,symbol,target_weight\n"
        "small_cap_v5_blend50,2026-12-22,2026-12-23,000001.SZ,0.5\n")


@pytest.mark.parametrize("instance,stage,orders", [
    ("live-small", "status", False), ("missing", "status", False),
    ("candidate-small", "prepare", False), ("candidate-small", "execute", True),
    ("candidate-small", "cleanup", True), ("sim-small", "execute", False),
    ("sim-small", "cleanup", False), ("sim-small", "sell", True),
    ("sim-small", "reconcile", True), ("sim-small", "holdings", True),
    ("sim-husky", "auction", False), ("sim-husky", "resume", True),
])
def test_refuse_before_io(runner, manifest, tmp_path, wires, instance, stage, orders):
    with pytest.raises(ValueError):
        runner.run_stage(manifest, instance, credentials(manifest, "sim"), tmp_path, stage, enable_orders=orders)
    assert not snapshot_tree(tmp_path) and not any(w.requests for w in wires.values())


@pytest.mark.parametrize("mode,strategy,stage", [
    ("disabled", "small_cap_v5_blend50", "status"),
    ("sell_only", "small_cap_v5_blend50", "sell"),
    ("observe", "small_cap_v5_blend50", "reconcile"),
    ("observe", "small_cap_v5_blend50", "plan"),
    ("auto", "other", "prepare"),
])
def test_reject_unsupported_modes(runner, tmp_path, mode, strategy, stage):
    raw = tomllib.loads(EXAMPLE.read_text())
    raw["instances"] = [dict(raw["instances"][0], mode=mode, strategy_id=strategy)]
    manifest = Manifest.model_validate(raw)
    with pytest.raises(ValueError):
        runner.run_stage(manifest, "sim-small", credentials(manifest, "sim"), tmp_path, stage)
    assert not snapshot_tree(tmp_path)


@pytest.mark.parametrize("instance,stage", [("candidate-small", "plan"), ("candidate-small", "holdings"),
                                             ("sim-small", "holdings"), ("sim-small", "status")])
def test_zero_write_queries(runner, tmp_path, wires, capsys, instance, stage):
    raw = tomllib.loads(EXAMPLE.read_text())
    raw["instances"][0]["mode"] = "observe"
    manifest = Manifest.model_validate(raw)
    if stage == "plan":
        targets(manifest.layout(tmp_path, instance).state)
    before = snapshot_tree(tmp_path)
    assert runner.run_stage(manifest, instance, credentials(manifest, "sim"), tmp_path, stage) == 0
    report = json.loads(capsys.readouterr().out)
    if stage == "plan":
        assert report["planned"][0]["target_quantity"] == 50000
    else:
        assert report["account_cash"] == 5000
    assert before == snapshot_tree(tmp_path)
    assert wires["sim"].closed and not wires["live"].requests
    assert {r["method"] for r in wires["sim"].requests} <= {
        "ping", "get_full_tick", "get_instrument_detail", "get_trading_calendar",
        "query_stock_asset", "query_stock_positions", "query_stock_orders"}


def test_husky_shadow_uses_isolated_picks(runner, tmp_path, capsys, wires):
    raw = tomllib.loads(EXAMPLE.read_text())
    raw["instances"][-1]["strategy_id"] = runner.HUSKY
    manifest = Manifest.model_validate(raw)
    state = manifest.layout(tmp_path, "candidate-small").state
    state.mkdir(parents=True)
    (state / "picks_20261223.csv").write_text("ts_code,position,limit,budget_fraction\n000001.SZ,1,10,1\n")
    before = snapshot_tree(tmp_path)
    assert runner.run_stage(manifest, "candidate-small", credentials(manifest, "sim"), tmp_path, "plan") == 0
    assert json.loads(capsys.readouterr().out)["planned"][0]["quantity"] > 0
    assert snapshot_tree(tmp_path) == before and not any(w.requests for w in wires.values())


def test_instance_binding_and_read_only_ledger(runner, manifest, monkeypatch, wires, tmp_path, capsys):
    from scripts import small_cap_v5_daily as small, attack_husky_daily as husky

    monkeypatch.setattr(small, "prepare_v5_daily_pipeline", lambda **kw: {"status": "ok"})
    monkeypatch.setattr(husky, "prepare_attack_husky_daily_pipeline", lambda **kw: {"status": "ok", "candidate_count": 2})
    private = credentials(manifest, "sim")
    for instance in ("sim-small", "sim-husky"):
        assert runner.run_stage(manifest, instance, private, tmp_path, "prepare") == 0
    capsys.readouterr()
    paths = manifest.layout(tmp_path, "sim-small")
    assert paths.ledger == manifest.layout(tmp_path, "sim-husky").ledger
    assert "dummy-credential" not in (paths.ledger.parent / "bindings.json").read_text()
    before = snapshot_tree(tmp_path)
    for instance in ("sim-small", "sim-husky"):
        assert runner.run_stage(manifest, instance, private, tmp_path, "status") == 0
        assert json.loads(capsys.readouterr().out)["cash"] == 1_000_000
    assert runner.run_stage(manifest, "sim-small", private, tmp_path, "holdings") == 0
    assert before == snapshot_tree(tmp_path)
    with pytest.raises(ValueError, match="account binding"):
        runner.run_stage(manifest, "sim-small", dict(private, account_id="other"), tmp_path, "reconcile")
    raw = tomllib.loads(EXAMPLE.read_text())
    raw["instances"][0]["capital_yuan"] += 1
    with pytest.raises(ValueError, match="instance binding"):
        runner.run_stage(Manifest.model_validate(raw), "sim-small", private, tmp_path, "reconcile")
    paths.ledger.unlink()
    with pytest.raises(ValueError, match="missing"):
        runner.run_stage(manifest, "sim-small", private, tmp_path, "cleanup", enable_orders=True)
    assert not paths.ledger.exists()


@pytest.mark.parametrize("instance,stage", [
    ("sim-small", "execute"), ("sim-small", "resume"), ("sim-small", "cleanup"), ("sim-small", "reconcile"),
    ("sim-husky", "auction"), ("sim-husky", "sell"), ("sim-husky", "cleanup"), ("sim-husky", "reconcile"),
])
def test_stage_context(runner, manifest, tmp_path, wires, monkeypatch, instance, stage):
    from bigqmt_signal_trader.compat.xttrader import BigQmtXtTrader
    from scripts import small_cap_v5_daily, attack_husky_daily

    item = manifest.instance(instance)
    daily = small_cap_v5_daily if item.strategy_id == runner.SMALL else attack_husky_daily
    paths = manifest.layout(tmp_path, instance)
    private = credentials(manifest, "sim")
    monkeypatch.setattr(BigQmtXtTrader, "_start_event_listener", lambda self: None)
    monkeypatch.setattr(BigQmtXtTrader, "_await_event_listener", lambda self: None)
    wire = wires["sim"]
    wire.pong["allow_order_methods"] = True
    orders = stage != "reconcile"
    seen = []

    def run_daily(args, day, *, context_factory):
        assert args.state_dir == paths.state and args.ledger == paths.ledger
        assert args.strategy == item.strategy_id and args.account == "fake-sim"
        if daily is attack_husky_daily:
            assert args.variant == "milestone-1"
        if args.command == "prepare":
            targets(paths.state)
            return 0, "ok"
        assert args.command == ("execute" if stage == "resume" else stage)
        assert args.cancel_unfilled == (stage == "cleanup")
        if stage == "resume":
            assert args.seconds == 300
        ledger, broker, service, engine = context_factory(
            account_id=args.account, strategy_id=args.strategy, ledger_path=args.ledger,
            enable_orders=args.enable_orders, datahub_config=args.datahub_config)
        assert ledger.wallet(args.account, args.strategy)["initial_cash"] == item.capital_yuan
        assert broker.enable_orders == orders and engine.strategy_id == args.strategy
        assert broker.trader.client.connection is wire
        engine.sync()
        assert live_quotes(service, [SYMBOL], NOW)[SYMBOL].price == 10
        seen.append(args.command)
        return 3, "pending"

    monkeypatch.setattr(daily, "_run_daily", run_daily)
    assert runner.run_stage(manifest, instance, private, tmp_path, "prepare") == 0
    if stage == "resume":
        from contextlib import closing
        with pytest.raises(ValueError, match="persisted rebalance"):
            runner.run_stage(manifest, instance, private, tmp_path, stage, enable_orders=True)
        assert not wire.requests
        with closing(runner.PortfolioLedger(paths.ledger)) as ledger:
            ledger.create_batch(wire.account, item.strategy_id, "2026-12-22", "2026-12-23", {})
    assert runner.run_stage(manifest, instance, private, tmp_path, stage, enable_orders=orders) == 3
    assert seen and wire.closed and not wires["live"].requests


@pytest.mark.parametrize("instance,stage,side,allowed", [
    ("sim-small", "execute", "buy", True), ("sim-small", "resume", "sell", True),
    ("sim-husky", "auction", "buy", True), ("sim-husky", "auction", "sell", False),
    ("sim-husky", "sell", "buy", False), ("sim-husky", "sell", "sell", True),
    ("sim-small", "cleanup", "buy", False),
])
def test_scoped_simulation_wire(manifest, wires, monkeypatch, instance, stage, side, allowed):
    from src.broker_contracts import OrderRequest

    wire = wires["sim"]
    wire.pong["allow_order_methods"] = True
    wire.data.update(sim_order_stock={"order_sys_id": "order1"}, sim_cancel_order_stock_sysid={"success": True})
    order = OrderRequest("c1", wire.account, manifest.instance(instance).strategy_id, "batch",
                         SYMBOL, side, 100, 10., "2026-12-23")
    with open_instance_bridge(manifest, instance, credentials(manifest, "sim"), order_stage=stage) as (broker, _):
        monkeypatch.setattr(broker, "_ensure_clock", lambda: None)
        if allowed:
            assert broker.submit(order, wait_settlement=False) == "order1"
        else:
            with pytest.raises(ProviderPermissionError):
                broker.submit(order)
        from dataclasses import replace
        with pytest.raises(ProviderPermissionError):
            broker.cancel(replace(order, strategy_id="other"), "order1")
        broker.cancel(order, "order1")
    writes = [r for r in wire.requests if r["method"] != "ping"]
    assert [r["method"] for r in writes] == (["sim_order_stock"] if allowed else []) + ["sim_cancel_order_stock_sysid"]
    assert all(r["params"]["expected_bridge"] == wire.identity for r in writes)


def test_simulation_requires_two_sided_permission(manifest, wires):
    for instance, stage in [("live-small", "execute"), ("candidate-small", "execute"), ("sim-small", "auction")]:
        with pytest.raises(ValueError):
            open_instance_bridge(manifest, instance, credentials(manifest, "live" if instance == "live-small" else "sim"),
                                 order_stage=stage)
    with pytest.raises(ProviderPermissionError):
        with open_instance_bridge(manifest, "sim-small", credentials(manifest, "sim"), order_stage="execute"):
            pytest.fail("server permission missing")
    assert [r["method"] for r in wires["sim"].requests] == ["ping"]
    assert not wires["live"].requests


def test_private_file_and_cli(runner, manifest, tmp_path, capsys):
    private = tmp_path / "private.toml"
    private.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in credentials(manifest, "sim").items()))
    private.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        runner.load_private(private)
    private.chmod(0o600)
    args = ["status", "--manifest", str(EXAMPLE), "--instance", "sim-small", "--private", str(private),
            "--root", str(tmp_path / "empty")]
    assert runner.main(args) == 0
    assert "dummy-credential" not in capsys.readouterr().out and not (tmp_path / "empty").exists()
    with pytest.raises(SystemExit):
        runner.main(args + ["--account", "override"])


def test_small_daily_restart_after_unknown_dispatch(runner, manifest, wires, tmp_path, monkeypatch):
    """Exercise the real daily script, SDK, execution and ledger with an ambiguous order response."""
    from bigqmt_signal_trader.compat.xttrader import BigQmtXtTrader
    from scripts import small_cap_v5_daily as daily
    from src.datahub.clock_sync import ClockGuard
    from src.utils import small_cap_live

    monkeypatch.setattr(BigQmtXtTrader, "_start_event_listener", lambda self: None)
    monkeypatch.setattr(BigQmtXtTrader, "_await_event_listener", lambda self: None)
    monkeypatch.setattr(ClockGuard, "check", lambda *a, **kw: None)
    monkeypatch.setattr(daily, "_check_is_trading_day", lambda day: (True, "2026-12-22", day))
    monkeypatch.setattr(daily, "prepare_v5_daily_pipeline", lambda **kw: targets(kw["state_dir"]) or {"status": "ok"})
    monkeypatch.setattr(daily, "execute_v5_rebalance_session", lambda *a, **kw: small_cap_live.execute_v5_rebalance_session(
        *a, **dict(kw, now_fn=lambda: NOW, seconds=0)))
    monkeypatch.setattr(daily, "cleanup_v5_unfilled_orders", lambda *a, **kw: small_cap_live.cleanup_v5_unfilled_orders(
        *a, **dict(kw, seconds=0)))
    wire = wires["sim"]
    wire.pong["allow_order_methods"] = True
    wire.data["query_stock_asset"] = {"cash": 1_000_000., "total_asset": 1_000_000.}
    wire.data["sim_order_stock"] = None
    args = manifest, "sim-small", credentials(manifest, "sim"), tmp_path
    assert runner.run_stage(*args, "prepare") == 0
    from contextlib import closing
    from src.trading import risk

    monkeypatch.setattr(risk, "_now", lambda: NOW)
    config = tomllib.loads(EXAMPLE.with_name("risk.example.toml").read_text())
    config["instances"].pop("sim-husky")
    for limits in (config["account"], config["instances"]["sim-small"]):
        limits.update(buy=True, reference_equity_yuan=1_000_000, peak_equity_yuan=1_000_000,
                      max_order_yuan=1_000_000, max_daily_yuan=1_000_000, min_cash_yuan=0,
                      max_symbol_yuan=1_000_000, max_exposure_yuan=1_000_000)
    with closing(runner.PortfolioLedger(manifest.layout(tmp_path, "sim-small").ledger)) as ledger:
        risk.RiskBook(ledger, wire.account).change(policy=risk.Policy.model_validate(config), revision=0,
                                                   operator="test", reason="synthetic restart")
    for stage in ("execute", "resume", "cleanup", "reconcile"):
        wire.closed = False
        assert runner.run_stage(*args, stage, enable_orders=stage != "reconcile") == 3
        assert wire.closed
    assert [r["method"] for r in wire.requests if r["method"].startswith("sim_")] == ["sim_order_stock"]
    layout = manifest.layout(tmp_path, "sim-small")
    with runner.PortfolioLedger.query_snapshot(layout.ledger) as ledger:
        pending = ledger.unresolved(wire.account, runner.SMALL)
        assert len(pending) == 1 and pending[0]["status"] == "unknown"
    assert (layout.state / "daily_nav_log.csv").exists()


def test_query_snapshot_includes_wal_and_discards_races(runner, tmp_path):
    from contextlib import closing

    path = tmp_path / "portfolio.sqlite"
    with closing(runner.PortfolioLedger(path)) as writer:
        writer.create_portfolio("sim", "one", 100., "2026-12-23")
        with runner.PortfolioLedger.query_snapshot(path) as reader:
            assert reader.wallet("sim", "one")["cash"] == 100.
    with pytest.raises(RuntimeError, match="changed during query"):
        with runner.PortfolioLedger.query_snapshot(path) as reader:
            assert reader.wallet("sim", "one")["cash"] == 100.
            with closing(runner.PortfolioLedger(path)) as writer:
                writer.create_portfolio("sim", "two", 200., "2026-12-23")


def test_unbound_or_redirected_state_cannot_be_adopted(runner, manifest, wires, tmp_path):
    args = manifest, "sim-small", credentials(manifest, "sim"), tmp_path
    with pytest.raises((FileNotFoundError, ValueError)):
        runner.run_stage(*args, "reconcile")
    layout = manifest.layout(tmp_path, "sim-small")
    layout.state.parent.mkdir(parents=True)
    layout.state.symlink_to(tmp_path / "other")
    with pytest.raises(ValueError, match="symlinks"):
        runner.run_stage(*args, "prepare")
    layout.state.unlink()
    targets(layout.state)
    with pytest.raises(ValueError, match="requires migration"):
        runner.run_stage(*args, "prepare")
    assert not layout.ledger.exists() and not wires["sim"].requests


def test_old_read_only_patch_cannot_accept_orders(manifest, wires):
    wire = wires["sim"]
    wire.pong["allow_order_methods"] = True
    wire.overrides["sim_dispatch_v1"] = None
    with pytest.raises(ProviderPermissionError):
        with open_instance_bridge(manifest, "sim-small", credentials(manifest, "sim"), order_stage="execute"):
            pytest.fail("server lacks simulation protocol")
    assert wire.closed and [r["method"] for r in wire.requests] == ["ping"]


def test_server_patch_rejects_mismatch_before_dispatch(tmp_path):
    import importlib.util
    import shutil
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import Mock

    from bigqmt_signal_trader import rpc_service
    from bigqmt_signal_trader.vk_rpc import BigQmtRpcHandlers

    relative = Path("src/bigqmt_signal_trader/rpc_service.py")
    source = tmp_path / relative
    source.parent.mkdir(parents=True)
    shutil.copyfile(rpc_service.__file__, source)
    subprocess.run(["git", "apply", "--include=" + str(relative), str(EXAMPLE.with_name("bridge_identity.patch"))],
                   cwd=tmp_path, check=True)
    spec = importlib.util.spec_from_file_location("bigqmt_signal_trader.patched_service", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    handlers = BigQmtRpcHandlers("fake-sim", SimpleNamespace(), None,
                                 order_gateway=SimpleNamespace(account_type="STOCK"))
    server = module.VkPubSubRpcService(None, handlers, account_id="fake-sim", transport=SimpleNamespace(),
                                      background_threads=False)
    server._publish_response = lambda *a: None
    handlers.handle = Mock(return_value={"success": True})
    identity = dict(environment="sim", qmt_host="192.168.0.100", channel="sim-vk")
    live = dict(environment="live", qmt_host="192.168.0.200", channel="live-vk")
    for method in ("sim_order_stock", "sim_cancel_order_stock_sysid"):
        for local, expected in [(None, identity), (live, live), (identity, None),
                                (identity, dict(identity, channel="other")), (identity, identity)]:
            handlers.bridge_identity = local
            request = dict(account_id="fake-sim", method=method,
                           params={"expected_bridge": expected, "account_id": "fake-sim"})
            reply = server.process_request(request)
            assert reply["method"] == method and reply.get("bridge_identity") == local
            assert reply["ok"] == (local == expected == identity)
            if reply["ok"]:
                assert reply["sim_dispatch_v1"] is True
                handlers.handle.assert_called_once_with(method[4:], {"account_id": "fake-sim"})
            else:
                handlers.handle.assert_not_called()
            handlers.handle.reset_mock()
