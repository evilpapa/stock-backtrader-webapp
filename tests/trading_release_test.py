"""Detached simulation releases using synthetic orders, models, partitions and calendar."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tomllib
import venv
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import lightgbm as lgb
import numpy as np
import pandas as pd
import pytest

from scripts import trading_release, trading_schedule, trading_watch
from src.broker_contracts import BrokerEvent, OrderRequest
from src.datahub.duckdb_frames import write_frame
from src.trading import ExecutionEngine, PaperBroker, Quote, operations, release, risk
from src.trading.deployment import SMALL, load_manifest
from src.trading.ownership import AccountReconciliationBlocked
from src.trading.portfolio import PortfolioLedger
from src.utils.attack_husky_live import MODEL_SPECS, STRATEGY_ID, VARIANT_NAME

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "deploy/trading"
DAY = "2026-12-23"
SIGNAL = "2026-12-22"
NOW = datetime.fromisoformat(DAY + "T08:10:00+08:00")
SYMBOL = "000001.SZ"


def write(path, value):
    path.write_text(json.dumps(value))


@pytest.fixture(scope="module")
def model():
    dataset = lgb.Dataset(np.arange(100.).reshape(-1, 1), label=np.arange(100.))
    return lgb.train(dict(num_threads=1, verbosity=-1), dataset, num_boost_round=1).model_to_string()


@pytest.fixture
def case(tmp_path, monkeypatch, model):
    monkeypatch.setattr(release, "_now", lambda: NOW)
    monkeypatch.setattr(risk, "_now", lambda: NOW.replace(hour=10))
    source = tmp_path / "developer"
    program, data = source / "code", source / "data"
    program.mkdir(parents=True)
    data.mkdir()
    manifest = load_manifest(CONFIG / "instances.example.toml")
    shutil.copyfile(CONFIG / "instances.example.toml", program / "instances.toml")
    for f in ("project/uv.lock", "project/pyproject.toml", "bigqmt-adapter/pyproject.toml",
              "qmt-parser/python/pyproject.toml", "project/scripts/trading_schedule.py",
              "project/scripts/trading_instance.py", "project/scripts/small_cap_v5_daily.py",
              "project/scripts/attack_husky_daily.py", "project/src/trading/release.py",
              "project/src/trading/risk.py", "project/src/trading/portfolio.py"):
        path = program / f
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# synthetic")
    for f in ("uv.lock", "pyproject.toml"):
        shutil.copyfile(ROOT / f, program / "project" / f)
    for relative, name in [("bigqmt-adapter", "bigqmt-adapter"), ("qmt-parser/python", "qmt-parser")]:
        (program / relative / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
        (program / relative / "__init__.py").write_text("# synthetic")
    for spec in MODEL_SPECS.values():
        path = program / "models" / spec.format(year=2026)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(model)
    meta = dict(build="v1", project_commit="1"*40, adapter_commit="2"*40, parser_commit="3"*40,
                ledger_schema=release.LEDGER_SCHEMA, risk_version=1, model_year=2026, variant="milestone-1")
    write(program / "release.json", meta)
    snap = dict(source="mock", version="s1", trade_date=DAY, signal_date=SIGNAL,
                cutoff=SIGNAL+"T15:00:00+08:00", available_at=DAY+"T08:00:00+08:00",
                inputs_sha256=release.describe(program)["inputs_sha256"])
    write(data / "snapshot.json", snap)
    (data / "targets_20261223.csv").write_text(
        f"strategy_id,signal_date,trade_date,symbol,target_weight\n{SMALL},{SIGNAL},{DAY},{SYMBOL},0.01\n")
    header = dict(trade_date=DAY, signal_date=SIGNAL, snapshot_version=22, strategy_id=STRATEGY_ID,
                  models_verified=len(MODEL_SPECS), variant=VARIANT_NAME, candidate_count=1,
                  prepared_at=DAY+"T07:55:00+08:00")
    write(data / "premarket_20261223.json", header)
    write_frame(data / "premarket_20261223.duckdb", pd.DataFrame([dict(date=pd.Timestamp(DAY), ts_code=SYMBOL)]))
    write_frame(data / "raw/daily/20261222.duckdb", pd.DataFrame([dict(trade_date="20261222", ts_code=SYMBOL, close=10.)]))
    ledger = manifest.account_ledger(tmp_path, "sim")
    profile = dict(environment="sim", account_id="fake", **manifest.sim.model_dump())
    instances = {i.instance_id: i.model_dump() for i in manifest.instances if i.role == "stable"}
    with closing(PortfolioLedger(ledger)) as db:
        write(ledger.with_name("bindings.json"), dict(profile=profile, instances=instances))
        for item in instances.values():
            db.create_portfolio("fake", item["strategy_id"], item["capital_yuan"], DAY)
            (ledger.parent / "instances" / item["instance_id"]).mkdir(parents=True)
        policy = tomllib.loads((CONFIG / "risk.example.toml").read_text())
        for scope in (policy["account"], policy["instances"]["sim-small"]):
            scope["buy"] = True
        book = risk.RiskBook(db, "fake")
        book.change(policy=risk.Policy.model_validate(policy), revision=0, operator="test", reason="drill")
        yield SimpleNamespace(root=tmp_path, ledger=ledger, db=db, book=book, manifest=manifest, source=source,
                              home=ledger.parent / "publication", program=program, data=data, meta=meta, snap=snap)


def program(c, build="v1"):
    write(c.program / "release.json", dict(c.meta, build=build))
    pin = release.describe(c.program)["sha256"]
    target = release.install(c.ledger, c.program, pin, "programs")
    venv.EnvBuilder(symlinks=True).create(target / ".venv")
    release.select(c.ledger, "activate", pin)
    return target


def publish(c):
    pin = release.describe(c.data)["sha256"]
    target = release.install(c.ledger, c.data, pin, "snapshots")
    release.select(c.ledger, "publish", pin)
    return target


class InterruptedBroker(PaperBroker):
    """Lose the reply after acceptance, then delay fills until the link recovers."""
    requires_fresh_quotes = True
    connection = "online"
    cash_error = 0

    def submit(self, request):
        super().submit(request)
        self.connection = "offline"
        raise TimeoutError("lost reply")

    def poll(self):
        if self.connection == "offline":
            raise ConnectionError("disconnected")
        return [] if self.connection == "delayed" else super().poll()

    def snapshot(self):
        # Independent counterparty balances for this single synthetic execution.
        positions = []
        cash = 2_000_000.
        if self.filled.get("drill1"):
            positions.append(dict(symbol=SYMBOL, quantity=100, sellable=0, price=10.))
            cash -= 1_005.
        return dict(account_id=self.account_id, cash=cash + self.cash_error,
                    frozen_cash=0., positions=positions, orders=[])


def test_disconnected_stop_rollback_and_isolated_restore(case, monkeypatch, tmp_path_factory):
    c = case
    first = program(c)
    daily = publish(c)
    program(c, "v2")
    shutil.rmtree(c.source)
    now = risk._now()
    identity = dict(environment="sim", account_alias=c.manifest.sim.account_alias)
    host = operations.Host(root=str(c.root), **identity)
    export = tmp_path_factory.mktemp("observer")

    def alerts(at):
        monkeypatch.setattr(operations, "_now", lambda: at)
        operations.publish(host, export)
        active, _, usable = trading_watch.evaluate(
            export / "sim.json", state={"active": {}, "pending": {}},
            max_age_seconds=120, now=at, **identity)
        assert usable
        return active

    broker = InterruptedBroker("fake")
    order = dict(symbol=SYMBOL, side="buy", quantity=100, limit_price=10., now=now,
                 quote=Quote(SYMBOL, 10., now, "xtquant", upper_limit=11., lower_limit=9.))
    with closing(PortfolioLedger(c.ledger, existing_only=True)) as db:
        engine = ExecutionEngine(db, broker, SMALL)
        assert engine.submit_order(client_id="drill1", **order)["outcome"] == "unknown"
        with pytest.raises(ConnectionError, match="disconnected"):
            engine.submit_order(client_id="drill2", **order)
    assert "unknown_orders" in alerts(now)

    # New connection and engine. The durable reservation must survive missing callbacks.
    broker.connection = "delayed"
    engine = ExecutionEngine(c.db, broker, SMALL)
    assert engine.submit_order(client_id="drill1", **order)["outcome"] == "unknown"
    with pytest.raises(RuntimeError, match="unresolved"):
        engine.submit_order(client_id="drill2", **order)
    assert c.db.available_cash("fake", SMALL) == 998_995.
    broker.connection = "online"
    engine.sync()
    assert engine.order_status("drill1")["success"]
    broker.cash_error = -100
    with pytest.raises(AccountReconciliationBlocked):
        engine.submit_order(client_id="drill2", **order)
    broker.cash_error = 0
    revision = c.book.change(mode="emergency_stop", operator="tester", reason="drill")
    active = alerts(now.replace(second=15))
    assert "stopped_emergency_stop" in active and "unknown_orders" not in active
    monkeypatch.setattr(release, "_now", lambda: NOW.replace(hour=16, minute=30))
    status = release.select(c.ledger, "rollback", first.name)
    assert status["revision"] == revision and status["mode"] == "emergency_stop"
    assert (c.home / "current").resolve() == first and (c.home / "daily").resolve() == daily

    # No writers in this fixture. SQLite backup includes committed WAL and risk history.
    backup = c.root / "backup"
    backup.mkdir()
    with closing(sqlite3.connect(c.ledger.as_uri() + "?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(backup / c.ledger.name)) as dest:
        source.backup(dest)
        assert dest.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    shutil.copyfile(c.ledger.with_name("bindings.json"), backup / "bindings.json")
    restored = c.manifest.account_ledger(c.root / "recovery", "sim")
    shutil.copytree(backup, restored.parent)
    assert risk.bindings(restored) == risk.bindings(c.ledger)
    before = c.book.status()
    with closing(PortfolioLedger(restored, existing_only=True)) as db:
        recovered = risk.RiskBook(db, "fake")
        assert recovered.status() == before
        assert db.order("drill1") == c.db.order("drill1")
        assert not db.account_unresolved("fake") and not db.has_unresolved_cancellation("fake")
        assert db.available_cash("fake", SMALL) == db.wallet("fake", SMALL)["cash"] == 998_995.
        assert db.positions("fake", SMALL)[SYMBOL]["sellable"] == 0
        report = db.reconciliation("fake", broker.snapshot())
        assert report["ok"] and not report["unallocated_positions"]
        assert report["allocated_cash"] == report["broker_cash_and_frozen"] == 1_998_995.
        # Replay in the original grant window to isolate the stop from session/expiry checks.
        with pytest.raises(risk.RiskDenied, match="emergency_stop"):
            ExecutionEngine(db, broker, SMALL).submit_order(client_id="drill2", **order)
        assert recovered.status()["recent"] != before["recent"]
        assert not db.order("drill2")
    assert c.book.status() == before
    assert broker.filled == {"drill1": 100}


def test_rollback_preserves_partial_fill_freeze_batch_and_stop(case):
    c = case
    first = program(c)
    data = publish(c)
    second = program(c, "v2")
    assert (c.home / "current").resolve() == second
    c.db.create_batch("fake", SMALL, SIGNAL, DAY, {"desired": {SYMBOL: 200}})
    order = OrderRequest("buy", "fake", SMALL, "explicit", SYMBOL, "buy", 200, 10., DAY)
    c.db.reserve(order, snapshot=dict(account_id="fake", positions=[], cash=2e6, orders=[]))
    c.db.update_status("buy", "submitted", "100")
    c.db.ingest_event(BrokerEvent("trade", "fake", NOW.replace(hour=10), "buy", "100", SYMBOL, "buy",
                                  quantity=100, price=10., trade_id="fill"), SMALL)
    revision = c.book.change(mode="emergency_stop", operator="tester", reason="mock stop")
    cash = c.db.available_cash("fake", SMALL)
    assert cash < c.db.wallet("fake", SMALL)["cash"] < 1_000_000
    inode = c.ledger.stat().st_ino
    shutil.rmtree(c.source)
    status = release.select(c.ledger, "rollback", first.name)
    assert status["pending"] == 1 and status["revision"] == revision and status["mode"] == "emergency_stop"
    assert (c.home / "current").resolve() == first and (c.home / "daily").resolve() == data
    assert c.ledger.stat().st_ino == inode
    with PortfolioLedger.query_snapshot(c.ledger) as db:
        assert db.order("buy")["filled"] == db.pending(db.order("buy")) == 100
        assert db.positions("fake", SMALL)[SYMBOL]["sellable"] == 0
        assert db.get_batch("fake", SMALL, DAY)
        assert db.available_cash("fake", SMALL) == cash
        assert risk.RiskBook(db, "fake").state()["mode"] == "emergency_stop"


@pytest.mark.parametrize("name", ["project/uv.lock", "project/scripts/trading_schedule.py", "instances.toml",
                                  "bigqmt-adapter/pyproject.toml", "models/r22/sell10_2026.txt"])
def test_reject_modified_package(case, name):
    digest = release.describe(case.program)["sha256"]
    (case.program / name).write_text("changed")
    with pytest.raises(ValueError, match="checksum"):
        release.install(case.ledger, case.program, digest, "programs")
    assert not case.home.exists()


@pytest.mark.parametrize("name", [".env", "bindings.json", "portfolios.sqlite", "sim.toml", "backup.pem"])
def test_exclude_private_state(case, name):
    (case.program / name).touch()
    with pytest.raises(ValueError, match="unsafe"):
        release.describe(case.program)


def test_symlinks_and_invalid_address(case):
    (case.program / "alias").symlink_to(case.data)
    with pytest.raises(ValueError, match="unsafe"):
        release.describe(case.program)
    with pytest.raises(ValueError, match="address"):
        release.install(case.ledger, case.program, "../other", "programs")


@pytest.mark.parametrize("key,value", [
    ("cutoff", SIGNAL + "T14:59:59+08:00"), ("cutoff", DAY + "T07:50:00+08:00"),
    ("available_at", DAY + "T08:11:00+08:00"), ("available_at", DAY + "T08:00:00"),
    ("trade_date", SIGNAL), ("signal_date", "2026-12-21"),
])
def test_cutoff(case, key, value):
    write(case.data / "snapshot.json", dict(case.snap, **{key: value}))
    with pytest.raises(ValueError):
        publish(case)
    assert not case.home.exists()


@pytest.mark.parametrize("name", ["targets_20261223.csv", "premarket_20261223.json",
                                  "premarket_20261223.duckdb", "raw/daily/20261222.duckdb"])
def test_missing_snapshot_input(case, name):
    (case.data / name).unlink()
    with pytest.raises(ValueError, match="incomplete"):
        publish(case)


def test_future_daily_partition_and_forged_date(case):
    path = case.data / "raw/daily/20261222.duckdb"
    write_frame(path, pd.DataFrame([dict(trade_date="20261223", ts_code=SYMBOL, close=10.)]))
    with pytest.raises(ValueError, match="partition"):
        publish(case)
    path.rename(path.with_name("20261223.duckdb"))
    write_frame(path, pd.DataFrame([dict(trade_date="20261222", ts_code=SYMBOL, close=10.)]))
    with pytest.raises(ValueError, match="future"):
        publish(case)


def test_invalid_model_and_schema(case):
    write(case.program / "release.json", dict(case.meta, ledger_schema="1"*64))
    with pytest.raises(ValueError, match="schema"):
        release.install(case.ledger, case.program, release.describe(case.program)["sha256"], "programs")
    (case.program / "models/r22/sell10_2026.txt").unlink()
    with pytest.raises(ValueError, match="models"):
        program(case)


def test_incompatible_ledger_does_not_replace_pointer(case):
    first = program(case)
    second = program(case, "v2")
    case.db._db.execute("ALTER TABLE orders ADD COLUMN incompatible TEXT")
    with pytest.raises(ValueError, match="schema"):
        release.select(case.ledger, "rollback", first.name)
    assert (case.home / "current").resolve() == second


def test_atomic_switch_guards(case, monkeypatch):
    first = program(case)
    second = program(case, "v2")
    with release._lock(case.home, write=False), pytest.raises(BlockingIOError):
        release.select(case.ledger, "rollback", first.name)
    monkeypatch.setattr(release, "_now", lambda: NOW.replace(hour=10))
    with pytest.raises(ValueError, match="protected"):
        release.select(case.ledger, "rollback", first.name)
    monkeypatch.setattr(release, "_now", lambda: NOW.replace(hour=17))
    lock = first / "bundle/project/uv.lock"
    lock.chmod(0o600)
    lock.write_text("changed")
    with pytest.raises(ValueError, match="checksum"):
        release.select(case.ledger, "rollback", first.name)
    assert (case.home / "current").resolve() == second


def test_mismatched_contract_and_risk(case):
    current = program(case)
    previous = publish(case)
    write(case.data / "snapshot.json", dict(case.snap, inputs_sha256="f"*64))
    with pytest.raises(ValueError, match="mismatch"):
        publish(case)
    assert (case.home / "daily").resolve() == previous
    case.meta["risk_version"] = 2
    with pytest.raises(ValueError, match="risk version"):
        program(case, "v2")
    assert (case.home / "current").resolve() == current


def test_cli_and_render(case, tmp_path, capsys):
    assert trading_release.main(["digest", str(case.program)]) == 0
    proof = json.loads(capsys.readouterr().out)
    assert proof["sha256"] == release.describe(case.program)["sha256"]
    output = tmp_path / "units"
    trading_schedule.render(output, release_home=case.home)
    unit = (output / "small-cap-v5-execute@.service").read_text()
    assert f"WorkingDirectory={case.home}/current/bundle/project" in unit
    assert f"ExecStart={case.home}/current/.venv/bin/python" in unit
    assert f"Environment=QUANT_RELEASE_HOME={case.home}" in unit


def test_disconnected_process_uses_local_program_and_both_inputs(case):
    # Boot a copied application in a fresh interpreter. Reuse installed third-party wheels for the drill.
    for package in ("scripts", "src"):
        for source in (ROOT / package).rglob("*.py"):
            dest = case.program / "project" / source.relative_to(ROOT)
            dest.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(source, dest)
    target = program(case)
    data = publish(case)
    shutil.rmtree(case.source)
    environment = dict(os.environ, QUANT_RELEASE_HOME=str(case.home), PYTHONPATH=os.pathsep.join(
        p for p in sys.path if p.endswith("site-packages")), PYTHONNOUSERSITE="1")
    probe = """
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock
import sys
from scripts import trading_instance as runner, small_cap_v5_daily as small, attack_husky_daily as husky
from src.trading import release, risk
from src.trading.deployment import load_manifest
from src.trading.models import Quote
from src.utils.attack_husky_live import load_frozen_models, load_premarket_candidates

class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.fromisoformat("2026-12-23T10:00:00+08:00")

runner.datetime = small.datetime = husky.datetime = Clock
risk._now = Clock.now
small._check_is_trading_day = husky._check_is_trading_day = lambda day: (True, "2026-12-22", day)
root = Path(sys.argv[1])
manifest = load_manifest(Path("../instances.toml"))
profile = dict(environment="sim", account_id="fake", username="mock", password="fake", **manifest.sim.model_dump())
stub = Mock(account_id="fake", requires_fresh_quotes=True)
stub.poll.return_value = []
stub.submit.return_value = "101"
stub.snapshot.return_value = dict(account_id="fake", cash=2000000., frozen_cash=0., positions=[], orders=[])
@contextmanager
def bridge(*args, **kw):
    yield stub, Mock()
runner.open_instance_bridge = bridge
def run(instance, stage):
    return runner.run_stage(manifest, instance, profile, root, stage, enable_orders=stage in ("auction","execute"))
assert run("sim-small", "prepare") == run("sim-husky", "prepare") == 0
def execute(engine, quotes, **kw):
    assert kw["weights"] == {"000001.SZ": .01}
    q = Quote("000001.SZ", 10., Clock.now(), "xtquant", upper_limit=11., lower_limit=9.)
    result = engine.rebalance(kw["weights"], {q.symbol:q}, signal_date=kw["signal_date"],
                              trade_date=kw["trade_date"], now=Clock.now())
    return result, {q.symbol:q}
small.execute_v5_rebalance_session = execute

assert run("sim-small", "execute") == 3
assert stub.submit.call_count == 1
def auction(args, day, *unused):
    assert load_premarket_candidates(args.published.data, day).ts_code.tolist() == ["000001.SZ"]
    assert args.raw_data_dir == args.published.data
    assert len(load_frozen_models(args.cache_dir, args.model_year)) == 17
    return 0, "synthetic"
husky._run_auction = auction
assert run("sim-husky", "auction") == 0
with release.published_inputs(manifest.account_ledger(root, "sim"), manifest, "execute", Clock.now()) as runtime:
    assert runtime.signal_date == "2026-12-22"
    target = runtime.data / "targets_20261223.csv"
    original = target.read_bytes()
target.chmod(0o600)
target.write_text("tampered")
try:
    run("sim-small", "execute")
except ValueError as error:
    assert "checksum" in str(error)
else:
    raise AssertionError("accepted altered snapshot")
assert stub.submit.call_count == 1
assert run("sim-small", "reconcile") == 3
target.write_bytes(original)
target.chmod(0o400)
print("offline complete")
"""
    result = subprocess.run([case.home / "current/.venv/bin/python", "-B", "-c", probe, str(case.root)],
                            cwd=target / "bundle/project", env=environment, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    assert "offline complete" in result.stdout
    assert (case.ledger.parent / "instances/sim-small/daily_nav_log.csv").is_file()
    assert release.describe(data / "bundle")["sha256"] == data.name


def test_invalid_lock(case):
    (case.program / "project/uv.lock").write_text("version = 1")
    with pytest.raises(ValueError, match="dependency"):
        program(case)


def test_rollback_rejects_different_model_set(case):
    previous = program(case)
    model = case.program / "models/r22/sell10_2026.txt"
    model.write_bytes(model.read_bytes() + b"\n")
    current = program(case, "v2")
    write(case.data / "snapshot.json", dict(case.snap, inputs_sha256=release.describe(case.program)["inputs_sha256"]))
    publish(case)
    with pytest.raises(ValueError, match="model"):
        release.select(case.ledger, "rollback", previous.name)
    assert (case.home / "current").resolve() == current


def test_earlier_snapshot_does_not_replace_current(case):
    program(case)
    current = publish(case)
    write(case.data / "snapshot.json", dict(case.snap, available_at=DAY+"T07:59:59+08:00"))
    with pytest.raises(ValueError, match="regress"):
        publish(case)
    assert (case.home / "daily").resolve() == current


def test_running_wrong_tree_blocked_before_dispatch(case):
    program(case)
    publish(case)
    with pytest.raises(ValueError, match="running program"):
        with release.published_inputs(case.ledger, case.manifest, "execute", NOW):
            pytest.fail("unpublished code ran")


def test_expired_snapshot(case, monkeypatch):
    program(case)
    monkeypatch.setattr(release, "_now", lambda: NOW.replace(day=24))
    with pytest.raises(ValueError, match="expired"):
        publish(case)


def test_invalid_target_signal(case):
    target = case.data / "targets_20261223.csv"
    target.write_text(target.read_text().replace(SIGNAL, DAY))
    with pytest.raises(ValueError):
        publish(case)


def test_mismatched_premarket(case):
    header = case.data / "premarket_20261223.json"
    write(header, dict(json.loads(header.read_text()), models_verified=16))
    with pytest.raises(ValueError, match="premarket"):
        publish(case)
