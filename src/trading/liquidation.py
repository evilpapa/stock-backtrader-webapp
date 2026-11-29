"""资产管理的逐仓清仓确认及 QMT 测试盘限价委托。"""

import math
import os
import sqlite3
from contextlib import closing
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from src.datahub import create_service
from src.datahub.account_assets import ASSET_DB, SHANGHAI, AccountAssets, Holding, asset_write_transaction
from src.datahub.providers.qmt_trading import QmtTradingProvider, create_test_account_trader

from .market import live_quotes
from .models import TERMINAL, OrderDisabled, OrderRequest
from .qmt_paper import SIMULATED_ACCOUNT_ID

MANUAL = "已记录 · 待手动执行"
SENDING = "提交中 · 待核对"
SUBMITTED = "已提交 · 等待成交"
UNKNOWN = "委托状态未知"
REJECTED = "委托已拒绝"
FILLED = "委托已成交"
CANCELED = "委托已撤销"
ACTIVE = (SENDING, SUBMITTED, UNKNOWN)


def qmt_liquidation_enabled(account: AccountAssets) -> bool:
    test_account = os.getenv("ASSET_QMT_TEST_ACCOUNT_ID", SIMULATED_ACCOUNT_ID).strip()
    permitted = os.getenv("ASSET_QMT_TEST_ORDER_ACCOUNT_ID", "").strip()
    return account.source == "test" and bool(permitted) and permitted == test_account == account.account_key


def _create_table(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS asset_liquidations (
            id TEXT PRIMARY KEY, source TEXT, account_key TEXT, symbol TEXT,
            quantity TEXT, limit_price TEXT, state TEXT, broker_id TEXT, created_at TEXT
        )
    """)


def _insert(connection, key, account, holding, state, limit_price=None):
    connection.execute(
        "INSERT INTO asset_liquidations VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)",
        (key, account.source, account.account_key, holding.symbol, str(holding.quantity),
         str(limit_price) if limit_price is not None else None, state, datetime.now(SHANGHAI).isoformat()),
    )


def liquidation_statuses(account: AccountAssets, path: Path = ASSET_DB) -> dict[str, str]:
    if not path.is_file() or not path.stat().st_size:
        return {}
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'asset_liquidations'",
        ).fetchone()
        if not exists:
            return {}
        return dict(connection.execute("""
            SELECT symbol, state FROM asset_liquidations
            WHERE source = ? AND account_key = ? ORDER BY rowid
        """, (account.source, account.account_key)))


def record_manual_liquidation(account: AccountAssets, holding: Holding, path: Path = ASSET_DB):
    with asset_write_transaction(path) as connection:
        _create_table(connection)
        row = connection.execute(
            "SELECT payload FROM account_assets WHERE source = ? AND account_key = ?",
            (account.source, account.account_key),
        ).fetchone()
        latest = AccountAssets.model_validate_json(row[0]) if row else account
        if not any(item.symbol == holding.symbol and item.quantity == holding.quantity and item.quantity > 0
                   for item in latest.holdings):
            raise ValueError("持仓数量已变化，请刷新后重新确认")
        pending = connection.execute("""
            SELECT state, quantity FROM asset_liquidations
            WHERE source = ? AND account_key = ? AND symbol = ? ORDER BY rowid DESC LIMIT 1
        """, (account.source, account.account_key, holding.symbol)).fetchone()
        if pending and pending[0] in ACTIVE:
            raise ValueError("已有待核对的委托，请先核对券商状态")
        if not pending or pending != (MANUAL, str(holding.quantity)):
            _insert(connection, uuid4().hex, account, holding, MANUAL)


def _reconcile(connection, account: AccountAssets, orders: list[dict]):
    for order in orders:
        event = order["event"]
        if (event.status in TERMINAL and event.side == "sell" and event.client_id
                and event.broker_id not in {"", "0", "-1"}
                and "order not found in system" not in event.detail.lower()):
            state = {"filled": FILLED, "canceled": CANCELED, "rejected": REJECTED}[event.status]
            connection.execute("""
                UPDATE asset_liquidations SET state = ?, broker_id = ?
                WHERE id = ? AND source = ? AND account_key = ? AND symbol = ?
                  AND state IN (?, ?, ?)
            """, (state, event.broker_id, event.client_id, account.source, account.account_key, event.symbol, *ACTIVE))


def reconcile_qmt_liquidations(account: AccountAssets, path: Path = ASSET_DB):
    if account.source != "test" or not any(state in ACTIVE for state in liquidation_statuses(account, path).values()):
        return
    trader = create_test_account_trader(account.account_key, os.getenv("ASSET_QMT_TEST_VK_URL"))
    try:
        broker = QmtTradingProvider(account.account_key, trader=trader)
        broker.health()
        orders = [{"event": event} for event in broker.read_orders()]
    finally:
        trader.stop()
    with asset_write_transaction(path) as connection:
        _reconcile(connection, account, orders)


def _update_result(path: Path, key: str, state: str, broker_id: str = ""):
    with asset_write_transaction(path) as connection:
        connection.execute("""
            UPDATE asset_liquidations SET state = ?, broker_id = ? WHERE id = ? AND state = ?
        """, (state, broker_id, key, SENDING))


def submit_qmt_liquidation(
    account: AccountAssets, holding: Holding, limit_price: Decimal, path: Path = ASSET_DB,
) -> str:
    if not qmt_liquidation_enabled(account):
        raise ValueError("该账户未配置 QMT 仿真委托权限")
    now = datetime.now(SHANGHAI)
    if now.weekday() >= 5 or not (time(9, 30) <= now.time() <= time(11, 30) or time(13) <= now.time() < time(14, 57)):
        raise ValueError("清仓限价委托仅在连续竞价时段提交")
    if not limit_price.is_finite() or limit_price <= 0:
        raise ValueError("限价必须是正数")
    key = f"am{uuid4().hex[:22]}"
    trader = create_test_account_trader(account.account_key, os.getenv("ASSET_QMT_TEST_VK_URL"))
    try:
        broker = QmtTradingProvider(account.account_key, enable_orders=True, trader=trader)
        health = broker.health()
        if health.get("allow_order_methods") is not True or health.get("account_type") != "STOCK":
            raise ValueError("QMT 桥接未开放股票账户委托权限")
        snapshot = broker.snapshot()
        matches = [position for position in snapshot["positions"] if position["symbol"] == holding.symbol]
        if len(matches) != 1 or matches[0]["quantity"] != holding.quantity or holding.quantity <= 0:
            raise ValueError("券商持仓已变化，请刷新后重新确认")
        available = matches[0]["sellable"]
        if available != holding.quantity:
            raise ValueError(f"目前可卖 {available}，不足以全部清仓")
        if any(order["event"].symbol == holding.symbol and order["status"] not in TERMINAL
               for order in snapshot["orders"]):
            raise ValueError("该证券有未完成委托，请先在 QMT 中核对")

        now = datetime.now(SHANGHAI)
        quote = live_quotes(create_service(), [holding.symbol], now)[holding.symbol]
        age = (datetime.now(SHANGHAI) - quote.timestamp).total_seconds()
        if not quote.tradable or quote.source != "xtquant" or not -2 <= age <= 30:
            raise ValueError("证券不可交易或行情已过期")
        price = float(limit_price)
        ticks = price / quote.price_tick
        if (quote.lower_limit is None or quote.upper_limit is None
                or not quote.lower_limit <= price <= quote.upper_limit
                or not math.isclose(ticks, round(ticks), rel_tol=0, abs_tol=1e-7)):
            raise ValueError("限价不符合交易所价格档位或涨跌停限制")
        request = OrderRequest(key, account.account_key, "asset_management", "liquidation", holding.symbol,
                               "sell", available, price, now.date().isoformat())
        with asset_write_transaction(path) as connection:
            _create_table(connection)
            _reconcile(connection, account, snapshot["orders"])
            active = connection.execute("""
                SELECT 1 FROM asset_liquidations
                WHERE source = ? AND account_key = ? AND symbol = ?
                  AND (state IN (?, ?, ?) OR state = ? AND substr(created_at, 1, 10) = ?)
            """, (account.source, account.account_key, holding.symbol, *ACTIVE, FILLED, now.date().isoformat()))
            if active.fetchone():
                raise ValueError("该证券已有清仓委托记录，请先核对成交与持仓")
            _insert(connection, key, account, holding, SENDING, limit_price)

        broker_id = ""
        try:
            broker_id = broker.submit(request)
            state = SUBMITTED
        except OrderDisabled:
            state = REJECTED
        except Exception:
            state = UNKNOWN
        _update_result(path, key, state, broker_id)
        return f"{state}（{broker_id}）" if broker_id else state
    finally:
        trader.stop()
