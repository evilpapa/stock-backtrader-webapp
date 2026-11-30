import json
import sys

import numpy as np
import pandas as pd
import pytest

from examples import index_timing_replication as fixed
from src.datahub.duckdb_frames import read_frame
from src.utils.research_strategy_backtest import load_index_timing_results, run_index_timing_backtest


@pytest.fixture
def research_bars():
    dates = pd.bdate_range("2002-01-04", "2025-12-31", name="date")
    steps = np.arange(len(dates))
    low = 100 + steps * 0.02 + 6 * np.sin(steps / 11)
    high = low + 10 + 3 * np.sin(steps / 28)
    close = low + 4 + np.sin(steps / 6)
    bars = pd.DataFrame({"open": close + np.cos(steps / 3), "high": high, "low": low, "close": close}, index=dates)
    bars.loc[:"2004-12-31", ["open", "high", "low"]] = np.nan
    return bars


def test_fixed_archive_and_custom_result_match_on_the_same_windows(tmp_path, monkeypatch, research_bars):
    archive = tmp_path / "archive"
    archive.mkdir()
    metadata = {"symbol": "000300.SH", "source": "fake", "frequency": "1d", "adjust": "none", "data_version": "fixture"}
    monkeypatch.setattr(fixed, "load_bars", lambda _: (research_bars, metadata))
    monkeypatch.setattr(sys, "argv", ["index_timing_replication", "--output-dir", str(archive)])
    fixed.main()

    summary = json.loads((archive / "summary.json").read_text(encoding="utf-8"))
    table = read_frame(archive / "daily.duckdb")
    loaded = load_index_timing_results(archive)
    assert loaded is not None and loaded.metadata == summary["data"] == metadata
    assert (archive / "nav.png").stat().st_size > 0
    assert list(summary["periods"]) == list(loaded.periods) == ["huatai", "everbright", "post_publication"]
    assert list(table.columns) == [
        "date", "open", "high", "low", "close", "execution_at", "indicator_MA20", "indicator_SMA10_20",
        "target_at_close_MA20", "target_at_close_SMA10_20", "target_at_close_buy_hold",
        "position_after_execution_MA20", "position_after_execution_SMA10_20", "position_after_execution_buy_hold",
        "return_MA20", "return_SMA10_20", "return_buy_hold", "nav_MA20", "nav_SMA10_20", "nav_buy_hold",
        "period", *metadata, "indicator_RSRS_slope", "indicator_RSRS_zscore", "target_at_close_RSRS_slope",
        "target_at_close_RSRS_zscore", "position_after_execution_RSRS_slope", "position_after_execution_RSRS_zscore",
        "return_RSRS_slope", "return_RSRS_zscore", "nav_RSRS_slope", "nav_RSRS_zscore",
    ]
    assert table.loc[table["date"] < pd.Timestamp("2005-01-01"), "execution_at"].eq("close").all()
    custom_path = tmp_path / "custom"
    fixed_names = {"MA20": "MA", "SMA10_20": "SMA_Cross"}

    for period, start, end, strategies in fixed.PERIODS:
        custom = run_index_timing_backtest(start_date=start, end_date=end, bars=research_bars, output_dir=custom_path)
        bundle = custom.periods[f"custom({start}~{end})"]
        daily = table.loc[table["period"].eq(period)].reset_index(drop=True)
        assert custom.metadata["source"] == "injected"
        assert bundle["cumulative"]["Date"].tolist() == daily["date"].dt.strftime("%Y-%m-%d").tolist()
        assert bundle["cumulative"].columns.tolist() == ["Date", "MA", "SMA_Cross", "RSRS_slope", "RSRS_zscore", "buy_hold"]
        metrics = bundle["metrics"].set_index("策略")
        for archived_name in (*strategies, "buy_hold"):
            custom_name = fixed_names.get(archived_name, archived_name)
            if archived_name != "buy_hold":
                np.testing.assert_array_equal(bundle["daily"][f"indicator_{custom_name}"], daily[f"indicator_{archived_name}"])
            np.testing.assert_array_equal(bundle["daily"][f"position_{custom_name}"], daily[f"position_after_execution_{archived_name}"])
            np.testing.assert_array_equal(bundle["cumulative"][custom_name], daily[f"nav_{archived_name}"])
            np.testing.assert_array_equal(loaded.periods[period]["cumulative"][archived_name], daily[f"nav_{archived_name}"])
            for name, value in summary["periods"][period]["strategies"][archived_name].items():
                actual = metrics.loc[custom_name, name]
                assert (pd.isna(actual) if value is None else actual == value), (period, archived_name, name)

    assert not custom_path.exists()


def test_custom_threshold_equality_and_execution_at_window_boundary():
    dates = pd.bdate_range("2024-01-02", periods=7, name="date")
    bars = pd.DataFrame({
        "open": [np.nan, 12.0, 8.0, np.nan, 11.0, 8.0, 10.0],
        "close": [10.0, 12.0, 12.0, 12.0, 10.0, 12.0, 12.0],
        "low": [np.nan, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
        "high": [np.nan, 10.0, 12.0, 13.0, 13.5, 14.5, 17.5],
    }, index=dates)
    start, end = "2024-01-04", "2024-01-10"
    result = run_index_timing_backtest(
        start_date=start, end_date=end, bars=bars.iloc[::-1], ma_window=2, fast_ma=1,
        rsrs_window=2, zscore_window=3, slope_buy=1.0, slope_sell=0.5,
    )
    bundle = result.periods[f"custom({start}~{end})"]
    daily = bundle["daily"]
    np.testing.assert_array_equal(daily["indicator_MA"], [0.0, 0.0, -1.0, 1.0, 0.0])
    np.testing.assert_array_equal(daily["position_MA"], [1.0, 1.0, 1.0, 0.0, 1.0])
    np.testing.assert_array_equal(daily["nav_MA"], [1.5, 1.5, 1.25, 1.0, 1.2])
    np.testing.assert_allclose(daily["indicator_RSRS_slope"], [2.0, 1.0, 0.5, 1.0, 3.0])
    np.testing.assert_array_equal(daily["position_RSRS_slope"], [0.0, 1.0, 1.0, 1.0, 1.0])
    assert daily["indicator_RSRS_zscore"].iloc[:2].isna().all()
    assert daily["indicator_RSRS_zscore"].iloc[2] == pytest.approx(-np.sqrt(2))
    metrics = bundle["metrics"].set_index("策略").loc["MA"]
    assert (metrics["entries"], metrics["exits"], metrics["invested_fraction"]) == (2, 1, 0.8)


def test_fixed_signals_warm_up_without_using_missing_early_ohlc(research_bars):
    indicators, targets = fixed.build_signals(research_bars)
    first_full = research_bars["low"].first_valid_index()
    assert first_full is not None
    full_dates = research_bars.loc[first_full:].index
    assert indicators["RSRS_slope"].first_valid_index() == full_dates[17]
    assert indicators["RSRS_zscore"].first_valid_index() == full_dates[19]
    assert targets.loc[: first_full, ["RSRS_slope", "RSRS_zscore"]].eq(0.0).all().all()
    assert indicators["MA20"].first_valid_index() == research_bars.index[19]
    assert indicators["SMA10_20"].first_valid_index() == research_bars.index[19]
