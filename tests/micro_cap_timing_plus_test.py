"""微盘择时增强策略状态机与回测的模拟数据测试（不访问网络）。"""

import sys
import unittest

import numpy as np
import pandas as pd

from examples import micro_cap_timing_plus as micro_cap_cli
from src.strategy.micro_cap_timing_plus import (
    MicroCapTimingParams,
    backtest,
    build_position_states,
    build_positions,
    performance,
)
from src.utils import research_strategy_backtest


def _signals(n: int, **flags: dict[int, bool]) -> pd.DataFrame:
    dates = pd.bdate_range("2020-01-01", periods=n)
    frame = pd.DataFrame({"close": 2.0, "ma": 1.0, "bottom": False, "crisis": False, "top": False}, index=dates)
    for column, days in flags.items():
        frame.iloc[list(days), frame.columns.get_loc(column)] = True
    return frame


class MicroCapTimingPlusTest(unittest.TestCase):
    def test_top_locks_flat_then_returns_to_trend(self) -> None:
        position = build_positions(_signals(20, top={3}), MicroCapTimingParams(top_lock_days=5))
        self.assertEqual(position.iloc[:3].tolist(), [1, 1, 1])
        self.assertEqual(position.iloc[3:8].tolist(), [0] * 5)
        self.assertEqual(position.iloc[8:].tolist(), [1] * 12)

    def test_bottom_overrides_trend_and_ignores_top_during_hold(self) -> None:
        signals = _signals(12, bottom={2}, top={4})
        signals["close"] = 0.5  # 趋势空仓
        position = build_positions(signals, MicroCapTimingParams(bottom_hold_days=5))
        self.assertEqual(position.tolist(), [0, 0] + [1] * 5 + [0] * 5)

    def test_backtest_executes_next_open_and_charges_cost(self) -> None:
        dates = pd.bdate_range("2020-01-01", periods=4)
        index = pd.DataFrame({"open": [100, 110, 121, 121], "close": [100, 110, 121, 121]}, index=dates, dtype=float)
        position = pd.Series([1.0, 1.0, 0.0, 0.0], index=dates)
        ret = backtest(index, position, cost=0.001)
        # 第 2 日开盘买入（成本 0.1%），第 2 日内无涨跌；第 3 日隔夜 +10%
        self.assertAlmostEqual(ret.iloc[0], -0.001)
        self.assertAlmostEqual(ret.iloc[1], 0.10)
        self.assertAlmostEqual(ret.iloc[2], -0.001, places=6)

    def test_performance_max_drawdown(self) -> None:
        metrics = performance(pd.Series([0.1, -0.5, 0.1]))
        self.assertAlmostEqual(metrics["最大回撤"], 0.5)

    def test_trend_exit_buffer_and_confirm_days_hysteresis(self) -> None:
        dates = pd.bdate_range("2020-01-01", periods=8)
        # ma 恒为 100；第 1 日上穿入场，第 2 日跌至 99.5 (未超 1% 缓冲)，第 3 日跌至 98.5 (跌破 1% 缓冲)
        frame = pd.DataFrame(
            {
                "close": [99.0, 101.0, 99.5, 98.5, 99.8, 100.5, 99.5, 99.2],
                "ma": [100.0] * 8,
                "bottom": [False] * 8,
                "crisis": [False] * 8,
                "top": [False] * 8,
            },
            index=dates,
        )
        pos_buf = build_positions(
            frame, MicroCapTimingParams(trend_exit_buffer=0.01, trend_exit_confirm_days=1),
            use_bottom=False, use_top=False,
        )
        # 第 2 日 99.5 保持持有；第 3 日 98.5 < 99.0 退出；第 5 日 100.5 > 100 重进；第 6/7 日 99.5/99.2 >= 99.0 维持
        self.assertEqual(pos_buf.tolist(), [0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0])

        pos_2d = build_positions(
            frame, MicroCapTimingParams(trend_exit_buffer=0.0, trend_exit_confirm_days=2),
            use_bottom=False, use_top=False,
        )
        # 第 2 日首次 <= 100 仍持有；第 3 日连续第 2 天 <= 100 退出；第 5 日重进；第 6 日首次 <= 100 持有；第 7 日连续第 2 天退出
        self.assertEqual(pos_2d.tolist(), [0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 0.0])

        states = build_position_states(frame, MicroCapTimingParams(), use_bottom=False, use_top=False)
        self.assertEqual(states["position"].tolist(), [0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0])


def test_micro_cap_cli_and_service_preserve_csv_encoding_and_content(tmp_path, monkeypatch):
    dates = pd.bdate_range("2020-01-01", periods=45, name="trade_date")
    close = pd.Series(np.linspace(100.0, 110.0, len(dates)), index=dates)
    index = pd.DataFrame({"open": close, "high": close + 1.0, "low": close - 1.0, "close": close})
    factors = pd.DataFrame({"flow_breadth": 0.5, "main_net_ratio": 0.1, "diffusion": 0.6}, index=dates)
    gap = pd.Series(0.0, index=dates)
    cli_dir = tmp_path / "cli"
    service_dir = tmp_path / "service"
    start_date, end_date = "2020-01-01", "2020-03-03"
    monkeypatch.setattr(
        research_strategy_backtest, "build_timing_dataset",
        lambda **kwargs: (index, factors, gap, pd.DataFrame()),
    )
    monkeypatch.setattr(sys, "argv", [
        "micro_cap_timing_plus", "--start", start_date, "--end", end_date, "--output-dir", str(cli_dir),
    ])

    micro_cap_cli.main()
    frames = research_strategy_backtest.run_micro_cap_timing_backtest(
        start_date=start_date, end_date=end_date, output_dir=service_dir,
    )

    filenames = {"micro_cap_index.csv", "signals.csv", "performance_metrics.csv", "cumulative_returns.csv"}
    assert {path.name for path in cli_dir.iterdir()} == filenames
    assert {path.name for path in service_dir.iterdir()} == filenames
    for filename in filenames:
        cli_bytes = (cli_dir / filename).read_bytes()
        assert not cli_bytes.startswith(b"\xef\xbb\xbf")
        assert (service_dir / filename).read_bytes() == b"\xef\xbb\xbf" + cli_bytes
    assert len(frames.metrics) == 5
    assert frames.signals["Date"].tolist() == dates.strftime("%Y-%m-%d").tolist()


if __name__ == "__main__":
    unittest.main()
