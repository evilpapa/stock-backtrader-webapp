"""周期无关全天候多资产配置策略的回测流水线、消融实验与结果读取服务。

本模块承担四项职责：

* 生成 6 类 8 只 ETF 的多宏观周期合成日线行情（离线、确定性、零网络）；
* 计算连续无重置的三段切片指标（保留建仓前一日基行，三段收益因子连乘等于全期）；
* 运行主策略 ``CycleAgnosticStrategy`` 与两类基准对照，并原子落盘结果表；
* 运行预登记的 9 组消融实验矩阵并汇总统一对比表。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import backtrader as bt
import numpy as np
import pandas as pd

from src.atomic_file import atomic_file_batch
from src.execution_targets import backtrader_targets, write_targets
from src.risk import RiskConfig
try:
	from src.strategy import CycleAgnosticStrategy
except ImportError:  # pragma: no cover - 兼容策略尚未在包入口导出时的直接模块导入
	from src.strategy.cycle_agnostic import CycleAgnosticStrategy
from src.strategy.cycle_agnostic_core import (
	DEFAULT_BUCKET_BOUNDS,
	DEFAULT_BUCKET_MAP,
	DEFAULT_RISK_BUDGETS,
	DEFAULT_STATIC_BUCKET_WEIGHTS,
)
from src.strategy_evaluation import drawdown_from_returns, evaluate_returns, supplementary_return_metrics
from src.utils.backtest_common import (
	PortfolioSnapshots,
	add_named_price_data,
	build_cerebro,
	build_return_metrics,
	build_risk_frames,
	prepare_price_data,
	read_result_detail,
	restore_metric_scores,
)
from src.utils.schemas import DataSourceParams


STRATEGY_NAME = "周期无关全天候"
EQUAL_BUCKET_NAME = "六类等权持有"
QB_REPLICA_NAME = "六类相对带40%(qb复现)"
DATA_CACHE_NAME = "周期无关全天候"

DEFAULT_OUTPUT_DIR = Path("examples") / "cycle_agnostic"
DEFAULT_START_DATE = "2020-09-24"
DEFAULT_END_DATE = "2025-12-31"
DEFAULT_INITIAL_CASH = 1_000_000.0
DEFAULT_BAND = 0.40
DEFAULT_TARGET_VOL = 0.07
DEFAULT_SEGMENTS = 3
DEFAULT_CYCLE_DAYS = 1520
DEFAULT_CYCLE_SEED = 42

DEFAULT_CYCLE_AGNOSTIC_ASSETS: list[dict[str, str]] = [
	{"symbol": "511010.SH", "name": "国债ETF", "bucket": "rates"},
	{"symbol": "511880.SH", "name": "银华日利", "bucket": "cash"},
	{"symbol": "512890.SH", "name": "红利低波ETF", "bucket": "dividend_equity"},
	{"symbol": "513500.SH", "name": "标普500ETF", "bucket": "growth_equity"},
	{"symbol": "518880.SH", "name": "黄金ETF", "bucket": "gold"},
	{"symbol": "159981.SZ", "name": "能化ETF", "bucket": "commodities"},
	{"symbol": "159985.SZ", "name": "豆粕ETF", "bucket": "commodities"},
	{"symbol": "159980.SZ", "name": "有色ETF", "bucket": "commodities"},
]

# 静态降波对照（M3）：按 rates/cash/dividend_equity/growth_equity/gold/commodities 顺序。
BOND_HEAVY_BUCKET_WEIGHTS: dict[str, float] = {
	"rates": 0.40,
	"cash": 0.10,
	"dividend_equity": 0.10,
	"growth_equity": 0.15,
	"gold": 0.15,
	"commodities": 0.10,
}

RESULT_FILENAMES = (
	"daily_positions.csv",
	"risk_events.csv",
	"risk_summary.csv",
	"daily_weights.csv",
	"trade_log.csv",
	"rebalance_history.json",
	"segment_metrics.csv",
	"drawdowns.csv",
	"daily_returns.csv",
	"cumulative_returns.csv",
	"performance_metrics.csv",
)

TRADE_COLUMNS = ["date", "symbol", "action", "price", "size", "value", "commission"]


@dataclass(frozen=True)
class CycleAgnosticFrames:
	"""周期无关策略回测输出的指标、净值、权重、调仓与风控结果表。"""

	metrics: pd.DataFrame
	returns: pd.DataFrame
	cumulative: pd.DataFrame
	drawdown: pd.DataFrame
	weights: pd.DataFrame
	rebalance_history: pd.DataFrame
	trades: pd.DataFrame
	segment_metrics: pd.DataFrame
	risk_events: pd.DataFrame | None = None
	risk_summary: pd.DataFrame | None = None
	positions: pd.DataFrame | None = None
	ablation: pd.DataFrame | None = None


# ---------------------------------------------------------------------------
# 离线合成多宏观周期行情
# ---------------------------------------------------------------------------

_SYNTHETIC_INITIAL_PRICES: dict[str, float] = {
	"511010.SH": 109.50,
	"511880.SH": 101.20,
	"512890.SH": 1.05,
	"513500.SH": 1.42,
	"518880.SH": 4.02,
	"159981.SZ": 1.18,
	"159985.SZ": 1.72,
	"159980.SZ": 1.01,
}

# 全期年化目标波动（最终按实现波动精确再缩放）。
_SYNTHETIC_TARGET_VOL: dict[str, float] = {
	"511010.SH": 0.015,
	"511880.SH": 0.005,
	"512890.SH": 0.15,
	"513500.SH": 0.18,
	"518880.SH": 0.17,
	"159981.SZ": 0.26,
	"159985.SZ": 0.22,
	"159980.SZ": 0.24,
}

# 四因子载荷：[risk_on, rates, commodity, gold]，逐行标准化后作为相关结构。
_SYNTHETIC_FACTOR_LOADINGS: dict[str, tuple[float, float, float, float]] = {
	"511010.SH": (-0.25, 0.85, 0.05, 0.20),
	"511880.SH": (0.00, 0.00, 0.00, 0.00),
	"512890.SH": (0.85, 0.30, 0.15, -0.05),
	"513500.SH": (0.95, 0.20, 0.10, -0.10),
	"518880.SH": (0.10, 0.30, 0.25, 0.85),
	"159981.SZ": (0.35, -0.05, 0.85, 0.15),
	"159985.SZ": (0.15, -0.05, 0.70, 0.10),
	"159980.SZ": (0.50, 0.05, 0.85, 0.20),
}

# 5 段宏观 regime：增长扩张、滞胀/商品飙升、高通胀加息股债双杀、衰退/长债黄金走强、
# 黄金单腿急跌回调。每段给出各标的年化漂移与波动乘数（相对目标波动）。
_SYNTHETIC_REGIMES: tuple[dict[str, Any], ...] = (
	{
		"name": "增长扩张",
		"weight": 300,
		"vol_multiplier": 0.85,
		"factor_multipliers": {"risk_on": 1.00, "rates": 1.00, "commodity": 1.00, "gold": 1.00},
		"annual_returns": {
			"511010.SH": 0.020,
			"511880.SH": 0.023,
			"512890.SH": 0.10,
			"513500.SH": 0.16,
			"518880.SH": 0.03,
			"159981.SZ": 0.06,
			"159985.SZ": 0.04,
			"159980.SZ": 0.07,
		},
	},
	{
		"name": "滞胀商品飙升",
		"weight": 310,
		"vol_multiplier": 1.15,
		"factor_multipliers": {"risk_on": 0.55, "rates": 0.90, "commodity": 1.15, "gold": 1.00},
		"annual_returns": {
			"511010.SH": 0.005,
			"511880.SH": 0.023,
			"512890.SH": 0.03,
			"513500.SH": -0.05,
			"518880.SH": 0.15,
			"159981.SZ": 0.34,
			"159985.SZ": 0.27,
			"159980.SZ": 0.31,
		},
	},
	{
		"name": "高通胀加息股债双杀",
		"weight": 300,
		"vol_multiplier": 1.30,
		"factor_multipliers": {"risk_on": 1.10, "rates": 0.60, "commodity": 1.00, "gold": 0.80},
		"annual_returns": {
			"511010.SH": -0.06,
			"511880.SH": 0.020,
			"512890.SH": -0.10,
			"513500.SH": -0.18,
			"518880.SH": -0.03,
			"159981.SZ": 0.05,
			"159985.SZ": 0.03,
			"159980.SZ": 0.05,
		},
	},
	{
		"name": "衰退长债黄金走强",
		"weight": 320,
		"vol_multiplier": 1.05,
		"factor_multipliers": {"risk_on": 0.85, "rates": 1.00, "commodity": 0.90, "gold": 1.10},
		"annual_returns": {
			"511010.SH": 0.085,
			"511880.SH": 0.020,
			"512890.SH": -0.02,
			"513500.SH": -0.10,
			"518880.SH": 0.17,
			"159981.SZ": -0.10,
			"159985.SZ": -0.06,
			"159980.SZ": -0.08,
		},
	},
	{
		"name": "黄金单腿急跌回调",
		"weight": 290,
		"vol_multiplier": 1.00,
		"factor_multipliers": {"risk_on": 1.00, "rates": 1.00, "commodity": 1.00, "gold": 1.25},
		"annual_returns": {
			"511010.SH": 0.020,
			"511880.SH": 0.023,
			"512890.SH": 0.07,
			"513500.SH": 0.10,
			"518880.SH": -0.24,
			"159981.SZ": 0.03,
			"159985.SZ": 0.02,
			"159980.SZ": 0.04,
		},
	},
)

_SYNTHETIC_FACTOR_KEYS = ("risk_on", "rates", "commodity", "gold")

# 特质波动占比：在因子相关结构上混入独立噪声，避免同类商品相关性过度接近 1。
_SYNTHETIC_IDIOSYNCRATIC_SHARE = 0.45


def _regime_lengths(days: int) -> list[int]:
	"""把总交易日按 regime 权重分配为整数长度，保证求和恰好等于 days。"""
	if days < len(_SYNTHETIC_REGIMES):
		return [1] * max(days, 0)
	total_weight = sum(int(regime["weight"]) for regime in _SYNTHETIC_REGIMES)
	lengths = [max(1, int(round(days * int(regime["weight"]) / total_weight))) for regime in _SYNTHETIC_REGIMES]
	difference = days - sum(lengths)
	index = 0
	while difference != 0:
		position = index % len(lengths)
		if difference > 0:
			lengths[position] += 1
			difference -= 1
		elif lengths[position] > 1:
			lengths[position] -= 1
			difference += 1
		index += 1
	return lengths


def make_synthetic_cycle_data(
	days: int = DEFAULT_CYCLE_DAYS,
	seed: int = DEFAULT_CYCLE_SEED,
	start_date: str = DEFAULT_START_DATE,
) -> dict[str, pd.DataFrame]:
	"""确定性生成带 5 段宏观周期切换的 8 只 ETF 合成日线 OHLCV 行情。

	生成过程：
	1. 因子模型给出跨资产相关结构，逐 regime 施加漂移与波动乘数；
	2. 按全期目标波动重新缩放每个标的收益，保证波动量级符合真实资产；
	3. 由收益推导收盘价，再叠加跳空与日内振幅生成严格有效的 OHLC 与成交量。
	"""
	if days < 2:
		raise ValueError("合成行情至少需要 2 个交易日")
	regimes = _SYNTHETIC_REGIMES[: min(days, len(_SYNTHETIC_REGIMES))]
	lengths = _regime_lengths(days)
	if len(regimes) < len(_SYNTHETIC_REGIMES):
		lengths = lengths[: len(regimes)]

	symbols = [asset["symbol"] for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS]
	rng = np.random.default_rng(seed)
	loadings = np.array([_SYNTHETIC_FACTOR_LOADINGS[symbol] for symbol in symbols], dtype=float)
	norms = np.linalg.norm(loadings, axis=1, keepdims=True)
	normalized_loadings = loadings / np.where(norms > 0, norms, 1.0)

	daily_sigma = np.array([_SYNTHETIC_TARGET_VOL[symbol] / np.sqrt(252.0) for symbol in symbols], dtype=float)
	returns = np.zeros((days, len(symbols)), dtype=float)
	cursor = 0
	for regime, length in zip(regimes, lengths):
		if length <= 0:
			continue
		multipliers = np.array(
			[float(regime["factor_multipliers"].get(key, 1.0)) for key in _SYNTHETIC_FACTOR_KEYS], dtype=float
		)
		factors = rng.standard_normal((length, len(_SYNTHETIC_FACTOR_KEYS)))
		structure = (normalized_loadings * multipliers[None, :]).T
		shocks = factors @ structure
		shock_std = shocks.std(axis=0, ddof=1)
		shocks = (shocks - shocks.mean(axis=0)) / np.where(shock_std > 1e-12, shock_std, 1.0)
		idiosyncratic = rng.standard_normal((length, len(symbols)))
		idiosyncratic_std = idiosyncratic.std(axis=0, ddof=1)
		idiosyncratic = (idiosyncratic - idiosyncratic.mean(axis=0)) / np.where(
			idiosyncratic_std > 1e-12, idiosyncratic_std, 1.0
		)
		shocks = (1.0 - _SYNTHETIC_IDIOSYNCRATIC_SHARE) * shocks + _SYNTHETIC_IDIOSYNCRATIC_SHARE * idiosyncratic
		shock_std = shocks.std(axis=0, ddof=1)
		shocks = (shocks - shocks.mean(axis=0)) / np.where(shock_std > 1e-12, shock_std, 1.0)
		drift = np.array([float(regime["annual_returns"].get(symbol, 0.0)) for symbol in symbols], dtype=float) / 252.0
		regime_returns = drift[None, :] + daily_sigma[None, :] * float(regime["vol_multiplier"]) * shocks
		returns[cursor: cursor + length] = regime_returns
		cursor += length

	# 按全期实现波动精确缩放到目标波动，保证各资产波动量级稳定可复现。
	realized = returns.std(axis=0, ddof=1) * np.sqrt(252.0)
	target = np.array([_SYNTHETIC_TARGET_VOL[symbol] for symbol in symbols], dtype=float)
	scale = np.where(realized > 1e-12, target / realized, 1.0)
	returns = returns * scale[None, :]

	dates = pd.bdate_range(start=start_date, periods=days)
	price_data: dict[str, pd.DataFrame] = {}
	for column, symbol in enumerate(symbols):
		initial_price = _SYNTHETIC_INITIAL_PRICES[symbol]
		close = initial_price * np.cumprod(1.0 + returns[:, column])
		sigma = float(daily_sigma[column])
		gap = np.clip(rng.normal(0.0, max(sigma * 0.25, 1e-5), size=days), -0.02, 0.02)
		previous_close = np.empty(days, dtype=float)
		previous_close[0] = initial_price
		previous_close[1:] = close[:-1]
		open_price = previous_close * (1.0 + gap)
		spread = np.clip(np.abs(rng.normal(0.0, max(sigma * 0.45, 1e-5), size=days)), 0.0, 0.05)
		lower_body = np.minimum(open_price, close)
		upper_body = np.maximum(open_price, close)
		low = np.minimum(lower_body, lower_body * (1.0 - spread))
		high = np.maximum(upper_body, upper_body * (1.0 + spread))
		volume = rng.integers(500_000, 5_000_000, size=days).astype(float)
		frame = pd.DataFrame(
			{"Open": open_price, "High": high, "Low": low, "Close": close, "Volume": volume},
			index=dates,
		)
		values = frame[["Open", "High", "Low", "Close"]].to_numpy()
		if not np.isfinite(values).all() or (values <= 0).any():
			raise ValueError(f"合成行情 {symbol} 出现非正或非法价格")
		if (frame["Low"] > lower_body + 1e-12).any() or (frame["High"] < upper_body - 1e-12).any():
			raise ValueError(f"合成行情 {symbol} 违反 OHLC 约束")
		price_data[symbol] = frame
	return price_data


# ---------------------------------------------------------------------------
# 连续无重置切片指标
# ---------------------------------------------------------------------------


def _segment_row(label: str, segment_returns: pd.Series) -> dict[str, Any]:
	"""把一段连续收益序列转换为指标行（回撤以该段前一日净值为初始峰值）。"""
	evaluation = evaluate_returns(segment_returns)
	metrics = evaluation.metrics
	start = segment_returns.index[0]
	end = segment_returns.index[-1]
	return {
		"区间": label,
		"起始日期": pd.Timestamp(start).strftime("%Y-%m-%d"),
		"结束日期": pd.Timestamp(end).strftime("%Y-%m-%d"),
		"交易日数": int(len(segment_returns)),
		"累计收益率": metrics["total_return"],
		"年化收益率": metrics["annual_return"],
		"年化波动率": metrics["annual_volatility"],
		"夏普比率": metrics["sharpe"],
		"最大回撤": metrics["max_drawdown"],
		"卡尔马比率": metrics["calmar"],
	}


def compute_continuous_segment_metrics(nav: pd.Series, segments: int = DEFAULT_SEGMENTS) -> pd.DataFrame:
	"""计算全期与连续无重置分段指标。

	``nav`` 需包含建仓前一交易日的基行（通常为 ``1.0``）。分段直接切分连续日收益序列，
	每段以该段首日前一日的净值为基数，且窗口回撤把前一日净值作为初始峰值，
	因此 ``prod(1 + R_Si) == 1 + R_full`` 恒成立。
	"""
	if segments < 1:
		raise ValueError("分段数量必须大于等于 1")
	series = nav if isinstance(nav, pd.Series) else pd.Series(nav, dtype=float)
	series = pd.to_numeric(series, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
	if len(series) == 0:
		raise ValueError("净值序列为空")
	series = series.groupby(level=0).last().sort_index()
	if len(series) < 2:
		raise ValueError("净值序列至少需要 2 个观测值才能切分收益")
	returns = series.pct_change().dropna()
	if returns.empty:
		raise ValueError("净值序列没有可用的日收益")

	rows = [_segment_row("全期", returns)]
	positions = np.array_split(np.arange(len(returns)), segments)
	for index, chunk in enumerate(positions, start=1):
		if len(chunk) == 0:
			continue
		rows.append(_segment_row(f"S{index}", returns.iloc[chunk]))
	return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 行情清洗与策略执行辅助
# ---------------------------------------------------------------------------


def slice_price_data(
	price_data: dict[str, pd.DataFrame],
	start_date: str | None = None,
	end_date: str | None = None,
) -> dict[str, pd.DataFrame]:
	"""按日期区间切片已有多标的行情，保持每个标的列结构不变。"""
	sliced: dict[str, pd.DataFrame] = {}
	for symbol, frame in (price_data or {}).items():
		current = frame
		index = pd.to_datetime(current.index)
		mask = np.ones(len(current), dtype=bool)
		if start_date:
			mask &= index >= pd.Timestamp(start_date)
		if end_date:
			mask &= index <= pd.Timestamp(end_date)
		current = current.loc[mask]
		if len(current):
			sliced[symbol] = current
	return sliced


def _prepare_price_frames(
	price_data: dict[str, pd.DataFrame],
	assets: list[dict[str, str]],
) -> tuple[dict[str, pd.DataFrame], list[dict[str, str]]]:
	"""清洗注入行情并按共同交易日对齐，返回 (行情字典, 可用标的列表)。"""
	required = ("Open", "High", "Low", "Close", "Volume")
	frames: dict[str, pd.DataFrame] = {}
	for asset in assets:
		symbol = asset["symbol"]
		frame = price_data.get(symbol)
		if frame is None or len(frame) == 0:
			continue
		missing = [column for column in required if column not in frame.columns]
		if missing:
			raise ValueError(f"标的 {symbol} 行情缺少必要列: {missing}")
		cleaned = frame.loc[:, list(required)].apply(pd.to_numeric, errors="coerce").dropna()
		cleaned.index = pd.to_datetime(cleaned.index)
		cleaned = cleaned.sort_index()
		cleaned = cleaned.loc[~cleaned.index.duplicated(keep="last")]
		cleaned = cleaned.loc[(cleaned[["Open", "High", "Low", "Close"]] > 0).all(axis=1)]
		if cleaned.empty:
			continue
		frames[symbol] = cleaned
	if len(frames) < 2:
		raise RuntimeError("周期无关策略至少需要两只标的的完整行情")
	common_index = None
	for frame in frames.values():
		common_index = frame.index if common_index is None else common_index.intersection(frame.index)
	if common_index is None or common_index.empty:
		raise RuntimeError("可用标的行情没有共同交易日")
	common_index = common_index.sort_values()
	aligned = {symbol: frame.loc[common_index] for symbol, frame in frames.items()}
	available = [asset for asset in assets if asset["symbol"] in aligned]
	return aligned, available


def _asset_bucket_map(available: list[dict[str, str]]) -> dict[str, str]:
	"""按标的名称构造风险桶映射，供策略的 ``asset_buckets`` 参数使用。"""
	mapping: dict[str, str] = {}
	for asset in available:
		bucket = asset.get("bucket") or DEFAULT_BUCKET_MAP.get(asset.get("symbol", ""), "")
		if not bucket:
			raise ValueError(f"标的 {asset.get('symbol')} 缺少风险桶定义")
		mapping[asset["name"]] = bucket
	return mapping


def _base_strategy_kwargs(asset_buckets: dict[str, str]) -> dict[str, Any]:
	"""构造策略的公共参数基线（风险桶、预算、边界与默认调仓模式）。"""
	return {
		"asset_buckets": dict(asset_buckets),
		"static_bucket_weights": dict(DEFAULT_STATIC_BUCKET_WEIGHTS),
		"risk_budgets": dict(DEFAULT_RISK_BUDGETS),
		"bucket_bounds": dict(DEFAULT_BUCKET_BOUNDS),
		"cash_reserve": 0.10,
		"lookback_days": 126,
		"rebalance_mode": "monthly_target_plus_band",
		"vol_breach_override": True,
		"vol_override_delta": 0.10,
	}


class CycleAgnosticNavAnalyzer(bt.Analyzer):
	"""记录含建仓前一日 1.0 基行的连续净值曲线。

	Backtrader 在 ``cheat_on_open`` 下首个 bar 即完成建仓，若直接对逐日账户市值做差分，
	首日建仓摩擦会被丢弃；这里显式补一条前一交易日的 ``1.0`` 基行，使首日收益进入序列。
	"""

	def __init__(self) -> None:
		self.dates: list[pd.Timestamp] = []
		self.nav: list[float] = []
		self._initial: float | None = None

	def next(self) -> None:
		current_date = pd.Timestamp(self.datas[0].datetime.date(0))
		value = float(self.strategy.broker.getvalue())
		if self._initial is None:
			self._initial = float(getattr(self.strategy.broker, "startingcash", 0.0)) or value or 1.0
			baseline_date = current_date - pd.tseries.offsets.BDay(1)
			self.dates.append(baseline_date)
			self.nav.append(1.0)
		self.dates.append(current_date)
		self.nav.append(value / self._initial)

	def get_analysis(self) -> pd.Series:
		return pd.Series(self.nav, index=pd.DatetimeIndex(self.dates), dtype=float)


def _run_strategy_backtest(
	price_data: dict[str, pd.DataFrame],
	available: list[dict[str, str]],
	initial_cash: float,
	strategy_kwargs: dict[str, Any],
	risk_config: RiskConfig | None,
) -> tuple[Any, pd.Series]:
	"""用统一引擎（同资金、同成本、同 cheat_on_open）运行一次策略并返回 (策略, 净值)。"""
	cerebro = build_cerebro(initial_cash)
	cerebro.broker.set_coo(True)
	symbols = [asset["symbol"] for asset in available]
	names = [asset["name"] for asset in available]
	add_named_price_data(cerebro, price_data, symbols, names)
	cerebro.addanalyzer(PortfolioSnapshots, _name="snapshots", symbols=dict(zip(names, symbols)))
	cerebro.addanalyzer(CycleAgnosticNavAnalyzer, _name="navcurve")
	kwargs = dict(strategy_kwargs)
	if risk_config is not None:
		kwargs["risk_config"] = risk_config
	cerebro.addstrategy(CycleAgnosticStrategy, **kwargs)
	result = cerebro.run(cheat_on_open=True)[0]
	nav = _extract_nav(result)
	return result, nav


def _extract_nav(strategy_result: Any) -> pd.Series:
	"""读取自定义净值分析器结果并做健壮性清洗。"""
	raw = strategy_result.analyzers.navcurve.get_analysis()
	series = raw if isinstance(raw, pd.Series) else pd.Series(raw, dtype=float)
	series = pd.to_numeric(series, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
	series = series.groupby(level=0).last().sort_index()
	series = series.loc[series > 0]
	if len(series) < 2:
		raise RuntimeError("周期无关策略净值曲线长度不足，无法计算绩效")
	return series.astype(float)


# ---------------------------------------------------------------------------
# 结果表构建
# ---------------------------------------------------------------------------


def _build_weight_frame(rebalance_history: list[dict] | None, names: list[str]) -> pd.DataFrame:
	"""把调仓历史展开为日期 × 标的权重宽表。"""
	rows = []
	for snapshot in rebalance_history or []:
		if not isinstance(snapshot, dict):
			continue
		weights = snapshot.get("target_weights_by_name") or {}
		date_value = snapshot.get("execution_date") or snapshot.get("date") or snapshot.get("signal_date")
		if not date_value:
			continue
		row: dict[str, Any] = {"Date": date_value}
		for name in names:
			row[name] = float(weights.get(name, 0.0))
		row["权重合计"] = sum(row[name] for name in names)
		rows.append(row)
	return pd.DataFrame(rows, columns=["Date", *names, "权重合计"])


def _build_rebalance_table(rebalance_history: list[dict] | None) -> pd.DataFrame:
	"""把调仓历史整理为便于展示与读取的扁平表。"""
	columns = [
		"日期",
		"信号日",
		"执行日",
		"触发原因",
		"触发范围",
		"突破项数量",
		"目标权重合计",
		"预期年化波动",
		"波动缩放",
		"买入现金缩放",
	]
	rows = []
	for record in rebalance_history or []:
		if not isinstance(record, dict):
			continue
		weights = record.get("target_weights_by_name") or {}
		rows.append(
			{
				"日期": record.get("date") or record.get("execution_date") or record.get("signal_date") or "",
				"信号日": record.get("signal_date", ""),
				"执行日": record.get("execution_date") or record.get("date", ""),
				"触发原因": record.get("reason", ""),
				"触发范围": record.get("trigger_scope", ""),
				"突破项数量": len(record.get("breached_items") or []),
				"目标权重合计": float(sum(float(value) for value in weights.values())),
				"预期年化波动": record.get("expected_annual_vol"),
				"波动缩放": record.get("vol_scale"),
				"买入现金缩放": record.get("buy_cash_scale"),
			}
		)
	return pd.DataFrame(rows, columns=columns)


def _build_trade_frame(trade_log: list[dict] | None) -> pd.DataFrame:
	"""把成交日志转换为统一列结构的 DataFrame（空日志也保留列名）。"""
	records = [record for record in (trade_log or []) if isinstance(record, dict)]
	if not records:
		return pd.DataFrame(columns=TRADE_COLUMNS)
	frame = pd.DataFrame(records)
	for column in TRADE_COLUMNS:
		if column not in frame.columns:
			frame[column] = None
	leading = [column for column in frame.columns if column not in TRADE_COLUMNS]
	return frame.loc[:, [*TRADE_COLUMNS, *leading]]


def _load_rebalance_records(path: Path) -> pd.DataFrame:
	"""读取 rebalance_history.json 并还原为扁平表，缺失或空文件返回空表。"""
	if not path.exists():
		return pd.DataFrame()
	try:
		raw = json.loads(path.read_text(encoding="utf-8"))
	except (OSError, json.JSONDecodeError):
		return pd.DataFrame()
	if not isinstance(raw, list) or not raw:
		return pd.DataFrame()
	return _build_rebalance_table(raw)


def _period_drawdown_frame(returns_map: dict[str, pd.Series]) -> pd.DataFrame:
	"""按日收益构建各策略回撤表。"""
	data: dict[str, Any] = {"Date": returns_map[list(returns_map)[0]].index.strftime("%Y-%m-%d")}
	for name, returns in returns_map.items():
		data[name] = drawdown_from_returns(returns).values
	return pd.DataFrame(data)


# ---------------------------------------------------------------------------
# 主回测流水线
# ---------------------------------------------------------------------------


def _control_strategy_kwargs(
	asset_buckets: dict[str, str],
	*,
	band: float,
	trigger_scope: str,
) -> dict[str, Any]:
	"""构造静态六类等权对照参数（关闭动态配置器与目标波动缩放）。"""
	kwargs = _base_strategy_kwargs(asset_buckets)
	kwargs.update(
		{
			"allocator": "fixed",
			"rebalance_mode": "band",
			"band": float(band),
			"trigger_scope": trigger_scope,
			"target_vol": None,
			"trend_ma_window": 0,
			"vol_breach_override": False,
			"static_bucket_weights": dict(DEFAULT_STATIC_BUCKET_WEIGHTS),
		}
	)
	return kwargs


def run_cycle_agnostic_backtest(
	assets: list[dict[str, str]] | None = None,
	start_date: str = DEFAULT_START_DATE,
	end_date: str = DEFAULT_END_DATE,
	initial_cash: float = DEFAULT_INITIAL_CASH,
	output_dir: Path | None = DEFAULT_OUTPUT_DIR,
	price_data: dict[str, pd.DataFrame] | None = None,
	data_source_params: DataSourceParams | None = None,
	risk_config: RiskConfig | None = None,
	strategy_kwargs: dict[str, Any] | None = None,
	allocator: str = "risk_budget",
	cov_method: str = "ledoit_wolf_cc",
	target_vol: float | None = DEFAULT_TARGET_VOL,
	band: float = DEFAULT_BAND,
	trigger_scope: str = "bucket",
	segments: int = DEFAULT_SEGMENTS,
	include_controls: bool = True,
) -> CycleAgnosticFrames:
	"""运行主策略与两类无风险择时对照，并原子落盘统一格式结果表。"""
	asset_list = list(assets or DEFAULT_CYCLE_AGNOSTIC_ASSETS)
	if price_data is None:
		symbols = [asset["symbol"] for asset in asset_list]
		price_data = prepare_price_data(symbols, start_date, end_date, DATA_CACHE_NAME, data_source_params)
	aligned_price_data, available = _prepare_price_frames(price_data, asset_list)
	asset_names = [asset["name"] for asset in available]
	asset_buckets = _asset_bucket_map(available)

	main_kwargs = _base_strategy_kwargs(asset_buckets)
	main_kwargs.update(
		{
			"allocator": allocator,
			"cov_method": cov_method,
			"target_vol": target_vol,
			"band": float(band),
			"trigger_scope": trigger_scope,
		}
	)
	main_kwargs.update(strategy_kwargs or {})

	main_result, main_nav = _run_strategy_backtest(
		aligned_price_data, available, initial_cash, main_kwargs, risk_config
	)

	run_names: list[str] = [STRATEGY_NAME]
	run_results: list[Any] = [main_result]
	run_navs: list[pd.Series] = [main_nav]

	if include_controls:
		hold_kwargs = _control_strategy_kwargs(asset_buckets, band=0.999, trigger_scope="bucket")
		hold_result, hold_nav = _run_strategy_backtest(
			aligned_price_data, available, initial_cash, hold_kwargs, risk_config
		)
		run_names.append(EQUAL_BUCKET_NAME)
		run_results.append(hold_result)
		run_navs.append(hold_nav)

		qb_kwargs = _control_strategy_kwargs(asset_buckets, band=0.40, trigger_scope="asset")
		qb_result, qb_nav = _run_strategy_backtest(
			aligned_price_data, available, initial_cash, qb_kwargs, risk_config
		)
		run_names.append(QB_REPLICA_NAME)
		run_results.append(qb_result)
		run_navs.append(qb_nav)

	# 净值与收益按共同交易日对齐，保证横向可比。
	common_nav_index = run_navs[0].index
	for nav in run_navs[1:]:
		common_nav_index = common_nav_index.intersection(nav.index)
	common_nav_index = common_nav_index.sort_values()
	aligned_navs = [nav.reindex(common_nav_index).astype(float) for nav in run_navs]
	return_series = [nav.pct_change().dropna() for nav in aligned_navs]
	common_returns_index = return_series[0].index
	for returns in return_series[1:]:
		common_returns_index = common_returns_index.intersection(returns.index)
	common_returns_index = common_returns_index.sort_values()
	aligned_returns = [returns.reindex(common_returns_index).astype(float) for returns in return_series]

	metric_rows = []
	for name, result, returns in zip(run_names, run_results, aligned_returns):
		metric_rows.append(
			{"策略": name}
			| build_return_metrics(returns)
			| supplementary_return_metrics(returns)
			| {
				"总交易日": int(len(returns)),
				"调仓次数": len(getattr(result, "rebalance_history", []) or []),
				"成交笔数": len(getattr(result, "trade_log", []) or []),
			}
		)
	metrics = pd.DataFrame(metric_rows)

	date_labels = common_returns_index.strftime("%Y-%m-%d")
	returns_data: dict[str, Any] = {"Date": date_labels}
	cumulative_data: dict[str, Any] = {"Date": date_labels}
	for name, returns in zip(run_names, aligned_returns):
		returns_data[name] = returns.values
		cumulative_data[name] = (1.0 + returns).cumprod().values
	returns_df = pd.DataFrame(returns_data)
	cumulative_df = pd.DataFrame(cumulative_data)
	drawdown_df = _period_drawdown_frame(dict(zip(run_names, aligned_returns)))

	weights_df = _build_weight_frame(main_result.rebalance_history, asset_names)
	rebalance_df = _build_rebalance_table(main_result.rebalance_history)
	trades_df = _build_trade_frame(main_result.trade_log)
	segment_metrics = compute_continuous_segment_metrics(main_nav, segments)
	positions = main_result.analyzers.snapshots.get_analysis()
	risk_events, risk_summary = build_risk_frames(main_result)

	if output_dir is not None:
		target_dir = Path(output_dir)
		with atomic_file_batch(target_dir) as batch:
			positions.to_csv(batch.path("daily_positions.csv"), index=False, encoding="utf-8-sig")
			risk_events.to_csv(batch.path("risk_events.csv"), index=False, encoding="utf-8-sig")
			risk_summary.to_csv(batch.path("risk_summary.csv"), index=False, encoding="utf-8-sig")
			weights_df.to_csv(batch.path("daily_weights.csv"), index=False, encoding="utf-8-sig")
			trades_df.to_csv(batch.path("trade_log.csv"), index=False, encoding="utf-8-sig")
			pd.DataFrame(main_result.rebalance_history).to_json(
				batch.path("rebalance_history.json"),
				orient="records",
				force_ascii=False,
				indent=2,
			)
			segment_metrics.to_csv(batch.path("segment_metrics.csv"), index=False, encoding="utf-8-sig")
			drawdown_df.to_csv(batch.path("drawdowns.csv"), index=False, encoding="utf-8-sig")
			returns_df.to_csv(batch.path("daily_returns.csv"), index=False, encoding="utf-8-sig")
			cumulative_df.to_csv(batch.path("cumulative_returns.csv"), index=False, encoding="utf-8-sig")
			metrics.to_csv(batch.path("performance_metrics.csv"), index=False, encoding="utf-8-sig")

	return CycleAgnosticFrames(
		metrics=metrics,
		returns=returns_df,
		cumulative=cumulative_df,
		drawdown=drawdown_df,
		weights=weights_df,
		rebalance_history=rebalance_df,
		trades=trades_df,
		segment_metrics=segment_metrics,
		risk_events=risk_events,
		risk_summary=risk_summary,
		positions=positions,
	)


def load_cycle_agnostic_results(output_dir: Path = DEFAULT_OUTPUT_DIR) -> CycleAgnosticFrames | None:
	"""读取已保存的周期无关策略结果；缺失主指标文件返回 None，全空归档抛 ValueError。"""
	target_dir = Path(output_dir)
	metrics_path = target_dir / "performance_metrics.csv"
	if not metrics_path.exists():
		return None

	def _read_csv(name: str) -> pd.DataFrame:
		path = target_dir / name
		if not path.exists():
			return pd.DataFrame()
		return read_result_detail(path)

	metrics = _read_csv("performance_metrics.csv")
	returns = _read_csv("daily_returns.csv")
	cumulative = _read_csv("cumulative_returns.csv")
	drawdown = _read_csv("drawdowns.csv")
	weights = _read_csv("daily_weights.csv")
	trades = _read_csv("trade_log.csv")
	segment_metrics = _read_csv("segment_metrics.csv")
	rebalance_df = _load_rebalance_records(target_dir / "rebalance_history.json")
	for candidate in (metrics, returns, cumulative, drawdown, weights, trades, segment_metrics, rebalance_df):
		if not candidate.empty:
			break
	else:
		raise ValueError(f"周期无关策略结果归档为空: {target_dir}")

	if not metrics.empty and "策略" not in metrics.columns:
		metrics.insert(0, "策略", STRATEGY_NAME)
	if not metrics.empty and not returns.empty:
		metrics = restore_metric_scores(metrics, returns)

	positions_path = target_dir / "daily_positions.csv"
	positions = (
		pd.read_csv(positions_path, encoding="utf-8-sig", dtype={"代码": str}, keep_default_na=False, na_values=[""])
		if positions_path.exists()
		else None
	)
	risk_events_path = target_dir / "risk_events.csv"
	risk_summary_path = target_dir / "risk_summary.csv"
	ablation_path = target_dir / "ablation_comparison.csv"
	return CycleAgnosticFrames(
		metrics=metrics,
		returns=returns,
		cumulative=cumulative,
		drawdown=drawdown,
		weights=weights,
		rebalance_history=rebalance_df,
		trades=trades,
		segment_metrics=segment_metrics,
		risk_events=read_result_detail(risk_events_path) if risk_events_path.exists() else None,
		risk_summary=read_result_detail(risk_summary_path) if risk_summary_path.exists() else None,
		positions=positions,
		ablation=read_result_detail(ablation_path) if ablation_path.exists() else None,
	)


# ---------------------------------------------------------------------------
# 预登记消融实验矩阵
# ---------------------------------------------------------------------------


def _ablation_arm_specs() -> list[tuple[str, str, dict[str, Any]]]:
	"""返回预登记 9 组消融实验的 (策略名, 说明, 参数覆盖)。"""
	fixed_equal: dict[str, Any] = {
		"allocator": "fixed",
		"rebalance_mode": "band",
		"trigger_scope": "bucket",
		"target_vol": None,
		"trend_ma_window": 0,
		"vol_breach_override": False,
		"static_bucket_weights": dict(DEFAULT_STATIC_BUCKET_WEIGHTS),
	}
	monthly_bucket: dict[str, Any] = {
		"rebalance_mode": "monthly_target_plus_band",
		"band": DEFAULT_BAND,
		"trigger_scope": "bucket",
	}
	return [
		("M0_EW6_Hold", "六类等权买入持有", fixed_equal | {"band": 0.999}),
		(
			"M1_QB_Band40_Asset",
			"qb 复现：六类等权 + 资产级 40% 相对带",
			fixed_equal | {"band": DEFAULT_BAND, "trigger_scope": "asset"},
		),
		(
			"M2_QB_Band40_Bucket",
			"修复单商品触发：六类等权 + 桶级 40% 相对带",
			fixed_equal | {"band": DEFAULT_BAND},
		),
		(
			"M3_QB_BondHeavy",
			"静态降波对照：40/10/10/15/15/10 + 桶级 40% 带",
			fixed_equal | {"band": DEFAULT_BAND, "static_bucket_weights": dict(BOND_HEAVY_BUCKET_WEIGHTS)},
		),
		(
			"M4_InvVol_Bucket",
			"逆波动率 + 10% 现金缓冲 + 桶级带",
			monthly_bucket | {"allocator": "inv_vol", "cov_method": "sample", "cash_reserve": 0.10},
		),
		(
			"M5_ERC_Sample",
			"样本协方差 + 约束风险预算 ERC + 10% 现金",
			monthly_bucket
			| {"allocator": "risk_budget", "cov_method": "sample", "cash_reserve": 0.10, "target_vol": None},
		),
		(
			"M6_ERC_LW_VolTarget",
			"主推策略：Ledoit-Wolf 收缩 + 约束 ERC + 7% 目标波动 + 桶级漂移带",
			monthly_bucket
			| {
				"allocator": "risk_budget",
				"cov_method": "ledoit_wolf_cc",
				"cash_reserve": 0.10,
				"target_vol": DEFAULT_TARGET_VOL,
			},
		),
		(
			"M7_HRP_VolTarget",
			"AFML HRP + 7% 目标波动 + 桶级漂移带",
			monthly_bucket
			| {
				"allocator": "hrp",
				"cov_method": "ledoit_wolf_cc",
				"cash_reserve": 0.10,
				"target_vol": DEFAULT_TARGET_VOL,
			},
		),
		(
			"M8_ERC_LW_VolTarget_Trend",
			"M6 + 进攻桶 120 日均线温和降波 0.5x",
			monthly_bucket
			| {
				"allocator": "risk_budget",
				"cov_method": "ledoit_wolf_cc",
				"cash_reserve": 0.10,
				"target_vol": DEFAULT_TARGET_VOL,
				"trend_ma_window": 120,
				"trend_buckets": ("growth_equity", "commodities"),
				"trend_scale": 0.5,
			},
		),
	]


def _annualized_turnover(strategy_result: Any, nav: pd.Series, initial_cash: float) -> float:
	"""按成交金额估算年化单边换手率：总成交额 / 2 / 平均权益 / 年数。"""
	trades = getattr(strategy_result, "trade_log", None) or []
	traded_value = 0.0
	for record in trades:
		if not isinstance(record, dict):
			continue
		try:
			traded_value += abs(float(record.get("value", 0.0)))
		except (TypeError, ValueError):
			continue
	mean_equity = float(nav.mean()) * float(initial_cash) if len(nav) else 0.0
	years = len(nav) / 252.0
	if not trades or mean_equity <= 0 or years <= 0:
		return 0.0
	value = traded_value / 2.0 / mean_equity / years
	return float(value) if np.isfinite(value) else 0.0


def _average_max_bucket_risk_contribution(rebalance_history: list[dict] | None) -> float:
	"""统计每次调仓中最大单桶风险贡献的平均值，用于检验风险集中度是否真正下降。"""
	max_values: list[float] = []
	for record in rebalance_history or []:
		if not isinstance(record, dict):
			continue
		contributions = record.get("risk_contributions") or {}
		values = []
		for raw in contributions.values():
			try:
				value = abs(float(raw))
			except (TypeError, ValueError):
				continue
			if np.isfinite(value):
				values.append(value)
		if values:
			max_values.append(max(values))
	if not max_values:
		return 0.0
	value = float(np.mean(max_values))
	return value if np.isfinite(value) else 0.0


def _summarize_ablation_arm(
	arm_id: str,
	purpose: str,
	strategy_result: Any,
	nav: pd.Series,
	segments: int,
	initial_cash: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
	"""汇总单组消融实验的全期/S1-S3/S1-S3 指标、换手与风险集中度。"""
	returns = nav.pct_change().dropna()
	base_metrics = build_return_metrics(returns)
	segment_frame = compute_continuous_segment_metrics(nav, segments)
	segment_map: dict[str, float] = {}
	for record in segment_frame.to_dict("records"):
		value = record.get("累计收益率")
		segment_map[str(record.get("区间"))] = float(value) if value is not None and np.isfinite(value) else 0.0

	row: dict[str, Any] = {
		"策略": arm_id,
		"说明": purpose,
		"累计收益率": base_metrics["累计收益率"],
		"年化收益率": base_metrics["年化收益率"],
		"年化波动率": base_metrics["年化波动率"],
		"夏普比率": base_metrics["夏普比率"],
		"最大回撤": base_metrics["最大回撤"],
		"卡尔马比率": base_metrics["卡尔马比率"],
	}
	for index in range(1, segments + 1):
		value = segment_map.get(f"S{index}")
		row[f"S{index}收益率"] = float(value) if value is not None else 0.0
	row["调仓次数"] = len(getattr(strategy_result, "rebalance_history", []) or [])
	row["成交笔数"] = len(getattr(strategy_result, "trade_log", []) or [])
	row["年化单边换手"] = _annualized_turnover(strategy_result, nav, initial_cash)
	row["平均最大单桶风险贡献"] = _average_max_bucket_risk_contribution(
		getattr(strategy_result, "rebalance_history", None)
	)
	segment_rows = [{"策略": arm_id, **record} for record in segment_frame.to_dict("records")]
	return row, segment_rows


def run_cycle_agnostic_ablation(
	price_data: dict[str, pd.DataFrame] | None = None,
	assets: list[dict[str, str]] | None = None,
	initial_cash: float = DEFAULT_INITIAL_CASH,
	output_dir: Path | None = None,
	segments: int = DEFAULT_SEGMENTS,
	risk_config: RiskConfig | None = None,
	start_date: str = DEFAULT_START_DATE,
	end_date: str = DEFAULT_END_DATE,
	data_source_params: DataSourceParams | None = None,
) -> pd.DataFrame:
	"""运行预登记 9 组消融实验矩阵并返回统一对比表。

	所有实验共享同一行情、同一成本模型、同一执行引擎（cheat_on_open）与同一初始资金，
	仅改变配置器、协方差估计、目标波动、漂移带范围与趋势降波开关。
	"""
	asset_list = list(assets or DEFAULT_CYCLE_AGNOSTIC_ASSETS)
	if price_data is None:
		symbols = [asset["symbol"] for asset in asset_list]
		price_data = prepare_price_data(symbols, start_date, end_date, DATA_CACHE_NAME, data_source_params)
	aligned_price_data, available = _prepare_price_frames(price_data, asset_list)
	asset_buckets = _asset_bucket_map(available)

	rows: list[dict[str, Any]] = []
	segment_rows: list[dict[str, Any]] = []
	for arm_id, purpose, overrides in _ablation_arm_specs():
		kwargs = _base_strategy_kwargs(asset_buckets)
		kwargs.update(overrides)
		result, nav = _run_strategy_backtest(
			aligned_price_data, available, initial_cash, kwargs, risk_config
		)
		row, arm_segments = _summarize_ablation_arm(
			arm_id, purpose, result, nav, segments, initial_cash
		)
		rows.append(row)
		segment_rows.extend(arm_segments)

	comparison = pd.DataFrame(rows)
	numeric_columns = [column for column in comparison.columns if column not in {"策略", "说明"}]
	for column in numeric_columns:
		comparison[column] = (
			pd.to_numeric(comparison[column], errors="coerce")
			.replace([np.inf, -np.inf], np.nan)
			.fillna(0.0)
		)
	segment_table = pd.DataFrame(segment_rows)

	if output_dir is not None:
		target_dir = Path(output_dir)
		with atomic_file_batch(target_dir) as batch:
			segment_table.to_csv(batch.path("ablation_segment_metrics.csv"), index=False, encoding="utf-8-sig")
			comparison.to_csv(batch.path("ablation_comparison.csv"), index=False, encoding="utf-8-sig")
	return comparison


def export_cycle_agnostic_targets(
	output_path: Path,
	*,
	assets: list[dict[str, str]] | None = None,
	start_date: str = DEFAULT_START_DATE,
	end_date: str = DEFAULT_END_DATE,
	initial_cash: float = DEFAULT_INITIAL_CASH,
	price_data: dict[str, pd.DataFrame] | None = None,
	data_source_params: DataSourceParams | None = None,
	risk_config: RiskConfig | None = None,
	strategy_kwargs: dict[str, Any] | None = None,
	allocator: str = "risk_budget",
	cov_method: str = "ledoit_wolf_cc",
	target_vol: float | None = DEFAULT_TARGET_VOL,
	band: float = DEFAULT_BAND,
	trigger_scope: str = "bucket",
	calendar: pd.DatetimeIndex | list[Any] | None = None,
	latest_only: bool = False,
) -> pd.DataFrame:
	"""运行周期无关策略并按统一执行目标契约原子导出 execution_targets.csv（仅导出目标，不派单）。"""
	asset_list = list(assets or DEFAULT_CYCLE_AGNOSTIC_ASSETS)
	if price_data is None:
		symbols = [asset["symbol"] for asset in asset_list]
		price_data = prepare_price_data(symbols, start_date, end_date, DATA_CACHE_NAME, data_source_params)
	aligned_price_data, available = _prepare_price_frames(price_data, asset_list)
	asset_buckets = _asset_bucket_map(available)
	symbol_map = {asset["name"]: asset["symbol"] for asset in available}

	main_kwargs = _base_strategy_kwargs(asset_buckets)
	main_kwargs.update(
		{
			"allocator": allocator,
			"cov_method": cov_method,
			"target_vol": target_vol,
			"band": float(band),
			"trigger_scope": trigger_scope,
		}
	)
	main_kwargs.update(strategy_kwargs or {})

	strategy_result, _ = _run_strategy_backtest(
		aligned_price_data, available, initial_cash, main_kwargs, risk_config
	)
	if calendar is None:
		sample_index = next(iter(aligned_price_data.values())).index
		next_day = sample_index[-1] + pd.tseries.offsets.BDay(1)
		calendar = sample_index.append(pd.DatetimeIndex([next_day]))
	portfolios = backtrader_targets(
		strategy_result,
		calendar,
		strategy_id="cycle_agnostic",
		symbol_map=symbol_map,
	)
	if latest_only and portfolios:
		portfolios = [portfolios[-1]]
	return write_targets(portfolios, Path(output_path))
