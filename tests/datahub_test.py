"""DataHub 离线单元测试：不访问 Tushare/QMT。"""

from __future__ import annotations

import os
import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

import numpy as np
import pandas as pd

from src.datahub import DataHubConfig, create_service
from src.datahub.config import load_config, resolve_tushare_token
from src.datahub.exceptions import DataValidationError, SubscriptionError, TickerMappingError
from src.datahub.factory import ProviderFactory
from src.datahub.models import DataKind, DataRequest, DataResult
from src.datahub.normalizer import Normalizer
from src.datahub.providers.tushare import TushareProvider
from src.datahub.providers.xtquant import XtQuantProvider
from src.datahub.providers.local_cache import DuckDBCacheProvider
from src.datahub.realtime import RealtimeDataService
from src.datahub.router import DataRouter, RoutePolicy
from src.datahub.service import MarketDataService
from src.datahub.storage import DuckDBRepository, MemoryCache, SQLiteRepository
from src.datahub.ticker import TickerMapper
from src.datahub.mock import MockProvider
from src.utils.datahub_client import DataHubClient


class TushareCredentialTest(unittest.TestCase):
    def test_token_resolution_uses_explicit_then_environment_then_opt_in_dotenv(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"TUSHARE_TOKEN": " environment "}):
            dotenv = Path(directory) / ".env"
            dotenv.write_text("TUSHARE_TOKEN='local-file' # comment\n", encoding="utf-8")

            self.assertEqual(resolve_tushare_token(" explicit ", dotenv_path=dotenv), "explicit")
            self.assertEqual(resolve_tushare_token(dotenv_path=dotenv), "environment")
            os.environ.pop("TUSHARE_TOKEN")
            self.assertEqual(resolve_tushare_token(dotenv_path=dotenv), "local-file")
            self.assertIsNone(resolve_tushare_token())
            self.assertNotIn("TUSHARE_TOKEN", os.environ)

    def test_service_override_does_not_mutate_configuration_or_other_services(self):
        config = DataHubConfig(providers={"tushare": {"token": "configured", "timeout": 9}})
        service = create_service(config, tushare_token="request-specific")
        default_service = create_service(config)
        try:
            self.assertEqual(service.router.providers["tushare"].token, "request-specific")
            self.assertEqual(default_service.router.providers["tushare"].token, "configured")
            self.assertEqual(config.providers["tushare"], {"token": "configured", "timeout": 9})
        finally:
            default_service.close()
            service.close()

    def test_client_with_explicit_credentials_uses_configured_routes_and_cache(self):
        daily = RoutePolicy(("tushare", "xtquant"), retries=3, fallback_on_empty=True)
        financial = RoutePolicy(("tushare",), retries=2)
        config = DataHubConfig(
            providers={"tushare": {"token": "configured", "timeout": 9}, "xtquant": {}},
            routing={DataKind.DAILY: daily, DataKind.FINANCIAL: financial},
            cache={"enabled": True},
        )
        with patch("src.datahub.bootstrap.load_config", return_value=config):
            client = DataHubClient(token="explicit", timeout=13, data_source="qmt")
        try:
            self.assertEqual(client.data_source, "qmt")
            self.assertEqual(client.service.router.providers["tushare"].token, "explicit")
            self.assertEqual(client.service.router.providers["tushare"].timeout, 13)
            self.assertIsNotNone(client.service.cache)
            self.assertEqual(client.service.router.policies[DataKind.DAILY],
                             RoutePolicy(("xtquant", "tushare"), retries=3, fallback_on_empty=True))
            self.assertEqual(client.service.router.policies[DataKind.FINANCIAL], financial)
            self.assertEqual(config.routing[DataKind.DAILY], daily)
        finally:
            client.close()


class ServiceConstructionTest(unittest.TestCase):
    def test_successful_construction_transfers_resources_to_the_service(self):
        provider, repository = Mock(), Mock()
        with patch.object(ProviderFactory, "create", return_value=provider):
            service = create_service(DataHubConfig(providers={"mock": {}}), repository=repository)
        provider.close.assert_not_called()
        repository.close.assert_not_called()
        service.close()
        provider.close.assert_called_once_with()
        repository.close.assert_called_once_with()

    def test_factory_releases_created_providers_when_later_constructor_fails(self):
        providers = Mock()
        providers.first.close.side_effect = OSError("first close failed")
        failure = RuntimeError("third constructor failed")
        config = DataHubConfig(providers={"first": {}, "second": {}, "third": {}})
        with patch.object(ProviderFactory, "create", side_effect=[providers.first, providers.second, failure]):
            with self.assertRaises(RuntimeError) as outcome:
                ProviderFactory.create_enabled(config)
        self.assertIs(outcome.exception, failure)
        self.assertEqual(providers.mock_calls, [call.first.close(), call.second.close()])
        self.assertTrue(any("first close failed" in note for note in failure.__notes__))

    def test_bootstrap_rolls_back_providers_without_taking_ownership_of_injected_repository(self):
        configs = (
            DataHubConfig(routing={"invalid_kind": RoutePolicy(("mock",))}),
            DataHubConfig(cache={"ttl_seconds": "invalid_ttl"}),
        )
        for config in configs:
            with self.subTest(config=config):
                provider, repository = Mock(), Mock()
                provider.close.side_effect = OSError("cleanup failed")
                with patch.object(ProviderFactory, "create_enabled", return_value={"mock": provider}):
                    with self.assertRaises(ValueError):
                        create_service(config, repository=repository)
                provider.close.assert_called_once_with()
                repository.close.assert_not_called()

    def test_sdk_injection_rolls_back_before_client_initialization_completes(self):
        provider = Mock()
        failure = RuntimeError("XtQuant construction failed")
        with (
            patch("src.utils.datahub_client.TushareProvider", return_value=provider),
            patch("src.utils.datahub_client.XtQuantProvider", side_effect=failure),
        ):
            with self.assertRaises(RuntimeError) as outcome:
                DataHubClient(tushare_client=Mock(), xtdata_client=Mock())
        self.assertIs(outcome.exception, failure)
        provider.close.assert_called_once_with()

    def test_cache_provider_is_released_if_facade_initialization_fails(self):
        provider = Mock()
        with (
            patch("src.utils.datahub_client.DuckDBCacheProvider", return_value=provider),
            patch("src.utils.datahub_client.MarketDataService", side_effect=RuntimeError("facade construction failed")),
        ):
            with self.assertRaisesRegex(RuntimeError, "facade construction failed"):
                DataHubClient(data_source="cache", cache_path="mock.duckdb")
        provider.close.assert_called_once_with()

    def test_service_is_released_if_client_route_configuration_fails(self):
        service = Mock()
        with (
            patch("src.utils.datahub_client.create_service", return_value=service),
            patch.object(DataHubClient, "_prefer_xtquant", side_effect=RuntimeError("route configuration failed")),
        ):
            with self.assertRaisesRegex(RuntimeError, "route configuration failed"):
                DataHubClient(data_source="qmt")
        service.close.assert_called_once_with()


class TickerMapperTest(unittest.TestCase):
    def setUp(self):
        self.mapper = TickerMapper({"market_data": {"SH": "XSHG", "SZ": "XSHE", "BJ": "XBJ"}})

    def test_normalizes_markets_and_legacy_xtquant_aliases(self):
        cases = {
            "000001": "000001.SZ", "000001.XSHE": "000001.SZ", "600000.XSHG": "600000.SH",
            "300750.SZ": "300750.SZ", "688001.SH": "688001.SH", "430047.BJ": "430047.BJ",
            "510300.SH": "510300.SH", "000300.SZ": "000300.SZ",
        }
        for raw, expected in cases.items():
            self.assertEqual(self.mapper.normalize(raw), expected)
        self.assertEqual(self.mapper.to_xtquant("000001.SZ", "market_data"), "000001.XSHE")
        self.assertEqual(self.mapper.to_exchange("600000.XSHG"), "SH")

    def test_rejects_unknown_code_or_market(self):
        for raw in ("abc", "000001.XX", "12345.SZ", "000001.SH.EXTRA"):
            with self.assertRaises(TickerMappingError):
                self.mapper.normalize(raw)
        self.assertFalse(self.mapper.validate("bad"))


class NormalizerTest(unittest.TestCase):
    def setUp(self):
        self.request = DataRequest(symbols=("000001.SZ",), start="2024-01-01", end="2024-01-02")

    def test_tushare_units_time_semantics_and_deduplication(self):
        raw = pd.DataFrame([
            {"ts_code": "000001.SZ", "trade_date": "20240102", "open": 10, "high": 11, "low": 9, "close": 10.5, "vol": 12, "amount": 34},
            {"ts_code": "000001.SZ", "trade_date": "20240102", "open": 10, "high": 11, "low": 9, "close": 10.6, "vol": 13, "amount": 35},
        ])
        result = Normalizer().normalize(DataResult(raw, "tushare", DataKind.DAILY), self.request)
        frame = result.data
        self.assertEqual(len(frame), 1)
        self.assertEqual(frame.loc[0, "volume"], 1300)
        self.assertEqual(frame.loc[0, "amount"], 35000)
        self.assertEqual(str(frame.loc[0, "datetime"].tz), "Asia/Shanghai")
        self.assertEqual(frame.attrs["timestamp_semantics"], "start")
        self.assertEqual(len(frame.attrs["data_version"]), 20)

    def test_rejects_invalid_ohlc(self):
        raw = pd.DataFrame([{"symbol": "000001.SZ", "datetime": "2024-01-02", "open": 10, "high": 8, "low": 9, "close": 10, "volume": 1, "amount": 10}])
        with self.assertRaises(DataValidationError):
            Normalizer().normalize(DataResult(raw, "mock", DataKind.DAILY), self.request)

    def test_compact_xtquant_minute_timestamp_is_local_time(self):
        raw = pd.DataFrame([{"symbol": "600000.SH", "time": "20210104093000", "open": 10, "high": 10, "low": 10, "close": 10, "volume": 1, "amount": 10}])
        frame = Normalizer().normalize(DataResult(raw, "xtquant", DataKind.MINUTE), self.request).data
        self.assertEqual(frame.loc[0, 'datetime'].strftime('%Y-%m-%d %H:%M %z'), '2021-01-04 09:30 +0800')

    def test_financial_as_of_filters_future_announcements(self):
        request = DataRequest(symbols=("000001.SZ",), as_of="2024-04-01")
        raw = pd.DataFrame([
            {"ts_code": "000001.SZ", "end_date": "20231231", "ann_date": "2024-03-30", "f_ann_date": "2024-03-30", "report_type": "1", "revenue": 1},
            {"ts_code": "000001.SZ", "end_date": "20231231", "ann_date": "2024-04-02", "f_ann_date": "2024-04-02", "report_type": "1", "revenue": 2},
        ])
        frame = Normalizer().normalize(DataResult(raw, "tushare", DataKind.FINANCIAL), request).data
        self.assertEqual(frame["revenue"].tolist(), [1])


class ProviderTest(unittest.TestCase):
    def test_tushare_stock_basic_filters_invalid_codes_only_in_bulk(self):
        raw = pd.DataFrame({
            "ts_code": ["600000.SH", "T600018", "６０００００.SH", None, "000001.SZ", "833243!1.BJ", "430047.BJ"],
            "name": ["SH", "legacy", "unicode", "missing", "SZ", "vendor", "BJ"],
        })
        pro = Mock()
        pro.stock_basic.return_value = raw
        request = DataRequest(options={"list_status": "D"}, request_id="stock-basic")
        provider = TushareProvider(pro_client=pro)
        with closing(MarketDataService(DataRouter({"tushare": provider}))) as service:
            frame = service.get_stock_basic(request)
            self.assertEqual(frame["symbol"].tolist(), ["600000.SH", "000001.SZ", "430047.BJ"])
            self.assertEqual(frame["name"].tolist(), ["SH", "SZ", "BJ"])
            self.assertEqual(frame.attrs["source"], "tushare")
            self.assertEqual(frame.attrs["request_id"], "stock-basic")
            self.assertTrue(frame.attrs["data_version"])
            pro.stock_basic.assert_called_once_with(list_status="D")

            explicit = provider.get_stock_basic(DataRequest(symbols=("000001.XSHE",)))
            pro.stock_basic.assert_called_with(ts_code="000001.SZ")
            pd.testing.assert_frame_equal(explicit.data, raw)

    def test_tushare_bulk_financial_filters_before_normalization(self):
        pro = Mock()
        pro.income_vip.return_value = pd.DataFrame({
            "ts_code": ["600000.SH", "６０００００.SH", "430047.BJ\n", "833243!1.BJ", "430047.BJ"],
            "ann_date": ["20260401"] * 5,
            "end_date": ["20251231"] * 5,
        })
        provider = TushareProvider(pro_client=pro)
        with closing(MarketDataService(DataRouter({"tushare": provider}))) as service:
            frame = service.get_financial(DataRequest(table="income", options={"period": "20251231"}))
            self.assertCountEqual(frame["symbol"], ["600000.SH", "430047.BJ"])

    def test_xtquant_tick_retains_last_price_and_top_of_book(self):
        ticks = np.array(
            [(1704168600000, 10.1, [10.0, 9.9], [10.2, 10.3], [50, 25], [60, 30])],
            dtype=[
                ("time", "i8"), ("lastPrice", "f8"), ("bidPrice", "f8", (2,)),
                ("askPrice", "f8", (2,)), ("bidVol", "i8", (2,)), ("askVol", "i8", (2,)),
            ],
        )

        class FakeXt:
            @staticmethod
            def get_market_data(**kwargs):
                if kwargs["period"] != "tick" or "time" not in kwargs["field_list"]:
                    raise AssertionError(kwargs)
                return {"600000.SH": ticks}

        service = MarketDataService(DataRouter({"xtquant": XtQuantProvider(xtdata_client=FakeXt())}))
        request = DataRequest(symbols=("600000.SH",), frequency="tick", options={"download": False})
        frame = service.get(DataKind.TICK, request)
        columns = ["close", "last", "bid", "ask", "bid_volume", "ask_volume"]
        self.assertEqual(frame.loc[0, columns].tolist(), [10.1, 10.1, 10.0, 10.2, 50, 60])
        self.assertEqual(frame.attrs["source"], "xtquant")
        self.assertTrue(frame.attrs["data_version"])

    def test_xtquant_download_missing_preserves_present_symbols(self):
        calls = []
        first_symbol = "600000.SH"
        missing_symbol = "000001.SZ"

        class FakeXt:
            @staticmethod
            def get_market_data_ex(*, stock_list, **kwargs):
                calls.append(("read", stock_list))
                if stock_list == [missing_symbol]:
                    return {missing_symbol: [{"time": "20240103", "close": 8.5}]}
                return {first_symbol: [{"time": "20240102", "close": 10.5}], missing_symbol: []}

            @staticmethod
            def download_history_data2(*, stock_list, period, start_time, end_time):
                calls.append(("download", stock_list))

        provider = XtQuantProvider(xtdata_client=FakeXt())
        result = provider.get_daily(DataRequest(
            symbols=(first_symbol, missing_symbol), options={"download_missing": True},
        ))
        self.assertEqual(calls, [
            ("read", [first_symbol, missing_symbol]),
            ("download", [missing_symbol]),
            ("read", [missing_symbol]),
        ])
        self.assertEqual(result.data.set_index("symbol")["close"].to_dict(), {
            first_symbol: 10.5, missing_symbol: 8.5,
        })

    def test_xtquant_sector_list_accepts_native_sdk_signature(self):
        class FakeXt:
            @staticmethod
            def get_sector_list():
                return ["沪深ETF", "", "沪深A股"]

        service = MarketDataService(DataRouter({"xtquant": XtQuantProvider(xtdata_client=FakeXt())}))
        frame = service.query(DataKind.SECTOR_LIST, DataRequest(options={"allow_fallback": True}))
        self.assertEqual(frame["sector"].tolist(), ["沪深A股", "沪深ETF"])

    def test_tushare_minute_dates_units_and_adjustment(self):
        calls = []

        class FakePro:
            def stk_mins(self, **kwargs):
                calls.append(kwargs)
                return pd.DataFrame([{"ts_code": "600000.SH", "trade_time": "2021-01-04 09:31:00", "open": 10, "high": 10, "low": 10, "close": 10, "vol": 300, "amount": 3000}])

        provider = TushareProvider(pro_client=FakePro())
        request = DataRequest(symbols=("600000.SH",), start="2021-01-04", end="2021-01-04", frequency="1m")
        result = Normalizer().normalize(provider.get_minute(request), request)
        self.assertEqual(calls[0]["start_date"], "2021-01-04 00:00:00")
        self.assertEqual(calls[0]["end_date"], "2021-01-04 23:59:59")
        self.assertEqual(result.data.loc[0, "volume"], 300)
        self.assertEqual(result.data.loc[0, "amount"], 3000)
        self.assertEqual(result.data.attrs["timestamp_semantics"], "end")
        with self.assertRaises(ValueError):
            provider.get_minute(DataRequest(symbols=("600000.SH",), frequency="1m", adjust="qfq"))

    def test_tushare_extension_stays_inside_provider_adapter(self):
        calls = []

        class FakePro:
            def index_daily(self, **kwargs):
                calls.append(kwargs)
                return pd.DataFrame({"ts_code": ["000300.SH"], "trade_date": ["20240102"], "close": [3500.0]})

        provider = TushareProvider(pro_client=FakePro())
        router = DataRouter({"tushare": provider}, {DataKind.INDEX_DAILY: {"providers": ("tushare",)}})
        service = MarketDataService(router)
        frame = service.query(
            DataKind.INDEX_DAILY,
            DataRequest(start="20240101", end="20240102", options={"ts_code": "000300.SH"}),
        )
        self.assertEqual(calls[0]["ts_code"], "000300.SH")
        self.assertEqual(frame.loc[0, "close"], 3500.0)
        self.assertEqual(frame.attrs["source"], "tushare")

    def test_tushare_adapter_uses_documented_endpoint_and_is_normalized_by_service(self):
        calls = []

        class FakePro:
            def daily(self, **kwargs):
                calls.append(("daily", kwargs))
                return pd.DataFrame([{"ts_code": "000001.SZ", "trade_date": "20240102", "open": 10, "high": 11, "low": 9, "close": 10.5, "vol": 10, "amount": 20}])

        provider = TushareProvider(pro_client=FakePro())
        result = provider.get_daily(DataRequest(symbols=("000001.SZ",), start="20240101", end="20240102"))
        self.assertEqual(calls[0][0], "daily")
        self.assertEqual(calls[0][1]["ts_code"], "000001.SZ")
        frame = Normalizer().normalize(result, DataRequest(symbols=("000001.SZ",))).data
        self.assertEqual(frame["volume"].iloc[0], 1000)
        self.assertEqual(frame["amount"].iloc[0], 20000)

    def test_tushare_daily_uses_fund_daily_for_etf(self):
        calls = []

        class FakePro:
            def fund_daily(self, **kwargs):
                calls.append(kwargs)
                return pd.DataFrame([{
                    "ts_code": "510300.SH", "trade_date": "20240102",
                    "open": 4.0, "high": 4.1, "low": 3.9, "close": 4.05,
                    "vol": 10, "amount": 20,
                }])

        provider = TushareProvider(pro_client=FakePro())
        result = provider.get_daily(DataRequest(
            symbols=("510300.SH",), start="20240101", end="20240102", adjust="none",
        ))
        self.assertEqual(calls[0]["ts_code"], "510300.SH")
        self.assertEqual(result.data.iloc[0]["ts_code"], "510300.SH")

    def test_xtquant_adapter_downloads_then_reads_ex_data(self):
        calls = []

        class FakeXt:
            def download_history_data2(self, **kwargs):
                calls.append(("download", kwargs))

            def get_market_data_ex(self, **kwargs):
                calls.append(("get", kwargs))
                return {"000001.XSHE": pd.DataFrame([{"time": 1704153600000, "open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 100, "amount": 1000}])}

        provider = XtQuantProvider(xtdata_client=FakeXt(), ticker_mapper=TickerMapper({"market_data": {"SZ": "XSHE"}}))
        result = provider.get_daily(DataRequest(symbols=("000001.SZ",), start="20240101", end="20240102"))
        self.assertEqual(calls[0][0], "download")
        self.assertEqual(calls[1][0], "get")
        frame = Normalizer().normalize(result, DataRequest(symbols=("000001.SZ",))).data
        self.assertEqual(frame["symbol"].iloc[0], "000001.SZ")
        self.assertEqual(frame["amount"].iloc[0], 1000)

    def test_xtquant_adapter_accepts_official_field_dataframe_shape(self):
        class FakeXt:
            def get_market_data(self, **_kwargs):
                return {
                    field: pd.DataFrame([[value]], index=["000001.SZ"], columns=["20240102"])
                    for field, value in {"open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 100, "amount": 1000}.items()
                }

        provider = XtQuantProvider(xtdata_client=FakeXt())
        result = provider.get_daily(DataRequest(symbols=("000001.SZ",), options={"download": False}))
        frame = Normalizer().normalize(result, DataRequest(symbols=("000001.SZ",))).data
        self.assertEqual(frame["close"].iloc[0], 10.5)
        self.assertEqual(frame["symbol"].iloc[0], "000001.SZ")

    def test_xtquant_history_disables_subscribe_when_supported(self):
        calls = []

        class FakeXt:
            def get_market_data_ex(self, *, subscribe=True, **kwargs):
                calls.append((subscribe, kwargs))
                return {}

        provider = XtQuantProvider(xtdata_client=FakeXt())
        provider.get_minute(DataRequest(symbols=('000001.SZ',), frequency='1m', options={'download': False, 'fill_data': False}))
        self.assertFalse(calls[0][0])
        self.assertFalse(calls[0][1]['fill_data'])

    def test_xtquant_history_supports_sdk_without_subscribe(self):
        class FakeXt:
            def get_market_data_ex(self, field_list, stock_list, period, start_time, end_time, count, dividend_type, fill_data):
                return {}

        result = XtQuantProvider(xtdata_client=FakeXt()).get_minute(
            DataRequest(symbols=('000001.SZ',), frequency='1m', options={'download': False}))
        self.assertTrue(result.data.empty)

    def test_duckdb_cache_provider_reads_normalized_daily_data(self):
        import duckdb

        with TemporaryDirectory() as directory:
            database = f"{directory}/etf.duckdb"
            connection = duckdb.connect(database)
            connection.execute("""
                CREATE TABLE daily_bars (
                    symbol VARCHAR, trade_date DATE, open DOUBLE, high DOUBLE,
                    low DOUBLE, close DOUBLE, volume DOUBLE, amount DOUBLE,
                    dividend_type VARCHAR, source VARCHAR
                )
            """)
            connection.execute(
                "INSERT INTO daily_bars VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    "510300.SH", "2025-01-02", 4, 4.1, 3.9, 4.05, 100, 400, "none", "bigqmt",
                    "510300.SH", "2025-01-03", 4.05, 4.2, 4, 4.1, 120, 490, "none", "bigqmt",
                    "510300.SH", "2025-01-02", 8, 8.2, 7.8, 8.1, 100, 400, "front", "tushare",
                ],
            )
            connection.close()

            service = MarketDataService(
                DataRouter(
                    {"cache": DuckDBCacheProvider(database)},
                    {DataKind.DAILY: {"providers": ("cache",)}},
                )
            )
            frame = service.get_daily(DataRequest(
                symbols=("510300",), start="2025-01-01", end="2025-01-05", adjust="none",
            ))
            try:
                with self.assertRaisesRegex(ValueError, "仅保存不复权"):
                    service.get_daily(DataRequest(symbols=("510300",), adjust="front"))
            finally:
                service.close()
            self.assertEqual(len(frame), 2)
            self.assertEqual(frame["symbol"].tolist(), ["510300.SH", "510300.SH"])
            self.assertEqual(frame["source"].unique().tolist(), ["cache"])
            self.assertEqual(frame.attrs["underlying_source"], ["bigqmt"])

            client = DataHubClient(data_source="cache", cache_path=database)
            try:
                history = client.history_ohlcv("510300", "2025-01-01", "2025-01-05", dividend_type="none")
            finally:
                client.close()
            self.assertEqual(history["close"].tolist(), [4.05, 4.1])
            for key in ("source", "frequency", "adjust"):
                self.assertEqual(history.attrs[key], frame.attrs[key])
            self.assertRegex(history.attrs["data_version"], r"^[0-9a-f]{20}$")


class RouterAndServiceTest(unittest.TestCase):
    def test_close_releases_every_distinct_resource_and_propagates_first_error(self):
        resources = Mock()
        first_error = RuntimeError("repository close failed")
        resources.repository.close.side_effect = first_error
        resources.primary.close.side_effect = OSError("primary close failed")
        service = MarketDataService(DataRouter({
            "primary": resources.primary, "alias": resources.primary, "backup": resources.backup,
        }), repository=resources.repository)

        with self.assertRaises(RuntimeError) as outcome:
            service.close()

        self.assertIs(outcome.exception, first_error)
        self.assertEqual(resources.mock_calls, [call.repository.close(), call.primary.close(), call.backup.close()])

    def test_falls_back_only_after_primary_unavailable(self):
        request = DataRequest(symbols=("000001.SZ",))
        frame = pd.DataFrame([{"symbol": "000001.SZ", "datetime": "2024-01-02", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 3, "amount": 6}])
        primary = MockProvider("primary", {DataKind.DAILY: frame}, available=False)
        backup = MockProvider("backup", {DataKind.DAILY: frame})
        router = DataRouter({"primary": primary, "backup": backup}, {DataKind.DAILY: {"providers": ("primary", "backup")}})
        result = router.route(DataKind.DAILY, request)
        self.assertEqual(result.source, "backup")
        self.assertTrue(any(trace.status == "unavailable" for trace in router.traces))

    def test_service_cache_and_sqlite_persistence(self):
        request = DataRequest(symbols=("000001.SZ",))
        frame = pd.DataFrame([{"symbol": "000001.SZ", "datetime": "2024-01-02", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 3, "amount": 6}])
        provider = MockProvider("mock", {DataKind.DAILY: frame})
        with TemporaryDirectory() as directory:
            repo = SQLiteRepository(f"{directory}/data.db")
            service = MarketDataService(DataRouter({"mock": provider}, {DataKind.DAILY: {"providers": ("mock",)}}), cache=MemoryCache(), repository=repo)
            first = service.get_daily(request, persist=True)
            second = service.get_daily(request)
            self.assertEqual(len(provider.calls), 1)
            self.assertTrue(first.equals(second))
            stored = repo.query(DataKind.DAILY, request)
            self.assertIsNotNone(stored)
            self.assertEqual(stored.data.iloc[0]["symbol"], "000001.SZ")
            repo.close()

    def test_duckdb_repository_round_trip_and_idempotent_update(self):
        request = DataRequest(symbols=("000001.SZ",))
        frame = pd.DataFrame([{"symbol": "000001.SZ", "datetime": pd.Timestamp("2024-01-02"), "close": 10.0}])
        with TemporaryDirectory() as directory:
            repo = DuckDBRepository(directory)
            result = DataResult(frame, "mock", DataKind.DAILY)
            first_version = repo.save(result, request)
            repo.save(DataResult(frame.assign(close=11.0), "mock", DataKind.DAILY), request)
            stored = repo.query(DataKind.DAILY, request)
            self.assertIsNotNone(stored)
            self.assertEqual(len(stored.data), 1)
            self.assertEqual(stored.data["close"].iloc[0], 11.0)
            self.assertEqual(stored.metadata["storage"], "duckdb")
            self.assertEqual(len(first_version), 20)


class RealtimeTest(unittest.TestCase):
    def test_close_during_normalization_prevents_subscription_admission(self):
        provider = Mock()
        mapper = Mock(wraps=TickerMapper())
        service = RealtimeDataService(provider, mapper)
        normalizing = threading.Event()
        resume = threading.Event()

        def normalize(symbol):
            normalizing.set()
            self.assertTrue(resume.wait(2))
            return symbol

        mapper.normalize.side_effect = normalize
        with ThreadPoolExecutor(max_workers=1) as executor:
            subscribing = executor.submit(service.subscribe_quote, ["000001.SZ"], Mock())
            try:
                self.assertTrue(normalizing.wait(2))
                service.close()
            finally:
                resume.set()
            with self.assertRaisesRegex(SubscriptionError, "已关闭"):
                subscribing.result(timeout=2)
        provider.subscribe_quote.assert_not_called()
        provider.close.assert_called_once()

    def test_unsubscribe_only_cancels_the_handles_it_detached(self):
        provider = Mock()
        provider.subscribe_quote.side_effect = ["old-first", "old-second", "new-second"]
        service = RealtimeDataService(provider)
        cancelled = threading.Event()
        resume = threading.Event()
        first_id = service.subscribe_quote(["000001.SZ", "000002.SZ"], Mock())
        observer = Mock()

        def cancel(handle):
            if handle == "old-first":
                cancelled.set()
                self.assertTrue(resume.wait(2))

        provider.unsubscribe_quote.side_effect = cancel
        with ThreadPoolExecutor(max_workers=1) as executor:
            unsubscribing = executor.submit(service.unsubscribe, first_id)
            try:
                self.assertTrue(cancelled.wait(2))
                replacement = service.subscribe_quote(["000002.SZ"], observer)
            finally:
                resume.set()
            unsubscribing.result(timeout=2)

        self.assertEqual(provider.subscribe_quote.call_count, 3)
        payload = {"000002.SZ": {"lastPrice": 10.0}}
        provider.subscribe_quote.call_args_list[1].args[1](payload)
        observer.assert_not_called()
        provider.subscribe_quote.call_args.args[1](payload)
        self.assertEqual(observer.call_args.args[0].subscription_id, replacement)
        service.close()
        self.assertEqual(provider.unsubscribe_quote.call_args_list, [
            call("old-first"), call("old-second"), call("new-second"),
        ])

    def test_concurrent_subscriber_receives_the_shared_open_failure(self):
        provider = Mock()
        service = RealtimeDataService(provider)
        opening = threading.Event()
        joined_or_finished = threading.Event()
        resume = threading.Event()
        second_observer = Mock()

        class ObservedFuture(Future):
            def result(self, timeout=None):
                joined_or_finished.set()
                return super().result(timeout)

        def subscribe(symbols, callback):
            opening.set()
            self.assertTrue(resume.wait(2))
            raise SubscriptionError("shared open failed")

        def join():
            try:
                return service.subscribe_quote(["000001.SZ"], second_observer)
            finally:
                joined_or_finished.set()

        provider.subscribe_quote.side_effect = subscribe
        with patch("src.datahub.realtime.Future", ObservedFuture, create=True):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(service.subscribe_quote, ["000001.SZ"], Mock())
                try:
                    self.assertTrue(opening.wait(2))
                    second = executor.submit(join)
                    self.assertTrue(joined_or_finished.wait(2))
                finally:
                    resume.set()
                for subscriber in (first, second):
                    with self.assertRaisesRegex(SubscriptionError, "shared open failed"):
                        subscriber.result(timeout=2)

        provider.subscribe_quote.assert_called_once()
        provider.subscribe_quote.side_effect = None
        provider.subscribe_quote.return_value = "replacement"
        healthy = Mock()
        service.subscribe_quote(["000001.SZ"], healthy)
        provider.subscribe_quote.call_args.args[1]({"000001.SZ": {"lastPrice": 10.0}})
        second_observer.assert_not_called()
        healthy.assert_called_once()
        service.close()

    def test_sdk_worker_can_share_a_pending_handle_and_close_without_waiting_on_itself(self):
        sdk = Mock()
        provider = XtQuantProvider(xtdata_client=sdk)
        service = RealtimeDataService(provider)
        actions = []
        nested_observer = Mock()

        def observer(event):
            try:
                service.subscribe_quote([event.symbol], nested_observer)
                actions.append("joined")
                service.close()
                actions.append("close-requested")
            except Exception as failure:
                actions.append(failure)

        def subscribe(symbol, *, callback, **kwargs):
            worker = threading.Thread(target=callback, args=({symbol: {"lastPrice": 10.0}},), daemon=True)
            worker.start()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            actions.append("sdk-return")
            return 41

        def cancel(handle):
            actions.append(("cancelled", handle))
            if sdk.unsubscribe_quote.call_count == 1:
                raise TimeoutError("late cancel failed")

        close_provider = provider.close

        def close():
            actions.append("provider-closing")
            close_provider()

        sdk.subscribe_quote.side_effect = subscribe
        sdk.unsubscribe_quote.side_effect = cancel
        with patch.object(provider, "close", side_effect=close) as close_mock:
            with self.assertRaisesRegex(SubscriptionError, "late cancel failed"):
                service.subscribe_quote(["000001.SZ"], observer)
            close_mock.assert_called_once()

        self.assertEqual(actions, [
            "joined", "close-requested", "sdk-return", ("cancelled", 41), "provider-closing", ("cancelled", 41),
        ])
        sdk.subscribe_quote.assert_called_once()
        nested_observer.assert_not_called()

    def test_close_waits_for_external_cancellation_before_closing_provider(self):
        provider = Mock()
        provider.subscribe_quote.return_value = "live"
        service = RealtimeDataService(provider)
        subscription = service.subscribe_quote(["000001.SZ"], Mock())
        cancelling = threading.Event()
        awaiting_or_finished = threading.Event()
        resume = threading.Event()

        class ObservedFuture(Future):
            def result(self, timeout=None):
                awaiting_or_finished.set()
                return super().result(timeout)

        def cancel(handle):
            cancelling.set()
            self.assertTrue(resume.wait(2))

        def close():
            try:
                service.close()
            finally:
                awaiting_or_finished.set()

        provider.unsubscribe_quote.side_effect = cancel
        with patch("src.datahub.realtime.Future", ObservedFuture, create=True):
            with ThreadPoolExecutor(max_workers=2) as executor:
                unsubscribing = executor.submit(service.unsubscribe, subscription)
                try:
                    self.assertTrue(cancelling.wait(2))
                    closing = executor.submit(close)
                    self.assertTrue(awaiting_or_finished.wait(2))
                    provider.close.assert_not_called()
                finally:
                    resume.set()
                unsubscribing.result(timeout=2)
                closing.result(timeout=2)

        provider.unsubscribe_quote.assert_called_once_with("live")
        provider.close.assert_called_once()

    def test_two_sdk_callbacks_can_share_each_others_pending_connections(self):
        provider = Mock()
        service = RealtimeDataService(provider)
        symbols = {"000001.SZ": "000002.SZ", "000002.SZ": "000001.SZ"}
        both_callbacks = threading.Barrier(2, timeout=2)
        joined = {}
        failures = []

        def observer(event):
            try:
                both_callbacks.wait()
                joined[event.symbol] = service.subscribe_quote([symbols[event.symbol]], Mock())
            except BaseException as failure:
                failures.append(failure)

        def subscribe(symbol_list, callback):
            symbol = symbol_list[0]
            worker = threading.Thread(target=callback, args=({symbol: {"lastPrice": 10.0}},), daemon=True)
            worker.start()
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
            return symbol

        provider.subscribe_quote.side_effect = subscribe
        with ThreadPoolExecutor(max_workers=2) as executor:
            subscriptions = [executor.submit(service.subscribe_quote, [symbol], observer) for symbol in symbols]
            logical_ids = [subscription.result(timeout=4) for subscription in subscriptions]
        for logical_id in logical_ids:
            service.unsubscribe(logical_id)

        self.assertEqual(failures, [])
        self.assertEqual(joined.keys(), symbols.keys())
        self.assertEqual(provider.subscribe_quote.call_count, 2)
        provider.unsubscribe_quote.assert_not_called()
        service.close()
        provider.unsubscribe_quote.assert_has_calls([call(symbol) for symbol in symbols], any_order=True)
        self.assertEqual(provider.unsubscribe_quote.call_count, 2)

    def test_subscribe_checks_all_keys_after_an_interleaved_failed_reconnect(self):
        provider = Mock()
        service = RealtimeDataService(provider)
        second_opening = threading.Event()
        resume = threading.Event()
        attempts = {"000001.SZ": 0, "000002.SZ": 0}
        observer = Mock()

        def subscribe(symbols, callback):
            symbol = symbols[0]
            attempts[symbol] += 1
            attempt = attempts[symbol]
            if symbol == "000001.SZ" and attempt > 1:
                raise SubscriptionError("first symbol disconnected")
            if symbol == "000002.SZ" and attempt == 1:
                second_opening.set()
                self.assertTrue(resume.wait(2))
            return f"{symbol}/{attempt}"

        provider.subscribe_quote.side_effect = subscribe
        with ThreadPoolExecutor(max_workers=1) as executor:
            subscribing = executor.submit(service.subscribe_quote, ["000001.SZ", "000002.SZ"], observer)
            try:
                self.assertTrue(second_opening.wait(2))
                with self.assertRaisesRegex(SubscriptionError, "first symbol disconnected"):
                    service.reconnect()
            finally:
                resume.set()
            with self.assertRaisesRegex(SubscriptionError, "first symbol disconnected"):
                subscribing.result(timeout=2)

        service.close()
        self.assertEqual(provider.unsubscribe_quote.call_args_list, [
            call("000001.SZ/1"), call("000002.SZ/1"), call("000002.SZ/2"),
        ])

    def test_reconnect_checks_all_keys_after_an_interleaved_failed_reconnect(self):
        provider = Mock()
        service = RealtimeDataService(provider)
        second_opening = threading.Event()
        resume = threading.Event()
        attempts = {"000001.SZ": 0, "000002.SZ": 0}

        def subscribe(symbols, callback):
            symbol = symbols[0]
            attempts[symbol] += 1
            attempt = attempts[symbol]
            if symbol == "000001.SZ" and attempt > 2:
                raise SubscriptionError("first symbol disconnected")
            if symbol == "000002.SZ" and attempt == 2:
                second_opening.set()
                self.assertTrue(resume.wait(2))
            return f"{symbol}/{attempt}"

        provider.subscribe_quote.side_effect = subscribe
        logical_id = service.subscribe_quote(list(attempts), Mock())
        with ThreadPoolExecutor(max_workers=1) as executor:
            reconnecting = executor.submit(service.reconnect)
            try:
                self.assertTrue(second_opening.wait(2))
                with self.assertRaisesRegex(SubscriptionError, "first symbol disconnected"):
                    service.reconnect()
            finally:
                resume.set()
            with self.assertRaisesRegex(SubscriptionError, "first symbol disconnected"):
                reconnecting.result(timeout=2)

        provider.subscribe_quote.side_effect = ["recovered-first", "recovered-second"]
        service.reconnect()
        service.unsubscribe(logical_id)
        self.assertEqual([entry.args[0] for entry in provider.subscribe_quote.call_args_list[-2:]], [
            ["000001.SZ"], ["000002.SZ"],
        ])
        service.close()

    def test_close_from_an_established_stream_allows_the_provider_callback_to_finish(self):
        provider = Mock()
        provider.subscribe_quote.return_value = "live"
        service = RealtimeDataService(provider)
        callback_exited = threading.Event()
        provider_closed = threading.Event()
        released = []
        service.subscribe_quote(["000001.SZ"], lambda event: service.close())
        callback = provider.subscribe_quote.call_args.args[1]

        def cancel(handle):
            if not callback_exited.wait(2):
                raise TimeoutError("Provider still waiting for its callback")
            released.append(handle)

        provider.unsubscribe_quote.side_effect = cancel
        provider.close.side_effect = provider_closed.set
        try:
            callback({"000001.SZ": {"lastPrice": 10.0}})
        finally:
            callback_exited.set()

        self.assertTrue(provider_closed.wait(3))
        self.assertEqual(released, ["live"])
        provider.close.assert_called_once()

    def test_close_worker_start_failure_keeps_handles_available_for_explicit_close(self):
        provider = Mock()
        provider.subscribe_quote.return_value = "live"
        service = RealtimeDataService(provider)
        service.subscribe_quote(["000001.SZ"], lambda event: service.close())
        callback = provider.subscribe_quote.call_args.args[1]

        with patch("src.datahub.realtime.Thread") as worker:
            worker.return_value.start.side_effect = RuntimeError("cannot start close worker")
            with self.assertLogs("src.datahub.realtime", level="ERROR") as logs:
                callback({"000001.SZ": {"lastPrice": 10.0}})

        self.assertIn("cannot start close worker", str(logs.records[0].exc_info[1]))
        provider.unsubscribe_quote.assert_not_called()
        provider.close.assert_not_called()
        service.close()
        provider.unsubscribe_quote.assert_called_once_with("live")
        provider.close.assert_called_once()

    def test_failed_open_removes_observer_registered_from_its_immediate_callback(self):
        provider = Mock()
        service = RealtimeDataService(provider)
        nested, healthy = Mock(), Mock()
        payload = {"000001.SZ": {"lastPrice": 10.0}}

        def subscribe(symbols, callback):
            if symbols == ["000001.SZ"]:
                callback(payload)
                raise SubscriptionError("open failed after callback")
            return "nested-secondary"

        def observer(event):
            service.subscribe_quote([event.symbol, "000002.SZ"], nested)

        provider.subscribe_quote.side_effect = subscribe
        with self.assertRaisesRegex(SubscriptionError, "open failed after callback"):
            service.subscribe_quote(["000001.SZ"], observer)
        provider.unsubscribe_quote.assert_called_once_with("nested-secondary")

        provider.subscribe_quote.side_effect = None
        provider.subscribe_quote.return_value = "replacement"
        service.subscribe_quote(["000001.SZ"], healthy)
        provider.subscribe_quote.call_args.args[1](payload)
        nested.assert_not_called()
        healthy.assert_called_once()
        service.close()

    def test_observer_failure_is_logged_without_interrupting_shared_quote_or_tick_streams(self):
        for stream in ("quote", "tick"):
            with self.subTest(stream=stream):
                provider = Mock()
                service = RealtimeDataService(provider)
                subscribe = getattr(service, f"subscribe_{stream}")
                failure = ValueError("observer failed")
                broken = Mock(side_effect=failure)
                healthy = Mock()
                broken_id = subscribe(["000001.SZ"], broken)
                healthy_id = subscribe(["000001.SZ"], healthy)
                callback = getattr(provider, f"subscribe_{stream}").call_args.args[1]
                payload = {"000001.SZ": {"time": 1704153600000, "lastPrice": 10.0}}

                with self.assertLogs("src.datahub.realtime", level="ERROR") as logs:
                    callback(payload)
                    callback(payload)

                self.assertEqual(broken.call_count, 2)
                self.assertEqual(healthy.call_count, 2)
                event = healthy.call_args.args[0]
                self.assertEqual(event.subscription_id, healthy_id)
                self.assertEqual(event.symbol, "000001.SZ")
                self.assertEqual(event.data_kind, DataKind.TICK)
                self.assertEqual(event.payload, payload[event.symbol])
                self.assertEqual(event.datetime, pd.Timestamp("2024-01-02 08:00:00", tz="Asia/Shanghai"))
                self.assertEqual(len(logs.records), 2)
                for record in logs.records:
                    self.assertIn(broken_id, record.getMessage())
                    self.assertIn("000001.SZ", record.getMessage())
                    self.assertIn("realtime" if stream == "quote" else "tick", record.getMessage())
                    self.assertIs(record.exc_info[1], failure)
                getattr(provider, f"subscribe_{stream}").assert_called_once()
                getattr(provider, f"unsubscribe_{stream}").assert_not_called()
                service.close()

    def test_immediate_observer_failure_does_not_turn_into_an_xtquant_subscription_failure(self):
        sdk = Mock()
        payload = {"000001.SZ": {"lastPrice": 10.0}}

        def subscribe(symbol, **kwargs):
            kwargs["callback"](payload)
            return 41

        sdk.subscribe_quote.side_effect = subscribe
        service = RealtimeDataService(XtQuantProvider(xtdata_client=sdk))
        observer = Mock(side_effect=[ValueError("first callback"), None])
        with self.assertLogs("src.datahub.realtime", level="ERROR"):
            subscription = service.subscribe_quote(["000001.SZ"], observer)

        sdk.unsubscribe_quote.assert_not_called()
        sdk.subscribe_quote.call_args.kwargs["callback"](payload)
        self.assertEqual(observer.call_count, 2)
        self.assertEqual(observer.call_args.args[0].subscription_id, subscription)
        service.unsubscribe(subscription)
        sdk.unsubscribe_quote.assert_called_once_with(41)
        service.close()

    def test_failing_observer_can_cancel_itself_and_a_peer_without_delivering_to_removed_observers(self):
        provider = Mock()
        service = RealtimeDataService(provider)
        peer = Mock()
        healthy = Mock()
        peer_ids = []

        def broken(event):
            service.unsubscribe(event.subscription_id)
            service.unsubscribe(peer_ids[0])
            raise ValueError("cancelled observer")

        broken_id = service.subscribe_quote(["000001.SZ"], broken)
        peer_ids.append(service.subscribe_quote(["000001.SZ"], peer))
        healthy_id = service.subscribe_quote(["000001.SZ"], healthy)
        callback = provider.subscribe_quote.call_args.args[1]
        with self.assertLogs("src.datahub.realtime", level="ERROR") as logs:
            callback({"000001.SZ": {"lastPrice": 10.0}})

        peer.assert_not_called()
        healthy.assert_called_once()
        self.assertIn(broken_id, logs.records[0].getMessage())
        provider.unsubscribe_quote.assert_not_called()
        service.unsubscribe(healthy_id)
        provider.unsubscribe_quote.assert_called_once()
        service.close()

    def test_failing_observer_reconnect_keeps_the_replacement_stream_and_stops_old_dispatch(self):
        provider = Mock()
        provider.subscribe_quote.side_effect = ["original", "replacement"]
        service = RealtimeDataService(provider)
        healthy = Mock()

        def reconnect_once(event):
            if broken.call_count == 1:
                service.reconnect()
                raise ValueError("reconnected observer")

        broken = Mock(side_effect=reconnect_once)
        service.subscribe_quote(["000001.SZ"], broken)
        service.subscribe_quote(["000001.SZ"], healthy)
        original = provider.subscribe_quote.call_args.args[1]
        payload = {"000001.SZ": {"lastPrice": 10.0}}
        with self.assertLogs("src.datahub.realtime", level="ERROR"):
            original(payload)

        healthy.assert_not_called()
        original(payload)
        self.assertEqual(broken.call_count, 1)
        provider.subscribe_quote.call_args.args[1](payload)
        healthy.assert_called_once()
        self.assertEqual(broken.call_count, 2)
        service.close()
        self.assertEqual(provider.unsubscribe_quote.call_args_list, [call("original"), call("replacement")])

    def test_sdk_worker_callback_failure_does_not_escape_or_move_observer_execution(self):
        sdk = Mock()
        payload = {"000001.SZ": {"lastPrice": 10.0}}
        threads = []
        escaped = []
        observer_threads = []

        def observer(event):
            observer_threads.append(threading.get_ident())
            raise ValueError("worker observer")

        def subscribe(symbol, **kwargs):
            def deliver():
                try:
                    kwargs["callback"](payload)
                except BaseException as failure:
                    escaped.append(failure)

            worker = threading.Thread(target=deliver, daemon=True)
            threads.append(worker)
            worker.start()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            return 42

        sdk.subscribe_quote.side_effect = subscribe
        service = RealtimeDataService(XtQuantProvider(xtdata_client=sdk))
        with self.assertLogs("src.datahub.realtime", level="ERROR"):
            subscription = service.subscribe_quote(["000001.SZ"], observer)
        self.assertEqual(escaped, [])
        self.assertEqual(observer_threads, [threads[0].ident])
        self.assertNotEqual(observer_threads[0], threading.get_ident())
        service.unsubscribe(subscription)
        sdk.unsubscribe_quote.assert_called_once_with(42)
        service.close()

    def test_immediate_observer_can_cancel_or_close_then_raise_without_leaking_the_opening_handle(self):
        for action in ("cancel", "close"):
            with self.subTest(action=action):
                provider = Mock()
                service = RealtimeDataService(provider)

                def observer(event):
                    if action == "cancel":
                        service.unsubscribe(event.subscription_id)
                    else:
                        service.close()
                    raise ValueError("observer released subscription")

                def subscribe(symbols, callback):
                    callback({symbols[0]: {"lastPrice": 10.0}})
                    return "released"

                provider.subscribe_quote.side_effect = subscribe
                with self.assertLogs("src.datahub.realtime", level="ERROR"):
                    service.subscribe_quote(["000001.SZ", "000002.SZ"], observer)
                provider.subscribe_quote.assert_called_once()
                provider.unsubscribe_quote.assert_called_once_with("released")
                if action == "close":
                    provider.close.assert_called_once()
                else:
                    service.close()

    def test_provider_cancel_failure_inside_observer_is_isolated_and_retained_handle_is_retried(self):
        sdk = Mock()
        sdk.subscribe_quote.side_effect = [51, 52]
        sdk.unsubscribe_quote.side_effect = [TimeoutError("cancel failed"), None, None]
        service = RealtimeDataService(XtQuantProvider(xtdata_client=sdk))
        observer = Mock(side_effect=lambda event: service.unsubscribe(event.subscription_id))
        service.subscribe_quote(["000001.SZ"], observer)
        old_callback = sdk.subscribe_quote.call_args.kwargs["callback"]
        payload = {"000001.SZ": {"lastPrice": 10.0}}
        with self.assertLogs("src.datahub.realtime", level="ERROR") as logs:
            old_callback(payload)
        self.assertIsInstance(logs.records[0].exc_info[1], SubscriptionError)
        healthy = Mock()
        service.subscribe_quote(["000001.SZ"], healthy)
        old_callback(payload)
        healthy.assert_not_called()
        sdk.subscribe_quote.call_args.kwargs["callback"](payload)
        healthy.assert_called_once()
        service.close()
        self.assertEqual(sdk.unsubscribe_quote.call_args_list, [call(51), call(52), call(51)])

    def test_observer_isolation_does_not_catch_normalization_or_event_construction_errors(self):
        provider = Mock()
        service = RealtimeDataService(provider)
        observer = Mock()
        service.subscribe_quote(["000001.SZ"], observer)
        callback = provider.subscribe_quote.call_args.args[1]
        failure = ValueError("invalid event")
        with patch.object(service, "_events", side_effect=failure), self.assertRaises(ValueError) as raised:
            callback({"000001.SZ": {"lastPrice": 10.0}})
        self.assertIs(raised.exception, failure)
        with patch("src.datahub.realtime.RealtimeEvent", side_effect=failure), self.assertRaises(ValueError) as raised:
            callback({"000001.SZ": {"lastPrice": 10.0}})
        self.assertIs(raised.exception, failure)
        observer.assert_not_called()
        service.close()

    def test_sdk_failure_after_an_immediate_observer_callback_still_propagates_and_rolls_back(self):
        sdk = Mock()
        payload = {"000001.SZ": {"lastPrice": 10.0}}

        def subscribe(symbol, **kwargs):
            kwargs["callback"](payload)
            raise TimeoutError("SDK failed after callback")

        sdk.subscribe_quote.side_effect = subscribe
        service = RealtimeDataService(XtQuantProvider(xtdata_client=sdk))
        observer = Mock()
        with self.assertRaisesRegex(SubscriptionError, "SDK failed after callback"):
            service.subscribe_quote(["000001.SZ"], observer)
        observer.assert_called_once()
        sdk.subscribe_quote.side_effect = None
        sdk.subscribe_quote.return_value = 53
        healthy = Mock()
        subscription = service.subscribe_quote(["000001.SZ"], healthy)
        sdk.subscribe_quote.call_args.kwargs["callback"](payload)
        observer.assert_called_once()
        healthy.assert_called_once()
        service.unsubscribe(subscription)
        sdk.unsubscribe_quote.assert_called_once_with(53)
        service.close()

    def test_observer_process_control_exceptions_still_propagate(self):
        for failure in (KeyboardInterrupt(), SystemExit(2), GeneratorExit()):
            with self.subTest(failure=type(failure).__name__):
                provider = Mock()
                service = RealtimeDataService(provider)
                observer = Mock(side_effect=failure)
                service.subscribe_quote(["000001.SZ"], observer)
                with self.assertRaises(type(failure)) as raised:
                    provider.subscribe_quote.call_args.args[1]({"000001.SZ": {"lastPrice": 10.0}})
                self.assertIs(raised.exception, failure)
                service.close()

    def test_provider_callback_delivers_only_to_its_subscription_key(self):
        provider = Mock()
        provider.subscribe_quote.side_effect = ["quote", "other"]
        provider.subscribe_tick.return_value = "tick"
        service = RealtimeDataService(provider)
        quotes, ticks, other = Mock(), Mock(), Mock()
        quote_id = service.subscribe_quote(["000001.SZ"], quotes)
        tick_id = service.subscribe_tick(["000001.SZ"], ticks)
        service.subscribe_quote(["000002.SZ"], other)
        payload = {
            "000001.SZ": {"lastPrice": 10.0},
            "000002.SZ": {"lastPrice": 15.0},
        }

        provider.subscribe_quote.call_args_list[0].args[1](payload)
        quotes.assert_called_once()
        self.assertEqual(quotes.call_args.args[0].subscription_id, quote_id)
        self.assertEqual(quotes.call_args.args[0].data_kind, DataKind.TICK)
        ticks.assert_not_called()
        other.assert_not_called()
        provider.subscribe_tick.call_args.args[1](payload)
        ticks.assert_called_once()
        self.assertEqual(ticks.call_args.args[0].subscription_id, tick_id)
        quotes.assert_called_once()
        other.assert_not_called()

    def test_immediate_callback_can_share_handle_still_being_opened(self):
        provider = Mock()
        service = RealtimeDataService(provider)
        first, second = Mock(), Mock()
        subscriptions = []

        def subscribe(symbols, callback):
            if not subscriptions:
                callback({symbols[0]: {"lastPrice": 10.0}})
            return "shared"

        def add_observer(event):
            if first.call_count == 1:
                subscriptions.append(service.subscribe_quote([event.symbol], second))

        provider.subscribe_quote.side_effect = subscribe
        first.side_effect = add_observer
        first_id = service.subscribe_quote(["000001.SZ"], first)

        provider.subscribe_quote.assert_called_once()
        second.assert_not_called()
        service.unsubscribe(first_id)
        provider.unsubscribe_quote.assert_not_called()
        service.unsubscribe(subscriptions[0])
        provider.unsubscribe_quote.assert_called_once_with("shared")

    def test_reconnect_skips_subscriptions_removed_during_immediate_callback(self):
        provider = Mock()
        service = RealtimeDataService(provider)
        observer = Mock(side_effect=lambda event: service.unsubscribe(event.subscription_id))

        def reopen(symbols, callback):
            callback({symbols[0]: {"lastPrice": 10.0}})
            return "reopened"

        provider.subscribe_quote.side_effect = ["original-a", "original-b"]
        service.subscribe_quote(["000001.SZ", "000002.SZ"], observer)
        provider.subscribe_quote.side_effect = reopen
        service.reconnect()

        observer.assert_called_once()
        self.assertEqual([entry.args[0] for entry in provider.subscribe_quote.call_args_list], [
            ["000001.SZ"], ["000002.SZ"], ["000001.SZ"],
        ])
        self.assertEqual(provider.unsubscribe_quote.call_args_list, [
            call("original-a"), call("original-b"), call("reopened"),
        ])

    def test_reconnect_ignores_late_events_from_the_previous_provider_handle(self):
        provider = Mock()
        provider.subscribe_quote.side_effect = ["original", "replacement"]
        service = RealtimeDataService(provider)
        observer = Mock()
        service.subscribe_quote(["000001.SZ"], observer)
        original_callback = provider.subscribe_quote.call_args.args[1]

        service.reconnect()

        payload = {"000001.SZ": {"lastPrice": 10.0}}
        original_callback(payload)
        observer.assert_not_called()
        provider.subscribe_quote.call_args.args[1](payload)
        observer.assert_called_once()

    def test_xtquant_native_subscription_failure_rolls_back_open_ids(self):
        sdk = Mock()
        sdk.subscribe_quote.side_effect = [11, -1]
        provider = XtQuantProvider(xtdata_client=sdk)

        with self.assertRaisesRegex(SubscriptionError, "000002.SZ.*SDK 返回 -1"):
            provider.subscribe_tick(["000001.SZ", "000002.SZ"], Mock())

        provider.close()
        sdk.unsubscribe_quote.assert_called_once_with(11)

    def test_xtquant_partial_subscribe_rolls_back_and_retains_failed_cleanup(self):
        sdk = Mock()
        sdk.subscribe_quote.side_effect = [11, TimeoutError("subscribe timeout")]
        sdk.unsubscribe_quote.side_effect = [TimeoutError("cancel timeout"), None]
        provider = XtQuantProvider(xtdata_client=sdk)
        observer = Mock()

        with self.assertRaisesRegex(SubscriptionError, "subscribe timeout") as failure:
            provider.subscribe_quote(["000001.SZ", "000002.SZ"], observer)

        self.assertIn("cancel timeout", " ".join(failure.exception.__notes__))
        sdk.unsubscribe_quote.assert_called_once_with(11)
        sdk.subscribe_quote.call_args_list[0].kwargs["callback"]({"000001.SZ": {"lastPrice": 10.0}})
        observer.assert_not_called()
        provider.close()
        self.assertEqual(sdk.unsubscribe_quote.call_args_list, [call(11), call(11)])

    def test_xtquant_cancel_retries_only_unreleased_handles(self):
        sdk = Mock()
        sdk.subscribe_quote.side_effect = [21, 22, 23]
        sdk.unsubscribe_quote.side_effect = [None, TimeoutError("cancel timeout"), None, None]
        provider = XtQuantProvider(xtdata_client=sdk)
        observer = Mock()
        subscription = provider.subscribe_tick(["000001.SZ", "000002.SZ", "000003.SZ"], observer)
        self.assertEqual(subscription, "21|22|23")

        with self.assertRaisesRegex(SubscriptionError, "cancel timeout"):
            provider.unsubscribe_tick(subscription)
        sdk.subscribe_quote.call_args_list[1].kwargs["callback"]({"000002.SZ": {"lastPrice": 10.0}})
        observer.assert_not_called()
        provider.unsubscribe_tick(subscription)
        provider.close()
        self.assertEqual(sdk.unsubscribe_quote.call_args_list, [call(21), call(22), call(23), call(22)])

    def test_xtquant_failed_cancel_cannot_deliver_to_replacement_subscription(self):
        sdk = Mock()
        sdk.subscribe_quote.side_effect = [31, 32]
        sdk.unsubscribe_quote.side_effect = [TimeoutError("cancel timeout"), None, None]
        service = RealtimeDataService(XtQuantProvider(xtdata_client=sdk))
        previous, current = Mock(), Mock()
        subscription = service.subscribe_quote(["000001.SZ"], previous)
        old_callback = sdk.subscribe_quote.call_args.kwargs["callback"]

        with self.assertRaisesRegex(SubscriptionError, "cancel timeout"):
            service.unsubscribe(subscription)
        service.subscribe_quote(["000001.SZ"], current)

        self.assertEqual(sdk.subscribe_quote.call_count, 2)
        payload = {"000001.SZ": {"lastPrice": 10.0}}
        old_callback(payload)
        current.assert_not_called()
        sdk.subscribe_quote.call_args.kwargs["callback"](payload)
        current.assert_called_once()
        previous.assert_not_called()
        service.close()
        self.assertEqual(sdk.unsubscribe_quote.call_args_list, [call(31), call(32), call(31)])

    def test_shared_subscription_lifecycle(self):
        class FakeRealtime:
            def __init__(self):
                self.calls = []
                self.callbacks = {}
                self.next_id = 1

            def subscribe_quote(self, symbols, callback=None):
                ident = str(self.next_id); self.next_id += 1
                self.calls.append(("subscribe", tuple(symbols)))
                self.callbacks[ident] = callback
                return ident

            def unsubscribe_quote(self, ident): self.calls.append(("unsubscribe", ident))
            def subscribe_tick(self, symbols, callback=None): return self.subscribe_quote(symbols, callback)
            def unsubscribe_tick(self, ident): return self.unsubscribe_quote(ident)
            def register_callback(self, callback): pass
            def close(self): self.calls.append(("close",))

        provider = FakeRealtime()
        service = RealtimeDataService(provider)
        received = []
        first = service.subscribe_quote(["000001.SZ"], received.append)
        second = service.subscribe_quote(["000001.SZ"], received.append)
        self.assertEqual(len([call for call in provider.calls if call[0] == "subscribe"]), 1)
        callback = provider.callbacks["1"]
        callback({"000001.SZ": {"time": 1704153600000, "lastPrice": 10.0}})
        self.assertEqual(len(received), 2)
        service.unsubscribe(first)
        self.assertFalse(any(call[0] == "unsubscribe" for call in provider.calls))
        service.unsubscribe(second)
        self.assertTrue(any(call[0] == "unsubscribe" for call in provider.calls))

    def test_partial_subscribe_releases_new_handles_without_removing_shared_handle(self):
        provider = Mock()
        provider.subscribe_quote.side_effect = ["shared", "acquired", SubscriptionError("failed"), "replacement"]
        service = RealtimeDataService(provider)
        active_callback = Mock()
        first = service.subscribe_quote(["000001.SZ"], active_callback)
        failed_callback = Mock()
        with self.assertRaisesRegex(SubscriptionError, "failed"):
            service.subscribe_quote(["000001.SZ", "000002.SZ", "000003.SZ"], failed_callback)

        self.assertEqual(provider.unsubscribe_quote.call_args_list, [call("acquired")])
        callback = provider.subscribe_quote.call_args_list[0].args[1]
        callback({"000001.SZ": {"lastPrice": 10.0}})
        active_callback.assert_called_once()
        failed_callback.assert_not_called()

        replacement = service.subscribe_quote(["000002.SZ"], Mock())
        self.assertEqual(provider.subscribe_quote.call_args.args[0], ["000002.SZ"])
        service.unsubscribe(replacement)
        service.unsubscribe(first)
        self.assertEqual(provider.unsubscribe_quote.call_args_list, [
            call("acquired"), call("replacement"), call("shared"),
        ])

    def test_immediate_callback_can_unsubscribe_while_opening_a_handle(self):
        provider = Mock()

        def subscribe(symbols, callback):
            callback({symbols[0]: {"lastPrice": 10.0}})
            return "immediate"

        provider.subscribe_quote.side_effect = subscribe
        service = RealtimeDataService(provider)
        observer = Mock(side_effect=lambda event: service.unsubscribe(event.subscription_id))

        service.subscribe_quote(["000001.SZ", "000002.SZ"], observer)

        observer.assert_called_once()
        provider.subscribe_quote.assert_called_once()
        provider.unsubscribe_quote.assert_called_once_with("immediate")

    def test_reconnect_retry_rebuilds_all_still_requested_symbols(self):
        provider = Mock()
        provider.subscribe_quote.side_effect = [
            "original-a", "original-b", "partial-a", SubscriptionError("disconnected"),
            "new-a", "new-b",
        ]
        service = RealtimeDataService(provider)
        first = service.subscribe_quote(["000001.SZ", "000002.SZ"], Mock())
        second = service.subscribe_quote(["000001.SZ"], Mock())

        with self.assertRaisesRegex(SubscriptionError, "disconnected"):
            service.reconnect()
        service.reconnect()

        self.assertEqual(
            [request.args[0] for request in provider.subscribe_quote.call_args_list],
            [["000001.SZ"], ["000002.SZ"]] * 3,
        )
        service.unsubscribe(first)
        service.unsubscribe(second)
        self.assertEqual(provider.unsubscribe_quote.call_args_list, [
            call("original-a"), call("original-b"), call("partial-a"), call("new-b"), call("new-a"),
        ])

    def test_unsubscribe_after_failed_reconnect_does_not_recreate_removed_subscription(self):
        provider = Mock()
        provider.subscribe_tick.side_effect = ["original", SubscriptionError("disconnected")]
        service = RealtimeDataService(provider)
        subscription = service.subscribe_tick(["000001.SZ"], Mock())

        with self.assertRaises(SubscriptionError):
            service.reconnect()
        service.unsubscribe(subscription)
        service.reconnect()
        self.assertEqual(provider.subscribe_tick.call_count, 2)
        provider.unsubscribe_tick.assert_called_once_with("original")

    def test_reconnect_can_replace_a_handle_lost_by_disconnected_provider(self):
        provider = Mock()
        provider.subscribe_quote.side_effect = ["old", "replacement"]
        provider.unsubscribe_quote.side_effect = [SubscriptionError("handle lost"), None]
        service = RealtimeDataService(provider)
        subscription = service.subscribe_quote(["000001.SZ"], Mock())

        service.reconnect()
        service.unsubscribe(subscription)

        self.assertEqual(provider.unsubscribe_quote.call_args_list, [call("old"), call("replacement")])

    def test_close_attempts_all_handles_and_closes_provider_when_a_cancel_fails(self):
        provider = Mock()
        provider.subscribe_quote.side_effect = ["first", "second"]
        provider.unsubscribe_quote.side_effect = [SubscriptionError("cancel failed"), None]
        service = RealtimeDataService(provider)
        service.subscribe_quote(["000001.SZ", "000002.SZ"], Mock())

        with self.assertRaisesRegex(SubscriptionError, "cancel failed"):
            service.close()
        self.assertEqual(provider.unsubscribe_quote.call_args_list, [call("first"), call("second")])
        provider.close.assert_called_once()
        with self.assertRaises(SubscriptionError):
            service.subscribe_quote(["000003.SZ"], Mock())


class RouteConfigurationTest(unittest.TestCase):
    def test_default_yaml_inherits_router_defaults_and_applies_production_overrides(self):
        config = load_config()
        self.assertEqual(set(config.routing), {kind.value for kind in DataKind})
        for kind, default_policy in DataRouter.DEFAULT_POLICIES.items():
            resolved = config.routing[kind.value]
            if kind == DataKind.SECTOR_MEMBER:
                self.assertEqual(resolved, RoutePolicy(("xtquant",), retries=1))
            elif kind in {DataKind.SECTOR_LIST, DataKind.INSTRUMENT}:
                self.assertEqual(resolved, RoutePolicy(default_policy.providers, retries=0))
            else:
                self.assertEqual(resolved, RoutePolicy(default_policy.providers, retries=1, fallback_on_empty=default_policy.fallback_on_empty))

    def test_trading_yaml_does_not_inherit_default_routes(self):
        config = load_config("src/datahub/config/trading.yaml")
        self.assertEqual(
            config.routing,
            {
                "realtime": RoutePolicy(("xtquant",), retries=0),
                "instrument": RoutePolicy(("xtquant",), retries=0),
                "trade_calendar": RoutePolicy(("xtquant",), retries=0),
            },
        )

    def test_route_policy_from_mapping_and_custom_yaml_override(self):
        self.assertEqual(
            RoutePolicy.from_mapping({"providers": ["xtquant"], "fallback_on_empty": True}, default_retries=2),
            RoutePolicy(("xtquant",), retries=2, fallback_on_empty=True),
        )
        with TemporaryDirectory() as directory:
            cfg_path = Path(directory) / "custom.yaml"
            cfg_path.write_text(
                "inherit_default_routes: true\n"
                "retry:\n  count: 2\n"
                "routing:\n"
                "  daily: {fallback_on_empty: true}\n"
                "  financial: {providers: [xtquant], retries: 0}\n",
                encoding="utf-8",
            )
            config = load_config(cfg_path)
        self.assertEqual(config.routing["daily"], RoutePolicy(("tushare", "xtquant"), retries=2, fallback_on_empty=True))
        self.assertEqual(config.routing["financial"], RoutePolicy(("xtquant",), retries=0, fallback_on_empty=False))
        self.assertEqual(config.routing["tick"], RoutePolicy(("xtquant",), retries=2, fallback_on_empty=False))

    def test_sqlite_repository_closes_connection_when_schema_init_fails(self):
        import sqlite3
        from src.datahub.exceptions import StorageError

        connection = Mock()
        connection.execute.side_effect = sqlite3.DatabaseError("corrupt header")
        with TemporaryDirectory() as directory, patch("src.datahub.storage.sqlite3.connect", return_value=connection):
            with self.assertRaises(StorageError):
                SQLiteRepository(Path(directory) / "cache.sqlite")
        connection.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
