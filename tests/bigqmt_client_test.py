import unittest
from unittest.mock import Mock

import pandas as pd
import pytest

from scripts.qmt_tutor import (
    fetch_000001_history,
    get_000001_instrument_detail,
    get_000001_local_data,
)
from src.datahub import DataHubError
from src.utils.datahub_client import DataHubClient, market_data_payload_to_ohlcv


class BigQmtClientTest(unittest.TestCase):
    """Big QMT 行情客户端转换与 RPC 参数组装测试。"""

    def test_normalizes_bigqmt_dataframe_payload(self):
        """验证 Big QMT DataFrame 载荷会被规范化为 OHLCV 表。"""
        payload = {
            "__bigqmt_type__": "DataFrame",
            "records": [
                {"time": "20240102", "open": 10.0, "high": 11.0, "low": 9.5, "close": 10.8, "volume": 1000},
                {"time": "20240103", "open": 10.5, "high": 11.5, "low": 10.1, "close": 11.2, "volume": 1200},
            ],
        }

        frame = market_data_payload_to_ohlcv(payload, "000001.SZ")

        self.assertEqual(frame.columns.tolist(), ["date", "open", "high", "low", "close", "volume"])
        self.assertEqual(frame["date"].dt.strftime("%Y%m%d").tolist(), ["20240102", "20240103"])
        self.assertEqual(frame["close"].tolist(), [10.8, 11.2])

    def test_fetch_history_uses_native_xtdata_contract(self):
        """验证历史行情接口按原生 xtdata 行情接口组装参数。"""
        calls = []

        class FakeXtdata:
            def get_market_data_ex(self, **params):
                calls.append(params)
                return {"000001.SZ": pd.DataFrame([{
                    "time": "20240102", "open": 10.0, "high": 11.0,
                    "low": 9.5, "close": 10.8, "volume": 1000,
                }])}

        client = DataHubClient(timeout=3.0, xtdata_client=FakeXtdata())
        self.addCleanup(client.close)
        frame = client.history_ohlcv(
            "000001",
            pd.Timestamp("2024-01-02"),
            "2024-01-03",
            dividend_type="qfq",
        )

        params = calls[0]
        self.assertEqual(params["stock_list"], ["000001.SZ"])
        self.assertEqual(params["field_list"], ["open", "high", "low", "close", "volume"])
        self.assertEqual(params["start_time"], "20240102")
        self.assertEqual(params["dividend_type"], "front")
        self.assertNotIn("timeout_seconds", params)
        self.assertEqual(frame["close"].tolist(), [10.8])

    def test_parses_native_xtdata_field_frames(self):
        payload = {
            field: pd.DataFrame([[value]], index=["000001.SZ"], columns=["20240102"])
            for field, value in {
                "open": 10.0, "high": 11.0, "low": 9.5, "close": 10.8, "volume": 1000,
            }.items()
        }

        frame = market_data_payload_to_ohlcv(payload, "000001.SZ")

        self.assertEqual(frame["date"].dt.strftime("%Y%m%d").tolist(), ["20240102"])
        self.assertEqual(frame["close"].tolist(), [10.8])

    def test_normalizes_12_digit_millisecond_timestamps(self):
        payload = {
            "__bigqmt_type__": "DataFrame",
            "records": {
                "time": [663004800000],
                "open": [10.0],
                "high": [11.0],
                "low": [9.5],
                "close": [10.8],
                "volume": [1000],
            },
        }

        frame = market_data_payload_to_ohlcv(payload, "000001.SZ")

        self.assertEqual(frame["date"].iloc[0], pd.Timestamp("1991-01-04 16:00:00"))


@pytest.mark.parametrize("outcome", ["bars", "empty", "query_failure"])
@pytest.mark.parametrize("borrowed", [False, True])
def test_history_tutorial_closes_only_owned_client(outcome, borrowed, monkeypatch):
    client = Mock(spec=DataHubClient)
    factory = Mock(return_value=client)
    monkeypatch.setattr(fetch_000001_history, "DataHubClient", factory)
    failure = RuntimeError("history query failed")
    frame = pd.DataFrame({"date": ["20240103", "20240102"], "close": [12.0, 11.0]})
    client.daily_bars.return_value = {"000001.SZ": frame} if outcome == "bars" else {}
    if outcome == "query_failure":
        client.daily_bars.side_effect = failure
    kwargs = {
        "start": "20240101",
        "end": "20240103",
        "dividend_type": "front",
        "download_missing": True,
        "timeout": 3.0,
        "qmt": client if borrowed else None,
    }

    if outcome == "bars":
        result = fetch_000001_history.fetch_history("000001", **kwargs)
        assert result.to_dict("list") == {"date": ["20240102", "20240103"], "close": [11.0, 12.0]}
    elif outcome == "empty":
        with pytest.raises(DataHubError, match="Big QMT 未返回 000001.SZ 的历史数据"):
            fetch_000001_history.fetch_history("000001", **kwargs)
    else:
        with pytest.raises(RuntimeError) as raised:
            fetch_000001_history.fetch_history("000001", **kwargs)
        assert raised.value is failure

    client.daily_bars.assert_called_once_with(
        ["000001.SZ"], "20240101", "20240103", dividend_type="front", download_missing=True,
    )
    if borrowed:
        factory.assert_not_called()
        client.close.assert_not_called()
    else:
        factory.assert_called_once_with(timeout=3.0, prefer_xtquant=True)
        client.close.assert_called_once_with()


@pytest.mark.parametrize("query_failed", [False, True])
def test_instrument_detail_tutorial_closes_wrapper(query_failed, monkeypatch):
    sdk = object()
    client = Mock(spec=DataHubClient)
    factory = Mock(return_value=client)
    monkeypatch.setattr(get_000001_instrument_detail, "DataHubClient", factory)
    detail = {"InstrumentName": "模拟证券"}
    failure = RuntimeError("detail query failed")
    client.instrument_detail.return_value = detail
    if query_failed:
        client.instrument_detail.side_effect = failure
        with pytest.raises(DataHubError, match="QMT get_instrument_detail 请求失败") as raised:
            get_000001_instrument_detail.fetch_instrument_detail("000001", is_detail=False, timeout=4.0, xtdata_client=sdk)
        assert raised.value.__cause__ is failure
    else:
        result = get_000001_instrument_detail.fetch_instrument_detail("000001", is_detail=False, timeout=4.0, xtdata_client=sdk)
        assert result is detail

    factory.assert_called_once_with(timeout=4.0, xtdata_client=sdk)
    client.instrument_detail.assert_called_once_with("000001.SZ", is_detail=False)
    client.close.assert_called_once_with()


@pytest.mark.parametrize("query_failed", [False, True])
def test_local_data_tutorial_closes_wrapper(query_failed, monkeypatch):
    sdk = object()
    client = Mock(spec=DataHubClient)
    factory = Mock(return_value=client)
    monkeypatch.setattr(get_000001_local_data, "DataHubClient", factory)
    raw = {"000001.SZ": [{"close": 10}]}
    failure = RuntimeError("local query failed")
    client.local_data.return_value = raw
    kwargs = {
        "fields": ["close"], "period": "5m", "start": "20240101", "end": "20240103",
        "count": 3, "dividend_type": "back", "fill_data": True, "data_dir": "local-cache",
        "timeout": 5.0, "xtdata_client": sdk,
    }
    params = {
        "field_list": ["close"], "stock_list": ["000001.SZ"], "period": "5m",
        "start_time": "20240101", "end_time": "20240103", "count": 3,
        "dividend_type": "back", "fill_data": True, "data_dir": "local-cache",
    }
    if query_failed:
        client.local_data.side_effect = failure
        with pytest.raises(DataHubError, match="QMT get_local_data 请求失败") as raised:
            get_000001_local_data.get_local_data("000001", **kwargs)
        assert raised.value.__cause__ is failure
    else:
        result = get_000001_local_data.get_local_data("000001", **kwargs)
        assert result == {"stock_code": "000001.SZ", "params": params, "data": raw}

    factory.assert_called_once_with(timeout=5.0, xtdata_client=sdk)
    client.local_data.assert_called_once_with(**params)
    client.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
