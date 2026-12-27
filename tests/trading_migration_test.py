"""Synthetic legacy trees. Do not read production or local simulation data."""
import fcntl
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import trading_instance, trading_migrate as tool
from src.trading import BrokerEvent, OrderRequest, PortfolioLedger
from src.trading.deployment import HUSKY, SMALL, load_manifest
from src.utils.small_cap_live import LEGACY_STRATEGY_IDS

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy/trading/instances.example.toml"
OLD = LEGACY_STRATEGY_IDS[0]
ACCOUNT, DAY, CODE = "fake-009", "2026-12-23", "000001.SZ"


def tree(path):
    return {p.relative_to(path): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in path.rglob("*")}


@pytest.fixture
def case(tmp_path):
    manifest = load_manifest(EXAMPLE)
    private = dict(manifest.sim.model_dump(), environment="sim", account_id=ACCOUNT,
                   username="test-user", password="private-value")
    source, logs, root = tmp_path / "old/trading", tmp_path / "old/logs", tmp_path / "new"
    for strategy, name in ((OLD, "small_cap"), (HUSKY, "attack_husky")):
        state = source / strategy
        (state / "runs/20261223").mkdir(parents=True)
        (state / "runs/20261223/report.json").write_text(json.dumps({"strategy_id": strategy}))
        (state / ".lock").write_text("old pid")
        (state / "daily_nav_log.csv").write_text(
            f"trade_date,account_id,strategy_id,equity\n{DAY},{ACCOUNT},{strategy},1000000\n")
        (logs / name).mkdir(parents=True)
        (logs / name / "daily.log").write_text(f"{strategy} original")
    for name in ("state.json", "signal_20261223.json"):
        (source / OLD / name).write_text(json.dumps(dict(strategy_id=OLD, launch_date=DAY)))
    for name in ("targets_latest.csv", "targets_20261223.csv"):
        (source / OLD / name).write_text(
            f"strategy_id,trade_date,signal_date,symbol,target_weight\n{OLD},{DAY},2026-12-22,{CODE},0.25\n")
    (source / HUSKY / "lots.json").write_text(json.dumps([dict(entry_date=DAY, ts_code=CODE, qty=300)]))
    (source / HUSKY / "premarket_20261223.duckdb").write_bytes(b"mock\x00snapshot")
    db = source / tool.LEDGER
    with closing(PortfolioLedger(db)) as ledger:
        for strategy in (OLD, HUSKY):
            ledger.create_portfolio(ACCOUNT, strategy, 1_000_000, DAY)
        ledger.seed_position(ACCOUNT, HUSKY, CODE, 300, 200, 9.)
        batch = ledger.create_batch(ACCOUNT, OLD, "2026-12-22", DAY, {"desired": {CODE: 100}})
        order = OrderRequest("client", ACCOUNT, OLD, batch, CODE, "buy", 100, 10., DAY)
        assert ledger.reserve(order)
        ledger.update_status("client", "submitted", "contract")
        fill = BrokerEvent("trade", ACCOUNT, datetime.fromisoformat(DAY), client_id="client", broker_id="contract",
                           symbol=CODE, side="buy", quantity=100, price=10., trade_id="trade")
        ledger.record_event(fill)
        ledger.apply_fill(fill, "client")
        ledger.corporate_action_proxy(ACCOUNT, OLD, DAY, {CODE: (10, 5)})
        cash = ledger.wallet(ACCOUNT, OLD)["cash"]
        ledger.reserve(OrderRequest("other", ACCOUNT, HUSKY, "batch", CODE, "sell", 100, 10., DAY))
        ledger.update_status("other", "submitted", "sell1")
        ledger.claim_cancel("other", ACCOUNT, HUSKY)
        ledger.cancel_result("other", "acknowledged")
        ledger.update_status("other", "canceled")
    return SimpleNamespace(source=source, logs=logs, root=root, db=db, manifest=manifest, private=private,
                           target=manifest.account_ledger(root, "sim").parent, cash=cash, fill=fill, batch=batch,
                           run=lambda **kw: tool.migrate(manifest, private, root, source=source, logs=logs, **kw))


def test_dry_run_migration_and_instance_readback(case, capsys):
    before = tree(case.source.parent)
    preview = case.run()
    assert preview["status"] == "dry_run" and not case.root.exists()
    assert preview["counts"] == dict(wallets=2, positions=2, batches=1, orders=2, fills=1,
                                      adjustments=1, events=1, cancel_requests=1)
    assert ACCOUNT not in json.dumps(preview)
    assert preview["wallets"][SMALL]["cash"] == case.cash
    assert preview["wallets"][HUSKY]["sellable"] == 200
    report = case.run(apply=True)
    assert report == dict(preview, status="migrated")
    assert tree(case.source.parent) == before
    receipt = case.target / "bindings.json"
    assert receipt.stat().st_mode & 0o777 == 0o600
    assert "private-value" not in receipt.read_text() and "test-user" not in receipt.read_text()
    small = case.manifest.layout(case.root, "sim-small")
    husky = case.manifest.layout(case.root, "sim-husky")
    assert (small.state / ".lock").read_bytes() == b""
    assert (small.state / "logs/daily.log").read_text() == OLD + " original"
    assert OLD in (small.state / "runs/20261223/report.json").read_text()
    for name in ("targets_latest.csv", "targets_20261223.csv", "daily_nav_log.csv", "signal_20261223.json", "state.json"):
        assert SMALL in (small.state / name).read_text() and OLD not in (small.state / name).read_text()
    for name in ("lots.json", "premarket_20261223.duckdb", "daily_nav_log.csv"):
        assert (case.source / HUSKY / name).read_bytes() == (husky.state / name).read_bytes()
    for instance, expected in (("sim-small", 200), ("sim-husky", 300)):
        assert trading_instance.run_stage(case.manifest, instance, case.private, case.root, "status") == 0
        assert json.loads(capsys.readouterr().out)["positions"][CODE]["quantity"] == expected
    current = tree(case.root)
    assert case.run(apply=True)["status"] == "unchanged"
    assert tree(case.root) == current
    with closing(PortfolioLedger(small.ledger)) as ledger:
        assert ledger.get_batch(ACCOUNT, SMALL, DAY)["id"] == case.batch
        assert ledger.order("client")["broker_id"] == "contract"
        assert ledger.cancellation("other")["state"] == "acknowledged"
        assert not ledger.apply_fill(case.fill, "client")
        ledger.corporate_action_proxy(ACCOUNT, SMALL, DAY, {CODE: (10, 5)})
        assert ledger.positions(ACCOUNT, SMALL)[CODE]["quantity"] == 200


@pytest.mark.parametrize("status,reported", [("unknown", 0), ("submitted", 0), ("cancel_pending", 0), ("canceled", 50)])
def test_unresolved_stays_blocked(case, status, reported):
    with closing(PortfolioLedger(case.db)) as ledger:
        ledger.reserve(OrderRequest("pending", ACCOUNT, OLD, case.batch, CODE, "buy", 100, 12., DAY))
        ledger.update_status("pending", status, "pending-1", reported=reported)
    for apply in (False, True):
        report = case.run(apply=apply)
        assert report["status"] == "blocked" and report["wallets"][SMALL]["unresolved"] == {status: 1}
        assert not case.target.exists() and not (case.root / "backups").exists()


def test_open_wal_snapshot_includes_commits_not_uncommitted_changes(case):
    with closing(sqlite3.connect(case.db)) as db:
        db.execute("UPDATE wallets SET cash=12345 WHERE strategy=?", (OLD,))
        db.commit()
        db.execute("UPDATE wallets SET cash=0 WHERE strategy=?", (OLD,))
        before = tree(case.source)
        preview = case.run()
        assert preview["wallets"][SMALL]["cash"] == 12345
        assert tree(case.source) == before
        db.rollback()


def test_backup_restore_without_source_and_tamper_detection(case, tmp_path):
    result = case.run(apply=True)
    archive = case.root / "backups/sim/paper-main" / result["backup_id"]
    assert OLD in (archive / "trading" / OLD / "state.json").read_text()
    restored = tmp_path / "restored"
    kwargs = dict(restore_from=archive, apply=True)
    report = tool.migrate(case.manifest, case.private, restored, **kwargs)
    assert report["status"] == "restored"
    assert tool._hash(restored / "sim/paper-main") == tool._hash(case.target)
    with closing(PortfolioLedger(restored / "sim/paper-main" / tool.LEDGER)) as ledger:
        ledger.seed_position(ACCOUNT, SMALL, "600000.SH", 100, 100, 10.)
    before = tree(restored)
    with pytest.raises(ValueError, match="destination differs"):
        tool.migrate(case.manifest, case.private, restored, **kwargs)
    assert tree(restored) == before
    (archive / "trading" / OLD / "state.json").write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        tool.migrate(case.manifest, case.private, tmp_path / "bad", **kwargs)


def test_interrupted_publish_resumes_from_exact_backup(case, monkeypatch):
    rename = Path.rename

    def fail_publish(path, target):
        if target == case.target:
            raise OSError("interruption")
        return rename(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_publish)
        with pytest.raises(OSError, match="interruption"):
            case.run(apply=True)
    assert not case.target.exists()
    backup, = (case.root / "backups/sim/paper-main").iterdir()
    assert case.run(apply=True)["backup_id"] == backup.name


def test_refuse_held_locks_or_changed_source(case, monkeypatch):
    with (case.source / HUSKY / ".lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="running"):
            case.run(apply=True)
    original = tool._build

    def drift(*args):
        report = original(*args)
        (case.logs / "small_cap/daily.log").write_text("changed")
        return report

    monkeypatch.setattr(tool, "_build", drift)
    with pytest.raises(ValueError, match="changed"):
        case.run(apply=True)
    assert not case.target.exists()


@pytest.mark.parametrize("fault", ["account", "capital", "wallet", "old_new", "unknown", "ambiguous", "state",
                                    "link", "csv", "nav", "lots", "orphan", "integrity", "ledger_link"])
def test_reject_inconsistent_inputs(case, fault):
    if fault == "account":
        case.private["account_id"] = "wrong"
    elif fault == "capital":
        with closing(sqlite3.connect(case.db)) as db, db:
            db.execute("UPDATE wallets SET initial_cash=1")
    elif fault in {"wallet", "old_new", "unknown"}:
        with closing(PortfolioLedger(case.db)) as ledger:
            ledger.create_portfolio("other" if fault == "wallet" else ACCOUNT,
                                    SMALL if fault == "old_new" else "unexpected", 1_000_000, DAY)
    elif fault == "ambiguous":
        (case.source / SMALL).mkdir()
    elif fault == "state":
        (case.source / OLD / "state.json").write_text('{"strategy_id":"foreign"}')
    elif fault == "link":
        (case.source / OLD / "escape").symlink_to(case.logs)
    elif fault == "csv":
        (case.source / OLD / "targets_latest.csv").write_text("strategy_id\nother\n")
    elif fault == "nav":
        (case.source / HUSKY / "daily_nav_log.csv").write_text("strategy_id,account_id\nother,other\n")
    elif fault == "lots":
        (case.source / HUSKY / "lots.json").unlink()
    elif fault == "orphan":
        with closing(sqlite3.connect(case.db)) as db, db:
            db.execute("DELETE FROM orders WHERE client_id='other'")
    elif fault == "integrity":
        case.db.write_bytes(b"corrupt")
    else:
        case.db.rename(case.source / "original")
        case.db.symlink_to(case.source / "original")
    with pytest.raises((ValueError, sqlite3.Error)):
        case.run(apply=True)
    assert not case.target.exists()


def test_cli_default_is_preview(case, tmp_path, capsys):
    profile = tmp_path / "profile.toml"
    profile.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in case.private.items()))
    profile.chmod(0o600)
    args = ["--manifest", str(EXAMPLE), "--private", str(profile), "--source", str(case.source),
            "--logs", str(case.logs), "--root", str(case.root)]
    assert tool.main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "dry_run"
    assert not case.root.exists()
    assert tool.main(args + ["--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "migrated"


def test_current_wallet_and_custom_instance_names(case):
    from src.utils.small_cap_live import migrate_legacy_strategy_identity

    migrate_legacy_strategy_identity(account_id=ACCOUNT, ledger_path=case.db, state_dir=case.source / OLD)
    (case.source / OLD).rename(case.source / SMALL)
    (case.source / SMALL / ".lock").unlink()
    raw = case.manifest.model_dump()
    for item in raw["instances"]:
        if item["role"] == "stable":
            item["instance_id"] += "-new"
    manifest = type(case.manifest).model_validate(raw)
    result = tool.migrate(manifest, case.private, case.root, source=case.source, logs=case.logs, apply=True)
    assert result["wallets"][SMALL]["source_strategy"] == SMALL
    assert result["wallets"][SMALL]["instance"] == "sim-small-new"
    assert result["wallets"][HUSKY]["instance"] == "sim-husky-new"
    assert not (case.source / SMALL / ".lock").exists()
    assert (case.target / "instances/sim-small-new/.lock").is_file()
    assert not (case.target / "shadow").exists()
    with closing(PortfolioLedger(case.target / tool.LEDGER)) as ledger:
        ledger.corporate_action_proxy(ACCOUNT, SMALL, DAY, {CODE: (10, 5)})
        assert ledger.positions(ACCOUNT, SMALL)[CODE]["quantity"] == 200


@pytest.mark.parametrize("fault", ["lots", "state", "fill", "events", "unsupported", "live", "overlap", "bad_mode"])
def test_reject_inconsistent_ownership_and_paths(case, fault):
    if fault == "lots":
        (case.source / HUSKY / "lots.json").write_text(json.dumps([dict(entry_date=DAY, ts_code="600000.SH", qty=300)]))
    elif fault == "state":
        (case.source / OLD / "state.json").unlink()
    elif fault in ("fill", "events", "unsupported"):
        with closing(sqlite3.connect(case.db)) as db, db:
            db.execute({"fill": "UPDATE fills SET symbol='600000.SH'",
                        "events": """UPDATE events SET payload='{"account_id":"wrong"}'""",
                        "unsupported": "CREATE TABLE unknown(name TEXT)"}[fault])
    elif fault == "live":
        case.private["environment"] = "live"
    elif fault == "overlap":
        with pytest.raises(ValueError, match="separately"):
            tool.migrate(case.manifest, case.private, case.source / "target", source=case.source, logs=case.logs, apply=True)
        return
    elif fault == "bad_mode":
        raw = case.manifest.model_dump()
        raw["instances"][0]["mode"] = "observe"
        with pytest.raises(ValueError, match="stable automatic"):
            tool.migrate(type(case.manifest).model_validate(raw), case.private, case.root,
                         source=case.source, logs=case.logs, apply=True)
        return
    with pytest.raises(ValueError):
        case.run(apply=True)
    assert not case.root.exists()


def test_pin_preview_and_report_absent_service_logs(case):
    preview = case.run()
    assert preview["missing_log_dirs"] == []
    (case.logs / "small_cap/daily.log").unlink()
    (case.logs / "small_cap").rmdir()
    with pytest.raises(ValueError, match="preview"):
        case.run(apply=True, expect_backup_id=preview["backup_id"])
    assert not case.root.exists()
    updated = case.run()
    assert updated["missing_log_dirs"] == ["small_cap"]
    result = case.run(apply=True, expect_backup_id=updated["backup_id"])
    assert result["wallets"][SMALL]["log_files"] == 0
    assert (case.target / "instances/sim-small/logs").is_dir()
