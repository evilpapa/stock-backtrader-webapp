"""小盘股 Backtrader 策略测试。"""
import unittest
from unittest.mock import Mock, patch

import backtrader as bt
import pandas as pd

from examples import small_cap as small_cap_cli
from src.strategy import SmallCapPandasData, SmallCapStrategy
from src.utils import small_cap_backtest
from src.utils.datahub_universe import StockUniverseSnapshot


def make_feed(base: float, daily_return: float, amount: float = 10_000_000) -> SmallCapPandasData:
	"""生成不触发涨跌停过滤的合成日线。"""
	dates = pd.date_range("2024-01-01", periods=50, freq="D")
	closes = [base * (1 + daily_return) ** index for index in range(len(dates))]
	frame = pd.DataFrame(
		{
			"open": closes,
			"high": [price * 1.01 for price in closes],
			"low": [price * 0.99 for price in closes],
			"close": closes,
			"volume": [amount / price for price in closes],
			"amount": amount,
		},
		index=dates,
	)
	return SmallCapPandasData(dataname=frame)


class SmallCapStrategyTest(unittest.TestCase):
	def _snapshot(self) -> StockUniverseSnapshot:
		return StockUniverseSnapshot(
			pd.Timestamp("2024-02-19"),
			pd.DataFrame([
				{"code": "600001.SH", "name": "Small", "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 8.0},
				{"code": "600002.SH", "name": "Large", "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 15.0},
				{"code": "600003.SH", "name": "ST", "listing_date": "20200101", "is_st": True, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 5.0},
			]),
		)

	def _run(self, market_factors=None, **params):
		cerebro = bt.Cerebro()
		cerebro.adddata(make_feed(10, 0.002), name="600001.SH")
		cerebro.adddata(make_feed(10, 0.001), name="600002.SH")
		cerebro.adddata(make_feed(10, 0.003), name="600003.SH")
		cerebro.broker.setcash(100_000)
		cerebro.broker.setcommission(commission=0)
		strategy_params = {
			"universe_snapshot": self._snapshot(), "market_factors": market_factors,
			"stock_num": 1, "pool_num": 2, "rebalance_days": 1, "listing_days": 375,
			"min_cap": 5, "max_cap": 20, "vol_days": 5, "rev_days": 5, "amt_days": 5,
			"shape_days": 5, "atr_days": 5, "amount_z_days": 5, "market_guard": False,
			"avoid_months": (),
		}
		strategy_params.update(params)
		cerebro.addstrategy(SmallCapStrategy, **strategy_params)
		return cerebro.run()[0]

	def test_selects_lowest_scoring_eligible_stock(self):
		"""ST 股票应剔除，剩余股票按 qb 评分选择得分最低者。"""
		strategy = self._run()
		snapshot = strategy.rebalance_history[-1]
		self.assertEqual(snapshot["selected_names"], ["600001.SH"])
		self.assertNotIn("600003.SH", snapshot["scores"])
		self.assertEqual(snapshot["target_weights_by_name"]["600003.SH"], 0.0)

	def test_market_guard_reduces_exposure(self):
		"""NHNL、相对收益和涨停数同时恶化时应降低仓位。"""
		factors = pd.DataFrame({"nhnl": [-40], "limit_up_count": [10]}, index=[pd.Timestamp("2024-02-19")])
		strategy = self._run(
			market_factors=factors, market_guard=True, guard_nhnl=-30,
			guard_limit_up=29, guard_rel=1.0, guard_pos=0.3,
		)
		self.assertAlmostEqual(strategy.rebalance_history[-1]["exposure"], 0.3)

	def test_universe_snapshots_wait_until_backtest_start(self):
		"""指标预热阶段不应读取尚未生效的股票池快照。"""
		strategy = self._run(
			universe_snapshot=None,
			universe_snapshots={self._snapshot().as_of: self._snapshot()},
			backtest_start_date="2024-02-19",
		)
		self.assertTrue(strategy.rebalance_history)
		self.assertGreaterEqual(strategy.rebalance_history[0]["date"], pd.Timestamp("2024-02-19").date())

	def test_page_and_cli_close_universe_client_when_no_stock_is_eligible(self):
		snapshot = self._snapshot()
		client = Mock()
		client.snapshot.return_value = StockUniverseSnapshot(snapshot.as_of, snapshot.stocks.assign(is_st=True))
		with (
			patch.object(small_cap_backtest, "DatahubUniverseClient", return_value=client),
		):
			with self.assertRaisesRegex(RuntimeError, "当前快照没有满足 Small2 基础条件"):
				small_cap_backtest.run_small_cap_page_backtest(start_date="2024-02-19", end_date="2024-02-25")
			with self.assertRaisesRegex(RuntimeError, "当前快照没有满足 Small2 基础条件"):
				small_cap_cli.main(["--start-date", "2024-02-19", "--end-date", "2024-02-25", "--tushare-token", "mock"])
		client.daily_bars.assert_not_called()
		self.assertEqual(client.close.call_count, 2)

	def test_shared_inputs_filter_before_fetch_and_keep_market_indices_and_warmup(self):
		snapshot = self._snapshot()
		prices = {"600001.SH": make_feed(10, 0.002).p.dataname}
		client = Mock()
		client.snapshot.return_value = snapshot
		client.daily_bars.return_value = prices
		with patch.object(small_cap_backtest, "DatahubUniverseClient", return_value=client) as factory:
			filtered, bars = small_cap_backtest.load_small_cap_inputs(
				start_date="2024-02-19", end_date="2024-02-25", codes=None, min_cap=5, max_cap=20,
				token="mock", timeout=9,
			)
		factory.assert_called_once_with(token="mock", timeout=9)
		client.snapshot.assert_called_once_with("2024-02-19", "沪深A股", codes=None)
		client.daily_bars.assert_called_once_with(
			["000300.SH", "000852.SH", "600001.SH", "600002.SH"],
			pd.Timestamp("2024-02-19") - pd.Timedelta(days=200), "2024-02-25",
		)
		pd.testing.assert_frame_equal(filtered.stocks, snapshot.stocks.iloc[:2])
		self.assertIs(bars, prices)
		client.close.assert_called_once_with()

	def test_shared_inputs_close_after_snapshot_or_history_failure(self):
		for failed_query in ("snapshot", "daily_bars"):
			with self.subTest(failed_query=failed_query):
				client = Mock()
				client.snapshot.return_value = self._snapshot()
				getattr(client, failed_query).side_effect = OSError("simulated query failure")
				with patch.object(small_cap_backtest, "DatahubUniverseClient", return_value=client):
					with self.assertRaisesRegex(OSError, "simulated query failure"):
						small_cap_backtest.load_small_cap_inputs(
							start_date="2024-02-19", end_date="2024-02-25", codes=None, min_cap=5, max_cap=20,
						)
				client.close.assert_called_once_with()


if __name__ == "__main__":
	unittest.main()
