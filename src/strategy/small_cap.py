"""Small Cap V3 全市场小市值五份错峰轮动与多道风控/恐慌层策略。

核心规则依据 ``docs/strategies/small_cap/V3_README.md``：
1. 账户结构：五份错峰（每交易日更新 1/5 子组合，每份 30 只，实际持仓为近 5 日并集）。
2. 选股：主板、非 ST/停牌/退市、上市 ≥ 375 天、总市值 5~100 亿、股价 > 1 元，
   按总市值升序取前 100 只，剔除上一交易日涨跌停；池内按总市值 (+1.0, 越小越好)、
   20 日动量 (-0.08)、20 日波动率 (-0.25)、RSRS(18) (+0.30) 百分位加权取前 30 只。
3. 建仓节奏：往上加仓每日最多 +20 个百分点，往下减仓不限速，恐慌触发当天直达目标仓位。
4. 五道常规风控（全用 T-1 收盘数据，取最小值）：市场风控 (70%)、成交额强弱 (0%)、
   小盘回撤 (0%)、日经闸门 (0%)、月份回避 1/4 月 (0%)。
5. 恐慌层（中证 1000 T-1 收盘）：常规风控将仓位压到 0 时，若距近 250 日高点 ≤ -20%
   且昨日涨幅 ≥ +3%，当日直接满仓；常规风控恢复 > 0 立即交回，否则最多维持 19 交易日。
6. 逐只止盈（14:54）：1/4 月外，当日涨幅 ≥ 7% 且最高价比现价高 ≥ 2% 整只卖出，
   当日不再买回，次日照常参与轮动。

本模块同时作为纯领域规则（供全市场面板回测复用）与 Backtrader 策略的单一权威实现。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Any

import backtrader as bt
import numpy as np
import pandas as pd

from src.utils.datahub_universe import StockUniverseSnapshot

from ._base import BaseStrategy

_CHINEXT_20PCT_START = pd.Timestamp("2020-08-24")
_PRICE_TICK = Decimal("0.01")
SHENWAN_FIN_RE_INDUSTRIES = frozenset({"银行", "非银行金融", "综合金融", "房地产"})


@dataclass(frozen=True, slots=True)
class SmallCapParams:
	"""V3 策略参数契约。"""

	# 一、账户结构
	tranche_count: int = 5
	stock_num: int = 30
	pool_num: int = 100
	# 二、硬性过滤与四因子打分
	min_cap: float = 5.0
	max_cap: float = 100.0
	min_price: float = 1.0
	listing_days: int = 375
	main_board_only: bool = True
	exclude_prev_limit: bool = True
	cap_basis: str = "total"
	cap_w: float = 1.0
	mom_w: float = -0.08
	vol_w: float = -0.25
	rsrs_w: float = 0.30
	mom_days: int = 20
	vol_days: int = 20
	rsrs_days: int = 18
	rsrs_r2_weighted: bool = False
	# 三、仓位与加仓节奏
	pos: float = 1.0
	max_daily_add: float = 0.20
	clear_tranches_on_zero: bool = True
	# 四、五道常规风控（T-1 收盘口径）
	market_guard: bool = True
	guard_nhnl: float = -30.0
	guard_nhnl_ma_days: int = 8
	guard_rel: float = -0.0105
	guard_rel_days: int = 20
	guard_limit_up: int = 33
	guard_pos: float = 0.70
	turnover_guard: bool = True
	turnover_top_n: int = 50
	turnover_ret_days: int = 10
	turnover_top_threshold: float = -0.097
	turnover_bottom_threshold: float = -0.005
	drawdown_guard: bool = True
	account_dd_threshold: float = -0.10
	pool_ret_days: int = 10
	pool_ret_threshold: float = -0.06
	nikkei_guard: bool = True
	nikkei_ret_days: int = 10
	nikkei_ma_days: int = 10
	nikkei_threshold: float = -0.06
	avoid_months: tuple[int, ...] = (1, 4)
	# 五、恐慌层（T-1 中证 1000 收盘口径）
	panic_enabled: bool = True
	panic_pos: float = 1.0
	panic_dd_days: int = 250
	panic_dd_threshold: float = -0.20
	panic_ret_threshold: float = 0.03
	panic_max_days: int = 19
	panic_override_avoid_months: bool = False
	# 六、逐只止盈（14:54）
	take_profit_enabled: bool = True
	take_profit_gain: float = 0.07
	take_profit_pullback: float = 0.02
	# 七、V4 微盘择时增强（micro_cap_timing_plus，默认关闭保持 V3 完全兼容）
	micro_timing_enabled: bool = False
	micro_timing_off_pos: float = 0.0
	micro_bottom_panic_mode: str = "off"  # "off" | "replace" | "union"
	micro_bottom_bypass_ramp: bool = False
	# 八、V5 申万宏源质量/价值/行业上限/红利防御增强（默认关闭保持 V3/V4 完全兼容）
	quality_profit_filter: bool = False
	quality_shenwan_filter: bool = False
	quality_drop_pct: float = 0.20
	value_w: float = 0.0
	value_top_pct: float = 1.0
	industry_max_pct: float = 1.0
	dividend_idle_mode: str = "off"  # "off" | "always" | "ma20"
	dividend_idle_cap: float = 1.0
	# 九、V3.1 放量低位二阶段筛选（选完 stock_num 后再按放量低位分从高到低保留前 80%，默认关闭）
	vol_low_filter_enabled: bool = False
	vol_low_keep_ratio: float = 0.80
	vol_low_keep_num: int | None = None
	vol_low_vol_days: int = 20
	vol_low_keep_highest: bool = True


def small_cap_v3_1_params(base: SmallCapParams | None = None) -> SmallCapParams:
	"""返回 Small Cap V3.1 预设：在基础选股选出 30 只后再按放量低位分从高到低保留前 24 只。"""
	return replace(
		base or SmallCapParams(),
		vol_low_filter_enabled=True,
		vol_low_keep_ratio=0.80,
		vol_low_keep_num=24,
		vol_low_vol_days=20,
		vol_low_keep_highest=True,
	)


def small_cap_v5_v3_params(base: SmallCapParams | None = None) -> SmallCapParams:
	"""返回 Small Cap V5 旗舰高收益单账本预设（V3 风控 + 申万价值打分 + 行业 15% 上限）。"""
	return replace(base or SmallCapParams(), value_w=0.25, industry_max_pct=0.15)


def small_cap_v5_c2_params(base: SmallCapParams | None = None) -> SmallCapParams:
	"""返回 Small Cap V5 低回撤微盘择时子账本预设（V4_C2 择时 + 申万价值打分 + 行业 15% 上限）。"""
	return replace(
		base or SmallCapParams(),
		market_guard=False,
		turnover_guard=False,
		drawdown_guard=False,
		nikkei_guard=False,
		avoid_months=(),
		panic_enabled=False,
		micro_timing_enabled=True,
		micro_timing_off_pos=0.0,
		micro_bottom_bypass_ramp=True,
		value_w=0.25,
		industry_max_pct=0.15,
	)


@dataclass(frozen=True, slots=True)
class SmallCapRiskInputs:
	"""单日决策所需的全部 T-1 收盘风控输入与当日月份。"""

	month: int
	nhnl_ma: float | None = None
	zz1000_rel_hs300: float | None = None
	limit_up_count: float | None = None
	turnover_top_ret: float | None = None
	turnover_bottom_ret: float | None = None
	account_drawdown: float | None = None
	pool_ret: float | None = None
	nikkei_ret_ma: float | None = None
	zz1000_dd250: float | None = None
	zz1000_ret1: float | None = None
	micro_timing_pos: float | None = None
	micro_bottom_active: bool = False
	micro_bottom_episode: int = 0
	micro_top_active: bool = False


@dataclass(frozen=True, slots=True)
class SmallCapExposureDecision:
	"""单日风控、恐慌层与加仓限速的综合仓位决策。"""

	regular_pos: float
	target_exposure: float
	panic_active: bool
	panic_days_held: int
	mode: str
	guards: dict[str, float]


def _is_finite(value: float | None) -> bool:
	return value is not None and isinstance(value, (int, float, np.number)) and math.isfinite(float(value))


def limit_rate_for_code(
	code: str,
	*,
	is_st: bool = False,
	trade_date: pd.Timestamp | None = None,
) -> Decimal:
	"""返回 A 股板块对应的涨跌停幅度（与交易所规则一致）。"""
	normalized = str(code).upper()
	if normalized.endswith(".BJ") or normalized.startswith(("4", "8", "9")):
		return Decimal("0.30")
	if normalized.startswith("688"):
		return Decimal("0.20")
	if normalized.startswith("30"):
		if trade_date is None or pd.Timestamp(trade_date).normalize() >= _CHINEXT_20PCT_START:
			return Decimal("0.20")
	if is_st:
		return Decimal("0.05")
	return Decimal("0.10")


def _calc_limit_prices(
	code: str,
	pre_close: float,
	*,
	is_st: bool = False,
	trade_date: pd.Timestamp | None = None,
) -> tuple[Decimal, Decimal]:
	base = Decimal(str(pre_close))
	rate = limit_rate_for_code(code, is_st=is_st, trade_date=trade_date)
	up = (base * (Decimal("1") + rate)).quantize(_PRICE_TICK, rounding=ROUND_HALF_UP)
	down = (base * (Decimal("1") - rate)).quantize(_PRICE_TICK, rounding=ROUND_HALF_UP)
	return up, down


def is_limit_up_price(
	code: str,
	pre_close: float,
	price: float,
	*,
	is_st: bool = False,
	trade_date: pd.Timestamp | None = None,
) -> bool:
	"""判断价格是否达到或超过涨停价。"""
	if not (_is_finite(pre_close) and _is_finite(price) and pre_close > 0 and price > 0):
		return False
	up, _ = _calc_limit_prices(code, float(pre_close), is_st=is_st, trade_date=trade_date)
	return Decimal(str(float(price))) >= up


def is_limit_down_price(
	code: str,
	pre_close: float,
	price: float,
	*,
	is_st: bool = False,
	trade_date: pd.Timestamp | None = None,
) -> bool:
	"""判断价格是否达到或低于跌停价。"""
	if not (_is_finite(pre_close) and _is_finite(price) and pre_close > 0 and price > 0):
		return False
	_, down = _calc_limit_prices(code, float(pre_close), is_st=is_st, trade_date=trade_date)
	return Decimal(str(float(price))) <= down


def is_limit_move_price(
	code: str,
	pre_close: float,
	price: float,
	*,
	is_st: bool = False,
	trade_date: pd.Timestamp | None = None,
) -> bool:
	"""判断价格是否触及涨停或跌停。"""
	if not (_is_finite(pre_close) and _is_finite(price) and pre_close > 0 and price > 0):
		return True
	up, down = _calc_limit_prices(code, float(pre_close), is_st=is_st, trade_date=trade_date)
	cur = Decimal(str(float(price)))
	return cur >= up or cur <= down


def compute_rsrs_slope(
	low: np.ndarray | pd.Series,
	high: np.ndarray | pd.Series,
	*,
	r2_weighted: bool = False,
) -> float:
	"""计算单个窗口的 RSRS OLS 回归斜率 ``cov(low, high) / var(low)``。"""
	x = np.asarray(low, dtype=float)
	y = np.asarray(high, dtype=float)
	if x.size < 2 or x.size != y.size or not (np.isfinite(x).all() and np.isfinite(y).all()):
		return float("nan")
	dx = x - x.mean()
	dy = y - y.mean()
	var_x = float(np.dot(dx, dx))
	if var_x <= 0.0:
		return float("nan")
	cov_xy = float(np.dot(dx, dy))
	beta = cov_xy / var_x
	if not r2_weighted:
		return beta
	var_y = float(np.dot(dy, dy))
	if var_y <= 0.0:
		return 0.0
	r2 = (cov_xy * cov_xy) / (var_x * var_y)
	return beta * r2


def compute_vol_low_score(
	amount: float,
	prev_amounts: np.ndarray | pd.Series,
	high: float,
	low: float,
	close: float,
	*,
	pre_close: float | None = None,
	pct_chg: float | None = None,
) -> float:
	"""计算单只标的在信号日 T-1 的 V3.1 放量低位分数：``20日量比 × (1 - 日内位置)``。

	- 20 日量比 = 当日成交额 ÷ 前 N 个交易日成交额均值（不含当日）
	- 日内位置 = (收盘 - 当日最低) ÷ (当日最高 - 当日最低)；若最高 == 最低，按涨跌取 1(涨)/0(跌)/0.5(平)
	"""
	if not (
		_is_finite(amount)
		and float(amount) > 0.0
		and _is_finite(high)
		and _is_finite(low)
		and _is_finite(close)
	):
		return float("nan")
	prev = np.asarray(prev_amounts, dtype=float)
	prev = prev[np.isfinite(prev) & (prev > 0.0)]
	if prev.size == 0:
		return float("nan")
	mean_prev = float(prev.mean())
	if not (math.isfinite(mean_prev) and mean_prev > 0.0):
		return float("nan")
	vol_ratio = float(amount) / mean_prev

	h, l, c = float(high), float(low), float(close)
	span = h - l
	if span > 1e-12:
		intraday_pos = max(0.0, min(1.0, (c - l) / span))
	elif span >= -1e-12:
		if _is_finite(pct_chg):
			delta = float(pct_chg)
		elif _is_finite(pre_close) and float(pre_close) > 0.0:
			delta = c - float(pre_close)
		else:
			delta = 0.0
		if delta > 1e-12:
			intraday_pos = 1.0
		elif delta < -1e-12:
			intraday_pos = 0.0
		else:
			intraday_pos = 0.5
	else:
		return float("nan")
	return vol_ratio * (1.0 - intraday_pos)


def compute_vol_low_score_panel(
	amount: pd.DataFrame,
	high: pd.DataFrame,
	low: pd.DataFrame,
	close: pd.DataFrame,
	*,
	pre_close: pd.DataFrame | None = None,
	pct_chg: pd.DataFrame | None = None,
	vol_days: int = 20,
) -> pd.DataFrame:
	"""向量化计算全市场逐日 V3.1 放量低位分数矩阵（第 ``d`` 行严格仅含截至 ``d`` 日收盘信息）。"""
	window = max(int(vol_days), 1)
	amt_pos = amount.where(amount > 0.0)
	prev_mean = amt_pos.shift(1).rolling(window, min_periods=1).mean()
	vol_ratio = amt_pos.div(prev_mean.where(prev_mean > 0.0))

	h_arr = high.to_numpy(dtype=float)
	l_arr = low.to_numpy(dtype=float)
	c_arr = close.to_numpy(dtype=float)
	span = h_arr - l_arr
	valid_hlc = np.isfinite(h_arr) & np.isfinite(l_arr) & np.isfinite(c_arr)
	has_span = valid_hlc & (span > 1e-12)
	flat_bar = valid_hlc & (span <= 1e-12) & (span >= -1e-12)

	intraday_pos = np.full(c_arr.shape, np.nan, dtype=float)
	with np.errstate(divide="ignore", invalid="ignore"):
		raw_pos = np.where(has_span, (c_arr - l_arr) / span, np.nan)
	intraday_pos = np.where(has_span, np.clip(raw_pos, 0.0, 1.0), intraday_pos)

	if flat_bar.any():
		if pct_chg is not None:
			delta = pct_chg.reindex_like(close).to_numpy(dtype=float)
		elif pre_close is not None:
			pc = pre_close.reindex_like(close).to_numpy(dtype=float)
			delta = np.where(np.isfinite(pc) & (pc > 0.0), c_arr - pc, np.nan)
		else:
			delta = np.zeros_like(c_arr)
		flat_val = np.where(
			np.isfinite(delta) & (delta > 1e-12),
			1.0,
			np.where(np.isfinite(delta) & (delta < -1e-12), 0.0, 0.5),
		)
		intraday_pos = np.where(flat_bar, flat_val, intraday_pos)

	score_arr = vol_ratio.to_numpy(dtype=float) * (1.0 - intraday_pos)
	return pd.DataFrame(score_arr, index=close.index, columns=close.columns)


def _mad_zscore(series: pd.Series) -> pd.Series:
	"""截面 MAD 去极值 + Z-score 标准化（遵循申万宏源价值因子预处理规范）。"""
	vals = pd.to_numeric(series, errors="coerce").astype(float)
	finite = vals[np.isfinite(vals)]
	if finite.size < 2:
		return pd.Series(np.nan, index=series.index, dtype=float)
	med = float(finite.median())
	mad = float((finite - med).abs().median())
	if mad > 0.0:
		bound = 5.0 * mad
		clipped = vals.clip(lower=med - bound, upper=med + bound)
	else:
		clipped = vals
	std = float(clipped.std(ddof=1))
	if not (math.isfinite(std) and std > 0.0):
		return pd.Series(0.0, index=series.index, dtype=float).where(vals.notna())
	return (clipped - float(clipped.mean())) / std


def compute_shenwan_value_score(
	ep: pd.Series,
	dv: pd.Series,
	fcf_yield: pd.Series,
	industry: pd.Series | None = None,
) -> pd.Series:
	"""申万宏源价值三因子合成：EP(1/PE_TTM)、股息率、自由现金流率 MAD 去极值标准化后等权。

	银行、非银行金融、房地产行业仅由 EP 与股息率等权合成（剔除自由现金流率）。
	"""
	z_ep = _mad_zscore(ep)
	z_dv = _mad_zscore(dv)
	z_fcf = _mad_zscore(fcf_yield)
	if industry is not None:
		ind_aligned = industry.reindex(ep.index)
		is_fin_re = ind_aligned.isin(SHENWAN_FIN_RE_INDUSTRIES)
		z_fcf = z_fcf.where(~is_fin_re, np.nan)
	stacked = pd.concat([z_ep.rename("ep"), z_dv.rename("dv"), z_fcf.rename("fcf")], axis=1)
	valid_cnt = stacked.notna().sum(axis=1)
	# 至少具备 2 个有效子因子才输出复合价值分，避免单因子噪音主导
	return stacked.mean(axis=1, skipna=True).where(valid_cnt >= 2)


def apply_shenwan_quality_filter(
	frame: pd.DataFrame,
	*,
	require_profit: bool = True,
	apply_union_drop: bool = True,
	drop_pct: float = 0.20,
) -> pd.Series:
	"""申万宏源两层质量反向剔除（PIT 截面口径）。

	1. 剔除 TTM 归母净利润 <= 0（含缺失）；
	2. 在剩余样本中剔除过去 12 季度 ROE_TTM 均值后 20% ∪ ROE 波动率前 20% ∪ 盈利质量后 20%。
	"""
	keep = pd.Series(True, index=frame.index, dtype=bool)
	if require_profit:
		prof = pd.to_numeric(frame["profit_ttm"], errors="coerce")
		keep &= prof.notna() & (prof > 0.0)
	if apply_union_drop and keep.any():
		sub = frame.loc[keep]
		roe_m = pd.to_numeric(sub["roe_12q_mean"], errors="coerce")
		roe_s = pd.to_numeric(sub["roe_12q_std"], errors="coerce")
		eq = pd.to_numeric(sub["earnings_quality"], errors="coerce")
		valid_sub = roe_m.notna() & roe_s.notna() & eq.notna()
		if valid_sub.sum() >= 5:
			q_roe_low = float(roe_m[valid_sub].quantile(drop_pct))
			q_std_high = float(roe_s[valid_sub].quantile(1.0 - drop_pct))
			q_eq_low = float(eq[valid_sub].quantile(drop_pct))
			pass_layer2 = (
				valid_sub
				& (roe_m > q_roe_low)
				& (roe_s < q_std_high)
				& (eq > q_eq_low)
			)
		else:
			pass_layer2 = valid_sub
		layer2_full = pd.Series(False, index=frame.index, dtype=bool)
		layer2_full.loc[pass_layer2.index] = pass_layer2
		keep &= layer2_full
	return keep


def score_small_cap_v3_pool(candidates: pd.DataFrame, params: SmallCapParams) -> pd.DataFrame:
	"""对候选股票池做池内百分位加权打分，按分数降序返回前 ``stock_num`` 只（支持 V5 价值打分与行业上限）。

	输入表须含 ``code``、``cap``、``mom``、``vol``、``rsrs`` 列；启用 V5 价值/行业上限时可附加 ``value``、``industry`` 列。
	"""
	if candidates.empty:
		return pd.DataFrame(columns=["cap", "mom", "vol", "rsrs", "score"])
	required = ["code", "cap", "mom", "vol", "rsrs"]
	use_value = params.value_w != 0.0 and "value" in candidates.columns
	if use_value:
		required.append("value")
	frame = candidates.dropna(subset=required).copy()
	if frame.empty:
		return pd.DataFrame(columns=["cap", "mom", "vol", "rsrs", "score"])
	score = (
		params.cap_w * (-frame["cap"]).rank(pct=True)
		+ params.mom_w * frame["mom"].rank(pct=True)
		+ params.vol_w * frame["vol"].rank(pct=True)
		+ params.rsrs_w * frame["rsrs"].rank(pct=True)
	)
	if use_value:
		score = score + params.value_w * frame["value"].rank(pct=True)
	frame["score"] = score
	ranked = frame.sort_values(["score", "cap", "code"], ascending=[False, True, True])
	if params.industry_max_pct < 1.0 and "industry" in ranked.columns:
		max_per_ind = max(1, int(math.floor(params.stock_num * params.industry_max_pct + 1e-9)))
		chosen_idx: list[int] = []
		ind_counts: dict[str, int] = {}
		for pos_idx, ind_val in enumerate(ranked["industry"].tolist()):
			if len(chosen_idx) >= params.stock_num:
				break
			ind_str = str(ind_val).strip() if pd.notna(ind_val) else ""
			if ind_str:
				if ind_counts.get(ind_str, 0) >= max_per_ind:
					continue
				ind_counts[ind_str] = ind_counts.get(ind_str, 0) + 1
			chosen_idx.append(pos_idx)
		ranked = ranked.iloc[chosen_idx]
	else:
		ranked = ranked.head(params.stock_num)
	if params.vol_low_filter_enabled and not ranked.empty:
		if "vol_low_score" not in ranked.columns:
			raise ValueError("启用 V3.1 放量低位二阶段筛选需要提供 vol_low_score 列")
		if params.vol_low_keep_num is not None and int(params.vol_low_keep_num) > 0:
			keep_n = min(len(ranked), int(params.vol_low_keep_num))
		else:
			keep_n = min(len(ranked), max(1, int(round(len(ranked) * float(params.vol_low_keep_ratio)))))
		ranked = ranked.sort_values(
			["vol_low_score", "score", "cap", "code"],
			ascending=[not params.vol_low_keep_highest, False, True, True],
			na_position="last",
		).head(keep_n)
	return ranked.set_index("code")


def evaluate_regular_risk(inputs: SmallCapRiskInputs, params: SmallCapParams) -> tuple[float, dict[str, float]]:
	"""评估五道常规风控（均基于 T-1 收盘输入及当日月份），返回 ``(min_pos, breakdown)``。"""
	guards: dict[str, float] = {}

	# 1. 市场风控 -> 70%
	market_pos = params.pos
	if (
		params.market_guard
		and _is_finite(inputs.nhnl_ma)
		and _is_finite(inputs.zz1000_rel_hs300)
		and _is_finite(inputs.limit_up_count)
		and float(inputs.nhnl_ma) <= params.guard_nhnl
		and float(inputs.zz1000_rel_hs300) <= params.guard_rel
		and float(inputs.limit_up_count) <= params.guard_limit_up
	):
		market_pos = params.guard_pos
	guards["market"] = market_pos

	# 2. 成交额强弱风控 -> 0%
	turnover_pos = params.pos
	if (
		params.turnover_guard
		and _is_finite(inputs.turnover_top_ret)
		and _is_finite(inputs.turnover_bottom_ret)
		and float(inputs.turnover_top_ret) <= params.turnover_top_threshold
		and float(inputs.turnover_bottom_ret) <= params.turnover_bottom_threshold
	):
		turnover_pos = 0.0
	guards["turnover"] = turnover_pos

	# 3. 小盘回撤风控 -> 0%
	drawdown_pos = params.pos
	if (
		params.drawdown_guard
		and _is_finite(inputs.account_drawdown)
		and _is_finite(inputs.pool_ret)
		and float(inputs.account_drawdown) <= params.account_dd_threshold
		and float(inputs.pool_ret) <= params.pool_ret_threshold
	):
		drawdown_pos = 0.0
	guards["drawdown"] = drawdown_pos

	# 4. 日经闸门 -> 0%
	nikkei_pos = params.pos
	if (
		params.nikkei_guard
		and _is_finite(inputs.nikkei_ret_ma)
		and float(inputs.nikkei_ret_ma) <= params.nikkei_threshold
	):
		nikkei_pos = 0.0
	guards["nikkei"] = nikkei_pos

	# 5. 月份回避 -> 0%
	month_pos = 0.0 if inputs.month in params.avoid_months else params.pos
	guards["month"] = month_pos

	# 6. V4 微盘择时门控（仅启用时生效；未启用或输入缺失保持满仓）
	micro_pos = params.pos
	if (
		params.micro_timing_enabled
		and _is_finite(inputs.micro_timing_pos)
		and float(inputs.micro_timing_pos) <= 0.0
	):
		micro_pos = max(0.0, min(params.pos, float(params.micro_timing_off_pos)))
	guards["micro_timing"] = micro_pos

	return min(guards.values()), guards


def is_panic_triggered(inputs: SmallCapRiskInputs, params: SmallCapParams) -> bool:
	"""判断 T-1 收盘中证 1000 是否满足恐慌深跌后的首根大阳线条件。"""
	return (
		params.panic_enabled
		and _is_finite(inputs.zz1000_dd250)
		and _is_finite(inputs.zz1000_ret1)
		and float(inputs.zz1000_dd250) <= params.panic_dd_threshold
		and float(inputs.zz1000_ret1) >= params.panic_ret_threshold
	)


def check_stock_take_profit(
	day_ret: float,
	high_price: float,
	cur_price: float,
	*,
	month: int,
	params: SmallCapParams,
) -> bool:
	"""逐只止盈检查（14:54）：1/4 月外，当日涨幅 ≥ 7% 且最高价比现价高 ≥ 2%。"""
	if not params.take_profit_enabled or month in params.avoid_months:
		return False
	if not (_is_finite(day_ret) and _is_finite(high_price) and _is_finite(cur_price) and cur_price > 0):
		return False
	pullback = float(high_price) / float(cur_price) - 1.0
	return float(day_ret) >= params.take_profit_gain and pullback >= params.take_profit_pullback


@dataclass
class SmallCapState:
	"""Small Cap V3 五份错峰队列、仓位爬坡、恐慌层与收盘峰值状态机。"""

	params: SmallCapParams
	tranches: deque[tuple[str, ...]] = field(init=False)
	current_exposure: float = 0.0
	panic_active: bool = False
	panic_days_held: int = 0
	consumed_micro_bottom_episode: int = 0
	peak_equity: float | None = None
	last_close_equity: float | None = None

	def __post_init__(self) -> None:
		if self.params.micro_bottom_panic_mode not in {"off", "replace", "union"}:
			raise ValueError(f"不支持的 micro_bottom_panic_mode: {self.params.micro_bottom_panic_mode}")
		if self.params.dividend_idle_mode not in {"off", "always", "ma20"}:
			raise ValueError(f"不支持的 dividend_idle_mode: {self.params.dividend_idle_mode}")
		self.tranches = deque(maxlen=max(int(self.params.tranche_count), 1))

	def account_drawdown(self) -> float | None:
		"""返回截至上一交易日收盘的账户回撤（不含盘中峰值）。"""
		if self.peak_equity is None or self.last_close_equity is None or self.peak_equity <= 0:
			return None
		return self.last_close_equity / self.peak_equity - 1.0

	def update_eod_peak(self, close_equity: float) -> None:
		"""15:01 收盘后更新账户净值与历史峰值。"""
		if not _is_finite(close_equity) or close_equity <= 0:
			return
		equity = float(close_equity)
		self.last_close_equity = equity
		if self.peak_equity is None or equity > self.peak_equity:
			self.peak_equity = equity

	def step_exposure(self, inputs: SmallCapRiskInputs) -> SmallCapExposureDecision:
		"""推进当日风控、恐慌接管/交回与加仓限速，返回当日目标仓位。"""
		params = self.params
		regular_pos, guards = evaluate_regular_risk(inputs, params)
		in_avoid_month = inputs.month in params.avoid_months
		panic_allowed = not in_avoid_month or params.panic_override_avoid_months

		bypass_ramp = False
		if self.panic_active:
			if regular_pos > 0.0:
				self.panic_active = False
				self.panic_days_held = 0
				desired = regular_pos
				mode = "panic_handback"
			elif not panic_allowed:
				self.panic_active = False
				self.panic_days_held = 0
				desired = 0.0
				mode = "avoid_month"
			elif self.panic_days_held >= params.panic_max_days:
				self.panic_active = False
				self.panic_days_held = 0
				desired = 0.0
				mode = "panic_expired"
			else:
				self.panic_days_held += 1
				desired = params.panic_pos
				bypass_ramp = True
				mode = "panic_hold"
		elif regular_pos == 0.0 and panic_allowed:
			v3_trig = params.micro_bottom_panic_mode in ("off", "union") and is_panic_triggered(inputs, params)
			micro_trig = (
				params.micro_bottom_panic_mode in ("replace", "union")
				and int(inputs.micro_bottom_episode) > 0
				and int(inputs.micro_bottom_episode) != self.consumed_micro_bottom_episode
			)
			if v3_trig or micro_trig:
				self.panic_active = True
				self.panic_days_held = 1
				desired = params.panic_pos
				bypass_ramp = True
				if micro_trig:
					self.consumed_micro_bottom_episode = int(inputs.micro_bottom_episode)
				mode = "panic_trigger" if v3_trig else "micro_bottom_trigger"
			else:
				desired = regular_pos
				mode = "regular"
		else:
			desired = regular_pos
			if (
				params.micro_bottom_bypass_ramp
				and inputs.micro_bottom_active
				and not in_avoid_month
				and desired > self.current_exposure
			):
				bypass_ramp = True
				mode = "micro_bottom_boost"
			else:
				mode = "regular"

		if bypass_ramp or desired < self.current_exposure:
			target_exposure = desired
		elif params.max_daily_add is not None and params.max_daily_add > 0:
			target_exposure = min(desired, self.current_exposure + params.max_daily_add)
		else:
			target_exposure = desired

		target_exposure = max(0.0, min(1.0, float(target_exposure)))
		self.current_exposure = target_exposure
		return SmallCapExposureDecision(
			regular_pos=regular_pos,
			target_exposure=target_exposure,
			panic_active=self.panic_active,
			panic_days_held=self.panic_days_held,
			mode=mode,
			guards=guards,
		)

	def update_tranches(self, selected: list[str], exposure: float) -> dict[str, float]:
		"""推进 1/5 子组合并返回合并后的选股目标权重（已乘以 ``exposure``）。"""
		if exposure <= 0.0:
			if self.params.clear_tranches_on_zero:
				self.tranches.clear()
			return {}
		if selected:
			self.tranches.append(tuple(selected))
		if not self.tranches:
			return {}
		tranche_share = 1.0 / len(self.tranches)
		weights: dict[str, float] = {}
		for slot in self.tranches:
			if not slot:
				continue
			per_stock = tranche_share / len(slot)
			for code in slot:
				weights[code] = weights.get(code, 0.0) + per_stock
		return {code: weight * exposure for code, weight in weights.items()}


class SmallCapPandasData(bt.feeds.PandasData):
	"""增加 ``amount`` 列的日线数据源。"""

	lines = ("amount",)
	params = (("amount", -1),)


class SmallCapStrategy(BaseStrategy):
	"""Small Cap V3 五份错峰小市值轮动 + 五道风控 + 恐慌层 + 个股止盈 Backtrader 策略。

	``universe_snapshot`` / ``universe_snapshots`` 需由调用方按交易日提供。
	可选传入 ``market_factors``（索引为日期，支持 ``nhnl``/``nhnl_ma8``、``limit_up_count``、
	``turnover_top_ret``、``turnover_bottom_ret``、``pool_ret``、``nikkei_ret_ma`` 列）
	以及指数/ETF 数据源（中证 1000、沪深 300、日经 ETF）。
	"""

	_name = "SmallCap"
	params = (
		("tranche_count", 5),
		("stock_num", 30),
		("pool_num", 100),
		("min_cap", 5.0),
		("max_cap", 100.0),
		("min_price", 1.0),
		("listing_days", 375),
		("rebalance_days", 1),
		("main_board_only", True),
		("exclude_prev_limit", True),
		("cap_basis", "total"),
		("cap_w", 1.0),
		("mom_w", -0.08),
		("vol_w", -0.25),
		("rsrs_w", 0.30),
		("mom_days", 20),
		("vol_days", 20),
		("rsrs_days", 18),
		("rsrs_r2_weighted", False),
		("pos", 1.0),
		("max_daily_add", 0.20),
		("clear_tranches_on_zero", True),
		("market_guard", True),
		("guard_nhnl", -30.0),
		("guard_nhnl_ma_days", 8),
		("guard_rel", -0.0105),
		("guard_rel_days", 20),
		("guard_days", None),  # 兼容旧参数名，优先级低于显式 guard_rel_days 改动
		("guard_limit_up", 33),
		("guard_pos", 0.70),
		("turnover_guard", True),
		("turnover_top_n", 50),
		("turnover_ret_days", 10),
		("turnover_top_threshold", -0.097),
		("turnover_bottom_threshold", -0.005),
		("drawdown_guard", True),
		("account_dd_threshold", -0.10),
		("pool_ret_days", 10),
		("pool_ret_threshold", -0.06),
		("nikkei_guard", True),
		("nikkei_ret_days", 10),
		("nikkei_ma_days", 10),
		("nikkei_threshold", -0.06),
		("avoid_months", (1, 4)),
		("panic_enabled", True),
		("panic_pos", 1.0),
		("panic_dd_days", 250),
		("panic_dd_threshold", -0.20),
		("panic_ret_threshold", 0.03),
		("panic_max_days", 19),
		("panic_override_avoid_months", False),
		("take_profit_enabled", True),
		("take_profit_gain", 0.07),
		("take_profit_pullback", 0.02),
		("micro_timing_enabled", False),
		("micro_timing_off_pos", 0.0),
		("micro_bottom_panic_mode", "off"),
		("micro_bottom_bypass_ramp", False),
		("vol_low_filter_enabled", False),
		("vol_low_keep_ratio", 0.80),
		("vol_low_keep_num", None),
		("vol_low_vol_days", 20),
		("vol_low_keep_highest", True),
		("use_prev_bar_signals", True),
		("universe_snapshot", None),
		("universe_snapshots", None),
		("backtest_start_date", None),
		("market_factors", None),
		("zz1000_name", "000852.SH"),
		("hs300_name", "000300.SH"),
		("nikkei_name", "513520.SH"),
		("min_trade_value_pct", 0.005),
		("print_log", False),
	)

	def __init__(self) -> None:
		super().__init__()
		snapshot = self.p.universe_snapshot
		self.snapshots = self._normalize_snapshots(self.p.universe_snapshots)
		if not self.snapshots and not isinstance(snapshot, StockUniverseSnapshot):
			raise ValueError("SmallCapStrategy 需要 universe_snapshot 或按调仓日提供的 universe_snapshots")
		self.snapshot = snapshot
		self.data_by_name = {data._name: data for data in self.datas}
		self._non_stock_names = {self.p.zz1000_name, self.p.hs300_name, self.p.nikkei_name}
		self._tradable_names = set(snapshot.stocks["code"]) if isinstance(snapshot, StockUniverseSnapshot) else set()
		self.rebalance_history: list[dict] = []
		self.market_factors = self._normalize_market_factors(self.p.market_factors)
		rel_days = int(self.p.guard_days) if self.p.guard_days is not None else int(self.p.guard_rel_days)
		self.v3_params = SmallCapParams(
			tranche_count=int(self.p.tranche_count),
			stock_num=int(self.p.stock_num),
			pool_num=int(self.p.pool_num),
			min_cap=float(self.p.min_cap),
			max_cap=float(self.p.max_cap),
			min_price=float(self.p.min_price),
			listing_days=int(self.p.listing_days),
			main_board_only=bool(self.p.main_board_only),
			exclude_prev_limit=bool(self.p.exclude_prev_limit),
			cap_basis=str(self.p.cap_basis),
			cap_w=float(self.p.cap_w),
			mom_w=float(self.p.mom_w),
			vol_w=float(self.p.vol_w),
			rsrs_w=float(self.p.rsrs_w),
			mom_days=int(self.p.mom_days),
			vol_days=int(self.p.vol_days),
			rsrs_days=int(self.p.rsrs_days),
			rsrs_r2_weighted=bool(self.p.rsrs_r2_weighted),
			pos=float(self.p.pos),
			max_daily_add=float(self.p.max_daily_add) if self.p.max_daily_add is not None else 0.0,
			clear_tranches_on_zero=bool(self.p.clear_tranches_on_zero),
			market_guard=bool(self.p.market_guard),
			guard_nhnl=float(self.p.guard_nhnl),
			guard_nhnl_ma_days=int(self.p.guard_nhnl_ma_days),
			guard_rel=float(self.p.guard_rel),
			guard_rel_days=rel_days,
			guard_limit_up=int(self.p.guard_limit_up),
			guard_pos=float(self.p.guard_pos),
			turnover_guard=bool(self.p.turnover_guard),
			turnover_top_n=int(self.p.turnover_top_n),
			turnover_ret_days=int(self.p.turnover_ret_days),
			turnover_top_threshold=float(self.p.turnover_top_threshold),
			turnover_bottom_threshold=float(self.p.turnover_bottom_threshold),
			drawdown_guard=bool(self.p.drawdown_guard),
			account_dd_threshold=float(self.p.account_dd_threshold),
			pool_ret_days=int(self.p.pool_ret_days),
			pool_ret_threshold=float(self.p.pool_ret_threshold),
			nikkei_guard=bool(self.p.nikkei_guard),
			nikkei_ret_days=int(self.p.nikkei_ret_days),
			nikkei_ma_days=int(self.p.nikkei_ma_days),
			nikkei_threshold=float(self.p.nikkei_threshold),
			avoid_months=tuple(int(m) for m in self.p.avoid_months),
			panic_enabled=bool(self.p.panic_enabled),
			panic_pos=float(self.p.panic_pos),
			panic_dd_days=int(self.p.panic_dd_days),
			panic_dd_threshold=float(self.p.panic_dd_threshold),
			panic_ret_threshold=float(self.p.panic_ret_threshold),
			panic_max_days=int(self.p.panic_max_days),
			panic_override_avoid_months=bool(self.p.panic_override_avoid_months),
			take_profit_enabled=bool(self.p.take_profit_enabled),
			take_profit_gain=float(self.p.take_profit_gain),
			take_profit_pullback=float(self.p.take_profit_pullback),
			micro_timing_enabled=bool(self.p.micro_timing_enabled),
			micro_timing_off_pos=float(self.p.micro_timing_off_pos),
			micro_bottom_panic_mode=str(self.p.micro_bottom_panic_mode),
			micro_bottom_bypass_ramp=bool(self.p.micro_bottom_bypass_ramp),
			vol_low_filter_enabled=bool(self.p.vol_low_filter_enabled),
			vol_low_keep_ratio=float(self.p.vol_low_keep_ratio),
			vol_low_keep_num=int(self.p.vol_low_keep_num) if self.p.vol_low_keep_num is not None else None,
			vol_low_vol_days=int(self.p.vol_low_vol_days),
			vol_low_keep_highest=bool(self.p.vol_low_keep_highest),
		)
		self.state = SmallCapState(self.v3_params)

	def next(self) -> None:
		day_date = self.datas[0].datetime.date(0)
		day = pd.Timestamp(day_date).normalize()
		if self.p.backtest_start_date is not None and day < pd.Timestamp(self.p.backtest_start_date).normalize():
			return
		try:
			if self._has_pending_orders():
				return
			# 14:54 逐只止盈检查（先于 14:55 调仓执行）
			take_profit_exits = self._run_take_profit(day_date.month)

			self.rebalance_counter += 1
			if self.rebalance_counter < int(self.p.rebalance_days):
				return
			self.rebalance_counter = 0

			self.snapshot = self._snapshot_for_date()
			self._tradable_names = set(self.snapshot.stocks["code"]) - self._non_stock_names

			selected, scores, pool_ret = self._pick(day)
			risk_inputs = self._build_risk_inputs(day, pool_ret)
			decision = self.state.step_exposure(risk_inputs)
			active_weights = self.state.update_tranches(selected, decision.target_exposure)
			for code in take_profit_exits:
				active_weights.pop(code, None)

			target_weights = self._target_weights(active_weights)
			self._rebalance(target_weights, skip_close=take_profit_exits)
			self.rebalance_history.append(
				{
					"date": day_date,
					"selected_names": selected,
					"scores": scores,
					"target_weights_by_name": target_weights,
					"exposure": decision.target_exposure,
					"regular_pos": decision.regular_pos,
					"mode": decision.mode,
					"panic_active": decision.panic_active,
					"take_profit_exits": sorted(take_profit_exits),
					"guards": decision.guards,
				}
			)
		finally:
			# 15:01 仅按收盘净值更新历史峰值（供次日回撤风控使用）
			self.state.update_eod_peak(float(self.broker.getvalue()))

	def _signal_ago(self) -> int:
		return -1 if self.p.use_prev_bar_signals else 0

	def _signal_day(self, day: pd.Timestamp) -> pd.Timestamp | None:
		if not self.p.use_prev_bar_signals:
			return day
		if len(self.datas[0]) < 2:
			return None
		return pd.Timestamp(self.datas[0].datetime.date(-1)).normalize()

	def _run_take_profit(self, month: int) -> set[str]:
		if not self.v3_params.take_profit_enabled or month in self.v3_params.avoid_months:
			return set()
		exits: set[str] = set()
		for data in self.datas:
			if data._name in self._non_stock_names:
				continue
			if self.getposition(data).size <= 0 or len(data) < 2:
				continue
			pre_close = float(data.close[-1])
			cur_price = float(data.close[0])
			high_price = float(data.high[0])
			if not (_is_finite(pre_close) and pre_close > 0):
				continue
			day_ret = cur_price / pre_close - 1.0
			if check_stock_take_profit(day_ret, high_price, cur_price, month=month, params=self.v3_params):
				self._track_order(self.close(data=data))
				exits.add(data._name)
		return exits

	def _required_bars(self) -> int:
		params = self.v3_params
		req_list = [params.mom_days + 1, params.vol_days + 1, params.rsrs_days, params.pool_ret_days + 1, 2]
		if params.vol_low_filter_enabled:
			req_list.append(params.vol_low_vol_days + 1)
		base = max(req_list)
		return base + (1 if self.p.use_prev_bar_signals else 0)

	def _frame_for_signal(self, data: bt.feed.DataBase) -> pd.DataFrame:
		count = self._required_bars()
		if len(data) < count:
			return pd.DataFrame()
		ago = self._signal_ago()
		win = count - (1 if ago == -1 else 0)
		close = list(data.close.get(ago=ago, size=win))
		high = list(data.high.get(ago=ago, size=win))
		low = list(data.low.get(ago=ago, size=win))
		cols_dict: dict[str, list[float]] = {"high": high, "low": low, "close": close}
		if self.v3_params.vol_low_filter_enabled and hasattr(data, "amount"):
			cols_dict["amount"] = list(data.amount.get(ago=ago, size=win))
		frame = pd.DataFrame(cols_dict)
		if len(frame) < win or not np.isfinite(frame[["high", "low", "close"]].to_numpy(dtype=float)).all():
			return pd.DataFrame()
		return frame

	def _pick(self, day: pd.Timestamp) -> tuple[list[str], dict[str, float], float | None]:
		params = self.v3_params
		codes = self.snapshot.eligible_codes(
			params.listing_days,
			params.min_cap,
			params.max_cap,
			params.main_board_only,
			min_price=params.min_price,
			cap_basis=params.cap_basis,
		)[: params.pool_num]
		rows = []
		pool_rets: list[float] = []
		sig_day = self._signal_day(day) or day
		for code in codes:
			data = self.data_by_name.get(code)
			if data is None:
				continue
			frame = self._frame_for_signal(data)
			if frame.empty:
				continue
			close = frame["close"]
			price = float(close.iloc[-1])
			if price <= params.min_price:
				continue
			# 池内 10 日收益率（用于小盘回撤风控）
			if len(close) > params.pool_ret_days and close.iloc[-params.pool_ret_days - 1] > 0:
				pool_rets.append(float(price / close.iloc[-params.pool_ret_days - 1] - 1.0))
			if params.exclude_prev_limit and is_limit_move_price(
				code, float(close.iloc[-2]), price, is_st=False, trade_date=sig_day
			):
				continue
			mom_base = float(close.iloc[-params.mom_days - 1])
			if mom_base <= 0:
				continue
			mom = price / mom_base - 1.0
			vol = float(close.pct_change().tail(params.vol_days).std())
			rsrs = compute_rsrs_slope(
				frame["low"].tail(params.rsrs_days),
				frame["high"].tail(params.rsrs_days),
				r2_weighted=params.rsrs_r2_weighted,
			)
			cap = self.snapshot.market_cap_for(code, prefer_total=(params.cap_basis == "total"))
			if not (_is_finite(cap) and _is_finite(mom) and _is_finite(vol) and _is_finite(rsrs)):
				continue
			row_item: dict[str, Any] = {"code": code, "cap": cap, "mom": mom, "vol": vol, "rsrs": rsrs}
			if params.vol_low_filter_enabled:
				if "amount" in frame.columns and len(frame) > params.vol_low_vol_days:
					amt_series = frame["amount"]
					row_item["vol_low_score"] = compute_vol_low_score(
						float(amt_series.iloc[-1]),
						amt_series.iloc[-params.vol_low_vol_days - 1 : -1],
						float(frame["high"].iloc[-1]),
						float(frame["low"].iloc[-1]),
						price,
						pre_close=float(close.iloc[-2]),
					)
				else:
					row_item["vol_low_score"] = float("nan")
			rows.append(row_item)
		pool_ret = float(np.mean(pool_rets)) if pool_rets else None
		if not rows:
			return [], {}, pool_ret
		selected = score_small_cap_v3_pool(pd.DataFrame(rows), params)
		return selected.index.tolist(), selected["score"].to_dict(), pool_ret

	def _build_risk_inputs(self, day: pd.Timestamp, pool_ret: float | None) -> SmallCapRiskInputs:
		sig_day = self._signal_day(day)
		nhnl_ma = self._factor_nhnl_ma(sig_day)
		limit_up = self._factor_value(sig_day, "limit_up_count")
		turnover_top = self._factor_value(sig_day, "turnover_top_ret")
		turnover_bottom = self._factor_value(sig_day, "turnover_bottom_ret")
		factor_pool_ret = self._factor_value(sig_day, "pool_ret")
		factor_nikkei = self._factor_value(sig_day, "nikkei_ret_ma")
		nikkei_ret_ma = factor_nikkei if _is_finite(factor_nikkei) else self._nikkei_ret_ma()
		zz_rel = self._relative_strength()
		zz_dd250, zz_ret1 = self._zz1000_panic_metrics()
		micro_pos = self._factor_value(sig_day, "micro_timing_pos")
		micro_bottom_act = self._factor_value(sig_day, "micro_bottom_active")
		micro_bottom_ep = self._factor_value(sig_day, "micro_bottom_episode")
		micro_top_act = self._factor_value(sig_day, "micro_top_active")
		return SmallCapRiskInputs(
			month=int(day.month),
			nhnl_ma=nhnl_ma,
			zz1000_rel_hs300=zz_rel,
			limit_up_count=limit_up,
			turnover_top_ret=turnover_top,
			turnover_bottom_ret=turnover_bottom,
			account_drawdown=self.state.account_drawdown(),
			pool_ret=factor_pool_ret if _is_finite(factor_pool_ret) else pool_ret,
			nikkei_ret_ma=nikkei_ret_ma,
			zz1000_dd250=zz_dd250,
			zz1000_ret1=zz_ret1,
			micro_timing_pos=micro_pos,
			micro_bottom_active=bool(micro_bottom_act) if micro_bottom_act is not None else False,
			micro_bottom_episode=int(micro_bottom_ep) if micro_bottom_ep is not None else 0,
			micro_top_active=bool(micro_top_act) if micro_top_act is not None else False,
		)

	def _factor_value(self, sig_day: pd.Timestamp | None, column: str) -> float | None:
		if sig_day is None or self.market_factors.empty or column not in self.market_factors.columns:
			return None
		if sig_day not in self.market_factors.index:
			return None
		value = self.market_factors.loc[sig_day, column]
		if isinstance(value, pd.Series):
			value = value.iloc[-1]
		val = pd.to_numeric(value, errors="coerce")
		return float(val) if pd.notna(val) and math.isfinite(float(val)) else None

	def _factor_nhnl_ma(self, sig_day: pd.Timestamp | None) -> float | None:
		precomputed = self._factor_value(sig_day, "nhnl_ma8")
		if precomputed is not None:
			return precomputed
		if sig_day is None or self.market_factors.empty or "nhnl" not in self.market_factors.columns:
			return None
		if sig_day not in self.market_factors.index:
			return None
		history = pd.to_numeric(self.market_factors.loc[:sig_day, "nhnl"], errors="coerce").dropna()
		window = self.v3_params.guard_nhnl_ma_days
		if len(history) < window:
			return None
		return float(history.tail(window).mean())

	def _relative_strength(self) -> float | None:
		zz1000 = self.data_by_name.get(self.p.zz1000_name)
		hs300 = self.data_by_name.get(self.p.hs300_name)
		ago = self._signal_ago()
		days = self.v3_params.guard_rel_days
		needed = days + 1 + (1 if ago == -1 else 0)
		if zz1000 is None or hs300 is None or len(zz1000) < needed or len(hs300) < needed:
			return None
		zz_cur, zz_prev = float(zz1000.close[ago]), float(zz1000.close[ago - days])
		hs_cur, hs_prev = float(hs300.close[ago]), float(hs300.close[ago - days])
		if zz_prev <= 0 or hs_prev <= 0:
			return None
		return (zz_cur / zz_prev - 1.0) - (hs_cur / hs_prev - 1.0)

	def _nikkei_ret_ma(self) -> float | None:
		nikkei = self.data_by_name.get(self.p.nikkei_name)
		ago = self._signal_ago()
		ret_days = self.v3_params.nikkei_ret_days
		ma_days = self.v3_params.nikkei_ma_days
		win = ret_days + ma_days
		needed = win + (1 if ago == -1 else 0)
		if nikkei is None or len(nikkei) < needed:
			return None
		closes = pd.Series(list(nikkei.close.get(ago=ago, size=win)), dtype=float)
		if len(closes) < win or not np.isfinite(closes.to_numpy()).all():
			return None
		rets = closes.pct_change(ret_days).dropna()
		if len(rets) < ma_days:
			return None
		return float(rets.tail(ma_days).mean())

	def _zz1000_panic_metrics(self) -> tuple[float | None, float | None]:
		zz1000 = self.data_by_name.get(self.p.zz1000_name)
		ago = self._signal_ago()
		dd_days = self.v3_params.panic_dd_days
		needed = max(dd_days, 2) + (1 if ago == -1 else 0)
		if zz1000 is None or len(zz1000) < needed:
			return None, None
		closes = np.asarray(list(zz1000.close.get(ago=ago, size=dd_days)), dtype=float)
		if closes.size < dd_days or not np.isfinite(closes).all():
			return None, None
		peak = float(closes.max())
		cur = float(closes[-1])
		prev = float(closes[-2])
		if peak <= 0 or prev <= 0:
			return None, None
		return cur / peak - 1.0, cur / prev - 1.0

	def _snapshot_for_date(self) -> StockUniverseSnapshot:
		"""取当前日最近一份不晚于它的快照，避免回测读取未来股票池数据。"""
		if not self.snapshots:
			return self.snapshot
		day = pd.Timestamp(self.datas[0].datetime.date(0)).normalize()
		available = [snapshot_day for snapshot_day in self.snapshots if snapshot_day <= day]
		if not available:
			raise ValueError(f"缺少不晚于 {day.date()} 的股票池快照")
		return self.snapshots[max(available)]

	@staticmethod
	def _normalize_snapshots(value: object) -> dict[pd.Timestamp, StockUniverseSnapshot]:
		if not isinstance(value, dict):
			return {}
		return {
			pd.Timestamp(day).normalize(): snapshot
			for day, snapshot in value.items()
			if isinstance(snapshot, StockUniverseSnapshot)
		}

	@staticmethod
	def _normalize_market_factors(value: object) -> pd.DataFrame:
		if not isinstance(value, pd.DataFrame) or value.empty:
			return pd.DataFrame(columns=["nhnl", "limit_up_count"])
		frame = value.copy()
		frame.index = pd.to_datetime(frame.index).normalize()
		return frame.sort_index()

	def _target_weights(self, active_weights: dict[str, float]) -> dict[str, float]:
		weights = {
			data._name: float(active_weights.get(data._name, 0.0))
			for data in self.datas
			if data._name in self._tradable_names
		}
		if not self.risk.enabled:
			return weights
		adjusted = self.apply_risk_weights(weights)
		return {name: adjusted.get(name, 0.0) for name in weights}

	def _rebalance(self, target_weights: dict[str, float], *, skip_close: set[str] | None = None) -> None:
		value = float(self.broker.getvalue())
		if not math.isfinite(value) or value <= 0:
			return
		skip = skip_close or set()
		threshold = value * float(self.p.min_trade_value_pct)
		sells: list[tuple[bt.feed.DataBase, int]] = []
		buys: list[tuple[bt.feed.DataBase, int]] = []
		for data in self.datas:
			name = data._name
			if name not in self._tradable_names or name in skip:
				continue
			weight = target_weights.get(name, 0.0)
			pos_size = self.getposition(data).size
			if weight == 0.0:
				if pos_size:
					self._track_order(self.close(data=data))
				continue
			price = float(data.close[0])
			if not (math.isfinite(price) and price > 0):
				continue
			diff = value * weight - pos_size * price
			if abs(diff) <= threshold:
				continue
			size = int(diff / price)
			if size < 0:
				sells.append((data, -size))
			elif size > 0:
				buys.append((data, size))
		# 先卖后买释放现金，减少减仓再买入时的资金不足拒单
		for data, size in sells:
			self._track_order(self.sell(data=data, size=size))
		for data, size in buys:
			self._track_order(self.buy(data=data, size=size))

	def _close_all(self) -> None:
		for data in self.datas:
			if data._name in self._tradable_names and self.getposition(data).size:
				self._track_order(self.close(data=data))
