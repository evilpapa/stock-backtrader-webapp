"""历史 IC 方向只可使用持有期已结束的观测。"""
import json
import sys
import unittest

import pandas as pd

from examples.intraday_all_factor_backtest import main as run_intraday_cli
from src.datahub.duckdb_frames import file_sha256, read_frame, write_frame
from src.utils import intraday_all_factor_backtest, research_strategy_backtest
from src.utils.intraday_all_factor_backtest import training_directions, weekly_execution_dates

class DirectionTimingTest(unittest.TestCase):
    def test_excludes_future_exit_and_requires_full_window(self):
        history=pd.DataFrame({'exit_date':pd.to_datetime(['2022-01-03','2022-01-10','2022-01-17']), 'rank_ic':[0.2,0.1,-0.9]})
        byfactor={'factor':history}
        self.assertEqual(training_directions(byfactor,pd.Timestamp('2022-01-09'),window=2),{})
        self.assertEqual(training_directions(byfactor,pd.Timestamp('2022-01-10'),window=2),{'factor':1})
        self.assertEqual(training_directions(byfactor,pd.Timestamp('2022-01-17'),window=2),{'factor':-1})

    def test_weekly_schedule_excludes_partial_week_and_handles_closed_friday(self):
        days = pd.DatetimeIndex(['2026-11-19', '2026-11-23', '2026-11-24', '2026-11-27', '2026-11-30'])
        end = pd.Timestamp('2026-11-23')
        self.assertEqual(weekly_execution_dates(days, end, pd.Timestamp('2026-11-24')),
                         {pd.Timestamp('2026-11-19'): end})


def test_weekly_research_cli_and_page_use_the_same_artifact_pipeline(tmp_path, monkeypatch):
    dates = pd.bdate_range("2021-01-04", periods=6)
    symbols = [f"{600000 + index}.SH" for index in range(20)]
    snapshots = tmp_path / "csi500" / "snapshots.duckdb"
    calendar = tmp_path / "calendar.duckdb"
    coverage = tmp_path / "coverage.duckdb"
    history = tmp_path / "history.csv"
    reference_dir = tmp_path / "quotes"
    write_frame(snapshots, pd.DataFrame({"con_code": symbols}))
    write_frame(calendar, pd.DataFrame({"date": dates}))
    coverage_rows = pd.MultiIndex.from_product([symbols, dates[:-1]], names=["symbol", "date"]).to_frame(index=False)
    write_frame(coverage, coverage_rows.assign(eligible=True))
    write_frame(reference_dir / "reference/stock_basic.duckdb", pd.DataFrame({
        "ts_code": symbols, "name": symbols,
    }))
    write_frame(reference_dir / "reference/index_000905.SH.duckdb", pd.DataFrame({
        "trade_date": dates.strftime("%Y%m%d"), "open": 200.0,
    }))
    for day in dates:
        write_frame(reference_dir / "raw/daily" / f"{day:%Y%m%d}.duckdb", pd.DataFrame({
            "ts_code": symbols, "trade_date": day.strftime("%Y%m%d"),
            "open": 10.0, "close": 10.0, "pre_close": 10.0, "vol": 1000,
        }))

    auction_fields = intraday_all_factor_backtest.FACTOR_COLUMNS
    minute_fields = [f"minute_{index}" for index in range(46 - len(auction_fields))]
    exit_dates = pd.date_range(end="2021-01-01", periods=52, freq="W-FRI")
    history_rows = pd.MultiIndex.from_product(
        [minute_fields + auction_fields, exit_dates], names=["factor", "exit_date"],
    ).to_frame(index=False)
    history_rows.assign(
        signal_date=history_rows["exit_date"] - pd.Timedelta(days=3), rank_ic=0.1,
    ).to_csv(history, index=False)

    def fake_factors(path, day, selected_symbols, snapshot_path, *, auction=False):
        columns = auction_fields if auction else minute_fields
        values = {field: range(len(selected_symbols)) for field in columns}
        return pd.DataFrame({"symbol": selected_symbols, "date": day, **values}), {}

    def reject_remote_calendar():
        raise AssertionError("expected the local exchange calendar")

    monkeypatch.setattr(intraday_all_factor_backtest, "load_factors", fake_factors)
    monkeypatch.setattr(intraday_all_factor_backtest, "create_service", reject_remote_calendar)
    cli_dir = tmp_path / "cli"
    page_dir = tmp_path / "page"
    paths = {
        "factor_dir": tmp_path / "minute", "auction_dir": tmp_path / "auction",
        "coverage": coverage, "history": history, "snapshots": snapshots, "reference_dir": reference_dir,
    }
    argv = [flag for key, value in paths.items() for flag in (f"--{key.replace('_', '-')}", str(value))]
    run_intraday_cli(argv + [
        "--output-dir", str(cli_dir), "--calendar", str(calendar), "--valuation-end", "2021-01-11",
    ])

    argv_before = sys.argv
    frames = research_strategy_backtest.run_intraday_all_factor_backtest(output_dir=page_dir, **paths)
    assert sys.argv is argv_before
    assert not frames.nav_detail.empty
    page_metrics = json.loads((page_dir / "metrics.json").read_text())
    assert page_metrics["code_sha256"] == file_sha256(intraday_all_factor_backtest.__file__)
    assert page_metrics["rebalance_count"] == 1
    assert page_metrics["latest_trade_date"] == "2021-01-11"
    assert len(page_metrics["daily_source_versions"]) == len(dates)
    assert {path.name for path in page_dir.iterdir()} == {path.name for path in cli_dir.iterdir()}
    for path in page_dir.glob("*.csv"):
        assert path.read_bytes() == (cli_dir / path.name).read_bytes()
    pd.testing.assert_frame_equal(read_frame(page_dir / "scores.duckdb"), read_frame(cli_dir / "scores.duckdb"))
    assert page_metrics == json.loads((cli_dir / "metrics.json").read_text())


if __name__=='__main__':unittest.main()
