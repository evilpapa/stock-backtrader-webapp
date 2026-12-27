import asyncio
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from mcp import ClientSession, McpError
from streamlit.testing.v1 import AppTest

from src.datahub.account_assets import SHANGHAI, AccountAssets, load_account_assets, save_account_assets
from src.datahub.providers.qmt_trading import read_test_account_assets
from src.datahub.providers.tonghuashun_ledger import fetch_live_accounts, query_accounts


class FakeLedger:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        data = {
            "promptAccountSelection": {
                "fund_key": [{"id": "10", "name": "普通账户", "param": "fundKey"}],
                "rzrq_fund_key": [{"id": "10", "name": "信用账户", "param": "rzrqFundKey"}],
            },
            "queryStockPosition": {
                "totalAsset": "10000", "totalLiability": "2000", "availableFunds": "0",
                "totalMarketValue": "8000", "holdings": [
                    {"stockCode": "600000", "holdQuantity": "100", "holdProfit": 0},
                    {"stockCode": "00700", "holdQuantity": "10", "holdProfit": ""},
                ],
            },
            "queryPnlSummary": {
                "netValueTrend": [{"time": "20261120", "netAsset": "7990", "totalNetValueIndex": "1055"}],
                "totalProfitLoss": "6", "totalReturnRate": "0.01",
            },
        }
        return SimpleNamespace(isError=False, structuredContent=data[name])


def test_ledger_queries_each_account_group_and_keeps_reported_values():
    session = FakeLedger()
    snapshots = asyncio.run(query_accounts(session, datetime(2026, 11, 26, tzinfo=SHANGHAI)))
    assert session.calls[1] == ("queryStockPosition", {"fundKey": "10", "rzrqFundKey": "", "manualId": ""})
    assert session.calls[4][1]["rzrqFundKey"] == "10"
    assert session.calls[4][1]["fundKey"] == ""
    assert session.calls[4][1]["startDate"] == "20261028"
    assert [snapshot.account_key for snapshot in snapshots] == ["fund_key:10", "rzrq_fund_key:10"]
    first = snapshots[0]
    assert first.net_asset == Decimal("8000")
    assert first.cash == Decimal(0)
    assert first.period_end == date(2026, 11, 20)
    assert first.history[0].net_value_index == Decimal("1055")
    assert [(holding.symbol, holding.profit) for holding in first.holdings] == [
        ("600000.SH", Decimal(0)), ("00700", None),
    ]


@pytest.fixture
def ledger_transport(monkeypatch):
    monkeypatch.setenv("ASSET_THS_MCP_URL", "https://ledger.test/mcp")
    client_class = httpx.AsyncClient
    clients = []

    def install(handler):
        def make_client(**kwargs):
            client = client_class(transport=httpx.MockTransport(handler), **kwargs)
            clients.append(client)
            return client

        monkeypatch.setattr(httpx, "AsyncClient", make_client)
        return clients

    return install


def test_ledger_http_timeout_reaches_the_page_and_keeps_the_saved_snapshot(monkeypatch, ledger_transport):
    from src.frames import asset_management

    def timeout(request):
        assert request.headers["Authorization"] == "Bearer fake-token"
        raise httpx.ReadTimeout("simulated timeout", request=request)

    clients = ledger_transport(timeout)
    saved = AccountAssets(
        source="live", account_key="fund_key:10", name="模拟普通账户",
        fetched_at=datetime(2026, 11, 26, tzinfo=SHANGHAI),
        total_asset=Decimal("10000"), net_asset=Decimal("8000"), holdings=[],
    )
    monkeypatch.setenv("ASSET_THS_MCP_TOKEN", "fake-token")
    monkeypatch.setattr(asset_management, "load_account_assets", lambda source: [saved])
    monkeypatch.setattr(asset_management, "save_account_assets", lambda snapshots: pytest.fail("unexpected write"))
    page = AppTest.from_string(
        "from src.frames.asset_management import render_asset_management\nrender_asset_management()"
    ).run()

    assert not clients
    page.button(key="refresh_assets_live").click().run()

    assert len(clients) == 1 and clients[0].is_closed
    assert not page.exception
    assert page.warning[0].value == "账户查询超时。下方显示上次成功获取的数据（如有）。"
    assert page.metric[0].value == "¥8,000.00"


def test_ledger_protocol_deadline_is_normalized_after_closing_the_client(monkeypatch, ledger_transport):
    class ShortSession(ClientSession):
        def __init__(self, reader, writer, *, read_timeout_seconds):
            super().__init__(reader, writer, read_timeout_seconds=timedelta(milliseconds=10))

    async def no_response(request):
        await asyncio.Event().wait()
        raise AssertionError("the simulated request must be cancelled")

    monkeypatch.setattr("mcp.ClientSession", ShortSession)
    clients = ledger_transport(no_response)

    with pytest.raises(TimeoutError) as raised:
        asyncio.run(fetch_live_accounts("fake-token"))

    assert len(clients) == 1 and clients[0].is_closed
    assert isinstance(raised.value.__cause__, ExceptionGroup)
    matched, remainder = raised.value.__cause__.split(McpError)
    assert matched is not None and remainder is None


@pytest.mark.parametrize("code", [-32603, 401])
def test_ledger_protocol_errors_keep_their_original_code(code, ledger_transport):
    def fail(request):
        payload = json.loads(request.content)
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": payload["id"], "error": {"code": code, "message": "fake error"}},
        )

    clients = ledger_transport(fail)

    with pytest.raises(ExceptionGroup) as raised:
        asyncio.run(fetch_live_accounts("fake-token"))

    assert len(clients) == 1 and clients[0].is_closed
    matched, remainder = raised.value.split(
        lambda error: isinstance(error, McpError) and error.error.code == code
    )
    assert matched is not None and remainder is None


def test_ledger_mixed_failure_is_not_hidden_by_a_timeout(monkeypatch, ledger_transport):
    failure = ExceptionGroup("multiple failures", [httpx.ReadTimeout("timeout"), RuntimeError("other error")])

    class BrokenSession(ClientSession):
        async def initialize(self):
            raise failure

    monkeypatch.setattr("mcp.ClientSession", BrokenSession)
    clients = ledger_transport(lambda request: pytest.fail("unexpected HTTP request"))

    with pytest.raises(ExceptionGroup) as raised:
        asyncio.run(fetch_live_accounts("fake-token"))

    assert len(clients) == 1 and clients[0].is_closed
    matched, remainder = raised.value.split(lambda error: error is failure)
    assert matched is not None and remainder is None


class FakeQmt:
    def __init__(self):
        self.client = SimpleNamespace(account_id="10001", call=self.ping)
        self.stopped = False
        self.total_asset = "2000"
        self.positions = [
            {"account_id": "10001", "stock_code": "000001.SZ", "volume": 100,
             "can_use_volume": 50, "cost_price": "8.15", "market_value": "1000"},
        ]

    def ping(self, method):
        assert method == "ping"
        return {"pong": True, "account_id": "10001"}

    def query_stock_asset(self, account):
        assert account.account_id == "10001"
        return {"account_id": "10001", "total_asset": self.total_asset, "cash": "1000"}

    def query_stock_positions(self, account):
        assert account.account_id == "10001"
        return self.positions

    def stop(self):
        self.stopped = True


def test_qmt_test_snapshot_persists_daily_history_and_rejects_stale_replacement(tmp_path):
    bridge = FakeQmt()
    account = read_test_account_assets("10001", trader=bridge)
    assert bridge.stopped
    assert account.holdings[0].profit == Decimal("185")
    assert account.holdings[0].sellable == Decimal("50")

    location = tmp_path / "assets.sqlite3"
    save_account_assets([account], location)
    bridge.total_asset = "3000"
    latest = read_test_account_assets("10001", trader=bridge)
    save_account_assets([latest], location)

    prior_day = latest.history[0].day - timedelta(days=1)
    history = account.history + [account.history[0].model_copy(update={"day": prior_day})]
    save_account_assets([account.model_copy(update={"history": history})], location)
    saved, = load_account_assets("test", location)
    assert saved.net_asset == Decimal("3000")
    assert [(point.day, point.net_asset) for point in saved.history] == [
        (prior_day, Decimal("2000")), (latest.history[0].day, Decimal("3000")),
    ]
    assert load_account_assets("live", location) == []


def test_qmt_rejects_other_accounts_and_incomplete_positions():
    bridge = FakeQmt()
    with pytest.raises(ValueError, match="configured QMT account differs"):
        read_test_account_assets("20002", trader=bridge)
    assert bridge.stopped
    bridge.positions = None
    with pytest.raises(RuntimeError, match="响应不完整"):
        read_test_account_assets("10001", trader=bridge)


def test_qmt_asset_config_defaults_to_current_sim_account_and_reads_dotenv(tmp_path, monkeypatch):
    from src.asset_qmt_config import SIMULATED_ACCOUNT_ID, QmtAssetConfig

    monkeypatch.delenv("ASSET_QMT_TEST_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("ASSET_QMT_TEST_ORDER_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("ASSET_QMT_TEST_VK_URL", raising=False)
    monkeypatch.setenv("BIGQMT_ACCOUNT_ID", "40226423")

    missing = tmp_path / "missing.env"
    default_cfg = QmtAssetConfig.from_env(dotenv_path=missing)
    assert default_cfg.account_id == SIMULATED_ACCOUNT_ID == "99021736"
    assert default_cfg.order_account_id == ""
    assert default_cfg.vk_url is None

    dotenv = tmp_path / ".env"
    dotenv.write_text(
        'ASSET_QMT_TEST_ACCOUNT_ID="99021736"\n'
        'ASSET_QMT_TEST_VK_URL=valkey://127.0.0.1:6379/5\n'
        'ASSET_QMT_TEST_ORDER_ACCOUNT_ID=99021736\n',
        encoding="utf-8",
    )
    from_dotenv = QmtAssetConfig.from_env(dotenv_path=dotenv)
    assert from_dotenv.account_id == "99021736"
    assert from_dotenv.vk_url == "valkey://127.0.0.1:6379/5"
    assert from_dotenv.order_account_id == ""
    assert not from_dotenv.permits_orders_for("99021736")

    monkeypatch.setenv("ASSET_QMT_TEST_ACCOUNT_ID", "")
    assert QmtAssetConfig.from_env(dotenv_path=dotenv).account_id == ""


def test_qmt_test_snapshot_handles_object_fallbacks_nonfinite_values_and_negative_cost():
    class CompatBridge:
        def __init__(self):
            self.client = SimpleNamespace(account_id="99021736", call=lambda m: {"pong": True, "account_id": "99021736"})
            self.stopped = False
            self.total_asset = 100000.5

        def query_stock_asset(self, account):
            return SimpleNamespace(
                account_id="99021736",
                total_asset=self.total_asset,
                available_cash=None,
                cash=50000.25,
                frozen_cash=float("nan"),
                market_value=50000.25,
            )

        def query_stock_positions(self, account):
            return [
                SimpleNamespace(
                    account_id="99021736",
                    stock_code="600519.SH",
                    stock_name="贵州茅台",
                    volume=100,
                    can_use_volume=100,
                    cost_price=None,
                    avg_price=1500.0,
                    price=float("nan"),
                    market_value=160000.0,
                ),
                SimpleNamespace(
                    account_id="99021736",
                    stock_code="000001.SZ",
                    stock_name="平安银行",
                    volume=200,
                    can_use_volume=200,
                    cost_price=-2.5,
                    avg_price=-2.5,
                    price=10.0,
                    market_value=2000.0,
                ),
            ]

        def stop(self):
            self.stopped = True

    bridge = CompatBridge()
    account = read_test_account_assets("99021736", trader=bridge)
    assert bridge.stopped
    assert account.cash == Decimal("50000.25")
    assert account.frozen_cash is None
    assert account.holdings[0].cost_price == Decimal("1500.0")
    assert account.holdings[0].price is None
    assert account.holdings[0].profit == Decimal("10000.0")
    assert account.holdings[1].profit == Decimal("2500.0")
    assert account.holdings[1].return_rate is None

    bridge.total_asset = float("nan")
    with pytest.raises(RuntimeError, match="响应不完整"):
        read_test_account_assets("99021736", trader=bridge)


def test_asset_management_test_tab_syncs_default_sim_account_and_renders_holdings(tmp_path, monkeypatch):
    import sys
    from unittest.mock import Mock

    from src.frames import asset_management

    monkeypatch.delenv("ASSET_QMT_TEST_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("ASSET_QMT_TEST_VK_URL", raising=False)
    monkeypatch.delenv("ASSET_QMT_TEST_ORDER_ACCOUNT_ID", raising=False)

    path = tmp_path / "assets.sqlite3"
    trader = Mock()
    trader.client.account_id = "99021736"
    trader.client.call.return_value = {"pong": True, "account_id": "99021736"}
    trader.query_stock_asset.return_value = SimpleNamespace(
        account_id="99021736",
        total_asset=1_000_000.0,
        available_cash=200_000.0,
        cash=200_000.0,
        frozen_cash=0.0,
        market_value=800_000.0,
    )
    trader.query_stock_positions.return_value = [
        SimpleNamespace(
            account_id="99021736",
            stock_code="000001.SZ",
            stock_name="平安银行",
            volume=1000,
            can_use_volume=1000,
            cost_price=10.0,
            avg_price=10.0,
            price=10.5,
            market_value=10_500.0,
        ),
    ]

    create_trader = Mock(return_value=trader)
    monkeypatch.setitem(
        sys.modules,
        "bigqmt_signal_trader.xtquant_compat",
        SimpleNamespace(BigQmtXtTrader=create_trader),
    )
    monkeypatch.setattr(asset_management, "load_account_assets", lambda source: load_account_assets(source, path))
    monkeypatch.setattr(asset_management, "save_account_assets", lambda snapshots: save_account_assets(snapshots, path))
    monkeypatch.setattr(asset_management, "load_holding_protections", lambda account: {})
    monkeypatch.setattr(asset_management, "liquidation_statuses", lambda account: {})

    page = AppTest.from_string(
        "from src.frames.asset_management import render_asset_management\nrender_asset_management()"
    ).run()
    page.radio[0].set_value("测试盘").run()
    assert any("99021736" in caption.value for caption in page.caption)

    page.button(key="refresh_assets_test").click().run()

    assert not page.exception
    assert not page.warning
    assert page.success[0].value == "资产和持仓已更新。"
    assert create_trader.call_args.kwargs["account_id"] == "99021736"
    assert page.metric[0].value == "¥1,000,000.00"
    assert page.metric[2].value == "¥200,000.00"
    assert page.metric[3].value == "¥800,000.00"
    assert len(page.dataframe) == 2
    trader.stop.assert_called_once_with()
