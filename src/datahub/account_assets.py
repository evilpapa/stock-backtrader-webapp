"""资产管理页的账户快照及本地历史。"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .holding_risk import StopRule
from .ticker import TickerMapper

SHANGHAI = ZoneInfo("Asia/Shanghai")
ASSET_DB = Path(__file__).resolve().parents[2] / "data" / "asset_management" / "accounts.sqlite3"
AssetSource = Literal["live", "test"]


class AssetModel(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)


class Holding(AssetModel):
    symbol: str
    name: str = ""
    quantity: Decimal
    sellable: Decimal | None = None
    cost_price: Decimal | None = None
    price: Decimal | None = None
    market_value: Decimal | None = None
    profit: Decimal | None = None
    return_rate: Decimal | None = None


class AssetPoint(AssetModel):
    day: date
    net_asset: Decimal
    net_value_index: Decimal | None = None


class AccountAssets(AssetModel):
    source: AssetSource
    account_key: str
    name: str
    fetched_at: AwareDatetime
    source_as_of: AwareDatetime | None = None
    total_asset: Decimal
    net_asset: Decimal | None = None
    cash: Decimal | None = None
    frozen_cash: Decimal | None = None
    market_value: Decimal | None = None
    liabilities: Decimal | None = None
    holdings: list[Holding]
    history: list[AssetPoint] = Field(default_factory=list)
    period_start: date | None = None
    period_end: date | None = None
    period_profit: Decimal | None = None
    period_return: Decimal | None = None


def holding_symbol(value: str) -> str:
    return TickerMapper.normalize(value) if TickerMapper.validate(value) else value


class HoldingProtection(AssetModel):
    high: Decimal | None = None
    stop_price: Decimal | None = None
    rule: StopRule | None = None


@contextmanager
def asset_write_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        yield connection


def _has_asset_table(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,),
    ).fetchone() is not None


@contextmanager
def asset_read_transaction(path: Path, table: str) -> Iterator[sqlite3.Connection | None]:
    if not path.is_file() or not path.stat().st_size:
        yield None
        return
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        connection.execute("BEGIN")
        yield connection if _has_asset_table(connection, table) else None


def latest_account_snapshot(connection: sqlite3.Connection, account: AccountAssets) -> AccountAssets:
    if not _has_asset_table(connection, "account_assets"):
        return account
    row = connection.execute(
        "SELECT payload FROM account_assets WHERE source = ? AND account_key = ?",
        (account.source, account.account_key),
    ).fetchone()
    return AccountAssets.model_validate_json(row[0]) if row else account


def _create_protection_table(connection: sqlite3.Connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS holding_protection (
            source TEXT, account_key TEXT, symbol TEXT, payload TEXT NOT NULL,
            PRIMARY KEY (source, account_key, symbol)
        )
    """)


def _load_protections(connection: sqlite3.Connection, key: tuple[str, str]) -> dict[str, HoldingProtection]:
    rows = connection.execute(
        "SELECT symbol, payload FROM holding_protection WHERE source = ? AND account_key = ?", key,
    )
    return {symbol: HoldingProtection.model_validate_json(payload) for symbol, payload in rows}


def _save_protection(connection: sqlite3.Connection, key: tuple[str, str], symbol: str, state: HoldingProtection):
    connection.execute("""
        INSERT INTO holding_protection VALUES (?, ?, ?, ?)
        ON CONFLICT (source, account_key, symbol) DO UPDATE SET payload = excluded.payload
    """, (*key, symbol, state.model_dump_json()))


def _observe_holding(state: HoldingProtection, holding: Holding) -> HoldingProtection:
    if holding.price is not None and holding.price > 0:
        state.high = max(state.high or holding.price, holding.price)
    if state.rule:
        line = state.rule.threshold(holding.cost_price, state.high)
        if line is not None:
            state.stop_price = max(state.stop_price or line, line)
    return state


def _observe_positions(connection: sqlite3.Connection, key: tuple[str, str], account: AccountAssets):
    protections = _load_protections(connection, key)
    current = {holding.symbol for holding in account.holdings if holding.quantity > 0}
    for holding in account.holdings:
        if holding.symbol in current:
            state = _observe_holding(protections.get(holding.symbol, HoldingProtection()), holding)
            protections[holding.symbol] = state
            _save_protection(connection, key, holding.symbol, state)
    connection.executemany(
        "DELETE FROM holding_protection WHERE source = ? AND account_key = ? AND symbol = ?",
        [(*key, symbol) for symbol in protections.keys() - current],
    )


def load_holding_protections(account: AccountAssets, path: Path = ASSET_DB) -> dict[str, HoldingProtection]:
    with asset_read_transaction(path, "holding_protection") as connection:
        if connection is None:
            return {}
        return _load_protections(connection, (account.source, account.account_key))


def save_stop_rule(account: AccountAssets, symbol: str, rule: StopRule, path: Path = ASSET_DB) -> HoldingProtection:
    key = (account.source, account.account_key)
    with asset_write_transaction(path) as connection:
        _create_protection_table(connection)
        latest = latest_account_snapshot(connection, account)
        holding = next((item for item in latest.holdings if item.symbol == symbol and item.quantity > 0), None)
        if holding is None:
            raise ValueError("当前账户已无该证券持仓")
        state = _observe_holding(_load_protections(connection, key).get(symbol, HoldingProtection()), holding)
        line = rule.threshold(holding.cost_price, state.high)
        if line is None:
            raise ValueError("当前快照缺少有效参考价，请刷新数据或填写指定止损价")
        if state.stop_price is not None and line < state.stop_price:
            raise ValueError(f"止损线只能上移，当前止损线为 {state.stop_price:.4f}")
        state.rule, state.stop_price = rule, line
        _save_protection(connection, key, symbol, state)
        return state


def save_account_assets(accounts: list[AccountAssets], path: Path = ASSET_DB) -> None:
    if not accounts:
        return
    with asset_write_transaction(path) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS account_assets (
                source TEXT, account_key TEXT, fetched_at TEXT, payload TEXT,
                PRIMARY KEY (source, account_key)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS asset_history (
                source TEXT, account_key TEXT, day TEXT, fetched_at TEXT, payload TEXT,
                PRIMARY KEY (source, account_key, day)
            )
        """)
        _create_protection_table(connection)
        for account in accounts:
            fetched_at = account.fetched_at.astimezone(SHANGHAI).isoformat()
            key = (account.source, account.account_key)
            updated = connection.execute("""
                INSERT INTO account_assets VALUES (?, ?, ?, ?)
                ON CONFLICT (source, account_key) DO UPDATE SET
                    fetched_at = excluded.fetched_at, payload = excluded.payload
                WHERE excluded.fetched_at >= account_assets.fetched_at
            """, (*key, fetched_at, account.model_dump_json(exclude={"history"})))
            if updated.rowcount:
                _observe_positions(connection, key, account)
            connection.executemany("""
                INSERT INTO asset_history VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (source, account_key, day) DO UPDATE SET
                    fetched_at = excluded.fetched_at, payload = excluded.payload
                WHERE excluded.fetched_at >= asset_history.fetched_at
            """, [(*key, point.day.isoformat(), fetched_at, point.model_dump_json())
                  for point in account.history])


def load_account_assets(source: AssetSource, path: Path = ASSET_DB) -> list[AccountAssets]:
    with asset_read_transaction(path, "account_assets") as connection:
        if connection is None:
            return []
        rows = connection.execute(
            "SELECT account_key, payload FROM account_assets WHERE source = ? ORDER BY account_key",
            (source,),
        ).fetchall()
        if not _has_asset_table(connection, "asset_history"):
            return [AccountAssets.model_validate_json(payload) for _, payload in rows]
        accounts = []
        for key, payload in rows:
            history = connection.execute("""
                SELECT payload FROM asset_history
                WHERE source = ? AND account_key = ? ORDER BY day
            """, (source, key))
            accounts.append(AccountAssets.model_validate_json(payload).model_copy(update={
                "history": [AssetPoint.model_validate_json(point) for point, in history],
            }))
        return accounts
