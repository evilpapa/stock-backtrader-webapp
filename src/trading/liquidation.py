"""资产管理的逐仓清仓确认及 QMT 测试盘限价委托。"""

import math
from contextlib import closing
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from src.asset_qmt_config import QmtAssetConfig
from src.datahub import create_service
from src.datahub.account_assets import ASSET_DB, SHANGHAI, AccountAssets, Holding
from src.datahub.providers.qmt_trading import QmtTradingProvider, create_test_account_trader

from .liquidation_journal import (
    ACTIVE,
    CANCELED as CANCELED,
    FILLED as FILLED,
    MANUAL as MANUAL,
    REJECTED,
    SENDING as SENDING,
    SUBMITTED,
    UNKNOWN,
    LiquidationJournal,
)
from .market import live_quotes
from .models import TERMINAL, OrderDisabled, OrderRequest


def qmt_liquidation_enabled(account: AccountAssets, *, config: QmtAssetConfig | None = None) -> bool:
    config = config if config is not None else QmtAssetConfig.from_env()
    return account.source == "test" and config.permits_orders_for(account.account_key)


def liquidation_statuses(account: AccountAssets, path: Path = ASSET_DB) -> dict[str, str]:
    return LiquidationJournal(path).statuses(account)


def record_manual_liquidation(account: AccountAssets, holding: Holding, path: Path = ASSET_DB) -> None:
    LiquidationJournal(path).record_manual(account, holding)


def reconcile_qmt_liquidations(
    account: AccountAssets, path: Path = ASSET_DB, *, provider: QmtTradingProvider | None = None,
) -> None:
    journal = LiquidationJournal(path)
    if account.source != "test" or not any(state in ACTIVE for state in journal.statuses(account).values()):
        return
    if provider is None:
        config = QmtAssetConfig.from_env()
        if config.account_id != account.account_key:
            raise ValueError("QMT 测试盘账户与待核对的清仓记录不一致")
        trader = create_test_account_trader(config.account_id, config.vk_url)
        try:
            provider = QmtTradingProvider(config.account_id, trader=trader)
            provider.health()
            events = provider.read_orders()
        finally:
            trader.stop()
    else:
        if provider.account_id != account.account_key:
            raise ValueError("QMT 测试盘账户与待核对的清仓记录不一致")
        events = provider.read_orders()
    journal.reconcile(account, events)


def submit_qmt_liquidation(
    account: AccountAssets, holding: Holding, limit_price: Decimal, path: Path = ASSET_DB,
) -> str:
    config = QmtAssetConfig.from_env()
    if not qmt_liquidation_enabled(account, config=config):
        raise ValueError("该账户未配置 QMT 仿真委托权限")
    now = datetime.now(SHANGHAI)
    if now.weekday() >= 5 or not (time(9, 30) <= now.time() <= time(11, 30) or time(13) <= now.time() < time(14, 57)):
        raise ValueError("清仓限价委托仅在连续竞价时段提交")
    if not limit_price.is_finite() or limit_price <= 0:
        raise ValueError("限价必须是正数")
    key = f"am{uuid4().hex[:22]}"
    trader = create_test_account_trader(config.account_id, config.vk_url)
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
        with closing(create_service()) as market_data:
            quote = live_quotes(market_data, [holding.symbol], now)[holding.symbol]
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
        journal = LiquidationJournal(path)
        events = (order["event"] for order in snapshot["orders"])
        if not journal.reserve(key, account, holding, limit_price, now, events):
            raise ValueError("该证券已有清仓委托记录，请先核对成交与持仓")

        broker_id = ""
        try:
            broker_id = broker.submit(request)
            state = SUBMITTED
        except OrderDisabled:
            state = REJECTED
        except Exception:
            state = UNKNOWN
        state, broker_id = journal.record_submission(key, state, broker_id)
        return f"{state}（{broker_id}）" if broker_id else state
    finally:
        trader.stop()
