import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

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

    with patch.object(client, "close", wraps=client.close) as close:
        script.main()
    close.assert_called_once_with()

    dates = ["20240102", "20240105"]
    assert [request.args for request in fetch.call_args_list] == [
        (client, api, day) for day in dates for api in apis
    ]
    sdk.trade_cal.assert_called_once_with(
        exchange="SSE", start_date="20240102", end_date="20240105", is_open="1",
    )
    if script is fetch_micro_cap_data:
        assert (raw.parent / "trade_cal.csv").read_bytes() == b"20240102\n20240105"


@pytest.mark.parametrize(("script", "stage"), [
    (fetch_micro_cap_data, "calendar"), (fetch_free_cash_flow_data, "calendar"),
    (fetch_micro_cap_data, "reference"), (fetch_free_cash_flow_data, "reference"),
    (fetch_free_cash_flow_data, "financial"),
    (fetch_micro_cap_data, "worker"), (fetch_free_cash_flow_data, "worker"),
    (fetch_micro_cap_data, "calendar_output"),
])
def test_research_cli_closes_client_after_each_failure_stage(script, stage, monkeypatch, tmp_path):
    client = Mock()
    failure = RuntimeError(f"{stage} failed")
    raw = tmp_path / "raw"
    factory = Mock(return_value=client)
    monkeypatch.setattr(script, "DataHubClient", factory)
    monkeypatch.setattr(script, "fetch_daily_dates", Mock(return_value=["20240102", "20240105"], side_effect=failure if stage == "calendar" else None))
    monkeypatch.setattr(script, "fetch_reference", Mock(side_effect=failure if stage == "reference" else None))
    monkeypatch.setattr(script, "fetch_one", Mock(side_effect=failure if stage == "worker" else None))
    monkeypatch.setenv("TUSHARE_TOKEN", "mock-token")
    monkeypatch.setattr(sys, "argv", [script.__name__, "--workers", "1"])
    if script is fetch_micro_cap_data:
        monkeypatch.setattr(script, "RAW_DIR", raw)
    else:
        monkeypatch.setattr(script, "DAILY_RAW_DIR", raw)
        monkeypatch.setattr(script, "fetch_financials", Mock(side_effect=failure if stage == "financial" else None))
    if stage == "calendar_output":
        original_write = Path.write_text

        def fail_calendar_write(path, *args, **kwargs):
            if path == raw.parent / "trade_cal.csv" or (
                path.parent.parent == raw.parent and path.parent.name.startswith(".trade_cal-")
            ):
                raise failure
            return original_write(path, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", fail_calendar_write)

    with pytest.raises(RuntimeError) as raised:
        script.main()

    assert raised.value is failure
    factory.assert_called_once_with(token="mock-token")
    client.close.assert_called_once_with()
    if stage == "calendar_output":
        assert not (raw.parent / "trade_cal.csv").exists()


@pytest.mark.parametrize("script", [fetch_micro_cap_data, fetch_free_cash_flow_data])
def test_research_cli_waits_for_other_workers_before_closing_after_failure(script, monkeypatch, tmp_path):
    client = Mock()
    failure = RuntimeError("worker failed")
    ready = threading.Barrier(2, timeout=3)
    waiting = threading.Event()
    exiting = threading.Event()
    release = threading.Event()
    outcomes = []
    pool_errors = []

    class ObservedExecutor(ThreadPoolExecutor):
        def __exit__(self, exc_type, exc_value, traceback):
            pool_errors.append(exc_value)
            exiting.set()
            return super().__exit__(exc_type, exc_value, traceback)

    def fetch(active_client, api, day):
        assert active_client is client
        ready.wait()
        if day == "20240102":
            raise failure
        waiting.set()
        assert release.wait(timeout=3)
        client.close.assert_not_called()

    def run():
        try:
            script.main()
        except BaseException as error:
            outcomes.append(error)

    monkeypatch.setattr(script, "DataHubClient", Mock(return_value=client))
    monkeypatch.setattr(script, "fetch_daily_dates", Mock(return_value=["20240102", "20240105"]))
    monkeypatch.setattr(script, "fetch_reference", Mock())
    monkeypatch.setattr(script, "fetch_one", fetch)
    monkeypatch.setattr(script, "ThreadPoolExecutor", ObservedExecutor)
    monkeypatch.setenv("TUSHARE_TOKEN", "mock-token")
    monkeypatch.setattr(sys, "argv", [script.__name__, "--workers", "2"])
    if script is fetch_micro_cap_data:
        monkeypatch.setattr(script, "RAW_DIR", tmp_path / "raw")
        monkeypatch.setattr(script, "APIS", ["daily"])
    else:
        monkeypatch.setattr(script, "DAILY_RAW_DIR", tmp_path / "raw")
        monkeypatch.setattr(script, "DAILY_APIS", ["daily"])
        monkeypatch.setattr(script, "fetch_financials", Mock())
    task = threading.Thread(target=run, daemon=True)
    task.start()
    try:
        assert waiting.wait(timeout=3)
        assert exiting.wait(timeout=3)
        assert pool_errors == [failure]
        client.close.assert_not_called()
    finally:
        release.set()
        task.join(timeout=3)
    assert not task.is_alive()
    assert outcomes == [failure]
    client.close.assert_called_once_with()


@pytest.mark.parametrize("script", [fetch_micro_cap_data, fetch_free_cash_flow_data])
def test_research_cli_resolves_token_from_dotenv_and_fails_fast_when_missing(script, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.setattr(sys, "argv", [script.__name__, "--workers", "1"])
    factory = Mock()
    monkeypatch.setattr(script, "DataHubClient", factory)

    with pytest.raises(ValueError, match="TUSHARE_TOKEN"):
        script.main()
    factory.assert_not_called()

    (tmp_path / ".env").write_text("TUSHARE_TOKEN=dotenv-secret\n", encoding="utf-8")
    client = Mock()
    factory.return_value = client
    monkeypatch.setattr(script, "fetch_daily_dates", Mock(return_value=[]))
    monkeypatch.setattr(script, "fetch_reference", Mock())
    if script is fetch_micro_cap_data:
        monkeypatch.setattr(script, "RAW_DIR", tmp_path / "raw")
    else:
        monkeypatch.setattr(script, "DAILY_RAW_DIR", tmp_path / "raw")
        monkeypatch.setattr(script, "fetch_financials", Mock())

    script.main()

    factory.assert_called_once_with(token="dotenv-secret")
    client.close.assert_called_once_with()
