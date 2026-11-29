import sys
from unittest.mock import Mock

import pandas as pd
import pytest

from scripts import fetch_free_cash_flow_data, fetch_micro_cap_data
from src.utils.datahub_client import DataHubClient


@pytest.mark.parametrize("script", [fetch_micro_cap_data, fetch_free_cash_flow_data])
def test_daily_research_cli_schedules_open_dates_from_datahub(
    script, monkeypatch, tmp_path,
):
    sdk = Mock()
    sdk.trade_cal.return_value = pd.DataFrame({
        "exchange": ["SSE"] * 5,
        "cal_date": ["20240105", "20240103", "20240102", "20240102", "20240104"],
        "is_open": ["1", "0", "1", "1", "0"],
    })
    client = DataHubClient(tushare_client=sdk)
    fetch = Mock()
    raw = tmp_path / "research" / "raw"
    monkeypatch.setattr(script, "DataHubClient", Mock(return_value=client))
    monkeypatch.setattr(script, "fetch_reference", Mock())
    monkeypatch.setattr(script, "fetch_one", fetch)
    monkeypatch.setenv("TUSHARE_TOKEN", "test-token")
    monkeypatch.setattr(sys, "argv", [
        script.__name__, "--start", "2024-01-02", "--end", "2024-01-05", "--workers", "1",
    ])
    if script is fetch_micro_cap_data:
        monkeypatch.setattr(script, "RAW_DIR", raw)
        apis = script.APIS
    else:
        monkeypatch.setattr(script, "DAILY_RAW_DIR", raw)
        monkeypatch.setattr(script, "fetch_financials", Mock())
        apis = script.DAILY_APIS

    script.main()

    dates = ["20240102", "20240105"]
    assert [request.args for request in fetch.call_args_list] == [
        (client, api, day) for day in dates for api in apis
    ]
    sdk.trade_cal.assert_called_once_with(
        exchange="SSE", start_date="20240102", end_date="20240105", is_open="1",
    )
    if script is fetch_micro_cap_data:
        assert (raw.parent / "trade_cal.csv").read_bytes() == b"20240102\n20240105"
