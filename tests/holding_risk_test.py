from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.datahub.account_assets import (
    SHANGHAI,
    AccountAssets,
    AssetPoint,
    Holding,
    load_account_assets,
    load_holding_protections,
    save_account_assets,
    save_stop_rule,
)
from src.datahub.holding_risk import StopRule, account_drawdown, evaluate_holding
from src.trading import liquidation
from src.trading.models import BrokerEvent, Quote


@pytest.fixture
def account():
    return AccountAssets(
        source="live", account_key="stock:01", name="账户", total_asset=100000,
        fetched_at=datetime(2026, 11, 27, 10, tzinfo=SHANGHAI),
        holdings=[Holding(symbol="600000.SH", quantity=1000, sellable=1000, cost_price=10, price=10,
                          market_value=10000)],
    )


def test_trailing_rule_survives_refresh_and_cannot_be_lowered(tmp_path, account):
    path = tmp_path / "assets.sqlite3"
    symbol = account.holdings[0].symbol
    save_account_assets([account], path)
    rule = StopRule(holding_type="long_stock", method="trailing", value=Decimal("0.20"))
    assert save_stop_rule(account, symbol, rule, path).stop_price == 8
    holding = account.holdings[0].model_copy(update={"price": Decimal(15)})
    later = account.model_copy(update={"fetched_at": account.fetched_at + timedelta(hours=1), "holdings": [holding]})
    save_account_assets([later], path)
    decline = later.model_copy(update={"fetched_at": later.fetched_at + timedelta(hours=1),
                                       "holdings": [holding.model_copy(update={"price": Decimal(12)})]})
    save_account_assets([decline, account], path)

    saved, = load_account_assets("live", path)
    state = load_holding_protections(saved, path)[symbol]
    assert state.high == 15 and state.stop_price == 12
    assert evaluate_holding(saved.holdings[0], saved.total_asset, state.rule, state.high, state.stop_price).grade == "已触发"
    looser = StopRule(holding_type="long_stock", method="trailing", value=Decimal("0.25"))
    with pytest.raises(ValueError, match="只能上移"):
        save_stop_rule(saved, symbol, looser, path)
    assert not load_holding_protections(saved.model_copy(update={"source": "test"}), path)

    closed = decline.model_copy(update={"holdings": [], "fetched_at": decline.fetched_at + timedelta(hours=1)})
    save_account_assets([closed], path)
    assert not load_holding_protections(saved, path)
    with pytest.raises(ValueError, match="已无该证券"):
        save_stop_rule(saved, symbol, rule, path)


def test_risk_uses_per_trade_budget_and_bond_threshold_as_signal(account):
    holding = account.holdings[0]
    loose = StopRule(holding_type="short_stock", method="cost", value=Decimal("0.20"))
    risk = evaluate_holding(holding, account.total_asset, loose, Decimal(10))
    assert risk.grade == "高风险"
    assert risk.loss_share == Decimal("0.02")
    bond = StopRule(holding_type="bond", method="trailing", value=Decimal("0.03"))
    assert evaluate_holding(holding.model_copy(update={"price": Decimal("9.7")}), account.total_asset,
                            bond, Decimal(10)).grade == "复核信号"
    assert evaluate_holding(holding.model_copy(update={"price": None}), account.total_asset,
                            bond, Decimal(10)).grade == "待数据"


@pytest.mark.parametrize(("index", "level"), [(98, "正常"), (97, "预警"), (95, "复盘"), (92, "降仓"), (90, "防守")])
def test_account_drawdown_prefers_net_value_index(index, level):
    points = [AssetPoint(day=date(2026, 11, 27), net_asset=120000, net_value_index=index),
              AssetPoint(day=date(2026, 11, 26), net_asset=100000, net_value_index=100)]
    assert account_drawdown(points)[:2] == (Decimal(index) / 100 - 1, level)
    assert account_drawdown(points[:1]) is None


def test_manual_liquidation_records_plan_and_leaves_holdings(account, tmp_path):
    path = tmp_path / "assets.sqlite3"
    save_account_assets([account], path)
    holding = account.holdings[0]
    liquidation.record_manual_liquidation(account, holding, path)
    assert liquidation.liquidation_statuses(account, path) == {holding.symbol: liquidation.MANUAL}
    assert load_account_assets("live", path)[0].holdings == [holding]
    with pytest.raises(ValueError, match="数量已变化"):
        liquidation.record_manual_liquidation(account, holding.model_copy(update={"quantity": 10}), path)
    with pytest.raises(ValueError, match="未配置"):
        liquidation.submit_qmt_liquidation(account, holding, Decimal(10), path)


def test_qmt_timeout_requires_reconciliation_before_retry(account, tmp_path, monkeypatch):
    account = account.model_copy(update={"source": "test", "account_key": "paper01"})
    holding = account.holdings[0]
    path = tmp_path / "assets.sqlite3"
    monkeypatch.setenv("ASSET_QMT_TEST_ACCOUNT_ID", account.account_key)
    monkeypatch.setenv("ASSET_QMT_TEST_ORDER_ACCOUNT_ID", account.account_key)
    sent, events = [], []
    position = {"symbol": holding.symbol, "quantity": 1000, "sellable": 900}

    class TradingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return account.fetched_at

    class Broker:
        def __init__(self, *args, **kwargs):
            pass

        def health(self):
            return {"allow_order_methods": True, "account_type": "STOCK"}

        def snapshot(self):
            return {"positions": [position], "orders": [{"event": event, "status": event.status} for event in events]}

        def read_orders(self):
            return events

        def submit(self, order):
            sent.append(order)
            raise TimeoutError

    monkeypatch.setattr(liquidation, "datetime", TradingClock)
    monkeypatch.setattr(liquidation, "QmtTradingProvider", Broker)
    monkeypatch.setattr(liquidation, "create_test_account_trader", lambda *args: SimpleNamespace(stop=lambda: None))
    monkeypatch.setattr(liquidation, "create_service", lambda: None)
    monkeypatch.setattr(liquidation, "live_quotes", lambda *args: {
        holding.symbol: Quote(holding.symbol, 10, account.fetched_at, "xtquant", upper_limit=11, lower_limit=9),
    })
    with pytest.raises(ValueError, match="不足以全部清仓"):
        liquidation.submit_qmt_liquidation(account, holding, Decimal(10), path)
    position["sellable"] = 1000
    with pytest.raises(ValueError, match="价格档位"):
        liquidation.submit_qmt_liquidation(account, holding, Decimal("10.001"), path)
    assert not sent
    assert liquidation.submit_qmt_liquidation(account, holding, Decimal(10), path) == liquidation.UNKNOWN
    with pytest.raises(ValueError, match="已有清仓委托"):
        liquidation.submit_qmt_liquidation(account, holding, Decimal(10), path)
    assert len(sent) == 1
    events.append(BrokerEvent("order", account.account_key, account.fetched_at, sent[0].client_id,
                              "broker1", holding.symbol, "sell", "canceled"))
    liquidation.reconcile_qmt_liquidations(account, path)
    assert liquidation.liquidation_statuses(account, path) == {holding.symbol: liquidation.CANCELED}
