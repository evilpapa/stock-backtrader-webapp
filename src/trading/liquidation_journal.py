"""SQLite journal for manually confirmed and QMT test-account liquidations."""

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from sqlite3 import Connection
from uuid import uuid4

from src.broker_contracts import BrokerEvent
from src.datahub.account_assets import (
    SHANGHAI,
    AccountAssets,
    Holding,
    asset_read_transaction,
    asset_write_transaction,
    latest_account_snapshot,
)

MANUAL = "已记录 · 待手动执行"
SENDING = "提交中 · 待核对"
SUBMITTED = "已提交 · 等待成交"
UNKNOWN = "委托状态未知"
REJECTED = "委托已拒绝"
FILLED = "委托已成交"
CANCELED = "委托已撤销"
ACTIVE = (SENDING, SUBMITTED, UNKNOWN)
_BROKER_TERMINAL_STATES = {"filled": FILLED, "canceled": CANCELED, "rejected": REJECTED}


def _create_table(connection: Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS asset_liquidations (
            id TEXT PRIMARY KEY, source TEXT, account_key TEXT, symbol TEXT,
            quantity TEXT, limit_price TEXT, state TEXT, broker_id TEXT, created_at TEXT
        )
    """)


def _insert(
    connection: Connection, key: str, account: AccountAssets, holding: Holding,
    state: str, created_at: datetime, limit_price: Decimal | None = None,
) -> None:
    connection.execute(
        "INSERT INTO asset_liquidations VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)",
        (key, account.source, account.account_key, holding.symbol, str(holding.quantity),
         str(limit_price) if limit_price is not None else None, state, created_at.isoformat()),
    )


def _reconcile(connection: Connection, account: AccountAssets, events: Iterable[BrokerEvent]) -> None:
    for event in events:
        state = _BROKER_TERMINAL_STATES.get(event.status)
        if (state is not None and event.account_id == account.account_key and event.side == "sell"
                and event.client_id and event.broker_id not in {"", "0", "-1"}
                and "order not found in system" not in event.detail.lower()):
            connection.execute("""
                UPDATE asset_liquidations SET state = ?, broker_id = ?
                WHERE id = ? AND source = ? AND account_key = ? AND symbol = ?
                  AND state IN (?, ?, ?)
            """, (state, event.broker_id, event.client_id, account.source, account.account_key, event.symbol, *ACTIVE))


class LiquidationJournal:
    def __init__(self, path: Path) -> None:
        self.path = path

    def statuses(self, account: AccountAssets) -> dict[str, str]:
        with asset_read_transaction(self.path, "asset_liquidations") as connection:
            if connection is None:
                return {}
            return dict(connection.execute("""
                SELECT symbol, state FROM asset_liquidations
                WHERE source = ? AND account_key = ? ORDER BY rowid
            """, (account.source, account.account_key)))

    def record_manual(self, account: AccountAssets, holding: Holding) -> None:
        with asset_write_transaction(self.path) as connection:
            _create_table(connection)
            latest = latest_account_snapshot(connection, account)
            if not any(item.symbol == holding.symbol and item.quantity == holding.quantity and item.quantity > 0
                       for item in latest.holdings):
                raise ValueError("持仓数量已变化，请刷新后重新确认")
            pending = connection.execute("""
                SELECT state, quantity FROM asset_liquidations
                WHERE source = ? AND account_key = ? AND symbol = ? ORDER BY rowid DESC LIMIT 1
            """, (account.source, account.account_key, holding.symbol)).fetchone()
            if pending and pending[0] in ACTIVE:
                raise ValueError("已有待核对的委托，请先核对券商状态")
            if pending != (MANUAL, str(holding.quantity)):
                _insert(connection, uuid4().hex, account, holding, MANUAL, datetime.now(SHANGHAI))

    def reconcile(self, account: AccountAssets, events: Iterable[BrokerEvent]) -> None:
        with asset_write_transaction(self.path) as connection:
            _reconcile(connection, account, events)

    def reserve(
        self, key: str, account: AccountAssets, holding: Holding, limit_price: Decimal,
        now: datetime, events: Iterable[BrokerEvent],
    ) -> bool:
        with asset_write_transaction(self.path) as connection:
            _create_table(connection)
            _reconcile(connection, account, events)
            blocked = connection.execute("""
                SELECT 1 FROM asset_liquidations
                WHERE source = ? AND account_key = ? AND symbol = ?
                  AND (state IN (?, ?, ?) OR state = ? AND substr(created_at, 1, 10) = ?)
            """, (account.source, account.account_key, holding.symbol, *ACTIVE, FILLED, now.date().isoformat()))
            if blocked.fetchone():
                return False
            _insert(connection, key, account, holding, SENDING, now, limit_price)
            return True

    def record_submission(self, key: str, state: str, broker_id: str) -> tuple[str, str]:
        with asset_write_transaction(self.path) as connection:
            connection.execute("""
                UPDATE asset_liquidations SET state = ?, broker_id = ? WHERE id = ? AND state = ?
            """, (state, broker_id, key, SENDING))
            result = connection.execute(
                "SELECT state, broker_id FROM asset_liquidations WHERE id = ?", (key,),
            ).fetchone()
            if result is None:
                raise RuntimeError("清仓委托记录不存在")
            return result
