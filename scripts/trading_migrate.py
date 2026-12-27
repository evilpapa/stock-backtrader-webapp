"""Stage an offline migration of the two stable simulation wallets. Defaults to dry-run."""
from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.trading_instance import account_bindings, load_private
from src.execution_targets import iso_day
from src.trading.deployment import HUSKY, SMALL, Manifest, instance_profile, load_manifest
from src.trading.ledger_migration import LEDGER, migrate_ledger, snapshot
from src.trading.portfolio import PortfolioLedger
from src.utils.small_cap_live import LEGACY_STRATEGY_IDS

LOG_DIRS = {SMALL: "small_cap", HUSKY: "attack_husky"}


def _check_path(path: Path) -> Path:
    path = path.absolute()
    if path.resolve() != path or path.is_symlink():
        raise ValueError("symlinks and parent traversal are not supported")
    return path


def _hash(path: Path) -> str:
    if path.is_symlink():
        raise ValueError("symlink in migration tree")
    if path.is_file():
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    if not path.is_dir():
        raise ValueError("missing or non-regular migration input")
    digest = hashlib.sha256(b"directory\0")
    for child in sorted(path.iterdir()):
        digest.update(os.fsencode(child.name) + b"\0" + _hash(child).encode())
    return digest.hexdigest()


def _lock(stack: ExitStack, state: Path) -> None:
    path = state / ".lock"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("invalid lock file")
    if path.exists():
        stream = stack.enter_context(path.open("rb"))
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("daily strategy is running") from None


def _states(source: Path) -> dict:
    candidates = [_check_path(source / key) for key in (SMALL, *LEGACY_STRATEGY_IDS)]
    found = [path for path in candidates if path.exists()]
    if len(found) != 1 or not found[0].is_dir():
        raise ValueError("missing or ambiguous small-cap state directory")
    husky = _check_path(source / HUSKY)
    if not husky.is_dir():
        raise ValueError("missing Husky state directory")
    return {SMALL: found[0], HUSKY: husky}


def _fingerprint(source: Path, logs: Path) -> dict:
    paths = [*_states(source).values(), source / LEDGER]
    paths.extend(logs / name for name in LOG_DIRS.values())
    paths.extend(source / f"{LEDGER}{suffix}" for suffix in ("-wal", "-journal"))
    return {path: _hash(_check_path(path)) for path in paths if path.exists() or path.is_symlink()}


def _copy_tree(source: Path, destination: Path) -> None:
    expected = _hash(source)
    shutil.copytree(source, destination, symlinks=True, copy_function=shutil.copyfile)
    if _hash(destination) != expected:
        raise ValueError("copy verification failed")
    for path in [destination, *destination.rglob("*")]:
        path.chmod(0o700 if path.is_dir() else 0o600)


def _backup(source, logs, backup, bindings):
    backup.mkdir(mode=0o700)
    trading = backup / "trading"
    trading.mkdir()
    snapshot(source / LEDGER, trading / LEDGER)
    for state in _states(source).values():
        _copy_tree(state, trading / state.name)
    (backup / "logs").mkdir()
    for name in LOG_DIRS.values():
        if (logs / name).exists():
            _copy_tree(logs / name, backup / "logs" / name)
    (backup / "bindings.json").write_text(json.dumps(bindings, sort_keys=True))
    (backup / "bindings.json").chmod(0o600)


def _csv_identity(path, strategy, account):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        fields = reader.fieldnames or []
        if "strategy_id" not in fields or len(fields) != len(set(fields)):
            raise ValueError("missing or ambiguous CSV identity")
        if path.name == "daily_nav_log.csv" and "account_id" not in fields:
            raise ValueError("missing NAV account")
        rows = list(reader)
    changed = False
    for row in rows:
        if None in row or None in row.values() or row.get("account_id", account) != account:
            raise ValueError("invalid CSV or foreign account")
        if strategy == SMALL and row["strategy_id"] in LEGACY_STRATEGY_IDS:
            row["strategy_id"] = SMALL
            changed = True
        if row["strategy_id"] != strategy:
            raise ValueError("foreign strategy in CSV")
    if changed:
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)


def _small_state(state: Path, account: str) -> None:
    if not (state / "state.json").is_file():
        raise ValueError("missing small-cap state, refusing to reset launch date")
    for path in state.glob("targets_*.csv"):
        _csv_identity(path, SMALL, account)
    for path in [state / "state.json", *state.glob("signal_*.json")]:
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or data.get("account_id", account) != account:
            raise ValueError("invalid small-cap state or account")
        if path.name == "state.json":
            if not data.get("launch_date"):
                raise ValueError("missing small-cap launch date")
            iso_day(data["launch_date"])
        if data.get("strategy_id") in LEGACY_STRATEGY_IDS:
            data["strategy_id"] = SMALL
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        if data.get("strategy_id") != SMALL:
            raise ValueError("foreign small-cap state")


def _husky_lots(state: Path, account: str, positions: dict) -> None:
    lots_path = state / "lots.json"
    lots = json.loads(lots_path.read_text()) if lots_path.exists() else []
    if not isinstance(lots, list) or (positions and not lots):
        raise ValueError("invalid or missing Husky lots")
    if any(not isinstance(row, dict) or row.get("account_id", account) != account
           or row.get("strategy_id", HUSKY) != HUSKY for row in lots):
        raise ValueError("foreign Husky lots")
    quantities = Counter()
    for row in lots:
        if (not isinstance(row.get("ts_code"), str) or not row.get("entry_date")
                or type(row.get("qty")) is not int or row["qty"] <= 0):
            raise ValueError("invalid Husky lot")
        iso_day(row["entry_date"])
        quantities[row["ts_code"]] += row["qty"]
    if quantities != {symbol: p["quantity"] for symbol, p in positions.items()}:
        raise ValueError("Husky lots differ from positions")


def _build(backup, output, bindings, items):
    if json.loads((backup / "bindings.json").read_text()) != bindings:
        raise ValueError("backup bindings mismatch")
    account = bindings["profile"]["account_id"]
    trading = backup / "trading"
    output.mkdir(mode=0o700)
    shutil.copyfile(backup / "bindings.json", output / "bindings.json")
    (output / "bindings.json").chmod(0o600)
    states = {}
    for strategy, old in _states(trading).items():
        state = output / "instances" / items[strategy].instance_id
        _copy_tree(old, state)
        # Never transfer advisory lock ownership or stale PID contents.
        (state / ".lock").unlink(missing_ok=True)
        (state / ".lock").touch(mode=0o600)
        logs = backup / "logs" / LOG_DIRS[strategy]
        if (state / "logs").exists():
            raise ValueError("state conflicts with service logs")
        if logs.exists():
            _copy_tree(logs, state / "logs")
        else:
            (state / "logs").mkdir(mode=0o700)
        nav = state / "daily_nav_log.csv"
        if nav.is_file():
            _csv_identity(nav, strategy, account)
        states[strategy] = state
    _small_state(states[SMALL], account)
    report = migrate_ledger(trading / LEDGER, output / LEDGER, states[SMALL], account, items)
    with PortfolioLedger.query_snapshot(output / LEDGER) as ledger:
        _husky_lots(states[HUSKY], account, ledger.positions(account, HUSKY))
    for strategy, state in states.items():
        wallet = report["wallets"][strategy]
        wallet["instance"] = state.name
        wallet["log_files"] = sum(p.is_file() for p in (state / "logs").rglob("*"))
        wallet["state_files"] = sum(p.is_file() for p in state.rglob("*")) - wallet["log_files"] - 1
    return report


def migrate(manifest: Manifest, private: dict, root: Path, *, source: Path | None = None,
            logs: Path | None = None, restore_from: Path | None = None, apply: bool = False,
            expect_backup_id: str | None = None) -> dict:
    items = {i.strategy_id: i for i in manifest.instances if i.role == "stable"}
    if set(items) != set(LOG_DIRS) or any(i.mode != "auto" for i in items.values()):
        raise ValueError("requires both stable automatic simulation instances")
    profile = instance_profile(manifest, items[SMALL].instance_id, private)
    bindings = account_bindings(profile, items.values())
    root = _check_path(root)
    target = _check_path(manifest.account_ledger(root, "sim").parent)
    archive = _check_path(root / "backups" / "sim" / profile.account_alias)
    if restore_from is not None:
        if source is not None or logs is not None:
            raise ValueError("choose either source with logs or restore-from")
        inputs = [_check_path(restore_from)]
    else:
        if source is None or logs is None:
            raise ValueError("source and logs are required")
        source, logs = _check_path(source), _check_path(logs)
        inputs = [source, logs]
    if any(not p.is_dir() or root.is_relative_to(p) or p.is_relative_to(root) for p in inputs):
        raise ValueError("input directories and destination root must exist separately")

    with ExitStack() as stack:
        if source is not None:
            for state in _states(source).values():
                _lock(stack, state)
            initial = _fingerprint(source, logs)
        # Keep the staged tree on the destination filesystem without creating a root on failure.
        parent = next(p for p in (root, *root.parents) if p.exists())
        work = Path(stack.enter_context(TemporaryDirectory(dir=parent if apply else None)))
        backup, output = work / "backup", work / "account"
        if restore_from is None:
            _backup(source, logs, backup, bindings)
        else:
            _copy_tree(restore_from, backup)
        key = _hash(backup)
        if expect_backup_id is not None and key != expect_backup_id:
            raise ValueError("inputs differ from the requested preview")
        if restore_from is not None and key != restore_from.name:
            raise ValueError("backup checksum mismatch")
        report = _build(backup, output, bindings, items)
        missing_logs = [name for name in LOG_DIRS.values() if not (backup / "logs" / name).exists()]
        report.update(backup_id=key, account_alias=profile.account_alias, missing_log_dirs=missing_logs,
                      status="dry_run", restore=restore_from is not None)
        if any(row["unresolved"] for row in report["wallets"].values()):
            return {**report, "status": "blocked", "reason": "unresolved_orders"}
        stored = archive / key
        if source is not None and initial != _fingerprint(source, logs):
            raise ValueError("source changed during migration")
        if stored.exists() and _hash(stored) != key:
            raise ValueError("existing backup differs")
        if target.exists():
            for item in items.values():
                _lock(stack, _check_path(target / "instances" / item.instance_id))
            if _hash(target) != _hash(output):
                raise ValueError("destination differs, refusing to replace account")
            if not stored.is_dir():
                raise ValueError("existing destination lacks verified backup")
            return {**report, "status": "unchanged"}
        if apply:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            archive.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not stored.exists():
                backup.rename(stored)
            output.rename(target)
            report["status"] = "restored" if restore_from else "migrated"
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("manifest", "private", "root"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--source", type=Path, help="legacy data/trading directory")
    inputs.add_argument("--restore-from", type=Path, help="verified backup directory")
    parser.add_argument("--logs", type=Path, help="legacy service log root")
    parser.add_argument("--expect-backup-id", help="refuse changes since the reviewed dry-run")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = migrate(load_manifest(args.manifest), load_private(args.private), args.root, source=args.source,
                         logs=args.logs, restore_from=args.restore_from, apply=args.apply,
                         expect_backup_id=args.expect_backup_id)
    except (ValueError, OSError, sqlite3.Error, csv.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    return 3 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
