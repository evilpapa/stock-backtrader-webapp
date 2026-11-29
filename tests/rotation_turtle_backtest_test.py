import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from examples.turtle_trading import main as run_turtle_cli
from src.utils import turtle_backtest
from src.utils.rotation_backtest import ROTATION_SPECS, load_rotation_results, run_rotation_backtest
from src.utils.turtle_backtest import run_turtle_backtest


def make_price_frame(closes: list[float]) -> pd.DataFrame:
	"""根据收盘价序列构造服务层测试用的 OHLCV 表。"""
	dates = pd.date_range("2024-01-01", periods=len(closes), freq="D")
	close = np.array(closes, dtype=float)
	return pd.DataFrame(
		{
			"Open": close,
			"High": close + 1.0,
			"Low": close - 1.0,
			"Close": close,
			"Volume": 1000000,
		},
		index=dates,
	)


class RotationAndTurtleBacktestServiceTest(unittest.TestCase):
	"""轮动与海龟回测服务输出文件和结果表的测试。"""

	def test_leading_rotation_service_builds_optional_result_frames(self):
		"""验证龙头轮动服务会生成可选的选股频率和调仓明细。"""
		spec = ROTATION_SPECS["LeadingRotation"]
		spec = spec.__class__(**{**spec.__dict__, "output_dir": Path(tempfile.mkdtemp())})
		assets = [
			{"symbol": "AAA", "name": "龙头A"},
			{"symbol": "BBB", "name": "龙头B"},
		]
		price_data = {
			"AAA": make_price_frame([100.0 + index * 0.8 for index in range(80)]),
			"BBB": make_price_frame([100.0 - index * 0.2 for index in range(80)]),
			"IDX": make_price_frame([100.0 + index * 0.1 for index in range(80)]),
		}

		frames = run_rotation_backtest(
			spec=spec,
			assets=assets,
			benchmark_symbol="IDX",
			benchmark_name="基准ETF",
			start_date="2024-01-01",
			end_date="2024-03-20",
			initial_cash=100000.0,
			momentum_window=10,
			rebalance_days=5,
			top_l=1,
			price_data=price_data,
		)

		self.assertEqual(frames.metrics["策略"].tolist(), [spec.strategy_name, "基准ETF", spec.equal_weight_name])
		self.assertTrue(frames.metrics["score"].between(0, 100).all())
		saved = pd.read_csv(spec.output_dir / "performance_metrics.csv")
		self.assertEqual(saved["score"].tolist(), frames.metrics["score"].tolist())
		pd.DataFrame().to_csv(spec.output_dir / "daily_weights.csv", index=False)
		reloaded = load_rotation_results(spec)
		self.assertIsNotNone(reloaded)
		self.assertTrue(reloaded.weights.empty)
		self.assertEqual(reloaded.metrics["score"].tolist(), frames.metrics["score"].tolist())
		self.assertFalse(frames.weights.empty)
		self.assertIsNotNone(frames.selection_frequency)
		self.assertIsNotNone(frames.rebalance_details)
		self.assertTrue((spec.output_dir / "selection_frequency.csv").exists())
		self.assertTrue((spec.output_dir / "rebalance_details.csv").exists())

	def test_sector_rotation_service_excludes_benchmark_from_equal_weight(self):
		"""验证行业轮动等权组合会排除基准标的。"""
		spec = ROTATION_SPECS["SectorRotation"]
		spec = spec.__class__(**{**spec.__dict__, "output_dir": Path(tempfile.mkdtemp())})
		assets = [
			{"symbol": "IDX", "name": "科创50ETF"},
			{"symbol": "AAA", "name": "行业A"},
			{"symbol": "BBB", "name": "行业B"},
		]
		price_data = {
			"IDX": make_price_frame([100.0 + index * 0.1 for index in range(80)]),
			"AAA": make_price_frame([100.0 + index * 0.7 for index in range(80)]),
			"BBB": make_price_frame([100.0 - index * 0.1 for index in range(80)]),
		}

		frames = run_rotation_backtest(
			spec=spec,
			assets=assets,
			benchmark_symbol="IDX",
			benchmark_name="科创50ETF",
			start_date="2024-01-01",
			end_date="2024-03-20",
			initial_cash=100000.0,
			momentum_window=10,
			rebalance_days=5,
			top_l=1,
			price_data=price_data,
		)

		self.assertEqual(frames.returns.columns.tolist(), ["Date", spec.strategy_name, "科创50ETF", spec.equal_weight_name])
		self.assertIn("行业A", frames.weights.columns)
		self.assertTrue((spec.output_dir / "daily_weights.csv").exists())

	def test_turtle_service_builds_equity_and_trade_outputs(self):
		"""验证海龟服务会生成权益曲线、交易日志和绩效表。"""
		with tempfile.TemporaryDirectory() as tmp:
			output_dir = Path(tmp)
			price_data = {
				"AAA": make_price_frame(
					[100.0 + index * 1.5 for index in range(35)]
					+ [152.0 - index * 2.0 for index in range(35)]
				)
			}
			frames = run_turtle_backtest(
				symbol="AAA",
				start_date="2024-01-01",
				end_date="2024-03-10",
				entry_period=10,
				exit_period=5,
				atr_period=10,
				max_units=2,
				risk_pct=0.01,
				lot_size=1,
				initial_cash=100000.0,
				allow_short=True,
				output_dir=output_dir,
				price_data=price_data,
			)

			self.assertIn("value", frames.equity.columns)
			self.assertIn("drawdown", frames.equity.columns)
			self.assertEqual(frames.metrics["策略"].tolist(), ["海龟交易策略"])
			self.assertIn("累计收益率", frames.metrics.columns)
			self.assertIn("卡玛比率", frames.metrics.columns)
			self.assertTrue(frames.metrics["score"].between(0, 100).all())
			self.assertTrue((output_dir / "equity_curve.csv").exists())
			self.assertTrue((output_dir / "trade_log.csv").exists())
			self.assertTrue((output_dir / "performance_metrics.csv").exists())


def test_turtle_cli_and_service_publish_the_same_artifacts(tmp_path, monkeypatch):
	price_data = {"AAA": make_price_frame([100.0 + index * 1.5 for index in range(35)] + [150.0] * 5)}
	cli_dir = tmp_path / "cli"
	service_dir = tmp_path / "service"
	monkeypatch.setattr(turtle_backtest, "prepare_price_data", lambda *args: price_data)

	run_turtle_cli([
		"--symbol", "AAA", "--start-date", "2024-01-01", "--end-date", "2024-02-09",
		"--no-allow-short", "--output-dir", str(cli_dir),
	])
	run_turtle_backtest(
		symbol="AAA", start_date="2024-01-01", end_date="2024-02-09",
		entry_period=20, exit_period=10, atr_period=20, max_units=4,
		risk_pct=0.01, lot_size=1, initial_cash=100000.0, allow_short=False,
		output_dir=service_dir, price_data=price_data,
	)

	filenames = {
		"equity_curve.csv", "trade_log.csv", "performance_metrics.csv",
		"price_with_signals.png", "equity_curve.png", "position_state.png",
	}
	assert {path.name for path in cli_dir.iterdir()} == filenames
	assert {path.name for path in service_dir.iterdir()} == filenames
	for filename in filenames:
		assert (cli_dir / filename).read_bytes() == (service_dir / filename).read_bytes()


if __name__ == "__main__":
	unittest.main()
