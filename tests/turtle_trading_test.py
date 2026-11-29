import unittest

import backtrader as bt
import pandas as pd

from src.strategy import TurtleTradingStrategy
from examples.turtle_trading import TurtleBacktestConfig, parse_args, run_backtest


def make_feed(closes: list[float], signal_bar: int | None = None, signal_side: str | None = None) -> bt.feeds.PandasData:
	"""构造可触发突破信号的 Backtrader 海龟测试数据源。"""
	dates = pd.date_range("2024-01-01", periods=len(closes), freq="D")
	rows = []
	prev_close = closes[0]
	for idx, close in enumerate(closes):
		open_price = prev_close
		high_price = close + 0.5
		low_price = close - 0.5

		if signal_bar is not None and idx == signal_bar:
			if signal_side == "both":
				high_price = close + 6.0
				low_price = close - 6.0
			elif signal_side == "up":
				high_price = close + 3.0
			elif signal_side == "down":
				low_price = close - 3.0

		rows.append(
			{
				"open": open_price,
				"high": high_price,
				"low": low_price,
				"close": close,
				"volume": 100000,
			}
		)
		prev_close = close

	df = pd.DataFrame(rows, index=dates)
	return bt.feeds.PandasData(dataname=df)


def make_title_case_ohlcv(closes: list[float], signal_bar: int | None = None) -> pd.DataFrame:
	"""构造示例回测入口使用的首字母大写 OHLCV 数据表。"""
	dates = pd.date_range("2024-01-01", periods=len(closes), freq="D")
	rows = []
	prev_close = closes[0]
	for idx, close in enumerate(closes):
		high_price = close + 25.0
		low_price = close - 25.0
		if signal_bar is not None and idx == signal_bar:
			high_price = close + 100.0
		rows.append(
			{
				"Open": prev_close,
				"High": high_price,
				"Low": low_price,
				"Close": close,
				"Volume": 100000,
			}
		)
		prev_close = close
	return pd.DataFrame(rows, index=dates)


class TurtleTradingStrategyTest(unittest.TestCase):
	"""海龟交易策略和示例入口的单元测试。"""

	def _run(self, feed: bt.feeds.PandasData, **params):
		"""用给定数据源和参数运行一次海龟策略回测。"""
		cerebro = bt.Cerebro()
		cerebro.adddata(feed)
		cerebro.broker.setcash(100000.0)
		cerebro.broker.setcommission(commission=0.0)
		cerebro.addstrategy(TurtleTradingStrategy, **params)
		results = cerebro.run()
		return results[0], cerebro.broker.getvalue()

	def test_long_breakout_and_pyramiding(self):
		"""验证向上突破后会开多并按规则加仓。"""
		closes = [100.0] * 20 + [103.0, 104.0, 105.0, 106.0, 107.0, 108.0]
		strategy, final_value = self._run(
			make_feed(closes, signal_bar=20, signal_side="up"),
			entry_period=20,
			exit_period=10,
			atr_period=5,
			max_units=3,
			risk_pct=0.0015,
			lot_size=1,
			allow_short=False,
		)

		self.assertGreater(strategy.unit_count, 0)
		self.assertEqual(strategy.unit_count, 3)
		self.assertGreater(len(strategy.trade_log), 0)
		self.assertGreater(final_value, 100000.0)

	def test_short_breakout(self):
		"""验证允许做空时向下突破会产生空头交易。"""
		closes = [100.0] * 20 + [97.0, 96.0, 95.0, 94.0, 93.0]
		strategy, final_value = self._run(
			make_feed(closes, signal_bar=20, signal_side="down"),
			entry_period=20,
			exit_period=10,
			atr_period=5,
			max_units=2,
			risk_pct=0.2,
			lot_size=1,
			allow_short=True,
		)

		self.assertGreater(len(strategy.trade_log), 0)
		self.assertLess(strategy.trade_log[0]["size"], 0)
		self.assertGreater(final_value, 100000.0)

	def test_stop_exit_resets_position_state(self):
		"""验证止损离场后仓位状态会被清空。"""
		closes = [100.0] * 20 + [103.0, 104.0, 98.0, 97.0, 97.0]
		strategy, _ = self._run(
			make_feed(closes, signal_bar=20, signal_side="up"),
			entry_period=20,
			exit_period=10,
			atr_period=5,
			max_units=2,
			risk_pct=0.2,
			lot_size=1,
			stop_atr=1.0,
			allow_short=False,
		)

		self.assertEqual(strategy.position.size, 0)
		self.assertEqual(strategy.unit_count, 0)
		self.assertIsNone(strategy.stop_price)

	def test_channel_exit_resets_position_state(self):
		"""验证通道离场后仓位和加仓计数会复位。"""
		closes = [100.0] * 20 + [103.0, 104.0, 105.0, 103.0, 102.0, 101.0, 101.0]
		strategy, _ = self._run(
			make_feed(closes, signal_bar=20, signal_side="up"),
			entry_period=20,
			exit_period=3,
			atr_period=5,
			max_units=1,
			risk_pct=0.2,
			lot_size=1,
			stop_atr=10.0,
			allow_short=False,
		)

		self.assertEqual(strategy.position.size, 0)
		self.assertEqual(strategy.unit_count, 0)

	def test_ambiguous_breakout_bar_is_skipped(self):
		"""验证同一根 K 线同时突破上下轨时会跳过交易。"""
		closes = [100.0] * 20 + [100.0, 100.0, 100.0]
		strategy, final_value = self._run(
			make_feed(closes, signal_bar=20, signal_side="both"),
			entry_period=20,
			exit_period=10,
			atr_period=5,
			max_units=1,
			risk_pct=0.2,
			lot_size=1,
		)

		self.assertEqual(len(strategy.trade_log), 0)
		self.assertEqual(strategy.position.size, 0)
		self.assertEqual(final_value, 100000.0)

	def test_example_cli_defaults_to_tradeable_lot_size(self):
		"""验证示例 CLI 默认使用可成交的最小交易单位。"""
		config = parse_args([])
		self.assertEqual(config.lot_size, 1)

		config = parse_args(["--lot-size", "100", "--symbol", "000001"])
		self.assertEqual(config.lot_size, 100)
		self.assertEqual(config.symbol, "000001")

	def test_example_backtest_with_default_lot_size_trades_high_price_symbol(self):
		"""验证默认手数也能让高价标的示例产生交易。"""
		closes = [1800.0] * 20 + [1875.0, 1885.0, 1895.0, 1905.0]
		config = TurtleBacktestConfig(
			symbol="TEST",
			entry_period=20,
			exit_period=10,
			atr_period=5,
			max_units=1,
			risk_pct=0.01,
			lot_size=1,
			initial_cash=100000.0,
			allow_short=False,
		)

		strategy = run_backtest(make_title_case_ohlcv(closes, signal_bar=20), config)

		self.assertGreater(len(strategy.trade_log), 0)
		self.assertNotEqual(strategy.position.size, 0)

	def test_parameter_injection(self):
		"""验证海龟策略参数能正确注入实例。"""
		strategy, _ = self._run(
			make_feed([100.0] * 30),
			entry_period=25,
			exit_period=15,
			atr_period=10,
			max_units=2,
			lot_size=1,
		)

		self.assertEqual(strategy.p.entry_period, 25)
		self.assertEqual(strategy.p.exit_period, 15)
		self.assertEqual(strategy.p.atr_period, 10)
		self.assertEqual(strategy.p.max_units, 2)
		self.assertEqual(strategy.entry_high.p.period, 25)
		self.assertEqual(strategy.exit_low.p.period, 15)
		self.assertEqual(strategy.atr.p.period, 10)


if __name__ == "__main__":
	unittest.main()
