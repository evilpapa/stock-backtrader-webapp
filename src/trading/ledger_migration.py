"""Offline verification for a detached copy of the shared simulation ledger."""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from src.trading.deployment import SMALL, Instance
from src.trading.portfolio import PortfolioLedger
from src.utils.small_cap_live import LEDGER_STRATEGY_TABLES, LEGACY_STRATEGY_IDS, migrate_legacy_strategy_identity

LEDGER = "portfolios.sqlite"
TABLES = (*LEDGER_STRATEGY_TABLES, "fills", "events", "cancel_requests")


def snapshot(source: Path, destination: Path) -> None:
    """Read the database and committed WAL frames on a private copy only."""
    if not source.is_file() or not source.stat().st_size:
        raise ValueError("missing or empty source ledger")
    if Path(f"{source}-journal").exists():
        raise ValueError("rollback journal present, recover the source before migration")
    if Path(f"{source}-wal").is_file():
        # SQLite may need to rebuild the shm index. Never do this in the original tree.
        shutil.copyfile(Path(f"{source}-wal"), Path(f"{destination}-wal"))
    shutil.copyfile(source, destination)
    destination.chmod(0o600)
    with closing(sqlite3.connect(destination)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise ValueError("WAL checkpoint blocked")


def _inspect(path: Path, account: str, items: dict[str, Instance], *, legacy: bool) -> dict:
    """Hash all rows including immutable order identities in their original rowid order."""
    if any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("expected a checkpointed standalone ledger")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("ledger integrity check failed")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables != set(TABLES) or db.execute(
                "SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view')").fetchone():
            raise ValueError("unsupported ledger schema")
        wallets = {}
        for owner, strategy, cash, capital, day in db.execute("SELECT account,strategy,cash,initial_cash,day FROM wallets"):
            current = SMALL if legacy and strategy in LEGACY_STRATEGY_IDS else strategy
            if owner != account or current not in items or current in wallets:
                raise ValueError("foreign, duplicate or unsupported wallet")
            if (capital != items[current].capital_yuan or not isinstance(cash, (int, float))
                    or not math.isfinite(cash) or cash < 0):
                raise ValueError("wallet capital or balance mismatch")
            wallets[current] = dict(cash=cash, initial_cash=capital, day=day, source_strategy=strategy)
        if wallets.keys() != items.keys():
            raise ValueError("missing strategy wallet")
        mapping = {row["source_strategy"]: strategy for strategy, row in wallets.items()}
        if db.execute("SELECT 1 FROM positions WHERE quantity < 0 OR sellable NOT BETWEEN 0 AND quantity").fetchone():
            raise ValueError("invalid position")
        if db.execute("""SELECT 1 FROM orders o LEFT JOIN
                (SELECT client_id, sum(quantity) qty FROM fills GROUP BY client_id) f USING(client_id)
                WHERE o.filled != coalesce(f.qty,0) OR o.status IS NULL OR o.reported IS NULL
                   OR o.filled NOT BETWEEN 0 AND o.quantity OR o.reported NOT BETWEEN 0 AND o.quantity
                   OR (o.status='filled' AND o.filled != o.quantity)""").fetchone():
            raise ValueError("inconsistent order and fill quantities")
        if db.execute("""SELECT 1 FROM fills f JOIN orders o USING(client_id)
                         WHERE f.symbol IS NOT o.symbol OR f.trade_date IS NOT o.trade_date""").fetchone():
            raise ValueError("fill and order identity mismatch")
        for table in ("fills", "cancel_requests"):
            if db.execute(f"SELECT 1 FROM {table} c LEFT JOIN orders o USING(client_id) WHERE o.client_id IS NULL").fetchone():
                raise ValueError("orphan order reference")
        counts = {}
        digest = hashlib.sha256()
        for table in TABLES:
            rows = db.execute(f"SELECT rowid,* FROM {table} ORDER BY rowid")
            columns = [field[0] for field in rows.description]
            counts[table] = 0
            for raw in rows:
                row = dict(zip(columns, raw, strict=True))
                if row.get("account", account) != account:
                    raise ValueError("mixed ledger accounts")
                if table == "events":
                    event = json.loads(row["payload"])
                    if not isinstance(event, dict) or event.get("account_id") != account:
                        raise ValueError("foreign event account")
                if table in LEDGER_STRATEGY_TABLES:
                    old = row["strategy"]
                    if old not in mapping:
                        raise ValueError("unbound strategy in ledger")
                    row["strategy"] = mapping[old]
                    if legacy and table == "adjustments" and mapping[old] == SMALL:
                        for alias in LEGACY_STRATEGY_IDS:
                            prefix = f"proxy:{account}:{alias}:"
                            if row["id"].startswith(prefix):
                                row["id"] = f"proxy:{account}:{SMALL}:" + row["id"][len(prefix):]
                digest.update(json.dumps([table, row], allow_nan=False, sort_keys=True).encode())
                counts[table] += 1
    with PortfolioLedger.query_snapshot(path) as ledger:
        for data in wallets.values():
            strategy = data["source_strategy"]
            positions = ledger.positions(account, strategy)
            data["positions"] = len(positions)
            data["quantity"] = sum(p["quantity"] for p in positions.values())
            data["sellable"] = sum(p["sellable"] for p in positions.values())
            data["unresolved"] = dict(Counter(o["status"] for o in ledger.unresolved(account, strategy)))
    return dict(counts=counts, wallets=wallets, rows_sha256=digest.hexdigest())


def migrate_ledger(backup: Path, destination: Path, state: Path, account: str, items: dict[str, Instance]) -> dict:
    """Preserve broker references and batch IDs. Migrate only known strategy ownership keys."""
    before = _inspect(backup, account, items, legacy=True)
    shutil.copyfile(backup, destination)
    destination.chmod(0o600)
    migrate_legacy_strategy_identity(account_id=account, strategy_id=SMALL, ledger_path=destination, state_dir=state)
    # Even a previously renamed wallet can still have the old composite adjustment key.
    with closing(sqlite3.connect(destination)) as db, db:
        for old in LEGACY_STRATEGY_IDS:
            prefix = f"proxy:{account}:{old}:"
            db.execute("""UPDATE adjustments SET id=? || substr(id,?)
                          WHERE account=? AND strategy=? AND substr(id,1,?)=?""",
                       (f"proxy:{account}:{SMALL}:", len(prefix) + 1, account, SMALL, len(prefix), prefix))
    after = _inspect(destination, account, items, legacy=False)
    if before["rows_sha256"] != after["rows_sha256"] or before["counts"] != after["counts"]:
        raise ValueError("ledger contents changed during migration")
    return before
