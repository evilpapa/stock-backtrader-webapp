"""tushare 空/None 响应进入可重试路径的回归测试（不访问真实 tushare）。

背景：2026-12-14 生产事故中，trade_cal 瞬时返回空表，TushareProvider 把空表一路
带到 Normalizer 才抛不可重试的 DataValidationError，导致 retry_provider_query 的
重试形同虚设。修复后，空/None 响应在 Provider 内转为 ProviderUnavailable，真正触发重试。
"""

from __future__ import annotations

import pandas as pd
import pytest

from src.datahub.exceptions import ProviderUnavailable
from src.datahub.models import DataRequest
from src.datahub.providers.tushare import TushareProvider
from src.datahub.retry import retry_provider_query
from src.datahub.router import DataRouter
from src.datahub.service import MarketDataService
from src.utils import small_cap_live
from src.utils.datahub_client import DataHubClient


def _calendar_frame() -> pd.DataFrame:
    """模拟 tushare trade_cal 的正常应答（交易日 12-11 与 12-14）。"""
    return pd.DataFrame({
        "exchange": ["SSE", "SSE"],
        "cal_date": ["20261211", "20261214"],
        "is_open": [1, 1],
    })


class _FlakyPro:
    """按顺序返回给定响应；耗尽后持续返回空表，模拟瞬时/持续空响应。"""

    def __init__(self, responses: list):
        self._responses = list(responses)
        self.calls = 0

    def trade_cal(self, **kwargs):
        self.calls += 1
        if self._responses:
            return self._responses.pop(0)
        return pd.DataFrame()


def _make_client(pro) -> DataHubClient:
    provider = TushareProvider(pro_client=pro)
    return DataHubClient(service=MarketDataService(DataRouter({"tushare": provider})))


def test_trade_calendar_empty_response_raises_retryable_error():
    provider = TushareProvider(pro_client=_FlakyPro([pd.DataFrame()]))
    request = DataRequest(start="20261109", end="20261229", options={"exchange": "SSE"})
    with pytest.raises(ProviderUnavailable) as excinfo:
        provider.get_trade_calendar(request)
    assert str(excinfo.value) == "Tushare trade_cal 返回空数据（start_date=20261109, end_date=20261229）"


def test_trade_calendar_none_response_raises_retryable_error():
    provider = TushareProvider(pro_client=_FlakyPro([None]))
    request = DataRequest(start="20261109", end="20261229", options={"exchange": "SSE"})
    with pytest.raises(ProviderUnavailable, match="trade_cal 返回空数据"):
        provider.get_trade_calendar(request)


def test_trade_calendar_transient_empty_retries_and_recovers():
    pro = _FlakyPro([pd.DataFrame(), _calendar_frame()])
    client = _make_client(pro)
    cal = retry_provider_query(
        lambda: client.query("trade_cal", exchange="SSE", start_date="20261109", end_date="20261229"),
        (0, 0),
    )
    assert not cal.empty
    assert set(cal["trade_date"].dt.strftime("%Y%m%d")) == {"20261211", "20261214"}
    assert pro.calls == 2


def test_trade_calendar_persistent_empty_raises_clear_error():
    client = _make_client(_FlakyPro([]))
    with pytest.raises(ProviderUnavailable) as excinfo:
        retry_provider_query(
            lambda: client.query("trade_cal", exchange="SSE", start_date="20261109", end_date="20261229"),
            (0, 0, 0),
        )
    message = str(excinfo.value)
    assert "trade_cal" in message
    assert "20261109" in message
    assert "20261229" in message


def test_resolve_exchange_trade_dates_recovers_after_transient_empty(monkeypatch):
    monkeypatch.setattr(small_cap_live, "RETRY_DELAYS", (0, 0))
    client = _make_client(_FlakyPro([pd.DataFrame(), _calendar_frame()]))
    is_open, signal_day, trade_day = small_cap_live.resolve_exchange_trade_dates(client, "2026-12-14")
    assert (is_open, signal_day, trade_day) == (True, "2026-12-11", "2026-12-14")


def test_resolve_exchange_trade_dates_raises_clear_error_on_persistent_empty(monkeypatch):
    monkeypatch.setattr(small_cap_live, "RETRY_DELAYS", (0, 0))
    client = _make_client(_FlakyPro([]))
    with pytest.raises(ProviderUnavailable) as excinfo:
        small_cap_live.resolve_exchange_trade_dates(client, "2026-12-14")
    assert "trade_cal" in str(excinfo.value)
    assert "20261109" in str(excinfo.value)
    assert "20261229" in str(excinfo.value)
