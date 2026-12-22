"""周期无关全天候多资产配置策略测试（100% 离线模拟数据，不触网、不碰真实账户）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import backtrader as bt
import numpy as np
import pandas as pd

from src.risk import RiskConfig
from src.strategy.cycle_agnostic_core import (
	DEFAULT_BUCKET_BOUNDS,
	DEFAULT_RISK_BUDGETS,
	DEFAULT_STATIC_BUCKET_WEIGHTS,
	compute_cycle_agnostic_allocation,
	compute_risk_contributions,
	estimate_covariance,
	evaluate_drift_trigger,
	plan_open_rebalance_orders,
	solve_constrained_risk_budget,
	solve_hrp_weights,
)
from src.utils.cycle_agnostic_backtest import (
	DEFAULT_CYCLE_AGNOSTIC_ASSETS,
	EQUAL_BUCKET_NAME,
	QB_REPLICA_NAME,
	RESULT_FILENAMES,
	STRATEGY_NAME,
	compute_continuous_segment_metrics,
	export_cycle_agnostic_targets,
	load_cycle_agnostic_results,
	make_synthetic_cycle_data,
	run_cycle_agnostic_ablation,
	run_cycle_agnostic_backtest,
)
from src.execution_targets import validate_targets
from src.trading.strategies import run_backtrader_signals

try:
	from src.strategy import CycleAgnosticStrategy
except ImportError:  # pragma: no cover - 兼容策略尚未在包入口导出时的直接模块导入
	from src.strategy.cycle_agnostic import CycleAgnosticStrategy


BUCKET_NAMES = ("rates", "dividend_equity", "growth_equity", "gold", "commodities")
ASSET_NAMES = [asset["name"] for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS]
ASSET_BUCKETS = {asset["name"]: asset["bucket"] for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS}


def _flat_ohlcv(days: int, price: float = 10.0, start: str = "2024-01-02") -> pd.DataFrame:
	"""构造价格恒定的合法日线行情。"""
	index = pd.bdate_range(start=start, periods=days)
	values = np.full(days, price, dtype=float)
	return pd.DataFrame(
		{
			"Open": values,
			"High": values * 1.001,
			"Low": values * 0.999,
			"Close": values,
			"Volume": np.full(days, 1_000_000.0),
		},
		index=index,
	)


class SyntheticCycleDataTest(unittest.TestCase):
	"""离线合成多周期行情的数据质量测试。"""

	def test_assets_cover_six_buckets_and_eight_symbols(self):
		self.assertEqual(len(DEFAULT_CYCLE_AGNOSTIC_ASSETS), 8)
		self.assertEqual({asset["symbol"] for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS}, set(
			["511010.SH", "511880.SH", "512890.SH", "513500.SH", "518880.SH", "159981.SZ", "159985.SZ", "159980.SZ"]
		))
		self.assertEqual(len({asset["bucket"] for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS}), 6)
		self.assertEqual(sum(1 for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS if asset["bucket"] == "commodities"), 3)

	def test_synthetic_data_is_deterministic_and_ohlc_valid(self):
		data = make_synthetic_cycle_data(days=1520, seed=42)
		self.assertEqual(list(data), [asset["symbol"] for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS])
		for symbol, frame in data.items():
			self.assertEqual(len(frame), 1520, symbol)
			self.assertEqual(list(frame.columns), ["Open", "High", "Low", "Close", "Volume"])
			self.assertTrue(frame.index.is_monotonic_increasing and frame.index.is_unique, symbol)
			prices = frame[["Open", "High", "Low", "Close"]]
			self.assertTrue((prices > 0).all().all(), symbol)
			self.assertTrue(np.isfinite(prices.to_numpy(dtype=float)).all(), symbol)
			lower = frame[["Open", "Close"]].min(axis=1)
			upper = frame[["Open", "Close"]].max(axis=1)
			self.assertTrue((frame["Low"] <= lower + 1e-12).all(), symbol)
			self.assertTrue((frame["High"] >= upper - 1e-12).all(), symbol)
			self.assertTrue((frame["Volume"] > 0).all(), symbol)

		same = make_synthetic_cycle_data(days=1520, seed=42)
		for symbol in data:
			pd.testing.assert_frame_equal(data[symbol], same[symbol])
		other = make_synthetic_cycle_data(days=200, seed=7)
		self.assertFalse(np.allclose(
			data["518880.SH"]["Close"].iloc[:200].to_numpy(),
			other["518880.SH"]["Close"].to_numpy(),
		))

	def test_synthetic_volatility_matches_asset_classes(self):
		data = make_synthetic_cycle_data(days=1520, seed=42)
		vols = {
			symbol: float(frame["Close"].pct_change().dropna().std(ddof=1) * np.sqrt(252.0))
			for symbol, frame in data.items()
		}
		self.assertTrue(0.012 <= vols["511010.SH"] <= 0.018, vols["511010.SH"])
		self.assertTrue(vols["511880.SH"] <= 0.008, vols["511880.SH"])
		self.assertTrue(0.13 <= vols["512890.SH"] <= 0.17, vols["512890.SH"])
		self.assertTrue(0.16 <= vols["513500.SH"] <= 0.20, vols["513500.SH"])
		self.assertTrue(0.15 <= vols["518880.SH"] <= 0.19, vols["518880.SH"])
		for symbol in ("159981.SZ", "159985.SZ", "159980.SZ"):
			self.assertTrue(0.19 <= vols[symbol] <= 0.28, (symbol, vols[symbol]))

	def test_synthetic_data_contains_five_macro_regimes(self):
		data = make_synthetic_cycle_data(days=1520, seed=42)
		bounds = [0, 300, 610, 910, 1230, 1520]

		def segment_return(symbol: str, segment: int) -> float:
			close = data[symbol]["Close"].to_numpy()
			start = bounds[segment]
			end = bounds[segment + 1] - 1
			base = close[start - 1] if start > 0 else close[0]
			return float(close[end] / base - 1.0)

		# 1) 增长扩张：权益与商品抬升，长债平稳
		self.assertGreater(segment_return("512890.SH", 0), 0.03)
		self.assertGreater(segment_return("513500.SH", 0), 0.05)
		# 2) 滞胀/商品飙升：商品大幅上涨，标普承压
		for symbol in ("159981.SZ", "159985.SZ", "159980.SZ"):
			self.assertGreater(segment_return(symbol, 1), 0.10, symbol)
		self.assertLess(segment_return("513500.SH", 1), 0.0)
		# 3) 高通胀加息股债双杀：长债与权益同跌
		self.assertLess(segment_return("511010.SH", 2), -0.02)
		self.assertLess(segment_return("513500.SH", 2), -0.08)
		self.assertLess(segment_return("512890.SH", 2), -0.05)
		# 4) 衰退：长债与黄金走强
		self.assertGreater(segment_return("511010.SH", 3), 0.04)
		self.assertGreater(segment_return("518880.SH", 3), 0.08)
		# 5) 黄金单腿急跌回调
		self.assertLess(segment_return("518880.SH", 4), -0.10)
		# 每段各标的都有真实日间波动
		for segment in range(5):
			start = bounds[segment]
			end = bounds[segment + 1]
			for symbol, frame in data.items():
				window = frame["Close"].iloc[start:end].pct_change().dropna()
				self.assertGreater(float(window.std(ddof=1)), 0.0, (symbol, segment))


class CoreMathTest(unittest.TestCase):
	"""核心数学工具单测：协方差、约束 ERC、HRP、波动率目标、漂移带、整手下单。"""

	@classmethod
	def setUpClass(cls):
		rng = np.random.default_rng(7)
		factors = rng.standard_normal((180, 3))
		loadings = rng.normal(0.3, 0.2, size=(6, 3))
		noise = rng.normal(0.0, 0.004, size=(180, 6))
		values = factors @ loadings.T * 0.003 + noise
		cls.returns = pd.DataFrame(
			values,
			index=pd.bdate_range("2022-01-03", periods=180),
			columns=[f"A{index}" for index in range(6)],
		)
		cls.lower = np.array([0.10, 0.05, 0.05, 0.05, 0.05])
		cls.upper = np.array([0.40, 0.30, 0.30, 0.30, 0.25])
		cls.budgets = np.array([0.20, 0.20, 0.20, 0.20, 0.20])

	def test_covariance_estimators_are_symmetric_positive_semidefinite(self):
		columns = list(self.returns.columns)
		for method in ("sample", "ewma", "ledoit_wolf_cc"):
			cov, diagnostics = estimate_covariance(self.returns, method=method)
			self.assertIsInstance(cov, pd.DataFrame, method)
			self.assertIsInstance(diagnostics, dict, method)
			matrix = cov.reindex(index=columns, columns=columns).to_numpy(dtype=float)
			self.assertEqual(matrix.shape, (6, 6), method)
			self.assertTrue(np.isfinite(matrix).all(), method)
			np.testing.assert_allclose(matrix, matrix.T, atol=1e-12, err_msg=method)
			eigenvalues = np.linalg.eigvalsh((matrix + matrix.T) / 2.0)
			self.assertGreaterEqual(float(eigenvalues.min()), -1e-10, method)
		sample_cov, _ = estimate_covariance(self.returns, method="sample")
		sample_matrix = sample_cov.reindex(index=columns, columns=columns).to_numpy(dtype=float)
		expected = np.cov(self.returns.to_numpy(dtype=float), rowvar=False, ddof=1)
		scale = float(np.sum(sample_matrix) / np.sum(expected))
		self.assertTrue(np.isclose(scale, 1.0, atol=1e-6) or np.isclose(scale * 252.0, 1.0, atol=1e-6))

	def test_constrained_erc_converges_and_enforces_bounds(self):
		cov_equal = np.diag(np.full(5, 0.15**2))
		weights, converged = solve_constrained_risk_budget(
			cov_equal, self.budgets, self.lower, self.upper, total_weight=1.0
		)
		weights = np.asarray(weights, dtype=float)
		self.assertTrue(converged)
		self.assertEqual(weights.shape, (5,))
		self.assertAlmostEqual(float(weights.sum()), 1.0, places=7)
		np.testing.assert_allclose(weights, 0.20, atol=5e-3)
		contributions = compute_risk_contributions(weights, cov_equal)
		self.assertAlmostEqual(float(np.sum(contributions)), 1.0, places=6)
		np.testing.assert_allclose(contributions, self.budgets, atol=5e-3)

		# 极低波动债券会想吞掉全部风险预算，必须被 40% 债券上限死死压住。
		vols = np.array([0.010, 0.20, 0.20, 0.20, 0.25])
		corr = np.full((5, 5), 0.15)
		np.fill_diagonal(corr, 1.0)
		cov = corr * np.outer(vols, vols)
		capped, _ = solve_constrained_risk_budget(
			cov, self.budgets, self.lower, self.upper, total_weight=1.0
		)
		capped = np.asarray(capped, dtype=float)
		self.assertLessEqual(float(capped[0]), 0.40 + 1e-8)
		self.assertGreaterEqual(float(capped[0]), 0.10 - 1e-8)
		self.assertAlmostEqual(float(capped.sum()), 1.0, places=6)
		self.assertTrue(np.all(capped >= self.lower - 1e-8))
		self.assertTrue(np.all(capped <= self.upper + 1e-8))

	def test_hrp_weights_sum_to_one_and_respect_bounds(self):
		vols = np.array([0.015, 0.15, 0.18, 0.17, 0.24])
		corr = np.full((5, 5), 0.2)
		np.fill_diagonal(corr, 1.0)
		cov = corr * np.outer(vols, vols)

		raw = np.asarray(solve_hrp_weights(cov), dtype=float)
		self.assertEqual(raw.shape, (5,))
		self.assertAlmostEqual(float(raw.sum()), 1.0, places=8)
		self.assertTrue(np.all(raw >= -1e-12))

		bounded = np.asarray(solve_hrp_weights(cov, self.lower, self.upper, total_weight=1.0), dtype=float)
		self.assertEqual(bounded.shape, (5,))
		self.assertAlmostEqual(float(bounded.sum()), 1.0, places=8)
		self.assertTrue(np.all(bounded >= self.lower - 1e-8))
		self.assertTrue(np.all(bounded <= self.upper + 1e-8))

	def test_volatility_target_scales_risk_down_and_moves_to_cash(self):
		raw_data = make_synthetic_cycle_data(days=260, seed=42)
		price_history = pd.DataFrame(
			{asset["name"]: raw_data[asset["symbol"]]["Close"] for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS}
		)
		common = dict(
			asset_buckets=ASSET_BUCKETS,
			allocator="risk_budget",
			cov_method="ledoit_wolf_cc",
			lookback_days=126,
			static_bucket_weights=dict(DEFAULT_STATIC_BUCKET_WEIGHTS),
			risk_budgets=dict(DEFAULT_RISK_BUDGETS),
			bucket_bounds=dict(DEFAULT_BUCKET_BOUNDS),
		)
		no_target = compute_cycle_agnostic_allocation(price_history, target_vol=None, **common)
		low_target = compute_cycle_agnostic_allocation(price_history, target_vol=0.02, **common)

		self.assertAlmostEqual(float(no_target.vol_scale), 1.0, places=8)
		self.assertLess(float(low_target.vol_scale), 1.0)
		self.assertGreater(float(low_target.vol_scale), 0.0)
		for result in (no_target, low_target):
			self.assertLessEqual(sum(result.asset_weights.values()), 1.0 + 1e-9)
			self.assertEqual(set(result.asset_weights), set(ASSET_BUCKETS))
			self.assertGreaterEqual(result.asset_weights.get("银华日利", 0.0), 0.10 - 1e-6)

		def risky_weight(result) -> float:
			return sum(
				weight for name, weight in result.asset_weights.items() if ASSET_BUCKETS.get(name) != "cash"
			)

		self.assertLess(risky_weight(low_target), risky_weight(no_target) - 1e-6)
		self.assertGreater(
			low_target.asset_weights.get("银华日利", 0.0), no_target.asset_weights.get("银华日利", 0.0) - 1e-12
		)

	def test_drift_trigger_relative_band_boundaries_and_tolerance_neighborhood(self):
		buckets = {"A": "commodities", "B": "commodities", "C": "commodities"}
		target = {"A": 0.10, "B": 0.10, "C": 0.10}
		tol = 1e-12

		clean = evaluate_drift_trigger(dict(target), target, buckets, band=0.40, trigger_scope="asset")
		self.assertFalse(clean.triggered)
		self.assertAlmostEqual(float(clean.max_abs_rel_diff), 0.0, places=12)

		# 带上限恰好 + 极小的 1e-12 邻域内不触发
		inside = {**target, "A": 0.10 * 1.40 + tol * 0.1}
		self.assertFalse(
			evaluate_drift_trigger(inside, target, buckets, band=0.40, trigger_scope="asset").triggered
		)
		# 越过 tol 邻域后触发 upper
		outside = {**target, "A": 0.10 * 1.40 + tol * 10.0}
		asset_result = evaluate_drift_trigger(outside, target, buckets, band=0.40, trigger_scope="asset")
		self.assertTrue(asset_result.triggered)
		self.assertEqual(asset_result.breached_items[0]["name"], "A")
		self.assertEqual(asset_result.breached_items[0]["direction"], "upper")
		# 同一场景在桶级下（商品桶合计仅 +13.3%）不触发
		self.assertFalse(
			evaluate_drift_trigger(outside, target, buckets, band=0.40, trigger_scope="bucket").triggered
		)

		# 明显跌破下带触发 lower
		lower_breach = {**target, "A": 0.04}
		lower_result = evaluate_drift_trigger(lower_breach, target, buckets, band=0.40, trigger_scope="asset")
		self.assertTrue(lower_result.triggered)
		self.assertEqual(lower_result.breached_items[0]["direction"], "lower")
		# 仍在带内的轻微下跌不触发
		self.assertFalse(
			evaluate_drift_trigger({**target, "A": 0.08}, target, buckets, band=0.40, trigger_scope="asset").triggered
		)

	def test_drift_trigger_exits_zero_target_positions(self):
		buckets = {"A": "commodities", "B": "commodities", "C": "commodities"}
		target = {"A": 0.0, "B": 0.10, "C": 0.10}
		actual = {"A": 0.02, "B": 0.10, "C": 0.10}
		for scope in ("asset", "bucket"):
			result = evaluate_drift_trigger(actual, target, buckets, band=0.40, trigger_scope=scope)
			self.assertTrue(result.triggered, scope)
			exit_items = [item for item in result.breached_items if item["direction"] == "exit"]
			self.assertEqual(len(exit_items), 1, scope)
			self.assertEqual(exit_items[0]["name"], "A", scope)

		# 零目标且实际持仓在容差之内不触发退出
		for actual_zero in ({"A": 0.0, "B": 0.10, "C": 0.10}, {"A": 1e-15, "B": 0.10, "C": 0.10}):
			for scope in ("asset", "bucket"):
				self.assertFalse(
					evaluate_drift_trigger(actual_zero, target, buckets, band=0.40, trigger_scope=scope).triggered
				)

	def test_plan_open_rebalance_orders_sells_first_and_never_overdraws(self):
		plan = plan_open_rebalance_orders(
			cash=10_000.0,
			current_sizes={"A": 1000.0},
			open_prices={"A": 20.0, "B": 10.0, "C": 50.0},
			target_weights={"A": 0.0, "B": 0.5, "C": 0.5},
			lot_size=100,
			commission_rate=0.0000854,
			min_commission=5.0,
			slippage_rate=0.0,
		)
		self.assertEqual(plan.sell_shares.get("A"), 1000)
		self.assertEqual(plan.buy_shares.get("A", 0), 0)
		self.assertGreater(plan.buy_shares.get("B", 0), 0)
		self.assertGreater(plan.buy_shares.get("C", 0), 0)
		for shares in plan.buy_shares.values():
			self.assertEqual(shares % 100, 0)
			self.assertGreater(shares, 0)
		for shares in plan.sell_shares.values():
			self.assertEqual(shares % 100, 0)
			self.assertGreater(shares, 0)
		self.assertLessEqual(plan.buy_cash_scale, 1.0)
		self.assertGreaterEqual(plan.buy_cash_scale, 0.0)
		# 显式复核：期初现金 + 卖出净回款 - 买入含费成本 >= 0，绝不允许透支
		equity = 10_000.0 + 1000.0 * 20.0
		sell_value = 1000 * 20.0
		sell_commission = max(5.0, sell_value * 0.0000854)
		prices = {"A": 20.0, "B": 10.0, "C": 50.0}
		buy_cost = 0.0
		for symbol, shares in plan.buy_shares.items():
			value = shares * prices[symbol]
			buy_cost += value + max(5.0, value * 0.0000854)
		self.assertGreaterEqual(10_000.0 + sell_value - sell_commission - buy_cost, -1e-6)
		self.assertGreaterEqual(plan.estimated_remaining_cash, -1e-6)
		self.assertLessEqual(plan.buy_cash_scale * equity, equity)

	def test_plan_open_rebalance_orders_partial_sell_and_small_order_skip(self):
		plan = plan_open_rebalance_orders(
			cash=1_000.0,
			current_sizes={"A": 1000.0},
			open_prices={"A": 20.0, "B": 10.0, "C": 50.0},
			target_weights={"A": 0.5, "B": 0.5, "C": 0.01},
			lot_size=100,
			commission_rate=0.0000854,
			min_commission=5.0,
			slippage_rate=0.0,
		)
		sold = plan.sell_shares.get("A", 0)
		self.assertGreater(sold, 0)
		self.assertEqual(sold % 100, 0)
		self.assertLessEqual(sold, 500)
		self.assertLess(sold, 1000)
		# 目标金额不足 1 手的标的被跳过，且不产生任何买单
		self.assertEqual(plan.buy_shares.get("C", 0), 0)
		self.assertIn("C", plan.skipped_small_orders)
		self.assertGreaterEqual(plan.estimated_remaining_cash, -1e-6)
		buy_cost = sum(
			shares * {"A": 20.0, "B": 10.0, "C": 50.0}[symbol]
			+ max(5.0, shares * {"A": 20.0, "B": 10.0, "C": 50.0}[symbol] * 0.0000854)
			for symbol, shares in plan.buy_shares.items()
		)
		sell_value = sold * 20.0
		sell_commission = max(5.0, sell_value * 0.0000854)
		self.assertGreaterEqual(1_000.0 + sell_value - sell_commission - buy_cost, -1e-6)


class StrategyBehaviourTest(unittest.TestCase):
	"""策略级行为测试：零前视、单商品触发隔离、风控混入结构。"""

	@staticmethod
	def _base_kwargs(overrides: dict | None = None) -> dict:
		kwargs = {
			"asset_buckets": dict(ASSET_BUCKETS),
			"allocator": "risk_budget",
			"cov_method": "ledoit_wolf_cc",
			"lookback_days": 60,
			"cash_reserve": 0.10,
			"static_bucket_weights": dict(DEFAULT_STATIC_BUCKET_WEIGHTS),
			"risk_budgets": dict(DEFAULT_RISK_BUDGETS),
			"bucket_bounds": dict(DEFAULT_BUCKET_BOUNDS),
			"target_vol": 0.07,
			"rebalance_mode": "monthly_target_plus_band",
			"band": 0.40,
			"trigger_scope": "bucket",
		}
		kwargs.update(overrides or {})
		return kwargs

	@staticmethod
	def _run_strategy(
		price_data: dict[str, pd.DataFrame],
		strategy_kwargs: dict,
		*,
		runonce: bool = True,
		risk_config: RiskConfig | None = None,
		initial_cash: float = 1_000_000.0,
	):
		cerebro = bt.Cerebro(runonce=runonce, cheat_on_open=True)
		cerebro.broker.setcash(initial_cash)
		cerebro.broker.setcommission(commission=0.0000854)
		cerebro.broker.set_coo(True)
		for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS:
			frame = price_data[asset["symbol"]]
			cerebro.adddata(bt.feeds.PandasData(dataname=frame), name=asset["name"])
		kwargs = dict(strategy_kwargs)
		if risk_config is not None:
			kwargs["risk_config"] = risk_config
		cerebro.addstrategy(CycleAgnosticStrategy, **kwargs)
		return cerebro.run(cheat_on_open=True)[0]

	def test_no_lookahead_future_perturbation_keeps_signals_and_orders(self):
		base_data = make_synthetic_cycle_data(days=170, seed=11)
		dates = next(iter(base_data.values())).index
		t_index = 120
		t_date = pd.Timestamp(dates[t_index])
		cutoff = t_date.strftime("%Y-%m-%d")

		perturbed: dict[str, pd.DataFrame] = {}
		for position, (symbol, frame) in enumerate(base_data.items()):
			changed = frame.copy()
			open_t = float(changed["Open"].iloc[t_index])
			close_t = open_t * 1.80
			changed.iloc[t_index, changed.columns.get_loc("Open")] = open_t
			changed.iloc[t_index, changed.columns.get_loc("Close")] = close_t
			changed.iloc[t_index, changed.columns.get_loc("High")] = max(open_t, close_t) * 1.05
			changed.iloc[t_index, changed.columns.get_loc("Low")] = min(open_t, close_t) * 0.95
			scale = 2.0 + 0.35 * position
			future_index = changed.index[t_index + 1:]
			if len(future_index):
				for column in ("Open", "High", "Low", "Close"):
					changed.loc[future_index, column] = changed.loc[future_index, column].to_numpy() * scale
				changed.loc[future_index, "Volume"] = changed.loc[future_index, "Volume"].to_numpy() * 1.5
			perturbed[symbol] = changed
		# 前 T 根（含 T-1 收盘、T 开盘）必须保持完全一致
		for symbol, frame in base_data.items():
			pd.testing.assert_frame_equal(
				frame.iloc[:t_index][["Open", "Close"]],
				perturbed[symbol].iloc[:t_index][["Open", "Close"]],
			)
			self.assertAlmostEqual(
				float(frame["Close"].iloc[t_index - 1]),
				float(perturbed[symbol]["Close"].iloc[t_index - 1]),
				places=12,
			)
			self.assertAlmostEqual(
				float(frame["Open"].iloc[t_index]), float(perturbed[symbol]["Open"].iloc[t_index]), places=12
			)

		kwargs = self._base_kwargs()
		for runonce in (True, False):
			base_result = self._run_strategy(base_data, kwargs, runonce=runonce)
			perturbed_result = self._run_strategy(perturbed, kwargs, runonce=runonce)
			label = f"runonce={runonce}"

			base_records = [
				record for record in base_result.rebalance_history
				if str(record.get("execution_date") or record.get("date")) <= cutoff
			]
			perturbed_records = [
				record for record in perturbed_result.rebalance_history
				if str(record.get("execution_date") or record.get("date")) <= cutoff
			]
			self.assertTrue(base_records, label)
			self.assertEqual(len(base_records), len(perturbed_records), label)
			for left, right in zip(base_records, perturbed_records):
				self.assertEqual(left.get("date"), right.get("date"), label)
				self.assertEqual(left.get("signal_date"), right.get("signal_date"), label)
				self.assertEqual(left.get("reason"), right.get("reason"), label)
				self.assertEqual(
					set(left["target_weights_by_name"]), set(right["target_weights_by_name"]), label
				)
				for name, weight in left["target_weights_by_name"].items():
					self.assertAlmostEqual(
						float(weight), float(right["target_weights_by_name"][name]), places=10, msg=f"{label}/{name}"
					)
				for key in ("expected_annual_vol", "vol_scale"):
					if left.get(key) is not None and right.get(key) is not None:
						self.assertAlmostEqual(float(left[key]), float(right[key]), places=8, msg=f"{label}/{key}")
					else:
						self.assertEqual(left.get(key), right.get(key), label)

			base_trades = [t for t in base_result.trade_log if str(t.get("date")) <= cutoff]
			perturbed_trades = [t for t in perturbed_result.trade_log if str(t.get("date")) <= cutoff]
			self.assertTrue(base_trades, label)
			self.assertEqual(len(base_trades), len(perturbed_trades), label)
			for left, right in zip(base_trades, perturbed_trades):
				self.assertEqual(left["symbol"], right["symbol"], label)
				self.assertEqual(left["action"], right["action"], label)
				self.assertEqual(int(left["size"]), int(right["size"]), label)
				self.assertAlmostEqual(float(left["price"]), float(right["price"]), places=8, msg=label)

			base_diag = [d for d in base_result.daily_diagnostics if str(d.get("date")) <= cutoff]
			perturbed_diag = [d for d in perturbed_result.daily_diagnostics if str(d.get("date")) <= cutoff]
			self.assertEqual(len(base_diag), len(perturbed_diag), label)
			for left, right in zip(base_diag, perturbed_diag):
				for key in ("vol_scale", "expected_annual_vol"):
					if left.get(key) is not None and right.get(key) is not None:
						self.assertAlmostEqual(float(left[key]), float(right[key]), places=8, msg=f"{label}/{key}")
					else:
						self.assertEqual(left.get(key), right.get(key), label)

	def test_single_commodity_breach_only_triggers_asset_scope(self):
		days = 70
		price_data: dict[str, pd.DataFrame] = {}
		for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS:
			frame = _flat_ohlcv(days, price=10.0)
			if asset["symbol"] == "159981.SZ":
				# 能化单腿上涨 80%，其余商品与全部资产价格不变：单资产越界、商品桶合计仍在带内
				frame.iloc[20:, :] = frame.iloc[20:, :] * 1.80
				frame.loc[frame.index[20]:, "High"] = frame.loc[frame.index[20]:, "Close"] * 1.001
				frame.loc[frame.index[20]:, "Low"] = frame.loc[frame.index[20]:, "Close"] * 0.999
			price_data[asset["symbol"]] = frame

		fixed_base = {
			"allocator": "fixed",
			"cov_method": "sample",
			"rebalance_mode": "band",
			"band": 0.40,
			"target_vol": None,
			"trend_ma_window": 0,
			"vol_breach_override": False,
			"static_bucket_weights": dict(DEFAULT_STATIC_BUCKET_WEIGHTS),
		}
		bucket_result = self._run_strategy(
			price_data, self._base_kwargs(fixed_base | {"trigger_scope": "bucket"}), runonce=True
		)
		asset_result = self._run_strategy(
			price_data, self._base_kwargs(fixed_base | {"trigger_scope": "asset"}), runonce=True
		)

		bucket_rebalances = list(bucket_result.rebalance_history)
		asset_rebalances = list(asset_result.rebalance_history)
		self.assertEqual(len(bucket_rebalances), 1, bucket_rebalances)
		self.assertGreaterEqual(len(asset_rebalances), 2, asset_rebalances)
		self.assertEqual(asset_rebalances[0]["reason"], "initial")
		self.assertEqual(asset_rebalances[1]["reason"], "band")
		self.assertEqual(asset_rebalances[1]["trigger_scope"], "asset")
		breached = asset_rebalances[1]["breached_items"]
		energy_items = [item for item in breached if item.get("name") == "能化ETF"]
		self.assertEqual(len(energy_items), 1, breached)
		self.assertGreater(float(energy_items[0]["rel_diff"]), 0.40)

	def test_risk_mixin_wraps_next_open_once_and_apply_risk_weights_clamps(self):
		wrapped = CycleAgnosticStrategy.__dict__.get("next_open")
		self.assertIsNotNone(wrapped)
		self.assertTrue(getattr(wrapped, "__risk_control__", False))
		inner = getattr(wrapped, "__wrapped__", None)
		self.assertIsNotNone(inner)
		self.assertFalse(getattr(inner, "__risk_control__", False))
		self.assertFalse(getattr(getattr(inner, "__wrapped__", None), "__risk_control__", False))

		price_data = make_synthetic_cycle_data(days=80, seed=5)
		risk_config = RiskConfig(
			enabled=True,
			max_drawdown=0.99,
			daily_loss_limit=0.0,
			target_volatility=0.0,
			max_gross_exposure=0.60,
			max_asset_weight=1.0,
		)
		result = self._run_strategy(
			price_data, self._base_kwargs(), runonce=True, risk_config=risk_config
		)
		weights = {
			"国债ETF": 1.0 / 6.0,
			"银华日利": 1.0 / 6.0,
			"红利低波ETF": 1.0 / 6.0,
			"标普500ETF": 1.0 / 6.0,
			"黄金ETF": 1.0 / 6.0,
			"能化ETF": 1.0 / 18.0,
			"豆粕ETF": 1.0 / 18.0,
			"有色ETF": 1.0 / 18.0,
		}
		self.assertAlmostEqual(sum(weights.values()), 1.0, places=12)
		adjusted = result.apply_risk_weights(weights)
		self.assertEqual(set(adjusted), set(weights))
		self.assertTrue(all(value >= 0.0 for value in adjusted.values()))
		self.assertLessEqual(sum(adjusted.values()), 0.60 + 1e-6)
		self.assertLess(sum(adjusted.values()), sum(weights.values()) - 0.1)
		self.assertTrue(result.rebalance_history)
		for record in result.rebalance_history:
			total = sum(float(value) for value in record["target_weights_by_name"].values())
			self.assertLessEqual(total, 0.60 + 1e-6)


class PipelineAndAblationTest(unittest.TestCase):
	"""完整回测流水线、原子落盘、结果读取、三段连续切片与 9 组消融实验测试。"""

	@classmethod
	def setUpClass(cls):
		cls.price_data = make_synthetic_cycle_data(days=300, seed=21)

	def test_continuous_segment_metrics_factor_identity_and_prev_day_peak(self):
		rng = np.random.default_rng(3)
		returns = pd.Series(rng.normal(0.0004, 0.008, size=90), index=pd.bdate_range("2023-01-02", periods=90))
		baseline_date = pd.Timestamp(returns.index[0]) - pd.tseries.offsets.BDay(1)
		nav = pd.concat([pd.Series([1.0], index=[baseline_date]), (1.0 + returns).cumprod()])
		segments = compute_continuous_segment_metrics(nav, segments=3)
		self.assertEqual(list(segments["区间"]), ["全期", "S1", "S2", "S3"])
		full = float(segments.loc[segments["区间"] == "全期", "累计收益率"].iloc[0])
		product = 1.0
		for index in (1, 2, 3):
			row = segments.loc[segments["区间"] == f"S{index}"].iloc[0]
			product *= 1.0 + float(row["累计收益率"])
		self.assertAlmostEqual(product, 1.0 + full, places=10)
		total_days = int(segments.loc[segments["区间"] == "全期", "交易日数"].iloc[0])
		self.assertEqual(int(segments.loc[segments["区间"] != "全期", "交易日数"].sum()), total_days)

		# 窗口回撤必须把前一日净值作为初始峰值：S2 首日下跌 -6.25% 后累计 -10.7%
		nav_peak = pd.Series([1.0, 1.10, 1.12, 1.05, 1.00], index=pd.bdate_range("2024-01-01", periods=5))
		peak_segments = compute_continuous_segment_metrics(nav_peak, segments=2)
		s2_row = peak_segments.loc[peak_segments["区间"] == "S2"].iloc[0]
		self.assertAlmostEqual(float(s2_row["累计收益率"]), 1.00 / 1.12 - 1.0, places=10)
		self.assertLess(float(s2_row["最大回撤"]), -0.10)

	def test_pipeline_atomic_archive_round_trip_and_segment_identity(self):
		with tempfile.TemporaryDirectory() as directory:
			output_dir = Path(directory) / "cycle_backtest"
			frames = run_cycle_agnostic_backtest(
				assets=DEFAULT_CYCLE_AGNOSTIC_ASSETS,
				initial_cash=1_000_000.0,
				output_dir=output_dir,
				price_data=self.price_data,
				segments=3,
			)

			self.assertFalse(frames.trades.empty)
			main_row = frames.metrics.loc[frames.metrics["策略"] == STRATEGY_NAME].iloc[0]
			self.assertGreater(int(main_row["成交笔数"]), 0)
			self.assertGreater(int(main_row["调仓次数"]), 0)
			self.assertEqual(set(frames.metrics["策略"]), {STRATEGY_NAME, EQUAL_BUCKET_NAME, QB_REPLICA_NAME})
			for name in (STRATEGY_NAME, EQUAL_BUCKET_NAME, QB_REPLICA_NAME):
				row = frames.metrics.loc[frames.metrics["策略"] == name].iloc[0]
				self.assertGreater(int(row["总交易日"]), 200, name)
				self.assertGreater(int(row["成交笔数"]), 0, name)

			for filename in RESULT_FILENAMES:
				self.assertTrue((output_dir / filename).exists(), filename)
			self.assertEqual(list(output_dir.glob(".publish-*")), [])

			# 主策略三段连续切片恒等式
			segments = frames.segment_metrics
			self.assertEqual(list(segments["区间"]), ["全期", "S1", "S2", "S3"])
			full = float(segments.loc[segments["区间"] == "全期", "累计收益率"].iloc[0])
			product = 1.0
			for index in (1, 2, 3):
				row = segments.loc[segments["区间"] == f"S{index}"].iloc[0]
				product *= 1.0 + float(row["累计收益率"])
			self.assertAlmostEqual(product, 1.0 + full, places=9)
			self.assertAlmostEqual(
				full, float(main_row["累计收益率"]), places=10
			)

			loaded = load_cycle_agnostic_results(output_dir)
			self.assertIsNotNone(loaded)
			left = frames.metrics.set_index("策略")
			right = loaded.metrics.set_index("策略")
			self.assertEqual(set(left.index), set(right.index))
			for column in ("累计收益率", "年化收益率", "年化波动率", "夏普比率", "最大回撤", "卡尔马比率", "成交笔数", "调仓次数"):
				np.testing.assert_allclose(
					left.loc[:, column].astype(float),
					right.loc[:, column].astype(float),
					rtol=1e-9,
					atol=1e-9,
					err_msg=column,
				)
			self.assertEqual(len(loaded.trades), len(frames.trades))
			self.assertEqual(len(loaded.rebalance_history), len(frames.rebalance_history))
			self.assertEqual(len(loaded.segment_metrics), len(frames.segment_metrics))
			np.testing.assert_allclose(
				frames.returns[STRATEGY_NAME].astype(float).to_numpy(),
				loaded.returns[STRATEGY_NAME].astype(float).to_numpy(),
				rtol=1e-9,
				atol=1e-10,
			)
			np.testing.assert_allclose(
				frames.segment_metrics["累计收益率"].astype(float).to_numpy(),
				loaded.segment_metrics["累计收益率"].astype(float).to_numpy(),
				rtol=1e-9,
				atol=1e-9,
			)

	def test_loader_returns_none_for_missing_main_file_and_raises_for_empty_archive(self):
		with tempfile.TemporaryDirectory() as directory:
			missing_dir = Path(directory) / "missing"
			missing_dir.mkdir()
			self.assertIsNone(load_cycle_agnostic_results(missing_dir))

			empty_archive = Path(directory) / "empty_archive"
			empty_archive.mkdir()
			(empty_archive / "performance_metrics.csv").write_text("", encoding="utf-8")
			with self.assertRaises(ValueError):
				load_cycle_agnostic_results(empty_archive)

	def test_ablation_runs_all_nine_arms_without_nan_and_consistent_segments(self):
		expected_arms = [
			"M0_EW6_Hold",
			"M1_QB_Band40_Asset",
			"M2_QB_Band40_Bucket",
			"M3_QB_BondHeavy",
			"M4_InvVol_Bucket",
			"M5_ERC_Sample",
			"M6_ERC_LW_VolTarget",
			"M7_HRP_VolTarget",
			"M8_ERC_LW_VolTarget_Trend",
		]
		with tempfile.TemporaryDirectory() as directory:
			output_dir = Path(directory) / "cycle_ablation"
			table = run_cycle_agnostic_ablation(
				price_data=self.price_data,
				assets=DEFAULT_CYCLE_AGNOSTIC_ASSETS,
				initial_cash=1_000_000.0,
				output_dir=output_dir,
			)
			self.assertEqual(list(table["策略"]), expected_arms)
			self.assertEqual(len(table), 9)
			for column in table.columns:
				if column in {"策略", "说明"}:
					continue
				values = pd.to_numeric(table[column], errors="coerce")
				self.assertFalse(values.isna().any(), column)
				self.assertTrue(np.isfinite(values.to_numpy(dtype=float)).all(), column)
			for record in table.to_dict("records"):
				product = 1.0
				for index in (1, 2, 3):
					product *= 1.0 + float(record[f"S{index}收益率"])
				self.assertAlmostEqual(
					product, 1.0 + float(record["累计收益率"]), places=8, msg=record["策略"]
				)
				self.assertGreater(int(round(float(record["成交笔数"]))), 0, record["策略"])
				risk_share = float(record["平均最大单桶风险贡献"])
				self.assertGreaterEqual(risk_share, 0.0, record["策略"])
				self.assertLessEqual(risk_share, 1.0 + 1e-6, record["策略"])
				self.assertGreaterEqual(float(record["年化单边换手"]), 0.0, record["策略"])
			self.assertTrue((output_dir / "ablation_comparison.csv").exists())
			self.assertTrue((output_dir / "ablation_segment_metrics.csv").exists())

	def test_export_execution_targets_and_run_backtrader_signals_contract(self):
		with tempfile.TemporaryDirectory() as directory:
			target_path = Path(directory) / "execution_targets.csv"
			exported = export_cycle_agnostic_targets(
				target_path,
				assets=DEFAULT_CYCLE_AGNOSTIC_ASSETS,
				price_data=self.price_data,
				initial_cash=1_000_000.0,
			)
			self.assertTrue(target_path.exists())
			validated = validate_targets(pd.read_csv(target_path))
			self.assertEqual(len(validated), len(exported))
			self.assertEqual(validated["strategy_id"].unique().tolist(), ["cycle_agnostic"])
			self.assertTrue(validated["signal_date"].lt(validated["trade_date"]).all())
			self.assertTrue(validated["target_weight"].between(0.0, 1.0).all())
			for _, group in validated.groupby("trade_date"):
				self.assertLessEqual(float(group["target_weight"].sum()), 1.0 + 1e-8)

			latest_path = Path(directory) / "latest_target.csv"
			latest = export_cycle_agnostic_targets(
				latest_path,
				assets=DEFAULT_CYCLE_AGNOSTIC_ASSETS,
				price_data=self.price_data,
				initial_cash=1_000_000.0,
				latest_only=True,
			)
			self.assertEqual(latest["trade_date"].nunique(), 1)
			self.assertEqual(latest["trade_date"].iloc[0], validated["trade_date"].max())

			# 通过公共 run_backtrader_signals 同样能以 cheat_on_open=True 产出可执行目标
			sample_index = next(iter(self.price_data.values())).index
			calendar = sample_index.append(pd.DatetimeIndex([sample_index[-1] + pd.tseries.offsets.BDay(1)]))
			named_prices = {
				asset["name"]: self.price_data[asset["symbol"]].rename(columns=str.lower)
				for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS
			}
			symbol_map = {asset["name"]: asset["symbol"] for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS}
			portfolios = run_backtrader_signals(
				"cycle_agnostic",
				named_prices,
				calendar,
				params={"asset_buckets": dict(ASSET_BUCKETS), "lookback_days": 60},
				symbol_map=symbol_map,
			)
			self.assertGreater(len(portfolios), 0)
			self.assertTrue(all(p.strategy_id == "cycle_agnostic" for p in portfolios))


if __name__ == "__main__":
	unittest.main()
