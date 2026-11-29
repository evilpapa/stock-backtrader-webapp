"""DataHub 离线单元测试：不访问 Tushare/QMT。"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

import numpy as np
import pandas as pd

from src.datahub import DataHubConfig, create_service
from src.datahub.config import resolve_tushare_token
from src.datahub.exceptions import DataValidationError, SubscriptionError, TickerMappingError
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


if __name__ == "__main__":
    unittest.main()
