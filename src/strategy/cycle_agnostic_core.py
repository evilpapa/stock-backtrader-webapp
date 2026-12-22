"""全天候多资产配置的协方差、风险预算、阈值带与开盘订单计算。"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from numbers import Integral, Real

import numpy as np
import pandas as pd


DEFAULT_BUCKET_MAP: dict[str, str] = {
	"511010.SH": "rates",
	"511880.SH": "cash",
	"512890.SH": "dividend_equity",
	"513500.SH": "growth_equity",
	"518880.SH": "gold",
	"159981.SZ": "commodities",
	"159985.SZ": "commodities",
	"159980.SZ": "commodities",
}

DEFAULT_STATIC_BUCKET_WEIGHTS: dict[str, float] = {
	"rates": 1.0 / 6.0,
	"cash": 1.0 / 6.0,
	"dividend_equity": 1.0 / 6.0,
	"growth_equity": 1.0 / 6.0,
	"gold": 1.0 / 6.0,
	"commodities": 1.0 / 6.0,
}

DEFAULT_BUCKET_BOUNDS: dict[str, tuple[float, float]] = {
	"rates": (0.10, 0.40),
	"dividend_equity": (0.05, 0.30),
	"growth_equity": (0.05, 0.30),
	"gold": (0.05, 0.30),
	"commodities": (0.05, 0.25),
}

DEFAULT_RISK_BUDGETS: dict[str, float] = {
	"rates": 0.20,
	"dividend_equity": 0.20,
	"growth_equity": 0.20,
	"gold": 0.20,
	"commodities": 0.20,
}


@dataclass(frozen=True)
class AllocationResult:
	asset_weights: dict[str, float]          # 按资产名键控的目标权重（和 <= 1.0）
	bucket_weights: dict[str, float]         # 按风险桶键控的目标权重
	risk_contributions: dict[str, float]     # 风险桶边际风险贡献占比（非风险/现金桶可为 0.0）
	expected_annual_vol: float               # 组合预期年化波动率（基于风险桶协方差）
	vol_scale: float                         # 波动率目标缩放系数 in (0, 1]
	trend_scales: dict[str, float]           # 各桶趋势乘数
	fallback_used: bool                      # 是否因样本不足或数值异常回退先验权重
	note: str = ""


@dataclass(frozen=True)
class DriftCheckResult:
	triggered: bool
	trigger_scope: str                       # "bucket" | "asset"
	breached_items: tuple[dict[str, float | str], ...]  # 每项含 name, actual, target, rel_diff, direction ("upper"|"lower"|"exit")
	max_abs_rel_diff: float


@dataclass(frozen=True)
class RebalanceOrderPlan:
	open_equity: float
	sell_shares: dict[str, int]              # 正整数表示卖出股数
	buy_shares: dict[str, int]               # 正整数表示买入股数
	buy_cash_scale: float                    # 买单现金缩放系数 in [0, 1]
	skipped_small_orders: tuple[str, ...]    # 因不足 1 手或余额不足跳过的标的
	estimated_remaining_cash: float


_TRADING_DAYS = 252


def _finite(value: float) -> bool:
	return isinstance(value, Real) and not isinstance(value, bool) and isfinite(value)


def _positive_int(value: int) -> bool:
	return isinstance(value, Integral) and not isinstance(value, bool) and value > 0


def _check_weights(weights: dict[str, float], *, unit_sum: bool = True) -> None:
	if not isinstance(weights, dict) or any(not _finite(w) or w < 0 for w in weights.values()):
		raise ValueError("权重必须是非负有限数值字典")
	if unit_sum and sum(weights.values()) > 1 + 1e-9:
		raise ValueError("权重之和不能超过 1")


def _aggregate(weights: dict[str, float], asset_buckets: dict[str, str]) -> dict[str, float]:
	totals = dict.fromkeys(asset_buckets.values(), 0.0)
	for name, bucket in asset_buckets.items():
		totals[bucket] += weights.get(name, 0.0)
	return totals


def expand_bucket_weights(
	bucket_weights: dict[str, float],
	asset_buckets: dict[str, str],
	intra_bucket_weights: dict[str, float] | None = None,
) -> dict[str, float]:
	"""桶内按相对权重拆分，未配置的桶均分。"""
	_check_weights(bucket_weights)
	fractions = _bucket_fractions(asset_buckets, intra_bucket_weights)
	return {name: bucket_weights.get(bucket, 0.0) * fractions[name] for name, bucket in asset_buckets.items()}


def _bucket_fractions(asset_buckets, intra_bucket_weights):
	intra = {} if intra_bucket_weights is None else intra_bucket_weights
	_check_weights(intra, unit_sum=False)
	groups = _aggregate(intra, asset_buckets)
	counts = _aggregate(dict.fromkeys(asset_buckets, 1), asset_buckets)
	configured = {asset_buckets[name] for name in intra if name in asset_buckets}
	result = {}
	for name, bucket in asset_buckets.items():
		if bucket in configured:
			if groups[bucket] <= 0:
				raise ValueError(f"{bucket} 桶内权重之和必须大于 0")
			fraction = intra.get(name, 0.0) / groups[bucket]
		else:
			fraction = 1 / counts[bucket]
		result[name] = fraction
	return result


def _ledoit_wolf_cc(centered: np.ndarray) -> tuple[np.ndarray, float]:
	"""Ledoit & Wolf (2004) 等相关目标，所有中心矩均以样本数 T 为分母。"""
	n, dimension = centered.shape
	sample = centered.T @ centered / n
	std = np.sqrt(np.diag(sample))
	products = np.outer(std, std)
	valid = (products > 0) & ~np.eye(dimension, dtype=bool)
	if not valid.any():
		return sample, 0.0
	mean_corr = np.mean(sample[valid] / products[valid])
	target = mean_corr * products
	np.fill_diagonal(target, np.diag(sample))
	gamma = np.sum((target - sample) ** 2)
	if gamma <= np.finfo(float).eps * np.sum(sample ** 2):
		return sample, 0.0

	# π 为样本协方差估计误差总方差，ρ 含对角项与目标的两个标准差导数项。
	squares = centered ** 2
	pi = squares.T @ squares / n - sample ** 2
	theta = (squares * centered).T @ centered / n - np.diag(sample)[:, None] * sample
	ratio = np.divide(std[None, :], std[:, None], out=np.zeros_like(sample), where=valid)
	rho = np.trace(pi) + mean_corr * np.sum(ratio * theta)
	alpha = float(np.clip((pi.sum() - rho) / (n * gamma), 0, 1))
	return sample + alpha * (target - sample), alpha


def estimate_covariance(
	returns: pd.DataFrame,
	method: str = "ledoit_wolf_cc",
	ewma_halflife: int = 42,
	min_obs: int = 20,
) -> tuple[pd.DataFrame, dict[str, float]]:
	"""对齐完整观测，估计日协方差并作对称正定修正。"""
	if not _positive_int(ewma_halflife) or not _positive_int(min_obs):
		raise ValueError("ewma_halflife 和 min_obs 必须为正整数")
	values = returns.to_numpy(dtype=float)
	values = values[np.isfinite(values).all(axis=1)]
	n = len(values)
	if n < max(2, min_obs) or not values.shape[1]:
		raise ValueError("协方差估计的有效样本不足")
	alpha = 0.0
	if method == "ewma":
		weights = np.exp2(-np.arange(n - 1, -1, -1) / ewma_halflife)
		weights /= weights.sum()
		centered = values - weights @ values
		cov = (centered.T * weights) @ centered / (1 - weights @ weights)
	elif method == "sample":
		centered = values - values.mean(axis=0)
		cov = centered.T @ centered / (n - 1)
	elif method == "ledoit_wolf_cc":
		cov, alpha = _ledoit_wolf_cc(values - values.mean(axis=0))
	else:
		raise ValueError(f"未知 cov_method: {method}")
	if not np.isfinite(cov).all():
		raise FloatingPointError("协方差包含非有限数值")
	eigenvalues, vectors = np.linalg.eigh(cov)
	if eigenvalues.min() < 1e-12:
		cov = (vectors * np.maximum(eigenvalues, 1e-12)) @ vectors.T
	frame = pd.DataFrame((cov + cov.T) / 2, index=returns.columns, columns=returns.columns)
	return frame, {"shrinkage_alpha": alpha, "n_obs": float(n)}


def compute_risk_contributions(
	weights: np.ndarray,
	cov: np.ndarray,
) -> np.ndarray:
	"""返回组合方差的逐项贡献占比。"""
	weights = np.asarray(weights, dtype=float)
	parts = weights * (cov @ weights)
	variance = parts.sum()
	return parts / variance if variance > 0 else np.zeros_like(weights)


def _check_bounds(lower, upper, total: float, n: int) -> tuple[np.ndarray, np.ndarray]:
	lo, hi = np.asarray(lower, dtype=float), np.asarray(upper, dtype=float)
	if (not _finite(total) or total < 0 or lo.shape != (n,) or hi.shape != (n,)
		or not np.isfinite(lo).all() or not np.isfinite(hi).all()
		or (lo < 0).any() or (hi < lo).any()
		or lo.sum() > total + 1e-12 or hi.sum() < total - 1e-12):
		raise ValueError("不可行的权重约束，需要 0 <= lower <= upper 且 sum(lower) <= total_weight <= sum(upper)")
	return lo, hi


def _project(values: np.ndarray, lo: np.ndarray, hi: np.ndarray, total: float) -> np.ndarray:
	"""欧氏投影 w = clip(values - λ, lo, hi)，按分段线性断点求 λ。"""
	if total <= lo.sum():
		return lo.copy()
	if total >= hi.sum():
		return hi.copy()
	breaks = np.concatenate((values - hi, values - lo))
	order = np.argsort(breaks)
	points = breaks[order]
	free = np.cumsum(np.where(order < len(values), 1, -1))[:-1]
	removed = np.cumsum(free * np.diff(points))
	index = min(np.searchsorted(removed, hi.sum() - total), len(removed) - 1)
	shift = points[index + 1] - (removed[index] - (hi.sum() - total)) / max(1, free[index])
	return np.clip(values - shift, lo, hi)


def _cov_matrix(cov: np.ndarray) -> np.ndarray:
	matrix = np.asarray(cov, dtype=float)
	if matrix.ndim != 2 or not len(matrix) or matrix.shape[0] != matrix.shape[1] or not np.isfinite(matrix).all():
		raise ValueError("cov 必须为非空有限方阵")
	matrix = (matrix + matrix.T) / 2
	if np.any(matrix.diagonal() < 0):
		raise ValueError("方差不能为负")
	return matrix


def solve_constrained_risk_budget(
	cov: np.ndarray,
	budgets: np.ndarray,
	lower_bounds: np.ndarray,
	upper_bounds: np.ndarray,
	total_weight: float = 1.0,
	max_iter: int = 500,
	tol: float = 1e-9,
) -> tuple[np.ndarray, bool]:
	"""投影梯度最小化风险贡献与目标预算的平方差，采用谱步长与回溯线搜索。"""
	cov = _cov_matrix(cov)
	lo, hi = _check_bounds(lower_bounds, upper_bounds, total_weight, len(cov))
	budget = np.asarray(budgets, dtype=float)
	if (budget.shape != lo.shape or not np.isfinite(budget).all() or (budget < 0).any()
		or budget.sum() <= 0 or not _positive_int(max_iter) or not _finite(tol) or tol <= 0):
		raise ValueError("风险预算须非负且合计为正，max_iter 和 tol 须为正")
	budget = budget / budget.sum()
	initial = np.sqrt(budget / np.maximum(cov.diagonal(), 1e-16))
	weights = _project(total_weight * initial / initial.sum(), lo, hi, total_weight)
	if total_weight == 0:
		return weights, True
	step = 1 / len(weights)
	previous = None
	for _ in range(max_iter):
		marginal = cov @ weights
		variance = weights @ marginal
		if variance <= 0:
			return weights, False
		rc = weights * marginal / variance
		error = rc - budget
		if np.max(np.abs(error)) <= tol:
			return weights, True
		gradient = (marginal * (error - 2 * (rc @ error)) + cov @ (weights * error)) / variance
		if previous is not None:
			change = weights - previous
			curvature = change @ (gradient - previous_gradient)
			if curvature > 0:
				step = min(1e4, (change @ change) / curvature)
		previous, previous_gradient = weights, gradient
		loss = error @ error
		while step > 1e-16:
			candidate = _project(weights - step * gradient, lo, hi, total_weight)
			direction = candidate - weights
			if np.max(np.abs(direction)) <= tol * min(1, step):
				return weights, True
			residual = compute_risk_contributions(candidate, cov) - budget
			if residual @ residual <= loss + 2e-4 * (gradient @ direction) + 1e-16 * loss:
				weights = candidate
				break
			step *= 0.5
		else:
			return weights, False
	return weights, False


def _single_linkage_order(distance: np.ndarray) -> list[int]:
	"""按最短簇间距离合并，保留左右子树叶序即得到准对角化顺序。"""
	clusters = [[i] for i in range(len(distance))]
	np.fill_diagonal(distance, np.inf)
	while len(clusters) > 1:
		left, right = np.unravel_index(distance.argmin(), distance.shape)
		merged = clusters[left] + clusters[right]
		nearest = np.minimum(distance[left], distance[right])
		keep = np.ones(len(clusters), dtype=bool)
		keep[[left, right]] = False
		clusters = [group for group, retain in zip(clusters, keep) if retain] + [merged]
		distance = np.pad(distance[np.ix_(keep, keep)], (0, 1), constant_values=np.inf)
		distance[-1, :-1] = distance[:-1, -1] = nearest[keep]
	return clusters[0]


def solve_hrp_weights(
	cov: np.ndarray,
	lower_bounds: np.ndarray | None = None,
	upper_bounds: np.ndarray | None = None,
	total_weight: float = 1.0,
) -> np.ndarray:
	"""AFML 第 16 章的单链接聚类、准对角化和逆方差递归二分。"""
	cov = _cov_matrix(cov)
	n = len(cov)
	lo, hi = _check_bounds(
		np.zeros(n) if lower_bounds is None else lower_bounds,
		np.full(n, total_weight) if upper_bounds is None else upper_bounds, total_weight, n,
	)
	variances = np.maximum(cov.diagonal(), 1e-16)
	corr = cov / np.sqrt(np.outer(variances, variances))
	order = _single_linkage_order(np.sqrt((1 - np.clip(corr, -1, 1)) / 2))
	weights = np.zeros(n)

	def cluster_variance(group):
		inverse = 1 / variances[group]
		ivp = inverse / inverse.sum()
		return max(0.0, ivp @ cov[np.ix_(group, group)] @ ivp)

	def bisect(group, weight):
		if len(group) == 1:
			weights[group[0]] = weight
			return
		mid = len(group) // 2
		left, right = group[:mid], group[mid:]
		v_left, v_right = cluster_variance(left), cluster_variance(right)
		fraction = v_right / (v_left + v_right) if v_left + v_right > 0 else 0.5
		bisect(left, weight * fraction)
		bisect(right, weight * (1 - fraction))

	bisect(order, total_weight)
	return _project(weights, lo, hi, total_weight)


def _bucket_returns(prices, asset_buckets, fractions, risk_names):
	"""用桶内固定比例聚合日收益，避免名义价格高的标的主导组合。"""
	mix = np.zeros((len(asset_buckets), len(risk_names)))
	for row, (name, bucket) in enumerate(asset_buckets.items()):
		if bucket in risk_names:
			mix[row, risk_names.index(bucket)] = fractions[name]
	active = mix.sum(axis=1) > 0
	values = prices.reindex(columns=list(asset_buckets)).to_numpy(dtype=float)[:, active]
	with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
		values = np.where(values > 0, values, np.nan)
		returns = (values[1:] / values[:-1] - 1) @ mix[active]
	return pd.DataFrame(returns, columns=risk_names)


def _risk_inputs(names, bounds, budgets, reserve):
	if bounds is None:
		bounds = DEFAULT_BUCKET_BOUNDS if set(names) == set(DEFAULT_BUCKET_BOUNDS) else {}
	if not isinstance(bounds, dict) or any(
		not isinstance(pair, (tuple, list)) or len(pair) != 2 or not all(_finite(x) for x in pair)
		or not 0 <= pair[0] <= pair[1] <= 1 for pair in bounds.values()
	):
		raise ValueError("bucket_bounds 须为桶名到 [下限, 上限] 的映射")
	lo, hi = zip(*(bounds.get(name, (0, 1)) for name in names))
	lo, hi = _check_bounds(lo, hi, 1 - reserve, len(names))
	if budgets is None:
		budgets = DEFAULT_RISK_BUDGETS if set(names) == set(DEFAULT_RISK_BUDGETS) else dict.fromkeys(names, 1)
	_check_weights(budgets, unit_sum=False)
	budget = np.array([budgets.get(name, 0.0) for name in names], dtype=float)
	if budget.sum() <= 0:
		raise ValueError("risk_budgets 的有效预算之和必须大于 0")
	return lo, hi, budget


def _allocate_risk(allocator, cov, vol_floor, total, lo, hi, budget):
	# 仅对定权使用波动率下限，事前风险与贡献度仍用估计协方差。
	adjusted = cov.copy()
	np.fill_diagonal(adjusted, np.maximum(adjusted.diagonal(), vol_floor ** 2 / _TRADING_DAYS))
	if allocator == "inv_vol":
		inverse = 1 / np.sqrt(adjusted.diagonal())
		return _project(total * inverse / inverse.sum(), lo, hi, total)
	if allocator == "hrp":
		return solve_hrp_weights(adjusted, lo, hi, total)
	weights, converged = solve_constrained_risk_budget(adjusted, budget, lo, hi, total)
	if not converged:
		raise ArithmeticError("风险预算求解未收敛")
	return weights


def compute_cycle_agnostic_allocation(
	price_history: pd.DataFrame,
	asset_buckets: dict[str, str],
	*,
	allocator: str = "risk_budget",
	cov_method: str = "ledoit_wolf_cc",
	lookback_days: int = 126,
	ewma_halflife: int = 42,
	cash_bucket: str = "cash",
	cash_reserve: float = 0.10,
	static_bucket_weights: dict[str, float] | None = None,
	risk_budgets: dict[str, float] | None = None,
	bucket_bounds: dict[str, tuple[float, float]] | None = None,
	intra_bucket_weights: dict[str, float] | None = None,
	vol_floor: float = 0.02,
	target_vol: float | None = 0.07,
	trend_ma_window: int = 0,
	trend_buckets: tuple[str, ...] = ("growth_equity", "commodities"),
	trend_scale: float = 0.5,
	fallback_asset_weights: dict[str, float] | None = None,
) -> AllocationResult:
	"""使用截至信号日的收盘序列配置，报告趋势处理后、目标波动缩放前的年化风险。"""
	if allocator not in ("fixed", "inv_vol", "risk_budget", "hrp"):
		raise ValueError(f"未知 allocator: {allocator}")
	if cov_method not in ("sample", "ewma", "ledoit_wolf_cc"):
		raise ValueError(f"未知 cov_method: {cov_method}")
	if not _positive_int(lookback_days) or not _positive_int(ewma_halflife):
		raise ValueError("lookback_days 和 ewma_halflife 必须为正整数")
	if not _finite(cash_reserve) or not 0 <= cash_reserve <= 1:
		raise ValueError("cash_reserve 必须在 [0, 1] 内")
	if not _finite(vol_floor) or vol_floor < 0 or (target_vol is not None and not _finite(target_vol)):
		raise ValueError("vol_floor 必须非负，target_vol 必须为有限数值或 None")
	if not isinstance(trend_ma_window, Integral) or isinstance(trend_ma_window, bool) or trend_ma_window < 0:
		raise ValueError("trend_ma_window 必须是非负整数")
	if not _finite(trend_scale) or not 0 <= trend_scale <= 1:
		raise ValueError("trend_scale 必须在 [0, 1] 内")
	if not isinstance(trend_buckets, (tuple, list)) or any(not isinstance(b, str) for b in trend_buckets):
		raise ValueError("trend_buckets 必须为桶名序列")
	if not isinstance(asset_buckets, dict) or not asset_buckets or not isinstance(cash_bucket, str) or not cash_bucket:
		raise ValueError("asset_buckets 和 cash_bucket 不能为空")
	if any(not isinstance(b, str) or not b for b in asset_buckets.values()):
		raise ValueError("资产桶名必须为非空字符串")
	buckets = list(dict.fromkeys(asset_buckets.values()))
	risk_names = [b for b in buckets if b != cash_bucket]
	static = static_bucket_weights
	if static is None:
		static = DEFAULT_STATIC_BUCKET_WEIGHTS
		if set(buckets) != set(static):
			static = dict.fromkeys(buckets, 1 / len(buckets))
	_check_weights(static)
	fractions = _bucket_fractions(asset_buckets, intra_bucket_weights)
	assets = {name: static.get(bucket, 0.0) * fractions[name] for name, bucket in asset_buckets.items()}
	if fallback_asset_weights is not None:
		_check_weights(fallback_asset_weights)
	if not risk_names:
		return AllocationResult(assets, _aggregate(assets, asset_buckets), {cash_bucket: 0.0}, 0.0, 1.0, {cash_bucket: 1.0}, False)
	if allocator != "fixed":
		lo, hi, budget = _risk_inputs(risk_names, bucket_bounds, risk_budgets, cash_reserve)
	prices = price_history.tail(max(lookback_days + 1, trend_ma_window))
	returns = _bucket_returns(prices, asset_buckets, fractions, risk_names)
	window = returns.tail(lookback_days)
	min_obs = max(2, min(20, lookback_days))
	cov = None
	note = ""
	try:
		if np.isfinite(window.to_numpy()).all(axis=1).sum() < min_obs:
			raise ArithmeticError("协方差估计的有效样本不足")
		covariance, _ = estimate_covariance(window, cov_method, ewma_halflife, min_obs)
		cov = covariance.to_numpy()
		if allocator != "fixed":
			risk = _allocate_risk(allocator, cov, vol_floor, 1 - cash_reserve, lo, hi, budget)
			weights = dict(zip(risk_names, risk.tolist()))
			weights[cash_bucket] = cash_reserve
			assets = {name: weights[bucket] * fractions[name] for name, bucket in asset_buckets.items()}
	except (ArithmeticError, np.linalg.LinAlgError) as exc:
		if allocator != "fixed":
			note = str(exc)
			if fallback_asset_weights is not None:
				assets = {name: fallback_asset_weights.get(name, 0.0) for name in asset_buckets}
			# 回退同样遵守风险桶上限和最低现金约束，保留先验桶内比例。
			prior = _aggregate(assets, asset_buckets)
			risk = np.array([prior[b] for b in risk_names])
			total = min(1 - cash_reserve, max(lo.sum(), risk.sum()))
			bounded = _project(risk, lo, hi, total)
			weights = dict(zip(risk_names, bounded.tolist()))
			weights[cash_bucket] = max(0.0, sum(assets.values()) - total)
			for name, bucket in asset_buckets.items():
				fraction = assets[name] / prior[bucket] if prior[bucket] else fractions[name]
				assets[name] = fraction * weights[bucket]

	base = _aggregate(assets, asset_buckets)
	trend = dict.fromkeys(buckets, 1.0)
	if trend_ma_window > 1 and len(prices) >= trend_ma_window:
		for bucket in risk_names:
			if bucket in trend_buckets:
				daily = returns[bucket].to_numpy()[-(trend_ma_window - 1):]
				nav = np.r_[1.0, np.cumprod(1 + daily)]
				if nav[-1] < nav.mean():
					trend[bucket] = trend_scale
	risk = np.array([base[b] * trend[b] for b in risk_names])
	contributions = dict.fromkeys(buckets, 0.0)
	annual_vol = 0.0
	if cov is not None:
		annual_vol = float(np.sqrt(max(0.0, risk @ cov @ risk) * _TRADING_DAYS))
		contributions.update(zip(risk_names, compute_risk_contributions(risk, cov).tolist()))
	scale = target_vol / annual_vol if target_vol is not None and 0 < target_vol < annual_vol else 1.0
	released = 0.0
	for name, bucket in asset_buckets.items():
		if bucket != cash_bucket:
			factor = trend[bucket] * scale
			released += assets[name] * (1 - factor)
			assets[name] *= factor
	if released and cash_bucket in buckets:
		for name, bucket in asset_buckets.items():
			if bucket == cash_bucket:
				assets[name] += released * fractions[name]
	return AllocationResult(assets, _aggregate(assets, asset_buckets), contributions, annual_vol, scale, trend, bool(note), note)


def evaluate_drift_trigger(
	actual_asset_weights: dict[str, float],
	target_asset_weights: dict[str, float],
	asset_buckets: dict[str, str],
	*,
	band: float = 0.40,
	trigger_scope: str = "bucket",
	tol: float = 1e-12,
) -> DriftCheckResult:
	"""相对漂移带上界开、下界闭。零目标资产始终逐只检查退出。"""
	if trigger_scope not in ("asset", "bucket"):
		raise ValueError("trigger_scope 必须是 asset 或 bucket")
	if not _finite(band) or not 0 < band < 1 or not _finite(tol) or tol < 0:
		raise ValueError("band 必须在 (0, 1) 内，tol 必须非负")
	_check_weights(actual_asset_weights, unit_sum=False)
	_check_weights(target_asset_weights, unit_sum=False)
	actual, target = actual_asset_weights, target_asset_weights
	breaches = []
	maximum = 0.0
	for name, weight in actual.items():
		if target.get(name, 0.0) == 0 and weight > tol:
			breaches.append({"name": name, "actual": weight, "target": 0.0, "rel_diff": 0.0, "direction": "exit"})
	if trigger_scope == "bucket":
		if (actual.keys() | target.keys()) - asset_buckets.keys():
			raise ValueError("缺少资产对应的风险桶")
		actual = _aggregate(actual, asset_buckets)
		target = _aggregate(target, asset_buckets)
	for name, goal in target.items():
		if goal == 0:
			continue
		weight = actual.get(name, 0.0)
		relative = weight / goal - 1
		maximum = max(maximum, abs(relative))
		if weight > goal * (1 + band) + tol:
			direction = "upper"
		elif weight <= goal * (1 - band) + tol:
			direction = "lower"
		else:
			continue
		breaches.append({"name": name, "actual": weight, "target": goal, "rel_diff": relative, "direction": direction})
	return DriftCheckResult(bool(breaches), trigger_scope, tuple(breaches), maximum)


def plan_open_rebalance_orders(
	cash: float,
	current_sizes: dict[str, float],
	open_prices: dict[str, float],
	target_weights: dict[str, float],
	*,
	lot_size: int = 100,
	commission_rate: float = 0.0000854,
	min_commission: float = 5.0,
	slippage_rate: float = 0.0,
	min_trade_value: float = 0.0,
) -> RebalanceOrderPlan:
	"""按开盘价估值，先计卖出净回款，再按含费用的可用资金缩买单。"""
	if not _positive_int(lot_size):
		raise ValueError("lot_size 必须为正整数")
	if any(not _finite(x) or x < 0 for x in (cash, commission_rate, min_commission, slippage_rate, min_trade_value)):
		raise ValueError("现金、交易费率与最小交易金额必须为非负有限数")
	if slippage_rate >= 1 or commission_rate >= 1:
		raise ValueError("slippage_rate 和 commission_rate 必须小于 1")
	_check_weights(target_weights, unit_sum=False)
	if any(not _finite(q) or q < 0 or int(q) != q for q in current_sizes.values()):
		raise ValueError("current_sizes 必须是非负整数股数")
	if (current_sizes.keys() | target_weights.keys()) - open_prices.keys():
		raise ValueError("持仓或目标资产缺少开盘价")
	if any(not _finite(p) or p <= 0 for p in open_prices.values()):
		raise ValueError("open_prices 必须为正的有限数")

	def cash_cost(name: str, shares: int) -> float:
		# 正数为买入支出，负数为卖出净回款。
		price = open_prices[name] * (1 + slippage_rate if shares > 0 else 1 - slippage_rate)
		amount = shares * price
		return amount + max(min_commission, abs(amount) * commission_rate)

	equity = cash + sum(q * open_prices[name] for name, q in current_sizes.items())
	remaining = cash
	sells, requests, buys = {}, {}, {}
	skipped = []
	for name, price in open_prices.items():
		position = int(current_sizes.get(name, 0))
		target = target_weights.get(name, 0.0)
		delta = equity * target / price - position
		if abs(delta) < 1e-10:
			continue
		shares = position if target == 0 else int(abs(delta) / lot_size) * lot_size
		if not shares or (target > 0 and shares * price < min_trade_value):
			skipped.append(name)
		elif delta < 0:
			cost = cash_cost(name, -shares)
			if cost > remaining:
				skipped.append(name)
				continue
			sells[name] = shares
			remaining -= cost
		else:
			requests[name] = shares

	required = sum(cash_cost(name, q) for name, q in requests.items())
	scale = remaining / required if required > remaining else 1.0
	for name, requested in requests.items():
		shares = int(requested * scale / lot_size) * lot_size
		# 最低佣金不随股数同比下降，逐单复核余额并扣除费用。
		if shares and cash_cost(name, shares) > remaining:
			price = open_prices[name] * (1 + slippage_rate)
			amount = max(0.0, min(remaining - min_commission, remaining / (1 + commission_rate)))
			shares = min(shares, int(amount / price / lot_size) * lot_size)
			if shares and cash_cost(name, shares) > remaining:
				shares -= lot_size
		if not shares or shares * open_prices[name] < min_trade_value:
			skipped.append(name)
			continue
		buys[name] = shares
		remaining -= cash_cost(name, shares)
	return RebalanceOrderPlan(equity, sells, buys, scale, tuple(skipped), remaining)
