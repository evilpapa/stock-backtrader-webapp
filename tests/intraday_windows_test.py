import pandas as pd
import pytest

from src.datahub.intraday_windows import execution_bars, execution_windows


def test_minute_research_ignores_backup_folders_and_download_copies(tmp_path):
    year = tmp_path / "year=2026"
    month = year / "month=12"
    quote = pd.DataFrame(
        {
            "trade_time": ["2026-12-25 10:00:00"],
            "ts_code": ["600000.SH"],
            "close": [10.0],
            "vol": [500],
            "amount": [5000.0],
            "low": [9.9],
        }
    )
    for folder, name, price in (
        ("day=25", "20261225", 10),
        ("day=25-bak", "20261225", 11),
        ("day=25", "20261225(1)", 12),
    ):
        partition = month / folder
        partition.mkdir(parents=True, exist_ok=True)
        quote.assign(close=float(price)).to_parquet(partition / f"{name}.parquet")
    windows = execution_windows(tmp_path, 2026)
    assert windows.bars.tolist() == [1] and windows.ten.tolist() == [10]
    assert execution_bars(tmp_path, 2026, windows).close.tolist() == [10]
    pd.concat([quote, quote]).to_parquet(month / "day=25/20261225.parquet")
    with pytest.raises(ValueError, match="execution bars"):
        execution_bars(tmp_path, 2026, windows)
    quote.to_parquet(year / "2026.parquet")
    with pytest.raises(ValueError, match="Overlapping"):
        execution_windows(tmp_path, 2026)
