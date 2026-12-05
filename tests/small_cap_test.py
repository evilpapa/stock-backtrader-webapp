"""Small3 (V03) 小市值核心规则、Backtrader 策略与全市场面板防前视测试（仅使用合成/模拟数据）。"""

import unittest
from unittest.mock import Mock, patch

import backtrader as bt
import numpy as np
import pandas as pd

from examples import small_cap as small_cap_cli
from src.strategy import Small3Params, SmallCapPandasData, SmallCapStrategy
from src.strategy.small_cap import (
	Small3RiskInputs,
	Small3State,
	check_stock_take_profit,
	compute_rsrs_slope,
	evaluate_regular_risk,
	is_limit_down_price,
	is_limit_move_price,
	is_limit_up_price,
	score_small3_pool,
)
from src.execution_targets import validate_targets
from src.utils import small_cap_backtest
from src.utils.datahub_universe import StockUniverseSnapshot
from src.utils.small_cap_panel import (
	Small3CostConfig,
	Small3MarketData,
	compute_micro_timing_table,
	precompute_small3_selection,
	run_small3_panel_backtest,
)


def make_feed(
	base: float,
	daily_return: float,
	amount: float = 10_000_000,
	periods: int = 60,
	start: str = "2024-01-01",
	high_mult: float = 1.01,
	low_mult: float = 0.99,
) -> SmallCapPandasData:
	"""生成不触发涨跌停过滤的合成日线。"""
	dates = pd.bdate_range(start, periods=periods)
	closes = [base * (1 + daily_return) ** index for index in range(len(dates))]
	frame = pd.DataFrame(
		{
			"open": closes,
			"high": [price * high_mult for price in closes],
			"low": [price * low_mult for price in closes],
			"close": closes,
			"volume": [amount / price for price in closes],
			"amount": amount,
		},
		index=dates,
	)
	return SmallCapPandasData(dataname=frame)


def make_synthetic_market_data(periods: int = 90) -> Small3MarketData:
	"""构造包含主板与非主板、指数及日经 ETF 的合成全市场面板。"""
	dates = pd.bdate_range("2024-01-02", periods=periods)
	rng = np.random.default_rng(42)
	codes = [f"600{i:03d}.SH" for i in range(1, 13)] + ["300001.SZ", "688001.SH", "830001.BJ"]
	n_dates, n_cols = len(dates), len(codes)

	rets = rng.normal(0.0005, 0.015, size=(n_dates, n_cols))
	rets[0, :] = 0.0
	prices = 10.0 * np.cumprod(1.0 + rets, axis=0)
	pre_close = np.vstack([prices[0:1], prices[:-1]])
	high = prices * 1.015
	low = prices * 0.985
	pct_chg = (prices / pre_close - 1.0) * 100.0
	pct_chg[0, :] = 0.0
	vol = np.full((n_dates, n_cols), 500_000.0)
	amount = prices * vol / 1000.0
	# 总市值 10 ~ 60 亿元不等
	base_mv = np.linspace(10.0, 60.0, n_cols)
	total_mv_yi = np.tile(base_mv, (n_dates, 1)) * (prices / 10.0)
	is_st = np.zeros((n_dates, n_cols), dtype=bool)
	is_st[:, 0] = True  # 600001.SH 设为 ST

	def _df(arr: np.ndarray) -> pd.DataFrame:
		return pd.DataFrame(arr, index=dates, columns=codes)

	list_dates = pd.Series(pd.Timestamp("2020-01-01"), index=codes)
	list_dates["600002.SH"] = pd.Timestamp("2024-01-01")  # 上市不足 375 天

	zz1000 = pd.Series(5000.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.01, size=n_dates)), index=dates)
	hs300 = pd.Series(3500.0 * np.cumprod(1.0 + rng.normal(0.0002, 0.008, size=n_dates)), index=dates)
	zz2000 = pd.Series(2500.0 * np.cumprod(1.0 + rng.normal(0.0004, 0.012, size=n_dates)), index=dates)
	nikkei = pd.Series(1.2 * np.cumprod(1.0 + rng.normal(0.0002, 0.008, size=n_dates)), index=dates)
	main_net = rng.normal(50.0, 200.0, size=(n_dates, n_cols))
	return Small3MarketData(
		close=_df(prices),
		high=_df(high),
		low=_df(low),
		pre_close=_df(pre_close),
		pct_chg=_df(pct_chg),
		vol=_df(vol),
		amount=_df(amount),
		total_mv_yi=_df(total_mv_yi),
		is_st=_df(is_st),
		list_dates=list_dates,
		zz1000=zz1000,
		hs300=hs300,
		nikkei=nikkei,
		open_price=_df(prices),
		main_net=_df(main_net),
		zz2000=zz2000,
		data_sources={"source": "synthetic"},
	)


class Small3CoreRulesTest(unittest.TestCase):
	"""验证 V03_README.md 规定的全部纯领域规则。"""

	def test_snapshot_prefers_total_market_cap_and_filters_main_board_and_price(self):
		snapshot = StockUniverseSnapshot(
			pd.Timestamp("2024-06-03"),
			pd.DataFrame(
				[
					{"code": "600001.SH", "name": "OKSmall", "close": 5.0, "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 50.0, "total_market_cap": 12.0},
					{"code": "000002.SZ", "name": "OKMid", "close": 3.0, "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 8.0, "total_market_cap": 20.0},
					{"code": "600003.SH", "name": "Penny", "close": 0.99, "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 6.0, "total_market_cap": 6.0},
					{"code": "300001.SZ", "name": "ChiNext", "close": 8.0, "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 6.0, "total_market_cap": 6.0},
					{"code": "688001.SH", "name": "STAR", "close": 8.0, "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 6.0, "total_market_cap": 6.0},
					{"code": "830001.BJ", "name": "BSE", "close": 8.0, "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 6.0, "total_market_cap": 6.0},
					{"code": "600004.SH", "name": "TooBig", "close": 8.0, "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 15.0, "total_market_cap": 120.0},
				]
			),
		)
		eligible = snapshot.eligible_codes(375, 5.0, 100.0, main_board_only=True, min_price=1.0)
		# 按总市值升序排序：600001.SH(12亿) < 000002.SZ(20亿)，即使流通市值相反
		self.assertEqual(eligible, ["600001.SH", "000002.SZ"])

	def test_four_factor_scoring_and_rsrs_direction(self):
		params = Small3Params(stock_num=2)
		candidates = pd.DataFrame(
			[
				{"code": "600001.SH", "cap": 10.0, "mom": -0.05, "vol": 0.01, "rsrs": 1.2},  # 小市值+低涨幅+低波+强趋势
				{"code": "600002.SH", "cap": 12.0, "mom": 0.15, "vol": 0.05, "rsrs": 0.6},   # 涨多+高波+弱趋势
				{"code": "600003.SH", "cap": 50.0, "mom": 0.00, "vol": 0.02, "rsrs": 1.0},   # 大市值
			]
		)
		ranked = score_small3_pool(candidates, params)
		self.assertEqual(ranked.index.tolist()[0], "600001.SH")
		self.assertEqual(len(ranked), 2)
		# RSRS 线性斜率验证：high = 1.2 * low + 0.1 -> slope == 1.2
		low = np.linspace(10.0, 15.0, 18)
		high = 1.2 * low + 0.1
		self.assertAlmostEqual(compute_rsrs_slope(low, high), 1.2, places=10)

	def test_limit_price_rules_across_boards(self):
		self.assertTrue(is_limit_up_price("600001.SH", 10.00, 11.00))
		self.assertTrue(is_limit_down_price("600001.SH", 10.00, 9.00))
		self.assertFalse(is_limit_move_price("600001.SH", 10.00, 10.99))
		self.assertTrue(is_limit_up_price("600001.SH", 10.00, 10.50, is_st=True))
		self.assertFalse(is_limit_up_price("300001.SZ", 10.00, 11.00, trade_date=pd.Timestamp("2024-01-02")))
		self.assertTrue(is_limit_up_price("300001.SZ", 10.00, 12.00, trade_date=pd.Timestamp("2024-01-02")))
		self.assertTrue(is_limit_up_price("300001.SZ", 10.00, 11.00, trade_date=pd.Timestamp("2020-08-20")))
		self.assertTrue(is_limit_up_price("830001.BJ", 10.00, 13.00))

	def test_five_regular_risk_guards_take_minimum(self):
		params = Small3Params()
		# 默认正常 -> 1.0
		pos, guards = evaluate_regular_risk(Small3RiskInputs(month=3), params)
		self.assertAlmostEqual(pos, 1.0)
		self.assertTrue(all(v == 1.0 for v in guards.values()))

		# 1. 市场风控三条同时满足 -> 0.70；缺一条仍为 1.0
		pos_hit, _ = evaluate_regular_risk(
			Small3RiskInputs(month=3, nhnl_ma=-30.0, zz1000_rel_hs300=-0.0105, limit_up_count=33), params
		)
		self.assertAlmostEqual(pos_hit, 0.70)
		pos_miss, _ = evaluate_regular_risk(
			Small3RiskInputs(month=3, nhnl_ma=-30.0, zz1000_rel_hs300=-0.0105, limit_up_count=34), params
		)
		self.assertAlmostEqual(pos_miss, 1.0)

		# 2. 成交额强弱风控 -> 0.0
		pos_turn, _ = evaluate_regular_risk(
			Small3RiskInputs(month=3, turnover_top_ret=-0.097, turnover_bottom_ret=-0.005), params
		)
		self.assertAlmostEqual(pos_turn, 0.0)

		# 3. 小盘回撤风控 -> 0.0
		pos_dd, _ = evaluate_regular_risk(
			Small3RiskInputs(month=3, account_drawdown=-0.10, pool_ret=-0.06), params
		)
		self.assertAlmostEqual(pos_dd, 0.0)

		# 4. 日经闸门 -> 0.0
		pos_nk, _ = evaluate_regular_risk(Small3RiskInputs(month=3, nikkei_ret_ma=-0.06), params)
		self.assertAlmostEqual(pos_nk, 0.0)

		# 5. 月份回避 (1月、4月) -> 0.0
		for avoid_m in (1, 4):
			pos_m, _ = evaluate_regular_risk(Small3RiskInputs(month=avoid_m), params)
			self.assertAlmostEqual(pos_m, 0.0)

	def test_staggered_tranches_ramp_up_and_instant_cut(self):
		params = Small3Params(tranche_count=5, stock_num=2, max_daily_add=0.20)
		state = Small3State(params)
		# 从 0 起步，每天最多加 20 个百分点，5 天到满仓 1.0
		expected_exposures = [0.2, 0.4, 0.6, 0.8, 1.0]
		for day_i, exp in enumerate(expected_exposures):
			decision = state.step_exposure(Small3RiskInputs(month=3))
			self.assertAlmostEqual(decision.target_exposure, exp)
			weights = state.update_tranches(["600001.SH", f"60001{day_i}.SH"], decision.target_exposure)
			self.assertAlmostEqual(sum(weights.values()), exp)
		# 满 5 份后：600001.SH 在全部 5 份出现 -> 权重 5/(5*2) = 0.50；其余每只出现 1 份 -> 0.10
		self.assertAlmostEqual(weights["600001.SH"], 0.50)
		self.assertAlmostEqual(weights["600010.SH"], 0.10)

		# 向下减仓不限速：市场风控触发直接从 1.0 降到 0.70
		cut = state.step_exposure(
			Small3RiskInputs(month=3, nhnl_ma=-40.0, zz1000_rel_hs300=-0.02, limit_up_count=20)
		)
		self.assertAlmostEqual(cut.target_exposure, 0.70)

	def test_panic_layer_trigger_handback_and_19_day_cap(self):
		params = Small3Params(panic_enabled=True, panic_pos=1.0, panic_max_days=19)
		state = Small3State(params)

		# 前提检查：常规风控 > 0 时，即使中证 1000 深跌大阳也不接管
		no_takeover = state.step_exposure(Small3RiskInputs(month=3, zz1000_dd250=-0.25, zz1000_ret1=0.05))
		self.assertFalse(no_takeover.panic_active)
		self.assertAlmostEqual(no_takeover.target_exposure, 0.20)

		# 常规风控压到 0（日经闸门）+ 恐慌条件成立 -> 当天直接满仓 1.0（绕过 +20% 爬坡）
		trig = state.step_exposure(
			Small3RiskInputs(month=3, nikkei_ret_ma=-0.08, zz1000_dd250=-0.25, zz1000_ret1=0.04)
		)
		self.assertTrue(trig.panic_active)
		self.assertEqual(trig.mode, "panic_trigger")
		self.assertEqual(trig.panic_days_held, 1)
		self.assertAlmostEqual(trig.target_exposure, 1.0)

		# 常规风控恢复 > 0 -> 立刻交回控制权，恐慌态清零
		handback = state.step_exposure(
			Small3RiskInputs(month=3, nhnl_ma=-40.0, zz1000_rel_hs300=-0.02, limit_up_count=20)
		)
		self.assertFalse(handback.panic_active)
		self.assertEqual(handback.mode, "panic_handback")
		self.assertAlmostEqual(handback.target_exposure, 0.70)

		# 19 天上限验证：常规风控持续为 0，最多维持 19 个交易日，第 20 天自动放弃
		state2 = Small3State(params)
		zero_with_panic = Small3RiskInputs(month=3, nikkei_ret_ma=-0.08, zz1000_dd250=-0.25, zz1000_ret1=0.04)
		zero_only = Small3RiskInputs(month=3, nikkei_ret_ma=-0.08)
		d1 = state2.step_exposure(zero_with_panic)
		self.assertEqual(d1.panic_days_held, 1)
		for expected_day in range(2, 20):
			d = state2.step_exposure(zero_only)
			self.assertTrue(d.panic_active)
			self.assertEqual(d.panic_days_held, expected_day)
			self.assertAlmostEqual(d.target_exposure, 1.0)
		expired = state2.step_exposure(zero_only)
		self.assertFalse(expired.panic_active)
		self.assertEqual(expired.mode, "panic_expired")
		self.assertAlmostEqual(expired.target_exposure, 0.0)

	def test_per_stock_take_profit_rule(self):
		params = Small3Params()
		# 当日涨 7.5%，最高价比现价高 2.5% -> 触发
		self.assertTrue(check_stock_take_profit(0.075, 11.02, 10.75, month=3, params=params))
		# 涨幅不足 7% -> 不触发
		self.assertFalse(check_stock_take_profit(0.065, 11.00, 10.65, month=3, params=params))
		# 上影不足 2% -> 不触发
		self.assertFalse(check_stock_take_profit(0.08, 10.90, 10.80, month=3, params=params))
		# 1 月、4 月不做止盈
		self.assertFalse(check_stock_take_profit(0.09, 11.50, 10.90, month=1, params=params))
		self.assertFalse(check_stock_take_profit(0.09, 11.50, 10.90, month=4, params=params))


class SmallCapStrategyTest(unittest.TestCase):
	def _snapshot(self) -> StockUniverseSnapshot:
		return StockUniverseSnapshot(
			pd.Timestamp("2024-02-19"),
			pd.DataFrame([
				{"code": "600001.SH", "name": "Small", "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 8.0, "total_market_cap": 8.0},
				{"code": "600002.SH", "name": "Large", "listing_date": "20200101", "is_st": False, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 15.0, "total_market_cap": 15.0},
				{"code": "600003.SH", "name": "ST", "listing_date": "20200101", "is_st": True, "is_suspended": False, "is_delisted": False, "float_shares": 1, "float_market_cap": 5.0, "total_market_cap": 5.0},
			]),
		)

	def _run(self, market_factors=None, extra_feeds=None, **params):
		cerebro = bt.Cerebro()
		cerebro.adddata(make_feed(10, 0.002), name="600001.SH")
		cerebro.adddata(make_feed(10, 0.001), name="600002.SH")
		cerebro.adddata(make_feed(10, 0.003), name="600003.SH")
		for name, feed in (extra_feeds or {}).items():
			cerebro.adddata(feed, name=name)
		cerebro.broker.setcash(100_000)
		cerebro.broker.setcommission(commission=0)
		strategy_params = {
			"universe_snapshot": self._snapshot(),
			"market_factors": market_factors,
			"tranche_count": 5,
			"stock_num": 1,
			"pool_num": 2,
			"rebalance_days": 1,
			"listing_days": 375,
			"min_cap": 5,
			"max_cap": 20,
			"mom_days": 5,
			"vol_days": 5,
			"rsrs_days": 5,
			"market_guard": False,
			"turnover_guard": False,
			"drawdown_guard": False,
			"nikkei_guard": False,
			"avoid_months": (),
			"max_daily_add": 0.20,
		}
		strategy_params.update(params)
		cerebro.addstrategy(SmallCapStrategy, **strategy_params)
		return cerebro.run()[0]

	def test_selects_highest_small3_scoring_eligible_stock(self):
		"""ST 股票应剔除，剩余主板股票按 Small3 四因子得分降序选择最优者。"""
		strategy = self._run()
		record = strategy.rebalance_history[-1]
		self.assertEqual(record["selected_names"], ["600001.SH"])
		self.assertNotIn("600003.SH", record["scores"])
		self.assertEqual(record["target_weights_by_name"]["600003.SH"], 0.0)
		self.assertAlmostEqual(record["exposure"], 1.0)

	def test_market_guard_uses_prev_day_nhnl_ma8_and_cuts_to_70_pct(self):
		"""T-1 日 NHNL 8日均值、相对收益和涨停数同时恶化时应直接降至 70% 仓位。"""
		dates = pd.bdate_range("2024-01-01", periods=60)
		factors = pd.DataFrame({"nhnl": -40.0, "limit_up_count": 20}, index=dates)
		extra = {
			"000852.SH": make_feed(5000.0, -0.002, periods=60),
			"000300.SH": make_feed(3500.0, 0.002, periods=60),
		}
		strategy = self._run(
			market_factors=factors,
			extra_feeds=extra,
			market_guard=True,
			guard_nhnl=-30.0,
			guard_nhnl_ma_days=8,
			guard_rel=-0.0105,
			guard_rel_days=10,
			guard_limit_up=33,
			guard_pos=0.70,
			max_daily_add=0.0,
		)
		self.assertAlmostEqual(strategy.rebalance_history[-1]["exposure"], 0.70)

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
		with patch.object(small_cap_backtest, "DatahubUniverseClient", return_value=client):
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
				start_date="2024-02-19",
				end_date="2024-02-25",
				codes=None,
				min_cap=5,
				max_cap=20,
				token="mock",
				timeout=9,
			)
		factory.assert_called_once_with(token="mock", timeout=9)
		client.snapshot.assert_called_once_with("2024-02-19", "沪深A股", codes=None)
		client.daily_bars.assert_called_once_with(
			["000300.SH", "000852.SH", "600001.SH", "600002.SH"],
			pd.Timestamp("2024-02-19") - pd.Timedelta(days=200),
			"2024-02-25",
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
							start_date="2024-02-19",
							end_date="2024-02-25",
							codes=None,
							min_cap=5,
							max_cap=20,
						)
				client.close.assert_called_once_with()


class Small3PanelAntiLookaheadTest(unittest.TestCase):
	"""验证全市场面板回测的因果时序（未来扰动不变性）与基本过滤约束。"""

	def test_panel_backtest_is_invariant_to_future_perturbation(self):
		base_data = make_synthetic_market_data(periods=90)
		cutoff = base_data.close.index[65]
		params = Small3Params(
			tranche_count=5,
			stock_num=3,
			pool_num=8,
			turnover_top_n=3,
			avoid_months=(),
			panic_dd_days=20,
		)
		costs = Small3CostConfig(slippage_rate=0.001, stamp_duty_rate=0.0005)

		res_orig = run_small3_panel_backtest(
			base_data,
			start_date=base_data.close.index[35],
			end_date=base_data.close.index[-1],
			params=params,
			cost_config=costs,
		)

		# 剧烈扰动 cutoff 之后的全部未来价格、总市值、ST 和指数
		after = base_data.close.index > cutoff
		pert_close = base_data.close.copy()
		pert_close.loc[after] *= 3.5
		pert_high = base_data.high.copy()
		pert_high.loc[after] *= 4.0
		pert_low = base_data.low.copy()
		pert_low.loc[after] *= 2.0
		pert_pct = base_data.pct_chg.copy()
		pert_pct.loc[after] = -9.0
		pert_mv = base_data.total_mv_yi.copy()
		pert_mv.loc[after] *= 0.2
		pert_zz = base_data.zz1000.copy()
		pert_zz.loc[after] *= 0.4
		pert_data = Small3MarketData(
			close=pert_close,
			high=pert_high,
			low=pert_low,
			pre_close=base_data.pre_close.copy(),
			pct_chg=pert_pct,
			vol=base_data.vol.copy(),
			amount=base_data.amount.copy(),
			total_mv_yi=pert_mv,
			is_st=base_data.is_st.copy(),
			list_dates=base_data.list_dates.copy(),
			zz1000=pert_zz,
			hs300=base_data.hs300.copy(),
			nikkei=base_data.nikkei.copy(),
			data_sources={"source": "perturbed"},
		)
		res_pert = run_small3_panel_backtest(
			pert_data,
			start_date=pert_data.close.index[35],
			end_date=pert_data.close.index[-1],
			params=params,
			cost_config=costs,
		)

		# 截至 cutoff 日（含）的全部净值、收益、仓位与选股必须完全一致
		pd.testing.assert_series_equal(res_orig.nav.loc[:cutoff], res_pert.nav.loc[:cutoff])
		pd.testing.assert_series_equal(res_orig.daily_returns.loc[:cutoff], res_pert.daily_returns.loc[:cutoff])
		orig_hist = [r for r in res_orig.rebalance_history if pd.Timestamp(r["date"]) <= cutoff]
		pert_hist = [r for r in res_pert.rebalance_history if pd.Timestamp(r["date"]) <= cutoff]
		self.assertEqual(orig_hist, pert_hist)

		# 且 ST (600001.SH)、次新 (600002.SH)、创业板/科创板/北交所永远不会入选
		forbidden = {"600001.SH", "600002.SH", "300001.SZ", "688001.SH", "830001.BJ"}
		for rec in res_orig.rebalance_history:
			self.assertFalse(forbidden.intersection(rec["selected_names"]))

	def test_v04_micro_timing_panel_is_invariant_to_future_perturbation(self):
		"""V04 微盘择时（含资金流、中证2000与状态机）在未来扰动下截断日前完全不变。"""
		base_data = make_synthetic_market_data(periods=90)
		cutoff = base_data.close.index[65]
		params = Small3Params(
			tranche_count=5,
			stock_num=3,
			pool_num=8,
			turnover_top_n=3,
			avoid_months=(),
			panic_dd_days=20,
			micro_timing_enabled=True,
			micro_timing_off_pos=0.50,
			micro_bottom_panic_mode="union",
			micro_bottom_bypass_ramp=True,
		)
		costs = Small3CostConfig(slippage_rate=0.001, stamp_duty_rate=0.0005)
		micro_orig = compute_micro_timing_table(base_data, size=6, min_listed_days=5, use_bottom=True, use_top=False)
		res_orig = run_small3_panel_backtest(
			base_data,
			start_date=base_data.close.index[35],
			end_date=base_data.close.index[-1],
			params=params,
			cost_config=costs,
			precomputed_micro_timing=micro_orig,
		)

		after = base_data.close.index > cutoff
		pert_close = base_data.close.copy()
		pert_close.loc[after] *= 2.5
		pert_open = base_data.open_price.copy()
		pert_open.loc[after] *= 2.5
		pert_high = base_data.high.copy()
		pert_high.loc[after] *= 3.0
		pert_low = base_data.low.copy()
		pert_low.loc[after] *= 1.8
		pert_pct = base_data.pct_chg.copy()
		pert_pct.loc[after] = -8.5
		pert_mv = base_data.total_mv_yi.copy()
		pert_mv.loc[after] *= 0.3
		pert_flow = base_data.main_net.copy()
		pert_flow.loc[after] = -9999.0
		pert_zz2000 = base_data.zz2000.copy()
		pert_zz2000.loc[after] *= 0.5

		pert_data = Small3MarketData(
			close=pert_close,
			high=pert_high,
			low=pert_low,
			pre_close=base_data.pre_close.copy(),
			pct_chg=pert_pct,
			vol=base_data.vol.copy(),
			amount=base_data.amount.copy(),
			total_mv_yi=pert_mv,
			is_st=base_data.is_st.copy(),
			list_dates=base_data.list_dates.copy(),
			zz1000=base_data.zz1000.copy(),
			hs300=base_data.hs300.copy(),
			nikkei=base_data.nikkei.copy(),
			open_price=pert_open,
			main_net=pert_flow,
			zz2000=pert_zz2000,
			data_sources={"source": "perturbed_v04"},
		)
		micro_pert = compute_micro_timing_table(pert_data, size=6, min_listed_days=5, use_bottom=True, use_top=False)
		res_pert = run_small3_panel_backtest(
			pert_data,
			start_date=pert_data.close.index[35],
			end_date=pert_data.close.index[-1],
			params=params,
			cost_config=costs,
			precomputed_micro_timing=micro_pert,
		)

		pd.testing.assert_frame_equal(micro_orig.loc[:cutoff], micro_pert.loc[:cutoff])
		pd.testing.assert_series_equal(res_orig.nav.loc[:cutoff], res_pert.nav.loc[:cutoff])
		pd.testing.assert_series_equal(res_orig.daily_returns.loc[:cutoff], res_pert.daily_returns.loc[:cutoff])


class Small4MicroTimingRulesTest(unittest.TestCase):
	"""验证 V04 微盘择时门控、底部接管单次幂等与免爬坡规则。"""

	def test_micro_timing_hard_and_soft_gates(self):
		hard_params = Small3Params(micro_timing_enabled=True, micro_timing_off_pos=0.0)
		pos_hard, guards_hard = evaluate_regular_risk(Small3RiskInputs(month=3, micro_timing_pos=0.0), hard_params)
		self.assertAlmostEqual(pos_hard, 0.0)
		self.assertAlmostEqual(guards_hard["micro_timing"], 0.0)

		soft_params = Small3Params(micro_timing_enabled=True, micro_timing_off_pos=0.50)
		pos_soft, guards_soft = evaluate_regular_risk(Small3RiskInputs(month=3, micro_timing_pos=0.0), soft_params)
		self.assertAlmostEqual(pos_soft, 0.50)
		self.assertAlmostEqual(guards_soft["micro_timing"], 0.50)

		pos_on, _ = evaluate_regular_risk(Small3RiskInputs(month=3, micro_timing_pos=1.0), soft_params)
		self.assertAlmostEqual(pos_on, 1.0)

	def test_micro_bottom_replace_panic_respects_single_episode_and_avoid_month(self):
		params = Small3Params(
			panic_enabled=True,
			panic_pos=1.0,
			panic_max_days=3,
			micro_bottom_panic_mode="replace",
			micro_bottom_bypass_ramp=True,
		)
		state = Small3State(params)

		# 替换模式下，原 V03 中证1000 恐慌信号不再触发接管
		d_v03 = state.step_exposure(
			Small3RiskInputs(month=3, nikkei_ret_ma=-0.08, zz1000_dd250=-0.25, zz1000_ret1=0.05, micro_bottom_episode=0)
		)
		self.assertFalse(d_v03.panic_active)
		self.assertAlmostEqual(d_v03.target_exposure, 0.0)

		# 1月回避期即使出现微盘底部也不越权接管
		d_jan = state.step_exposure(
			Small3RiskInputs(month=1, nikkei_ret_ma=-0.08, micro_bottom_active=True, micro_bottom_episode=1)
		)
		self.assertFalse(d_jan.panic_active)
		self.assertAlmostEqual(d_jan.target_exposure, 0.0)

		# 非回避月常规风控为 0 时，微盘底部 episode=1 接管满仓，满 3 日后到期且同一 episode 不重复触发
		inp = Small3RiskInputs(month=3, nikkei_ret_ma=-0.08, micro_bottom_active=True, micro_bottom_episode=1)
		d1 = state.step_exposure(inp)
		self.assertEqual(d1.mode, "micro_bottom_trigger")
		self.assertAlmostEqual(d1.target_exposure, 1.0)
		d2 = state.step_exposure(inp)
		d3 = state.step_exposure(inp)
		self.assertEqual((d2.panic_days_held, d3.panic_days_held), (2, 3))
		d4 = state.step_exposure(inp)
		self.assertEqual(d4.mode, "panic_expired")
		self.assertAlmostEqual(d4.target_exposure, 0.0)
		d5 = state.step_exposure(inp)
		self.assertFalse(d5.panic_active)
		self.assertAlmostEqual(d5.target_exposure, 0.0)

	def test_micro_bottom_bypass_ramp_jumps_to_full_exposure(self):
		params = Small3Params(max_daily_add=0.20, micro_bottom_bypass_ramp=True)
		state = Small3State(params)
		d = state.step_exposure(Small3RiskInputs(month=3, micro_bottom_active=True, micro_bottom_episode=2))
		self.assertEqual(d.mode, "micro_bottom_boost")
		self.assertAlmostEqual(d.target_exposure, 1.0)

	def test_backtrader_strategy_reads_micro_timing_from_market_factors(self):
		dates = pd.bdate_range("2024-01-01", periods=60)
		factors = pd.DataFrame(
			{
				"nhnl": 0.0,
				"limit_up_count": 50.0,
				"micro_timing_pos": 0.0,
				"micro_bottom_active": 0,
				"micro_bottom_episode": 0,
				"micro_top_active": 0,
			},
			index=dates,
		)
		helper = SmallCapStrategyTest()
		strategy = helper._run(
			market_factors=factors,
			micro_timing_enabled=True,
			micro_timing_off_pos=0.50,
			max_daily_add=0.0,
		)
		self.assertAlmostEqual(strategy.rebalance_history[-1]["exposure"], 0.50)

	def test_precomputed_selection_matches_direct_panel_backtest_and_exports_valid_targets(self):
		import tempfile
		from pathlib import Path

		data = make_synthetic_market_data(periods=80)
		params = Small3Params(tranche_count=5, stock_num=3, pool_num=8, turnover_top_n=3, avoid_months=(), panic_dd_days=20)
		start = data.close.index[35]
		end = data.close.index[-1]

		direct = run_small3_panel_backtest(data, start_date=start, end_date=end, params=params)
		sel = precompute_small3_selection(data, params, start_date=start, end_date=end)
		cached = run_small3_panel_backtest(
			data, start_date=start, end_date=end, params=params, precomputed_selection=sel
		)
		pd.testing.assert_series_equal(direct.nav, cached.nav)
		pd.testing.assert_series_equal(direct.daily_returns, cached.daily_returns)

		with tempfile.TemporaryDirectory() as tmp:
			out_csv = Path(tmp) / "targets.csv"
			exported = small_cap_backtest.export_small_cap_panel_targets(cached, out_csv, strategy_id="small_cap")
			validated = validate_targets(pd.read_csv(out_csv, dtype={"symbol": str}))
			self.assertEqual(len(exported), len(validated))
			self.assertTrue((validated["signal_date"] < validated["trade_date"]).all())
			self.assertEqual(set(validated["strategy_id"]), {"small_cap"})

	def test_blend_sleeve_returns_independent_and_quarterly_rebalance(self):
		dates = pd.bdate_range("2024-01-02", periods=90)
		ra = pd.Series(0.005, index=dates)
		rb = pd.Series(-0.001, index=dates)
		ret_indep, nav_indep, log_indep = small_cap_backtest.blend_sleeve_returns(
			ra, rb, weight_a=0.5, rebalance_freq=None
		)
		# 独立子账本期末净值必须等于各自复利净值均值
		expected_end = 0.5 * float((1.0 + ra).prod()) + 0.5 * float((1.0 + rb).prod())
		self.assertAlmostEqual(float(nav_indep.iloc[-1]), expected_end, places=10)
		self.assertGreater(float(log_indep["weight_a"].iloc[-1]), 0.55)
		self.assertEqual(int((log_indep["rebalance_transfer_pct"] > 0).sum()), 0)

		ret_qe, nav_qe, log_qe = small_cap_backtest.blend_sleeve_returns(
			ra, rb, weight_a=0.5, rebalance_freq="QE", rebalance_cost_rate=0.001
		)
		# 跨越 2024Q1 -> 2024Q2 末触发一次季末再平衡
		self.assertGreaterEqual(int((log_qe["rebalance_transfer_pct"] > 0).sum()), 1)
		self.assertAlmostEqual(float((1.0 + ret_qe).prod()), float(nav_qe.iloc[-1]), places=10)


if __name__ == "__main__":
	unittest.main()
