import datetime
import subprocess
import sys
import unittest
from unittest.mock import patch

import pandas as pd

from src.backtest_ohlcv import to_backtrader_ohlcv
from src.charts.stock import draw_pro_kline
from src.strategy_evaluation import SCORE_COLUMNS
from src.utils import gen_stock_df, run_backtrader
from src.utils.datahub_client import to_chinese_ohlcv
from src.utils.processing import BACKTRADER_METRIC_COLUMNS, load_stock_ohlcv
from src.utils.schemas import BacktraderParams, MarketDataParams, StrategyBase


class ProcessingMetricsTest(unittest.TestCase):
    """回测处理层输出指标的单元测试。"""

    def setUp(self):
        self.request = MarketDataParams(
            symbol="000001.SZ", period="1w", start_date="20240101", end_date="20240131",
            tushare_token="fake", tushare_timeout=8.0, dividend_type="none",
        )
        self.bars = pd.DataFrame({
            "date": pd.to_datetime(["2024-01-05 15:00", "2024-01-12 15:00"]),
            "open": [10.0, 12.0], "high": [13.0, 12.0], "low": [9.0, 10.0],
            "close": [12.0, 11.0], "volume": [500.0, 400.0],
        })
        self.bars.attrs = {"source": "mock", "frequency": "1w", "adjust": "none", "data_version": "v1"}

    def test_stock_history_honors_the_request_and_closes_on_all_outcomes(self):
        outcomes = {"bars": self.bars, "empty": self.bars.iloc[:0], "failure": RuntimeError("simulated history failure")}
        for label, outcome in outcomes.items():
            with self.subTest(outcome=label), patch("src.utils.processing.DataHubClient") as factory:
                client = factory.return_value
                if isinstance(outcome, RuntimeError):
                    client.history_ohlcv.side_effect = outcome
                    with self.assertRaisesRegex(RuntimeError, "simulated history failure"):
                        gen_stock_df(self.request)
                else:
                    client.history_ohlcv.return_value = outcome
                    expected = pd.DataFrame() if outcome.empty else to_chinese_ohlcv(self.bars)
                    pd.testing.assert_frame_equal(gen_stock_df(self.request), expected)
                factory.assert_called_once_with(token="fake", timeout=8.0)
                client.history_ohlcv.assert_called_once_with(
                    symbol="000001.SZ", period="1w", start_date="20240101", end_date="20240131",
                    dividend_type="none",
                )
                client.close.assert_called_once_with()

    def test_stock_snapshot_retains_datahub_dates_and_provenance_until_feed_conversion(self):
        with patch("src.utils.processing.DataHubClient") as factory:
            factory.return_value.history_ohlcv.return_value = self.bars
            snapshot = load_stock_ohlcv(self.request)
        pd.testing.assert_frame_equal(snapshot, self.bars)
        self.assertEqual(snapshot.attrs, self.bars.attrs)
        feed = to_backtrader_ohlcv(snapshot)
        self.assertEqual(feed.attrs, self.bars.attrs)
        self.assertEqual(feed.index.tolist(), [pd.Timestamp("2024-01-05"), pd.Timestamp("2024-01-12")])

    def test_research_feed_retains_same_session_bars_in_source_order(self):
        same_session = self.bars.assign(date=pd.to_datetime(["2024-01-05 11:00", "2024-01-05 15:00"]))
        with self.assertRaisesRegex(ValueError, "one daily bar per symbol/session"):
            to_backtrader_ohlcv(same_session)
        feed = to_backtrader_ohlcv(same_session, require_unique_sessions=False)
        self.assertEqual(feed.index.tolist(), [pd.Timestamp("2024-01-05")] * 2)
        self.assertEqual(feed["volume"].tolist(), [500.0, 400.0])

    def test_stock_chart_preserves_the_input_frame(self):
        chart_input = to_chinese_ohlcv(self.bars)
        expected_input = chart_input.copy(deep=True)
        options = draw_pro_kline(chart_input).get_options()
        pd.testing.assert_frame_equal(chart_input, expected_input)
        self.assertEqual(options["xAxis"][0]["data"], ["2024-01-05", "2024-01-12"])
        self.assertEqual(options["series"][0]["data"], [[10.0, 12.0, 9.0, 13.0], [12.0, 11.0, 10.0, 12.0]])
        self.assertEqual(options["series"][5]["data"], [[0, 500.0, -1], [1, 400.0, 1]])

    def test_processing_imports_without_loading_streamlit(self):
        subprocess.run(
            [sys.executable, "-c", (
                "import sys; from src.utils import gen_stock_df, run_backtrader; "
                "assert 'streamlit' not in sys.modules"
            )],
            check=True,
        )

    def test_run_backtrader_includes_summary_metric_columns(self):
        """验证回测结果包含累计收益和卡玛比率等汇总列。"""
        dates = pd.date_range("2024-01-01", periods=45, freq="D")
        close = [100.0 + index * 0.4 for index in range(len(dates))]
        frame = pd.DataFrame(
            {
                "date": dates,
                "open": close,
                "high": [value + 1.0 for value in close],
                "low": [value - 1.0 for value in close],
                "close": close,
                "volume": 100000,
            }
        )

        for period, frequency, annual_periods in [("1d", "D", 252), ("1w", "W-FRI", 52), ("1mon", "ME", 12)]:
            with self.subTest(period=period):
                period_dates = pd.date_range(dates[0], periods=len(dates), freq=frequency)
                result = run_backtrader(
                    frame.assign(date=period_dates),
                    StrategyBase(name="Ma", params={"maperiod": range(5, 7)}),
                    BacktraderParams(
                        start_date=datetime.date(2024, 1, 1),
                        end_date=period_dates[-1].date(),
                        start_cash=100000.0,
                        commission_fee=0.0,
                        stake=10,
                    ),
                    period=period,
                )

                self.assertEqual(result.columns.tolist(), ["maperiod", *BACKTRADER_METRIC_COLUMNS, *SCORE_COLUMNS])
                self.assertEqual(result["maperiod"].tolist(), [5, 6])
                self.assertTrue(result["score"].between(0, 100).all())
                expected_annual = ((1 + result["total_return"]) ** (annual_periods / len(dates)) - 1) * 100
                pd.testing.assert_series_equal(result["return"], expected_annual, check_names=False)
                expected_note = "样本不足一年" if len(dates) < annual_periods else ""
                self.assertTrue(result["score_note"].eq(expected_note).all())


if __name__ == "__main__":
    unittest.main()
