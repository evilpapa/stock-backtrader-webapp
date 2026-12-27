"""所有策略页面共用的现代卡片式 Streamlit 展示模板。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import html
import math
from typing import Any

import pandas as pd
import streamlit as st

from src.charts.comparison import (
	build_drawdown_comparison_chart,
	build_return_comparison_chart,
)
from src.charts.results import draw_weight_area
from src.datahub.ticker import TickerMapper
from src.frames.strategy_calendar import render_strategy_calendar
from src.frames.summary import (
	_annual_return_from_row,
	_cumulative_return_from_row,
	_max_drawdown_from_row,
	_number_or_none,
	_ratio_from_row,
	cumulative_return_from_frame,
)
from src.strategy_evaluation import GRADE_THRESHOLDS

TIME_RANGE_OPTIONS = ["近1月", "近3月", "近1年", "近3年", "今年以来", "全部"]

_BENCHMARK_DOTS = ("🔵", "🟣", "🟢", "🩵", "🔷")
_EXCESS_DOTS = ("🟠", "🩷", "🟡", "🟤")

STRATEGY_TEMPLATE_CSS = """
<style>
.stpl-hero-card {
	background: #ffffff;
	border: 1px solid #e5e7eb;
	border-radius: 16px;
	padding: 26px 28px 24px 28px;
	box-shadow: 0 1px 4px rgba(15, 23, 42, 0.04);
	margin-bottom: 18px;
}
.stpl-hero-head {
	display: flex;
	align-items: flex-start;
	justify-content: space-between;
	gap: 20px;
	margin-bottom: 20px;
}
.stpl-hero-main {
	min-width: 0;
	flex: 1 1 auto;
}
.stpl-eyebrow {
	color: #64748b;
	font-size: 0.82rem;
	font-weight: 500;
	letter-spacing: 0.04em;
	margin-bottom: 8px;
}
.stpl-title-row {
	display: flex;
	align-items: center;
	flex-wrap: wrap;
	gap: 10px;
	margin-bottom: 10px;
}
.stpl-title {
	color: #0f172a;
	font-size: 2rem;
	font-weight: 800;
	line-height: 1.15;
	margin: 0;
}
.stpl-badge {
	display: inline-flex;
	align-items: center;
	font-size: 0.78rem;
	font-weight: 500;
	padding: 3px 10px;
	border-radius: 6px;
	line-height: 1.4;
}
.stpl-badge-days {
	background: #f8fafc;
	border: 1px solid #e2e8f0;
	color: #475569;
}
.stpl-badge-active {
	background: #ecfdf5;
	border: 1px solid #a7f3d0;
	color: #059669;
	font-weight: 600;
	letter-spacing: 0.04em;
}
.stpl-subtitle {
	color: #64748b;
	font-size: 0.94rem;
	line-height: 1.6;
	margin: 0;
}
.stpl-rating-card {
	flex: 0 0 auto;
	display: flex;
	flex-direction: column;
	align-items: flex-end;
	gap: 6px;
	padding: 12px 18px 11px 18px;
	border-radius: 14px;
	border: 1px solid var(--stpl-rate-border, #fecaca);
	background: var(--stpl-rate-bg, linear-gradient(135deg, #fff5f5 0%, #fef2f2 100%));
	box-shadow: 0 6px 18px var(--stpl-rate-shadow, rgba(220, 38, 38, 0.12));
	min-width: 158px;
	cursor: default;
}
.stpl-rating-top {
	display: flex;
	align-items: center;
	gap: 12px;
}
.stpl-rating-num-wrap {
	display: flex;
	flex-direction: column;
	align-items: flex-end;
	line-height: 1;
}
.stpl-rating-label {
	color: var(--stpl-rate-muted, #991b1b);
	font-size: 0.7rem;
	font-weight: 600;
	letter-spacing: 0.08em;
	opacity: 0.78;
	margin-bottom: 5px;
}
.stpl-rating-score-line {
	display: inline-flex;
	align-items: baseline;
	gap: 3px;
}
.stpl-rating-score {
	color: var(--stpl-rate-accent, #dc2626);
	font-size: 2.15rem;
	font-weight: 850;
	line-height: 1;
	letter-spacing: -0.03em;
	font-variant-numeric: tabular-nums;
	text-shadow: 0 2px 10px var(--stpl-rate-shadow, rgba(220, 38, 38, 0.16));
}
.stpl-rating-denom {
	color: var(--stpl-rate-muted, #991b1b);
	font-size: 0.74rem;
	font-weight: 600;
	opacity: 0.55;
}
.stpl-rating-grade {
	display: inline-flex;
	align-items: center;
	justify-content: center;
	width: 44px;
	height: 44px;
	border-radius: 12px;
	background: var(--stpl-rate-badge, linear-gradient(135deg, #ef4444 0%, #dc2626 100%));
	color: #ffffff;
	font-size: 1.55rem;
	font-weight: 900;
	line-height: 1;
	letter-spacing: -0.02em;
	box-shadow: 0 4px 12px var(--stpl-rate-badge-shadow, rgba(220, 38, 38, 0.30));
}
.stpl-rating-bar {
	width: 100%;
	height: 4px;
	border-radius: 999px;
	background: rgba(15, 23, 42, 0.08);
	overflow: hidden;
}
.stpl-rating-bar-fill {
	height: 100%;
	border-radius: 999px;
	background: var(--stpl-rate-badge, linear-gradient(90deg, #ef4444 0%, #dc2626 100%));
}
.stpl-grade-a {
	--stpl-rate-accent: #dc2626;
	--stpl-rate-muted: #991b1b;
	--stpl-rate-border: #fecaca;
	--stpl-rate-bg: linear-gradient(135deg, #fff5f5 0%, #ffe4e6 100%);
	--stpl-rate-shadow: rgba(220, 38, 38, 0.14);
	--stpl-rate-badge: linear-gradient(135deg, #ef4444 0%, #b91c1c 100%);
	--stpl-rate-badge-shadow: rgba(220, 38, 38, 0.32);
}
.stpl-grade-b {
	--stpl-rate-accent: #ea580c;
	--stpl-rate-muted: #9a3412;
	--stpl-rate-border: #fed7aa;
	--stpl-rate-bg: linear-gradient(135deg, #fffbeb 0%, #ffedd5 100%);
	--stpl-rate-shadow: rgba(234, 88, 12, 0.14);
	--stpl-rate-badge: linear-gradient(135deg, #f97316 0%, #dc2626 100%);
	--stpl-rate-badge-shadow: rgba(234, 88, 12, 0.30);
}
.stpl-grade-c {
	--stpl-rate-accent: #2563eb;
	--stpl-rate-muted: #1e40af;
	--stpl-rate-border: #bfdbfe;
	--stpl-rate-bg: linear-gradient(135deg, #f0f9ff 0%, #dbeafe 100%);
	--stpl-rate-shadow: rgba(37, 99, 235, 0.13);
	--stpl-rate-badge: linear-gradient(135deg, #3b82f6 0%, #1d4ed8 100%);
	--stpl-rate-badge-shadow: rgba(37, 99, 235, 0.28);
}
.stpl-grade-d {
	--stpl-rate-accent: #475569;
	--stpl-rate-muted: #334155;
	--stpl-rate-border: #cbd5e1;
	--stpl-rate-bg: linear-gradient(135deg, #f8fafc 0%, #e2e8f0 100%);
	--stpl-rate-shadow: rgba(71, 85, 105, 0.12);
	--stpl-rate-badge: linear-gradient(135deg, #64748b 0%, #475569 100%);
	--stpl-rate-badge-shadow: rgba(71, 85, 105, 0.24);
}
.stpl-grade-e {
	--stpl-rate-accent: #15803d;
	--stpl-rate-muted: #166534;
	--stpl-rate-border: #bbf7d0;
	--stpl-rate-bg: linear-gradient(135deg, #f0fdf4 0%, #dcfce7 100%);
	--stpl-rate-shadow: rgba(21, 128, 61, 0.12);
	--stpl-rate-badge: linear-gradient(135deg, #22c55e 0%, #15803d 100%);
	--stpl-rate-badge-shadow: rgba(21, 128, 61, 0.26);
}
@media (max-width: 720px) {
	.stpl-hero-head {
		flex-direction: column;
		gap: 14px;
	}
	.stpl-rating-card {
		align-items: flex-start;
	}
}
.stpl-kpi-grid {
	display: grid;
	grid-template-columns: repeat(6, minmax(0, 1fr));
	gap: 12px;
}
@media (max-width: 1180px) {
	.stpl-kpi-grid {
		grid-template-columns: repeat(3, minmax(0, 1fr));
	}
}
@media (max-width: 680px) {
	.stpl-kpi-grid {
		grid-template-columns: repeat(2, minmax(0, 1fr));
	}
}
.stpl-kpi-card {
	background: #f8fafc;
	border: 1px solid #eef0f4;
	border-radius: 12px;
	padding: 15px 16px 14px 16px;
	display: flex;
	flex-direction: column;
	justify-content: space-between;
	min-height: 124px;
}
.stpl-kpi-header {
	display: flex;
	align-items: center;
	gap: 6px;
	color: #475569;
	font-size: 0.84rem;
	font-weight: 500;
	margin-bottom: 8px;
}
.stpl-kpi-help {
	display: inline-flex;
	align-items: center;
	justify-content: center;
	width: 16px;
	height: 16px;
	border-radius: 50%;
	border: 1px solid #cbd5e1;
	color: #94a3b8;
	font-size: 0.68rem;
	cursor: help;
}
.stpl-kpi-value {
	font-size: 1.72rem;
	font-weight: 750;
	line-height: 1.15;
	letter-spacing: -0.02em;
	margin-bottom: 8px;
}
.stpl-val-pos {
	color: #dc2626;
}
.stpl-val-neg {
	color: #16a34a;
}
.stpl-val-neutral {
	color: #475569;
}
.stpl-kpi-desc {
	min-height: 2.9em;
	color: #94a3b8;
	font-size: 0.76rem;
	line-height: 1.45;
}
.stpl-section-eyebrow {
	color: #64748b;
	font-size: 0.8rem;
	font-weight: 500;
	margin-bottom: 2px;
}
.stpl-section-title {
	color: #0f172a;
	font-size: 1.28rem;
	font-weight: 750;
	margin: 0 0 6px 0;
}
.stpl-universe-header {
	display: flex;
	align-items: baseline;
	gap: 10px;
	margin: 4px 0 14px 0;
}
.stpl-universe-title {
	color: #0f172a;
	font-size: 1.12rem;
	font-weight: 700;
}
.stpl-universe-count {
	color: #64748b;
	font-size: 0.88rem;
}
.stpl-chip-list {
	display: flex;
	flex-wrap: wrap;
	gap: 10px;
	margin-bottom: 12px;
}
.stpl-chip {
	display: inline-flex;
	align-items: center;
	gap: 8px;
	background: #f8fafc;
	border: 1px solid #e2e8f0;
	border-radius: 10px;
	padding: 8px 14px;
	font-size: 0.9rem;
}
.stpl-chip-code {
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	color: #475569;
	font-size: 0.84rem;
}
.stpl-chip-name {
	color: #0f172a;
	font-weight: 600;
}
.stpl-bench-label {
	color: #64748b;
	font-size: 0.84rem;
	text-align: right;
	padding-top: 8px;
}
.stpl-balance, .stpl-positions th {
	background: #f6f9fe;
	color: #475875;
	padding: 12px;
	border-radius: 10px;
}
.stpl-scroll { overflow: auto; max-height: 480px; border: 1px solid #e6edf5; border-radius: 12px; }
.stpl-scroll table.stpl-positions { width: 100%; white-space: nowrap; text-align: right; font-size: .9rem; }
.stpl-scroll .stpl-positions :is(td,th) { padding: 12px; border: 0; border-bottom: 1px solid #e6edf5; }
.stpl-scroll .stpl-positions :is(td,th):first-child { text-align: left; font-weight: 600; }
.stpl-scroll .stpl-positions th { position: sticky; top: 0; border-radius: 0; }
.stpl-positions small { display: block; color: #7688a3; font-weight: 400; }
[class*="st-key-stpl_"] button[data-variant] p, [class*="st-key-calendar_"] button[data-variant] p { color: inherit; }
[class*="st-key-calendar_"], [class*="st-key-stpl_"] {
	border-color: #e2e8f0; border-radius: 16px; box-shadow: 0 2px 10px #0f172a0a;
}
[class*="st-key-stpl_"] button[data-variant="pills"][data-selected="true"] {
	background: #0f172a; border-color: #0f172a; color: white !important;
}
[class*="st-key-stpl_"] button[data-variant="segmented_control"] {
	border-radius: 20px; border: 0; background: white; color: #64748b;
}
[class*="st-key-stpl_"] button[data-variant="segmented_control"][data-selected="true"] {
	background: #eef2ff; color: #4338ca;
}
[class*="st-key-calendar_"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"]:nth-child(7)) {
	flex-wrap: nowrap; gap: 4px;
}
[class*="st-key-calendar_"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"]:nth-child(7)) > [data-testid="stColumn"] {
	min-width: 0; flex: 1 1 0%;
}
[class*="st-key-calendar_"] button { min-width: 0; padding: 4px; }
[class*="st-key-calendar_"] button:disabled { background: #f1f5f9; border-color: transparent; }
[class*="st-key-calendar_"] button[data-variant="segmented_control"][data-selected="true"],
[class*="st-key-calendar_"] button[kind="primary"] { background: #2563eb; border-color: #2563eb; }
[class*="st-key-calendar_"] button[data-selected="true"] { color: white !important; }
</style>
"""


@dataclass(frozen=True)
class StrategyTemplateConfig:
	"""公共策略展示模板的元信息、标的池与默认对比配置。"""

	key: str
	title: str
	category: str = "量化策略"
	version: str = "1.0.0"
	status: str = "ACTIVE"
	subtitle: str = ""
	description_md: str = ""
	universe_title: str = "选股范围"
	universe_items: Sequence[dict[str, str]] | None = None
	universe_note: str = ""
	strategy_col: str | None = None
	preferred_benchmarks: tuple[str, ...] = ()
	default_benchmark_count: int = 1
	frequency: str = "1d"
	initial_nav: float | None = None  # 全区间首笔交易前的净值；未指定时以首条观测归零


def format_asset_display_code(symbol: str) -> str:
	"""将 6 位证券代码规范化为带交易所后缀的展示格式（如 510300.SH）。"""
	raw = str(symbol or "").strip()
	if not raw:
		return ""
	try:
		return TickerMapper.normalize(raw)
	except Exception:
		return raw


def filter_by_time_range(df: pd.DataFrame, range_key: str) -> pd.DataFrame:
	"""按快捷时间区间筛选含 Date 列的数据表，保证至少保留首尾有效点。"""
	if df.empty or "Date" not in df.columns or range_key == "全部":
		return df.copy()
	out = df.copy()
	dates = pd.to_datetime(out["Date"], errors="coerce")
	valid = dates.notna()
	if not valid.any():
		return out
	out = out.loc[valid].copy()
	dates = dates.loc[valid]
	end_dt = dates.max()
	if range_key == "近1月":
		start_dt = end_dt - pd.DateOffset(months=1)
	elif range_key == "近3月":
		start_dt = end_dt - pd.DateOffset(months=3)
	elif range_key == "近1年":
		start_dt = end_dt - pd.DateOffset(years=1)
	elif range_key == "近3年":
		start_dt = end_dt - pd.DateOffset(years=3)
	elif range_key == "今年以来":
		start_dt = pd.Timestamp(year=end_dt.year, month=1, day=1)
	else:
		return out
	filtered = out.loc[dates >= start_dt].copy()
	return (filtered if not filtered.empty else out.tail(1).copy()).reset_index(drop=True)


def _normalize_benchmark_cols(benchmark_cols: str | Sequence[str] | None) -> list[str]:
	"""将单个或多个基准列名统一规范为去重列表。"""
	if not benchmark_cols:
		return []
	if isinstance(benchmark_cols, str):
		return [benchmark_cols]
	seen: set[str] = set()
	ordered: list[str] = []
	for col in benchmark_cols:
		if col and col not in seen:
			seen.add(col)
			ordered.append(col)
	return ordered


def rebase_cumulative_returns_pct(
	df: pd.DataFrame,
	strategy_col: str,
	benchmark_cols: str | Sequence[str] | None = None,
	*,
	initial_nav: float | None = None,
) -> pd.DataFrame:
	"""用给定的期初净值或首个观测值计算窗口内的累计收益率（百分数）。"""
	clean = df.reset_index(drop=True)
	result = pd.DataFrame({"Date": clean["Date"]})
	benchmarks = _normalize_benchmark_cols(benchmark_cols)
	for col in [strategy_col, *benchmarks]:
		if not col or col not in clean.columns:
			continue
		series = pd.to_numeric(clean[col], errors="coerce")
		valid = series.dropna()
		base = initial_nav if initial_nav is not None else (float(valid.iloc[0]) if not valid.empty else None)
		if not base:
			result[col] = pd.Series([float("nan")] * len(clean))
		else:
			result[col] = ((series / base) - 1.0) * 100.0
	if strategy_col in result.columns:
		for index, bench in enumerate(benchmarks):
			if bench in result.columns:
				excess = result[strategy_col] - result[bench]
				result[f"__excess__:{bench}"] = excess
				if index == 0:
					result["__excess__"] = excess
	return result


def compute_window_drawdowns_pct(
	cumulative_df: pd.DataFrame,
	drawdown_df: pd.DataFrame,
	range_key: str,
	strategy_col: str,
	benchmark_cols: str | Sequence[str] | None = None,
) -> pd.DataFrame:
	"""计算指定时间窗口内的动态回撤曲线（非正百分数，如 -9.1 表示 -9.1%）。"""
	benchmarks = _normalize_benchmark_cols(benchmark_cols)
	cols = [strategy_col, *benchmarks]
	if range_key == "全部" and not drawdown_df.empty and "Date" in drawdown_df.columns and strategy_col in drawdown_df:
		clean_dd = drawdown_df.reset_index(drop=True)
		result = pd.DataFrame({"Date": clean_dd["Date"]})
		for col in cols:
			if col and col in clean_dd.columns:
				result[col] = pd.to_numeric(clean_dd[col], errors="coerce") * 100.0
			elif col in cumulative_df and "Date" in cumulative_df:
				nav = pd.to_numeric(cumulative_df[col], errors="coerce")
				derived = (nav / nav.cummax() - 1) * 100
				derived.index = pd.to_datetime(cumulative_df["Date"], errors="coerce")
				result[col] = pd.to_datetime(result["Date"], errors="coerce").map(derived[~derived.index.duplicated(keep="last")])
		return result

	if not cumulative_df.empty and "Date" in cumulative_df.columns:
		filtered = filter_by_time_range(cumulative_df, range_key)
		result = pd.DataFrame({"Date": filtered["Date"]})
		for col in cols:
			if not col or col not in filtered.columns:
				continue
			nav = pd.to_numeric(filtered[col], errors="coerce")
			running_max = nav.cummax()
			dd = (nav / running_max - 1.0) * 100.0
			result[col] = dd.where(running_max > 0)
		return result

	filtered_dd = filter_by_time_range(drawdown_df, range_key)
	result = pd.DataFrame({"Date": filtered_dd["Date"]})
	for col in cols:
		if col and col in filtered_dd.columns:
			result[col] = pd.to_numeric(filtered_dd[col], errors="coerce") * 100.0
	return result


def extract_hero_metrics(
	*,
	metrics: pd.DataFrame,
	cumulative: pd.DataFrame,
	drawdown: pd.DataFrame,
	summary_row: pd.Series | dict[str, Any] | None = None,
	strategy_col: str | None = None,
) -> dict[str, Any]:
	"""从绩效指标与净值/回撤表中提取顶部 Hero 卡片所需的 6 项核心指标与元信息。"""
	if summary_row is not None:
		row: pd.Series | dict[str, Any] = summary_row
	elif not metrics.empty:
		row = metrics.iloc[0]
	else:
		row = {}

	strategy_name = strategy_col or ""
	if not strategy_name and isinstance(row, (pd.Series, dict)):
		for key in ("策略", "组合", "scenario", "名称", "name"):
			val = row.get(key)
			if val is not None and str(val).strip():
				strategy_name = str(val).strip()
				break

	annual_return = _annual_return_from_row(row)
	cumulative_return = cumulative_return_from_frame(cumulative, strategy_name)
	if cumulative_return is None:
		cumulative_return = _cumulative_return_from_row(row)
	max_drawdown = _max_drawdown_from_row(row)
	volatility = _ratio_from_row(row, ["年化波动率", "年化波动", "波动率", "annual_volatility", "volatility"])
	sharpe = _ratio_from_row(row, ["夏普比率", "夏普", "sharpe", "sharpe_ratio"])
	calmar = _ratio_from_row(row, ["卡尔马比率", "卡玛比率", "卡玛", "calmar", "calmar_ratio"])

	score = _number_or_none(row.get("score")) if isinstance(row, (pd.Series, dict)) else None
	raw_grade = row.get("score_grade") if isinstance(row, (pd.Series, dict)) else None
	grade = next((g for _, g in GRADE_THRESHOLDS if g == raw_grade), None)
	return_points = _number_or_none(row.get("return_points")) if isinstance(row, (pd.Series, dict)) else None
	drawdown_points = _number_or_none(row.get("drawdown_points")) if isinstance(row, (pd.Series, dict)) else None
	sharpe_points = _number_or_none(row.get("sharpe_points")) if isinstance(row, (pd.Series, dict)) else None

	running_days: int | None = None
	latest_date: str | None = None
	for frame in (cumulative, drawdown):
		if not frame.empty and "Date" in frame.columns:
			dates = pd.to_datetime(frame["Date"], errors="coerce").dropna()
			if not dates.empty:
				running_days = int((dates.max() - dates.min()).days) + 1
				latest_date = dates.max().strftime("%Y-%m-%d")
				break

	return {
		"strategy_name": strategy_name,
		"annual_return": annual_return,
		"cumulative_return": cumulative_return,
		"max_drawdown": max_drawdown,
		"volatility": volatility,
		"sharpe": sharpe,
		"calmar": calmar,
		"score": score,
		"score_grade": grade,
		"return_points": return_points,
		"drawdown_points": drawdown_points,
		"sharpe_points": sharpe_points,
		"running_days": running_days,
		"latest_date": latest_date,
	}


def _fmt_pct(value: float | None) -> str:
	if value is None or not math.isfinite(value):
		return "N/A"
	return f"{value * 100:.2f}%"


def _fmt_ratio(value: float | None) -> str:
	if value is None or not math.isfinite(value):
		return "N/A"
	return f"{value:.2f}"


def _val_class(value: float | None, *, neutral: bool = False) -> str:
	if value is None or not math.isfinite(value) or neutral:
		return "stpl-val-neutral"
	return "stpl-val-pos" if value >= 0 else "stpl-val-neg"


def _benchmark_pill_label(bench: str, index: int) -> str:
	return f"{_BENCHMARK_DOTS[index % len(_BENCHMARK_DOTS)]} {bench}"


def _excess_pill_label(bench: str, index: int, total_benchmarks: int) -> str:
	dot = _EXCESS_DOTS[index % len(_EXCESS_DOTS)]
	return f"{dot} 超额" if total_benchmarks == 1 else f"{dot} 超额({bench})"


def _resolve_strategy_and_benchmarks(
	cumulative: pd.DataFrame,
	*,
	strategy_col: str | None,
	summary_name: str,
	preferred_benchmarks: tuple[str, ...],
) -> tuple[str | None, list[str]]:
	"""识别累计净值表中的策略主列与可选基准列，并按偏好排前。"""
	if cumulative.empty or "Date" not in cumulative.columns:
		return None, []
	value_cols = [col for col in cumulative.columns if col != "Date"]
	if not value_cols:
		return None, []
	primary: str | None = None
	for candidate in (strategy_col, summary_name):
		if candidate and candidate in value_cols:
			primary = candidate
			break
	if primary is None:
		primary = value_cols[0]
	benchmarks = [col for col in value_cols if col != primary]
	ordered_preferred = [col for col in preferred_benchmarks if col in benchmarks]
	remaining = [col for col in benchmarks if col not in ordered_preferred]
	return primary, [*ordered_preferred, *remaining]


def _render_hero_rating_html(info: dict[str, Any]) -> str:
	"""构建浮动在顶部卡片右侧的醒目评分与评级铭牌。"""
	score = info.get("score")
	if score is None or not math.isfinite(score):
		return ""
	grade = info.get("score_grade")
	grade_class = f"stpl-grade-{grade.lower()}" if grade in {"A", "B", "C", "D", "E"} else "stpl-grade-c"
	pct = max(0.0, min(100.0, float(score)))
	parts = []
	for label, key in (("收益分", "return_points"), ("回撤分", "drawdown_points"), ("夏普分", "sharpe_points")):
		val = info.get(key)
		if val is not None and math.isfinite(val):
			parts.append(f"{label} {val:.1f}")
	tooltip = " · ".join(parts) if parts else "按收益、回撤与夏普比率计算的百分制综合评分"
	grade_html = f'<div class="stpl-rating-grade">{html.escape(grade)}</div>' if grade else ""
	return (
		f'<div class="stpl-rating-card {grade_class}" title="{html.escape(tooltip)}">'
		f'<div class="stpl-rating-top">'
		f'<div class="stpl-rating-num-wrap">'
		f'<div class="stpl-rating-label">综合评级</div>'
		f'<div class="stpl-rating-score-line">'
		f'<span class="stpl-rating-score">{score:.1f}</span>'
		f'<span class="stpl-rating-denom">/100</span>'
		f"</div></div>"
		f"{grade_html}"
		f"</div>"
		f'<div class="stpl-rating-bar"><div class="stpl-rating-bar-fill" style="width:{pct:.1f}%"></div></div>'
		f"</div>"
	)


def _render_hero_card(config: StrategyTemplateConfig, info: dict[str, Any]) -> None:
	"""渲染顶部策略总览与 6 指标 KPI 卡片。"""
	badges_html = ""
	if info["running_days"] is not None:
		badges_html += f'<span class="stpl-badge stpl-badge-days">运行 {info["running_days"]} 天</span>'
	if config.status:
		badges_html += f'<span class="stpl-badge stpl-badge-active">{html.escape(config.status)}</span>'
	rating_html = _render_hero_rating_html(info)

	cum_desc = f"更新至 {info['latest_date']}" if info["latest_date"] else "回测区间累计收益率"
	kpis = [
		(
			"年化收益",
			"组合年化复合收益率，衡量长期平均每年的增值幅度",
			_fmt_pct(info["annual_return"]),
			_val_class(info["annual_return"]),
			"每年平均增值幅度，数字越高越赚",
		),
		(
			"累计收益",
			"回测区间内的总累计收益率",
			_fmt_pct(info["cumulative_return"]),
			_val_class(info["cumulative_return"]),
			cum_desc,
		),
		(
			"最大回撤",
			"历史净值从峰值到谷底的最大跌幅，衡量极端下行风险",
			_fmt_pct(info["max_drawdown"]),
			"stpl-val-neutral",
			"最大亏损幅度，越小越安全",
		),
		(
			"波动率",
			"年化收益率标准差，衡量组合净值波动幅度",
			_fmt_pct(info["volatility"]),
			"stpl-val-pos" if info["volatility"] is not None else "stpl-val-neutral",
			"组合活跃程度，越高代表波动越大",
		),
		(
			"夏普比率",
			"每承担 1 份风险波动所获得的超额年化收益",
			_fmt_ratio(info["sharpe"]),
			_val_class(info["sharpe"]),
			"每承担1份风险，赚了多少收益",
		),
		(
			"卡玛比率",
			"年化收益率与最大回撤绝对值的比值",
			_fmt_ratio(info["calmar"]),
			_val_class(info["calmar"]),
			"年化收益与最大回撤的比值",
		),
	]
	kpi_cards_html = "".join(
		(
			'<div class="stpl-kpi-card">'
			'<div class="stpl-kpi-header">'
			f"<span>{html.escape(label)}</span>"
			f'<span class="stpl-kpi-help" title="{html.escape(tooltip)}">?</span>'
			"</div>"
			f'<div class="stpl-kpi-value {css_class}">{html.escape(val_text)}</div>'
			f'<div class="stpl-kpi-desc">{html.escape(desc)}</div>'
			"</div>"
		)
		for label, tooltip, val_text, css_class, desc in kpis
	)
	subtitle_html = f'<div class="stpl-subtitle">{html.escape(config.subtitle)}</div>' if config.subtitle else ""

	st.markdown(
		(
			'<div class="stpl-hero-card">'
			'<div class="stpl-hero-head">'
			'<div class="stpl-hero-main">'
			f'<div class="stpl-eyebrow">{html.escape(config.category)} &bull; VERSION {html.escape(config.version)}</div>'
			'<div class="stpl-title-row">'
			f'<div class="stpl-title">{html.escape(config.title)}</div>'
			f"{badges_html}"
			"</div>"
			f"{subtitle_html}"
			"</div>"
			f"{rating_html}"
			"</div>"
			f'<div class="stpl-kpi-grid">{kpi_cards_html}</div>'
			"</div>"
		),
		unsafe_allow_html=True,
	)


def _render_info_and_universe_card(
	config: StrategyTemplateConfig,
	*,
	universe_editor: Callable[[], Any] | None = None,
	universe_editor_label: str = "编辑标的池",
) -> Any:
	"""渲染“策略说明 / 选股范围”卡片，并按需在选股范围内提供可展开编辑器。"""
	editor_result = None
	has_desc = bool(config.description_md.strip())
	items = list(config.universe_items or ())
	has_universe = bool(items) or bool(config.universe_note.strip()) or universe_editor is not None
	if not has_desc and not has_universe:
		return None

	with st.container(border=True, key=f"stpl_info_{config.key}"):
		tab_desc, tab_universe = st.tabs(["策略说明", config.universe_title])
		with tab_desc:
			if has_desc:
				st.markdown(config.description_md)
			elif config.subtitle:
				st.markdown(config.subtitle)
			else:
				st.caption("暂无策略说明。")
		with tab_universe:
			if items:
				preview_limit = 24
				visible = items[:preview_limit]
				chips_html = "".join(
					(
						'<span class="stpl-chip">'
						f'<span class="stpl-chip-code">{html.escape(format_asset_display_code(item.get("symbol", "")))}</span>'
						f'<span class="stpl-chip-name">{html.escape(str(item.get("name", "")))}</span>'
						"</span>"
					)
					for item in visible
				)
				more_note = (
					f'<div class="stpl-kpi-desc">已展示前 {preview_limit} 只，共 {len(items)} 只标的。</div>'
					if len(items) > preview_limit
					else ""
				)
				st.markdown(
					(
						'<div class="stpl-universe-header">'
						f'<span class="stpl-universe-title">{html.escape(config.universe_title)}</span>'
						f'<span class="stpl-universe-count">共 {len(items)} 只</span>'
						"</div>"
						f'<div class="stpl-chip-list">{chips_html}</div>'
						f"{more_note}"
					),
					unsafe_allow_html=True,
				)
			if config.universe_note.strip():
				st.markdown(config.universe_note)
			if universe_editor is not None:
				with st.expander(universe_editor_label, expanded=False):
					editor_result = universe_editor()
	return editor_result


def _render_return_curve_card(
	config: StrategyTemplateConfig,
	cumulative: pd.DataFrame,
	strategy_col: str,
	benchmarks: list[str],
) -> list[str]:
	"""渲染“收益曲线 · 策略 vs 基准累计收益”卡片，支持多选基准并返回已选基准列名列表。"""
	with st.container(border=True, key=f"stpl_returns_{config.key}"):
		header_left, bench_lbl_col, bench_sel_col, range_col = st.columns([2.0, 0.42, 1.85, 2.7])
		with header_left:
			st.markdown(
				'<div class="stpl-section-eyebrow">收益曲线</div>'
				'<div class="stpl-section-title">策略 vs 基准累计收益</div>',
				unsafe_allow_html=True,
			)
		selected_benchmarks: list[str] = []
		if benchmarks:
			bench_key = f"{config.key}_benchmarks_select"
			if bench_key in st.session_state:
				current = st.session_state[bench_key]
				valid = [b for b in current if b in benchmarks]
				if valid != current:
					st.session_state[bench_key] = valid
			preferred = [b for b in config.preferred_benchmarks if b in benchmarks]
			default_selected = preferred or benchmarks[: max(0, config.default_benchmark_count)]
			with bench_lbl_col:
				st.markdown('<div class="stpl-bench-label">基准</div>', unsafe_allow_html=True)
			with bench_sel_col:
				selected_benchmarks = st.multiselect(
					"基准",
					benchmarks,
					default=None if bench_key in st.session_state else default_selected,
					placeholder="选择基准",
					label_visibility="collapsed",
					key=bench_key,
				)
		with range_col:
			range_key = st.segmented_control(
				"收益区间",
				TIME_RANGE_OPTIONS,
				default="全部",
				label_visibility="collapsed",
				key=f"{config.key}_return_range",
			) or "全部"

		strategy_pill = "🔴 策略"
		bench_pills = [(bench, _benchmark_pill_label(bench, i)) for i, bench in enumerate(selected_benchmarks)]
		excess_pills = [
			(bench, _excess_pill_label(bench, i, len(selected_benchmarks)))
			for i, bench in enumerate(selected_benchmarks)
		]
		pill_options = [strategy_pill, *[p for _, p in bench_pills], *[p for _, p in excess_pills]]
		default_pills = [strategy_pill, *[p for _, p in bench_pills]]
		bench_sig = "|".join(selected_benchmarks)
		active_pills = st.pills(
			"显示曲线",
			pill_options,
			default=default_pills,
			selection_mode="multi",
			label_visibility="collapsed",
			key=f"{config.key}_return_series_{bench_sig}",
		)
		if not active_pills:
			active_pills = [strategy_pill]

		filtered = filter_by_time_range(cumulative, range_key)
		pct_df = rebase_cumulative_returns_pct(
			filtered, strategy_col, selected_benchmarks,
			initial_nav=config.initial_nav if range_key == "全部" else None,
		)

		series_specs: list[tuple[str, str, str]] = []
		if strategy_pill in active_pills:
			series_specs.append((strategy_col, "策略", "strategy"))
		for bench, pill in bench_pills:
			if pill in active_pills and bench in pct_df.columns:
				series_specs.append((bench, bench, "benchmark"))
		for bench, pill in excess_pills:
			col = f"__excess__:{bench}"
			if pill in active_pills and col in pct_df.columns:
				label = "超额" if len(selected_benchmarks) == 1 else f"超额({bench})"
				series_specs.append((col, label, "excess"))

		spec = build_return_comparison_chart(pct_df, series_specs)
		st.echarts_chart(spec, height=430, theme=None, alt="策略 vs 基准累计收益")
	return selected_benchmarks


def _render_drawdown_curve_card(
	config: StrategyTemplateConfig,
	cumulative: pd.DataFrame,
	drawdown: pd.DataFrame,
	strategy_col: str,
	selected_benchmarks: list[str],
) -> None:
	"""渲染“回撤曲线 · 策略 vs 基准回撤”卡片，同步展示全部已选基准。"""
	with st.container(border=True, key=f"stpl_drawdown_{config.key}"):
		header_left, range_col = st.columns([3.8, 2.8])
		with header_left:
			st.markdown(
				'<div class="stpl-section-eyebrow">回撤曲线</div>'
				'<div class="stpl-section-title">动态回撤</div>',
				unsafe_allow_html=True,
			)
		with range_col:
			range_key = st.segmented_control(
				"回撤区间",
				TIME_RANGE_OPTIONS,
				default="全部",
				label_visibility="collapsed",
				key=f"{config.key}_drawdown_range",
			) or "全部"

		strategy_pill = "🔴 策略"
		bench_pills = [(bench, _benchmark_pill_label(bench, i)) for i, bench in enumerate(selected_benchmarks)]
		pill_options = [strategy_pill, *[p for _, p in bench_pills]]
		bench_sig = "|".join(selected_benchmarks)
		active_pills = st.pills(
			"显示回撤曲线",
			pill_options,
			default=pill_options,
			selection_mode="multi",
			label_visibility="collapsed",
			key=f"{config.key}_drawdown_series_{bench_sig}",
		)
		if not active_pills:
			active_pills = [strategy_pill]

		dd_pct_df = compute_window_drawdowns_pct(
			cumulative,
			drawdown,
			range_key,
			strategy_col,
			selected_benchmarks,
		)
		series_specs: list[tuple[str, str, str]] = []
		if strategy_pill in active_pills:
			series_specs.append((strategy_col, "策略", "strategy"))
		for bench, pill in bench_pills:
			if pill in active_pills and bench in dd_pct_df.columns:
				series_specs.append((bench, bench, "benchmark"))

		spec = build_drawdown_comparison_chart(dd_pct_df, series_specs)
		st.echarts_chart(spec, height=360, theme=None, alt="策略 vs 基准回撤")


def _render_details_section(
	*,
	metrics: pd.DataFrame,
	weights: pd.DataFrame | None,
	extra_charts: Sequence[tuple[str, str, Any, int, str]],
	detail_tabs: Sequence[tuple[str, pd.DataFrame | None]],
	include_metrics_tab: bool,
	metrics_tab_label: str,
	detail_column_config: Callable[[str, pd.DataFrame], dict[str, Any]] | None,
) -> None:
	"""渲染持仓权重图、扩展图表与绩效/数据明细标签页。"""
	if weights is not None and not weights.empty and "Date" in weights.columns:
		with st.container(border=True):
			st.markdown(
				'<div class="stpl-section-eyebrow">仓位分布</div>'
				'<div class="stpl-section-title">调仓目标权重</div>',
				unsafe_allow_html=True,
			)
			st.echarts_chart(draw_weight_area(weights), height=420, alt="每日持仓权重")

	for eyebrow, title, spec, height, alt in extra_charts:
		with st.container(border=True):
			st.markdown(
				f'<div class="stpl-section-eyebrow">{html.escape(eyebrow)}</div>'
				f'<div class="stpl-section-title">{html.escape(title)}</div>',
				unsafe_allow_html=True,
			)
			st.echarts_chart(spec, height=height, alt=alt)

	tabs_data: list[tuple[str, pd.DataFrame]] = []
	if include_metrics_tab and not metrics.empty:
		tabs_data.append((metrics_tab_label, metrics))
	for label, frame in detail_tabs:
		if frame is not None and not frame.empty:
			tabs_data.append((label, frame))

	if not tabs_data:
		return

	with st.container(border=True):
		st.markdown(
			'<div class="stpl-section-eyebrow">数据明细</div>'
			'<div class="stpl-section-title">绩效对比与历史记录</div>',
			unsafe_allow_html=True,
		)
		tabs = st.tabs([label for label, _ in tabs_data])
		for tab, (label, frame) in zip(tabs, tabs_data):
			with tab:
				columns = detail_column_config(label, frame) if detail_column_config else None
				st.dataframe(frame, width="stretch", column_config=columns)


def render_strategy_dashboard(
	config: StrategyTemplateConfig,
	*,
	metrics: pd.DataFrame,
	cumulative: pd.DataFrame,
	drawdown: pd.DataFrame,
	summary_row: pd.Series | dict[str, Any] | None = None,
	weights: pd.DataFrame | None = None,
	records: pd.DataFrame | None = None,
	account: pd.DataFrame | None = None,
	trades: pd.DataFrame | None = None,
	extra_charts: Sequence[tuple[str, str, Any, int, str]] = (),
	detail_tabs: Sequence[tuple[str, pd.DataFrame | None]] = (),
	include_metrics_tab: bool = True,
	metrics_tab_label: str = "绩效指标",
	detail_column_config: Callable[[str, pd.DataFrame], dict[str, Any]] | None = None,
	universe_editor: Callable[[], Any] | None = None,
	universe_editor_label: str = "编辑标的池",
	fallback_image: tuple[str, str] | None = None,
) -> Any:
	"""按统一卡片式仪表盘模板渲染策略总览、说明与选股范围、收益回撤曲线及明细表。"""
	st.markdown(STRATEGY_TEMPLATE_CSS, unsafe_allow_html=True)

	info = extract_hero_metrics(
		metrics=metrics,
		cumulative=cumulative,
		drawdown=drawdown,
		summary_row=summary_row,
		strategy_col=config.strategy_col,
	)
	_render_hero_card(config, info)

	editor_result = _render_info_and_universe_card(
		config,
		universe_editor=universe_editor,
		universe_editor_label=universe_editor_label,
	)

	strategy_col, benchmarks = _resolve_strategy_and_benchmarks(
		cumulative,
		strategy_col=config.strategy_col,
		summary_name=info["strategy_name"],
		preferred_benchmarks=config.preferred_benchmarks,
	)
	if strategy_col is not None:
		selected_benchmarks = _render_return_curve_card(config, cumulative, strategy_col, benchmarks)
		has_drawdown = not drawdown.empty and "Date" in drawdown.columns
		if has_drawdown or not cumulative.empty:
			_render_drawdown_curve_card(config, cumulative, drawdown, strategy_col, selected_benchmarks)
		render_strategy_calendar(
			config.key, cumulative, strategy_col, weights=weights, records=records, account=account, trades=trades,
			frequency=config.frequency,
		)
	elif fallback_image is not None:
		img_path, img_caption = fallback_image
		with st.container(border=True):
			st.markdown(
				'<div class="stpl-section-eyebrow">收益曲线</div>'
				'<div class="stpl-section-title">历史回测净值图</div>',
				unsafe_allow_html=True,
			)
			st.image(img_path, caption=img_caption, width="stretch")

	_render_details_section(
		metrics=metrics,
		weights=weights,
		extra_charts=extra_charts,
		detail_tabs=detail_tabs,
		include_metrics_tab=include_metrics_tab,
		metrics_tab_label=metrics_tab_label,
		detail_column_config=detail_column_config,
	)
	return editor_result
