import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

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
from src.trading.liquidation_journal import LiquidationJournal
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


def test_asset_writers_support_a_database_without_account_snapshot_tables(account, tmp_path):
    path = tmp_path / "assets.sqlite3"
    holding = account.holdings[0]
    assert load_account_assets("live", path) == []
    assert not path.exists()

    liquidation.record_manual_liquidation(account, holding, path)
    assert liquidation.liquidation_statuses(account, path) == {holding.symbol: liquidation.MANUAL}
    assert load_account_assets("live", path) == []
    rule = StopRule(holding_type="long_stock", method="trailing", value=Decimal("0.20"))
    assert save_stop_rule(account, holding.symbol, rule, path).stop_price == 8

    save_account_assets([account], path)
    assert load_account_assets("live", path) == [account]
    assert load_holding_protections(account, path)[holding.symbol].rule == rule
    assert liquidation.liquidation_statuses(account, path) == {holding.symbol: liquidation.MANUAL}


def test_concurrent_confirmations_reserve_only_one_liquidation(account, tmp_path):
    account = account.model_copy(update={"source": "test"})
    holding = account.holdings[0]
    path = tmp_path / "assets.sqlite3"
    start = Barrier(2, timeout=5)

    def reserve(key):
        start.wait()
        return LiquidationJournal(path).reserve(key, account, holding, Decimal(10), account.fetched_at, ())

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reserve, ("first", "second")))

    assert sorted(results) == [False, True]
    assert liquidation.liquidation_statuses(account, path) == {holding.symbol: liquidation.SENDING}


@pytest.mark.parametrize(("explicit_url", "orders_available"), [(True, True), (False, True), (False, False)])
def test_asset_refresh_keeps_the_same_qmt_bridge_for_reconciliation(
    account, tmp_path, monkeypatch, explicit_url, orders_available,
):
    from streamlit.testing.v1 import AppTest

    from src.frames import asset_management

    account = account.model_copy(update={"source": "test", "account_key": "paper01", "holdings": []})
    holding = Holding(symbol="600000.SH", quantity=1000)
    path = tmp_path / "assets.sqlite3"
    journal = LiquidationJournal(path)
    assert journal.reserve("pending", account, holding, Decimal(10), account.fetched_at, ())
    bridge_url = "redis://first.invalid"
    monkeypatch.setenv("ASSET_QMT_TEST_ACCOUNT_ID", " paper01 ")
    monkeypatch.setenv("BIGQMT_VK_URL", bridge_url)
    if explicit_url:
        monkeypatch.setenv("ASSET_QMT_TEST_VK_URL", bridge_url)
    else:
        monkeypatch.delenv("ASSET_QMT_TEST_VK_URL", raising=False)
    monkeypatch.delenv("ASSET_QMT_TEST_ORDER_ACCOUNT_ID", raising=False)

    def read_asset(qmt_account):
        assert qmt_account.account_id == "paper01"
        monkeypatch.setenv("ASSET_QMT_TEST_ACCOUNT_ID", "paper02")
        monkeypatch.setenv("ASSET_QMT_TEST_VK_URL", "redis://second.invalid")
        monkeypatch.setenv("BIGQMT_VK_URL", "redis://second.invalid")
        return {"account_id": "paper01", "total_asset": "100000"}

    trader = Mock()
    trader.client.account_id = "paper01"
    trader.client.call.return_value = {"pong": True, "account_id": "paper01"}
    trader.query_stock_asset.side_effect = read_asset
    trader.query_stock_positions.return_value = []
    trader.query_stock_orders.return_value = [{
        "account_id": "paper01", "order_remark": "pending", "order_sysid": "broker1",
        "stock_code": holding.symbol, "order_type": 24, "order_status": 54,
        "order_time": account.fetched_at.isoformat(),
    }] if orders_available else None

    def resolve_bridge(*, account_id, timeout_seconds, vk_config):
        assert account_id == "paper01"
        assert timeout_seconds == 6 and vk_config["account_cache_fallback"] is False
        assert (vk_config.get("url") or os.environ["BIGQMT_VK_URL"]) == bridge_url
        return trader

    create_trader = Mock(side_effect=resolve_bridge)
    monkeypatch.setitem(sys.modules, "bigqmt_signal_trader.xtquant_compat",
                        SimpleNamespace(BigQmtXtTrader=create_trader))
    monkeypatch.setattr(asset_management, "load_account_assets", lambda source: load_account_assets(source, path))
    monkeypatch.setattr(asset_management, "save_account_assets", lambda snapshots: save_account_assets(snapshots, path))
    monkeypatch.setattr(asset_management, "reconcile_qmt_liquidations",
                        lambda snapshot, **kwargs: liquidation.reconcile_qmt_liquidations(snapshot, path, **kwargs))
    page = AppTest.from_string(
        "from src.frames.asset_management import render_asset_management\nrender_asset_management()"
    ).run()

    page.radio[0].set_value("测试盘").run()
    page.button(key="refresh_assets_test").click().run()

    assert not page.exception
    assert [warning.value for warning in page.warning] == (
        [] if orders_available else ["QMT 清仓委托状态暂未更新，请在交易端核对。"]
    )
    assert page.success[0].value == "资产和持仓已更新。"
    assert page.selectbox(key="asset_account_test").value == "paper01"
    assert create_trader.call_count == 1
    assert ("url" in create_trader.call_args.kwargs["vk_config"]) is explicit_url
    assert [call[0] for call in trader.method_calls] == [
        "client.call", "query_stock_asset", "query_stock_positions", "query_stock_orders", "stop",
    ]
    trader.stop.assert_called_once_with()
    expected_status = liquidation.CANCELED if orders_available else liquidation.SENDING
    assert liquidation.liquidation_statuses(account, path) == {holding.symbol: expected_status}


def test_qmt_reconciliation_rejects_pending_records_for_a_different_account(account, tmp_path, monkeypatch):
    account = account.model_copy(update={"source": "test", "account_key": "paper01"})
    path = tmp_path / "assets.sqlite3"
    holding = account.holdings[0]
    assert LiquidationJournal(path).reserve("pending", account, holding, Decimal(10), account.fetched_at, ())
    monkeypatch.setenv("ASSET_QMT_TEST_ACCOUNT_ID", "paper02")
    create_trader = Mock(side_effect=AssertionError("unexpected bridge connection"))
    monkeypatch.setattr(liquidation, "create_test_account_trader", create_trader)

    with pytest.raises(ValueError, match="测试盘账户"):
        liquidation.reconcile_qmt_liquidations(account, path)

    create_trader.assert_not_called()
    assert liquidation.liquidation_statuses(account, path) == {holding.symbol: liquidation.SENDING}


@pytest.mark.parametrize(("source", "selected", "permitted", "enabled"), [
    ("test", " paper01 ", " paper01 ", True),
    ("test", "paper01", None, False),
    ("test", "paper02", "paper01", False),
    ("test", "", "paper01", False),
    ("live", "paper01", "paper01", False),
])
def test_qmt_liquidation_requires_matching_explicit_authorization(
    account, monkeypatch, source, selected, permitted, enabled,
):
    account = account.model_copy(update={"source": source, "account_key": "paper01"})
    monkeypatch.setenv("ASSET_QMT_TEST_ACCOUNT_ID", selected)
    if permitted is None:
        monkeypatch.delenv("ASSET_QMT_TEST_ORDER_ACCOUNT_ID", raising=False)
    else:
        monkeypatch.setenv("ASSET_QMT_TEST_ORDER_ACCOUNT_ID", permitted)

    assert liquidation.qmt_liquidation_enabled(account) is enabled


@pytest.mark.parametrize(("reconcile_on", "broker_status", "journal_status"), [
    ("refresh", "canceled", liquidation.CANCELED),
    ("next_confirmation", "filled", liquidation.FILLED),
    ("during_submit", "filled", liquidation.FILLED),
])
def test_qmt_timeout_requires_reconciliation_before_retry(
    account, tmp_path, monkeypatch, reconcile_on, broker_status, journal_status,
):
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
            if reconcile_on == "during_submit":
                events.append(BrokerEvent("order", account.account_key, account.fetched_at, order.client_id,
                                          "broker1", holding.symbol, "sell", broker_status))
                liquidation.reconcile_qmt_liquidations(account, path)
            raise TimeoutError

    monkeypatch.setattr(liquidation, "datetime", TradingClock)
    monkeypatch.setattr(liquidation, "QmtTradingProvider", Broker)
    monkeypatch.setattr(liquidation, "create_test_account_trader", lambda *args: SimpleNamespace(stop=lambda: None))
    market_data = Mock()
    create_market_data = Mock(return_value=market_data)
    quote = Quote(holding.symbol, 10, account.fetched_at, "xtquant", upper_limit=11, lower_limit=9)
    lookup = Mock(return_value={holding.symbol: quote})
    monkeypatch.setattr(liquidation, "create_service", create_market_data)
    monkeypatch.setattr(liquidation, "live_quotes", lookup)
    with pytest.raises(ValueError, match="不足以全部清仓"):
        liquidation.submit_qmt_liquidation(account, holding, Decimal(10), path)
    create_market_data.assert_not_called()
    position["sellable"] = 1000
    lookup.side_effect = RuntimeError("simulated quote failure")
    with pytest.raises(RuntimeError, match="simulated quote failure"):
        liquidation.submit_qmt_liquidation(account, holding, Decimal(10), path)
    market_data.close.assert_called_once_with()
    assert liquidation.liquidation_statuses(account, path) == {}
    lookup.side_effect = None
    with pytest.raises(ValueError, match="价格档位"):
        liquidation.submit_qmt_liquidation(account, holding, Decimal("10.001"), path)
    assert not sent
    result = liquidation.submit_qmt_liquidation(account, holding, Decimal(10), path)
    assert market_data.close.call_count == 3
    if reconcile_on == "during_submit":
        assert result == f"{journal_status}（broker1）"
        assert liquidation.liquidation_statuses(account, path) == {holding.symbol: journal_status}
        assert len(sent) == 1
        return
    assert result == liquidation.UNKNOWN
    with pytest.raises(ValueError, match="已有清仓委托"):
        liquidation.submit_qmt_liquidation(account, holding, Decimal(10), path)
    assert len(sent) == 1
    events.append(BrokerEvent("order", account.account_key, account.fetched_at, sent[0].client_id,
                              "broker1", holding.symbol, "sell", broker_status))
    if reconcile_on == "next_confirmation":
        with pytest.raises(ValueError, match="已有清仓委托"):
            liquidation.submit_qmt_liquidation(account, holding, Decimal(10), path)
        assert len(sent) == 1
    else:
        liquidation.reconcile_qmt_liquidations(account, path)
    assert liquidation.liquidation_statuses(account, path) == {holding.symbol: journal_status}
