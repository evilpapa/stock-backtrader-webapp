"""D14 uses temporary registered simulation wallets and synthetic quotes and contracts only."""
import json
import subprocess
import sys
import tomllib
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from scripts import trading_risk
from src.broker_contracts import BrokerEvent
from src.trading import ExecutionEngine, PortfolioLedger, Quote, risk
from src.trading.deployment import HUSKY, SMALL, load_manifest
from src.trading.risk import Policy, RiskBook, RiskDenied

NOW = datetime.fromisoformat("2026-12-23T10:00:00+08:00")
DAY = NOW.date().isoformat()
A, B = "600000.SH", "000001.SZ"
CONFIG = Path(__file__).resolve().parents[1] / "deploy/trading"
OP = dict(operator="tester", reason="mock drill")


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(risk, "_now", lambda: NOW)
    manifest = load_manifest(CONFIG / "instances.example.toml")
    path = manifest.account_ledger(tmp_path, "sim")
    profile = dict(environment="sim", account_id="fake", **manifest.sim.model_dump())
    instances = {i.instance_id: i.model_dump() for i in manifest.instances if i.role == "stable"}
    config = tomllib.loads((CONFIG / "risk.example.toml").read_text())
    snapshot = dict(account_id="fake", cash=2_000_000., frozen_cash=0., positions=[], orders=[])
    stub = Mock(account_id="fake", requires_fresh_quotes=True)
    stub.snapshot.return_value = snapshot
    stub.poll.return_value = []
    stub.submit.return_value = "001"
    with closing(PortfolioLedger(path)) as ledger:
        path.with_name("bindings.json").write_text(json.dumps(dict(profile=profile, instances=instances)))
        for item in instances.values():
            ledger.create_portfolio("fake", item["strategy_id"], item["capital_yuan"], DAY)
        yield SimpleNamespace(path=path, config=config, snapshot=snapshot, broker=stub, ledger=ledger,
                              small=ExecutionEngine(ledger, stub, SMALL), husky=ExecutionEngine(ledger, stub, HUSKY),
                              book=RiskBook(ledger, "fake"), cli=["--root", str(tmp_path), "--account-alias", "paper-main"])


def install(c, *, version=1, allow=True, stopped=False):
    c.config["version"] = version
    if allow:
        for limits in (c.config["account"], *c.config["instances"].values()):
            limits.update(buy=True, sell=True, cancel=True, cancel_when_stopped=stopped)
    return c.book.change(**OP, revision=c.book.state()["revision"], policy=Policy.model_validate(c.config))


def control(c, mode, instance=None):
    return c.book.change(**OP, revision=c.book.state()["revision"], mode=mode, instance=instance)


def quote(s):
    return Quote(s, 10., NOW, "xtquant", upper_limit=11., lower_limit=9.)


def submit(engine, cid="a", s=A, side="buy"):
    return engine.submit_order(client_id=cid, symbol=s, side=side, quantity=100, limit_price=10.,
                               quote=quote(s), now=NOW)


def batch(c):
    orders = [dict(client_id=cid, quantity=100, side="buy", symbol=s, limit_price=10.)
              for cid, s in (("a", A), ("b", B))]
    return c.husky.submit_order_batch(orders, {s: quote(s) for s in (A, B)}, now=NOW, wait_settlement=False)


def report(cid="a", **kw):
    return BrokerEvent("order", "fake", NOW, cid, "001", A, "buy", "submitted", **kw)


def test_missing_policy_and_denied_permissions_are_audited(case):
    with pytest.raises(RiskDenied, match="missing_policy"):
        submit(case.small)
    install(case, allow=False)
    with pytest.raises(RiskDenied, match="account/buy"):
        submit(case.small)
    case.config["account"]["buy"] = True
    install(case, version=2, allow=False)
    with pytest.raises(RiskDenied, match="instance/buy"):
        submit(case.small)
    event = case.book.status()["recent"][0]["detail"]
    assert (event["instance"], event["version"], event["layer"], event["rule"], event["result"]) == (
        "sim-small", 2, "instance", "buy", "denied")
    assert event["intents"][0]["client_id"] == "a"
    assert not case.ledger.order("a")
    case.broker.submit.assert_not_called()


@pytest.mark.parametrize("field,value", [("environment", "live"), ("valid_until", NOW.replace(tzinfo=None)),
                                         ("valid_from", NOW.replace(hour=15)), ("version", True)])
def test_policy_schema(case, field, value):
    case.config[field] = value
    with pytest.raises(ValidationError):
        Policy.model_validate(case.config)


@pytest.mark.parametrize("key,value", [("max_drawdown", 1.1), ("min_cash_yuan", -1),
                                        ("max_exposure_yuan", float("inf")), ("bypass", True)])
def test_strict_limits(case, key, value):
    case.config["account"][key] = value
    with pytest.raises(ValidationError):
        install(case)


def test_version_time_and_instance_binding(case, monkeypatch):
    case.config["instances"].pop("sim-husky")
    install(case)
    with pytest.raises(RiskDenied, match="missing_or_changed_grant"):
        submit(case.husky)
    with pytest.raises(ValueError, match="version"):
        install(case)
    case.config["instances"]["sim-small"]["release"] = "unregistered"
    with pytest.raises(ValueError, match="binding"):
        install(case, version=2)
    for clock in (NOW.replace(hour=8), NOW.replace(hour=15)):
        monkeypatch.setattr(risk, "_now", lambda: clock)
        with pytest.raises(RiskDenied, match="authorization_window"):
            submit(case.small)
    case.broker.submit.assert_not_called()


@pytest.mark.parametrize("layer", ["account", "instance"])
@pytest.mark.parametrize("rule,value", [
    ("max_order_yuan", 999), ("max_daily_yuan", 999), ("min_cash_yuan", 999000),
    ("max_symbol_yuan", 999), ("max_exposure_yuan", 999), ("max_loss_yuan", 4),
    ("max_drawdown", 0.000001),
])
def test_buy_limits(case, layer, rule, value):
    limits = case.config["account"] if layer == "account" else case.config["instances"]["sim-small"]
    limits[rule] = 1999000 if rule == "min_cash_yuan" and layer == "account" else value
    install(case)
    with pytest.raises(RiskDenied, match=f"{layer}/{rule}"):
        submit(case.small)
    assert not case.ledger.order("a")
    case.broker.submit.assert_not_called()


@pytest.mark.parametrize("rule,value", [("max_daily_yuan", 1500), ("max_exposure_yuan", 1500),
                                        ("orders_per_minute", 1)])
def test_preflight_checks_whole_batch(case, rule, value):
    case.config["account"][rule] = value
    install(case)
    with pytest.raises(RiskDenied, match=rule):
        batch(case)
    case.broker.submit.assert_not_called()
    assert case.book.status()["recent"][0]["detail"]["preflight"]
    assert not case.ledger.account_unresolved("fake")


@pytest.mark.parametrize("rule,value", [("max_daily_yuan", 1500), ("orders_per_minute", 1),
                                        ("max_exposure_yuan", 1500), ("max_symbol_yuan", 1500)])
def test_cross_strategy_reservations_and_retry(case, rule, value):
    case.config["account"][rule] = value
    install(case)
    submit(case.small)
    submit(case.small)
    with pytest.raises(RiskDenied, match=rule):
        submit(case.husky, "b", A if rule == "max_symbol_yuan" else B)
    assert case.broker.submit.call_count == 1


def test_valuation_and_manual_holdings(case):
    case.snapshot["positions"].append(dict(symbol=B, quantity=100, sellable=100))
    case.config["account"]["max_exposure_yuan"] = 1900
    install(case)
    with pytest.raises(RiskDenied, match="missing_valuation"):
        submit(case.small)
    case.snapshot["positions"][0]["market_value"] = 1000.
    with pytest.raises(RiskDenied, match="max_exposure_yuan"):
        submit(case.small)


def test_sell_only_intersection_never_liquidates(case):
    case.ledger.seed_position("fake", SMALL, A, 100, 100, 10.)
    case.snapshot["positions"].append(dict(symbol=A, quantity=100, sellable=100, price=10.))
    install(case)
    control(case, "sell_only", "sim-small")
    with pytest.raises(RiskDenied, match="instance/sell_only"):
        submit(case.small, s=B)
    control(case, "paused")
    with pytest.raises(RiskDenied, match="account/paused"):
        submit(case.small, side="sell")
    control(case, "normal")
    case.broker.submit.assert_not_called()
    submit(case.small, side="sell")
    assert case.broker.submit.call_args.args[0].side == "sell"
    assert case.broker.submit.call_count == 1
    case.broker.cancel.assert_not_called()


def test_stop_interrupts_async_batch_and_survives_replacement(case):
    revision = install(case)

    def stop(_, **kwargs):
        with closing(PortfolioLedger(case.path)) as db:
            RiskBook(db, "fake").change(**OP, mode="emergency_stop")
        return ""

    case.broker.submit.side_effect = stop
    rows = batch(case)
    assert [r["status"] for r in rows] == ["sending", "error"], rows
    assert "emergency_stop" in rows[1]["detail"]
    assert not case.ledger.order("b")
    assert case.book.status()["pending_buys"] == ["a"]
    with pytest.raises(ValueError, match="stale"):
        case.book.change(**OP, mode="normal", revision=revision)
    install(case, version=2)
    assert case.book.state()["mode"] == "emergency_stop"
    case.broker.cancel.assert_not_called()
    case.broker.poll.return_value = [report()]
    case.husky.sync()
    assert case.ledger.order("a")["broker_id"] == "001"
    assert case.broker.submit.call_count == 1


@pytest.mark.parametrize("mode", ["paused", "emergency_stop", "sell_only"])
def test_rebalance_restart_no_automatic_resume(case, mode):
    install(case)
    control(case, mode)
    for _ in range(2):
        with closing(PortfolioLedger(case.path)) as ledger:
            with pytest.raises(RiskDenied, match=mode):
                ExecutionEngine(ledger, case.broker, SMALL).rebalance(
                    {A: .01}, {A: quote(A)}, signal_date="2026-12-22", trade_date=DAY, now=NOW)
    assert case.ledger.get_batch("fake", SMALL, DAY)
    case.broker.submit.assert_not_called()
    case.broker.cancel.assert_not_called()


def test_stopped_cancel_requires_both_grants_and_exact_ownership(case):
    install(case)
    submit(case.small)
    control(case, "emergency_stop")
    case.snapshot["orders"] = [dict(status="submitted", event=report())]
    with pytest.raises(RiskDenied, match="account/cancel_when_stopped"):
        case.small.cancel("a")
    case.config["account"]["cancel_when_stopped"] = True
    install(case, version=2, allow=False)
    with pytest.raises(RiskDenied, match="instance/cancel_when_stopped"):
        case.small.cancel("a")
    assert not case.ledger.cancellation("a")
    install(case, version=3, stopped=True)
    with pytest.raises(ValueError, match="owned"):
        case.husky.cancel("a")
    with pytest.raises(ValueError, match="owned"):
        case.small.cancel("desk")
    case.snapshot["orders"] = [dict(status="submitted", event=report("desk"))]
    with pytest.raises(ValueError, match="ownership"):
        case.small.cancel("a")
    case.broker.cancel.assert_not_called()
    case.snapshot["orders"] = [dict(status="submitted", event=report())]
    case.small.cancel("a")
    case.small.cancel("a")
    assert case.broker.cancel.call_count == 1
    assert case.broker.cancel.call_args.args[1] == "001"


def test_rate_window_and_cancellation_are_independent(case, monkeypatch):
    case.config["account"].update(cancels_per_minute=1, orders_per_minute=1)
    install(case)
    submit(case.small)
    with pytest.raises(RiskDenied, match="orders_per_minute"):
        submit(case.husky, "b", B)
    monkeypatch.setattr(risk, "_now", lambda: NOW + timedelta(seconds=60))
    case.broker.submit.return_value = "002"
    submit(case.husky, "b", B)
    event = BrokerEvent("order", "fake", NOW, "b", "002", B, "buy", "submitted")
    case.snapshot["orders"] = [dict(status="submitted", event=e) for e in (report(), event)]
    case.small.cancel("a")
    with pytest.raises(RiskDenied, match="cancels_per_minute"):
        case.husky.cancel("b")
    assert case.broker.cancel.call_count == 1


def test_cli_cross_process_stop_install_and_explicit_recovery(case, tmp_path, capsys):
    file = tmp_path / "private.toml"
    file.write_bytes((CONFIG / "risk.example.toml").read_bytes())
    args = [*case.cli, "--operator", "tester", "--reason", "drill"]
    file.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        trading_risk.main(["install", *args, "--policy", str(file), "--revision", "0"])
    file.chmod(0o600)
    trading_risk.main(["install", *args, "--policy", str(file), "--revision", "0"])
    capsys.readouterr()
    subprocess.run([sys.executable, "-m", "scripts.trading_risk", "emergency_stop", *args],
                   check=True, capture_output=True, timeout=20)
    trading_risk.main(["status", *case.cli])
    status = json.loads(capsys.readouterr().out)
    assert status["mode"] == "emergency_stop"
    assert "fake" not in json.dumps(status)
    with pytest.raises(RiskDenied, match="emergency_stop"):
        submit(case.small)
    trading_risk.main(["normal", *args, "--revision", str(status["revision"])])
    with pytest.raises(RiskDenied, match="account/buy"):
        submit(case.small)
    case.broker.submit.assert_not_called()


def test_manual_buy_in_exposure_and_stop_report(case):
    from src.trading.allocation import Posting

    case.snapshot.update(cash=2_010_000.)
    allocations = case.ledger.allocations("fake")
    allocations.baseline(Posting("base", "tester", NOW), case.snapshot, manual_cash=10000.)
    manual = report("desk")
    allocations.confirm_manual(Posting("verify", "tester", NOW), manual, quantity=100, limit_price=10.)
    case.snapshot["orders"] = [dict(status="submitted", event=manual)]
    case.config["account"]["max_exposure_yuan"] = 1500
    install(case, stopped=True)
    with pytest.raises(RiskDenied, match="max_exposure_yuan"):
        submit(case.small, "b", B)
    control(case, "emergency_stop")
    assert case.book.status()["manual_buys"] == 1
    with pytest.raises(ValueError, match="owned"):
        case.small.cancel("desk")
    case.broker.cancel.assert_not_called()
    case.broker.submit.assert_not_called()


def test_configured_ledger_fails_closed_after_loss_of_registry(case):
    install(case)
    case.path.with_name("bindings.json").unlink()
    with closing(PortfolioLedger(case.path)) as db:
        with pytest.raises(RiskDenied, match="invalid_binding"):
            submit(ExecutionEngine(db, case.broker, SMALL))
    case.broker.submit.assert_not_called()


def test_either_scope_can_restrict_without_relaxing_the_other(case):
    install(case)
    control(case, "sell_only")
    control(case, "normal", "sim-small")
    with pytest.raises(RiskDenied, match="account/sell_only"):
        submit(case.small)
    control(case, "paused", "sim-small")
    control(case, "normal")
    with pytest.raises(RiskDenied, match="instance/paused"):
        submit(case.small)
    submit(case.husky)
    assert case.broker.submit.call_count == 1
