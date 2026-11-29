from unittest.mock import Mock, call, patch

import pandas as pd
import pytest

from scripts import fetch_free_cash_flow_data, fetch_micro_cap_data
from src.datahub.duckdb_frames import read_frame
from src.datahub.exceptions import DataSourceTimeout, ProviderPermissionError


def test_daily_partition_recovers_and_stays_resumable(monkeypatch, tmp_path):
    monkeypatch.setattr(fetch_micro_cap_data, "RAW_DIR", tmp_path)
    expected = pd.DataFrame({"ts_code": ["600000.SH"], "close": [10.5]})
    client = Mock()
    client.query.side_effect = [DataSourceTimeout("brief outage"), expected]

    with patch("time.sleep") as sleep:
        for _ in range(2):
            fetch_micro_cap_data.fetch_one(client, "daily", "20240102")

    assert client.query.call_args_list == [call("daily", trade_date="20240102")] * 2
    assert sleep.call_args_list == [call(2)]
    pd.testing.assert_frame_equal(read_frame(tmp_path / "daily" / "20240102.duckdb"), expected)


def test_daily_partition_reports_permission_failure_without_creating_artifact(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setattr(fetch_micro_cap_data, "RAW_DIR", tmp_path)
    client = Mock()
    client.query.side_effect = ProviderPermissionError("permission denied")

    with patch("time.sleep") as sleep:
        fetch_micro_cap_data.fetch_one(client, "daily", "20240102")

    assert capsys.readouterr().out == "FAILED daily 20240102\n"
    client.query.assert_called_once()
    sleep.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_financial_partition_propagates_last_timeout_without_final_sleep(monkeypatch, tmp_path):
    monkeypatch.setattr(fetch_free_cash_flow_data, "DATA_DIR", tmp_path)
    client = Mock()
    timeout = DataSourceTimeout("outage")
    client.financial_period.side_effect = timeout

    with patch("time.sleep") as sleep:
        with pytest.raises(DataSourceTimeout) as raised:
            fetch_free_cash_flow_data.fetch_financials(client, "2024-03-31", "2024-03-31")

    assert raised.value is timeout
    assert client.financial_period.call_count == 6
    assert sleep.call_args_list == [call(delay) for delay in (2, 5, 8, 11, 14)]
    assert not list(tmp_path.rglob("*.duckdb"))
