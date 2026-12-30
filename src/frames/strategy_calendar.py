"""回测交易日热力日历、区间收益和持仓快照。"""

from __future__ import annotations

import calendar
from html import escape
import math
import re

import pandas as pd
import streamlit as st

CALENDAR_HEATMAP_CSS = """
<style>
[class*="st-key-calendar_"] {
	background: #ffffff;
	border-color: #e2e8f0;
	border-radius: 16px;
	box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
}
[class*="st-key-calendar_"] .stElementContainer:has([data-testid="stMarkdownContainer"] > style) {
	display: none !important;
}
[class*="st-key-calendar_"] button[data-variant="segmented_control"] {
	border-radius: 20px;
	border: 0;
	background: #f8fafc;
	color: #64748b;
}
[class*="st-key-calendar_"] button[data-variant="segmented_control"][data-selected="true"] {
	background: #eef2ff;
	color: #4338ca !important;
	font-weight: 600;
}
[class*="st-key-calendar_"] button[data-variant] p {
	color: inherit;
}
[class*="st-key-calendar_"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"]:nth-child(6)) {
	flex-wrap: nowrap;
	gap: 8px;
}
[class*="st-key-calendar_"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"]:nth-child(6)) > [data-testid="stColumn"] {
	min-width: 0;
	flex: 1 1 0%;
}
[class*="st-key-calendar_"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"]:nth-child(6)) .stElementContainer {
	margin-bottom: 0;
}
.stpl-cal-head {
	text-align: center;
	color: #475569;
	font-size: 0.84rem;
	font-weight: 500;
	padding: 2px 0 4px 0;
	letter-spacing: 0.02em;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"],
[class*="st-key-calendar_"] button[data-testid="stBaseButton-primary"] {
	width: 100%;
	min-width: 0;
	min-height: 98px;
	height: 100%;
	padding: 10px 8px;
	border-radius: 10px;
	border: 1px solid rgba(15, 23, 42, 0.06);
	background: #f8fafc;
	color: #0f172a;
	display: flex;
	flex-direction: column;
	align-items: center;
	justify-content: center;
	box-shadow: none;
	transition: transform 0.12s ease, box-shadow 0.12s ease, filter 0.12s ease;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"]:hover:not(:disabled),
[class*="st-key-calendar_"] button[data-testid="stBaseButton-primary"]:hover:not(:disabled) {
	filter: brightness(0.965);
	transform: translateY(-1px);
	box-shadow: 0 3px 10px rgba(15, 23, 42, 0.09);
	border-color: rgba(15, 23, 42, 0.12);
	color: #0f172a;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-primary"] {
	box-shadow: inset 0 0 0 2px #1e293b, 0 3px 10px rgba(15, 23, 42, 0.14);
	border-color: #1e293b;
	color: #0f172a;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"]:disabled {
	background: #f8fafc;
	border: 1px dashed #e2e8f0;
	color: #94a3b8;
	opacity: 0.72;
	cursor: default;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"] [data-testid="stMarkdownContainer"],
[class*="st-key-calendar_"] button[data-testid="stBaseButton-primary"] [data-testid="stMarkdownContainer"] {
	width: 100%;
	display: flex;
	flex-direction: column;
	align-items: center;
	justify-content: center;
	gap: 2px;
	text-align: center;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"] [data-testid="stMarkdownContainer"] p,
[class*="st-key-calendar_"] button[data-testid="stBaseButton-primary"] [data-testid="stMarkdownContainer"] p {
	margin: 0;
	padding: 0;
	line-height: 1.32;
	color: #334155;
	font-size: 0.72rem;
	font-weight: 450;
	font-variant-numeric: tabular-nums;
	white-space: nowrap;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"] [data-testid="stMarkdownContainer"] p:first-child,
[class*="st-key-calendar_"] button[data-testid="stBaseButton-primary"] [data-testid="stMarkdownContainer"] p:first-child {
	color: #475569;
	font-size: 0.76rem;
	font-weight: 500;
	margin-bottom: 1px;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"] [data-testid="stMarkdownContainer"] p:nth-child(2),
[class*="st-key-calendar_"] button[data-testid="stBaseButton-primary"] [data-testid="stMarkdownContainer"] p:nth-child(2) {
	color: #0f172a;
	font-size: 1.04rem;
	font-weight: 800;
	line-height: 1.24;
	margin: 1px 0 2px 0;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"] [data-testid="stMarkdownContainer"] p:nth-child(2) strong,
[class*="st-key-calendar_"] button[data-testid="stBaseButton-primary"] [data-testid="stMarkdownContainer"] p:nth-child(2) strong {
	color: #0f172a;
	font-weight: 800;
}
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"]:disabled [data-testid="stMarkdownContainer"] p,
[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"]:disabled [data-testid="stMarkdownContainer"] p:nth-child(2) {
	color: #94a3b8;
	font-weight: 500;
	font-size: 0.78rem;
}
.stpl-cal-week {
	min-height: 98px;
	height: 100%;
	box-sizing: border-box;
	background: #f8fafc;
	border: 1px solid #e2e8f0;
	border-radius: 10px;
	padding: 10px 14px;
	display: flex;
	flex-direction: column;
	justify-content: center;
	align-items: flex-start;
	gap: 2px;
	font-variant-numeric: tabular-nums;
}
.stpl-cal-week-pos {
	background: #fff9f9;
	border-color: #f3e0e0;
}
.stpl-cal-week-neg {
	background: #f5fbf7;
	border-color: #d9efe1;
}
.stpl-cal-week-title {
	color: #475569;
	font-size: 0.76rem;
	font-weight: 500;
	line-height: 1.3;
	white-space: nowrap;
}
.stpl-cal-week-ret {
	font-size: 1.04rem;
	font-weight: 800;
	line-height: 1.24;
	margin: 1px 0 2px 0;
}
.stpl-cal-pos {
	color: #dc2626;
}
.stpl-cal-neg {
	color: #16a34a;
}
.stpl-cal-flat {
	color: #475569;
}
.stpl-cal-week-sub {
	color: #334155;
	font-size: 0.72rem;
	font-weight: 450;
	line-height: 1.32;
	white-space: nowrap;
}
.stpl-cal-divider {
	border-top: 1px solid #e2e8f0;
	margin: 14px 0 10px 0;
}
@media (max-width: 768px) {
	[class*="st-key-calendar_"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"]:nth-child(6)) {
		gap: 4px;
		overflow-x: auto;
	}
	[class*="st-key-calendar_"] button[data-testid="stBaseButton-secondary"],
	[class*="st-key-calendar_"] button[data-testid="stBaseButton-primary"],
	.stpl-cal-week {
		min-height: 82px;
		padding: 6px 4px;
	}
}
</style>
"""


def _css_key_class(widget_key: str) -> str:
	"""返回 Streamlit 为 widget key 生成的精确 st-key-* CSS 类名。"""
	return "st-key-" + re.sub(r"[^a-zA-Z0-9_-]", "-", widget_key.strip())


def _dated(frame, column):
	if frame is None or column not in frame:
		return pd.DataFrame()
	dates = pd.to_datetime(frame[column].astype(str), errors="coerce").dt.normalize()
	return frame.drop(columns=column).set_axis(dates).loc[dates.notna().to_numpy()].sort_index(kind="stable")


def _clean_nav_series(frame: pd.DataFrame, column: str | None) -> pd.Series:
	if not column or column not in frame:
		return pd.Series(dtype="float64")
	series = pd.to_numeric(frame[column], errors="coerce").dropna()
	return series[~series.index.duplicated(keep="last")]


def _short_benchmark_label(name: str | None) -> str:
	if not name:
		return ""
	text = str(name).strip()
	for keyword, short in (
		("中证2000", "2000"),
		("中证1000", "1000"),
		("中证500", "500"),
		("沪深300", "300"),
		("科创50", "科创50"),
		("创业板", "创业板"),
		("上证50", "上证50"),
		("红利", "红利"),
	):
		if keyword in text:
			return short
	cleaned = re.sub(r"[*_`~\[\]()]", "", text)
	return cleaned if len(cleaned) <= 5 else cleaned[:4]


def _daily_return_map(series: pd.Series) -> dict[pd.Timestamp, float]:
	if series.empty:
		return {}
	values = series.to_numpy(dtype=float)
	prev = pd.Series(values).shift(1).fillna(1.0).to_numpy(dtype=float)
	result: dict[pd.Timestamp, float] = {}
	for dt, cur, base in zip(series.index, values, prev):
		if base > 0 and math.isfinite(cur) and math.isfinite(base):
			result[dt] = float(cur / base - 1.0)
	return result


def _period_return(series: pd.Series, period_dates: pd.DatetimeIndex) -> float | None:
	if series.empty or len(period_dates) == 0:
		return None
	valid = period_dates[period_dates.isin(series.index)]
	if len(valid) == 0:
		return None
	start_pos = series.index.get_loc(valid[0])
	base = float(series.iloc[start_pos - 1]) if start_pos > 0 else 1.0
	end_val = float(series.loc[valid[-1]])
	if base <= 0 or not math.isfinite(end_val) or not math.isfinite(base):
		return None
	return end_val / base - 1.0


def _relative_excess(strategy_ret: float | None, benchmark_ret: float | None) -> float | None:
	if strategy_ret is None or benchmark_ret is None:
		return None
	denom = 1.0 + benchmark_ret
	if denom > 0 and math.isfinite(denom):
		return (1.0 + strategy_ret) / denom - 1.0
	return strategy_ret - benchmark_ret


def _return_tile_bg(ret: float | None, *, scale: float = 0.022) -> str:
	"""按涨跌幅映射到红涨绿跌平滑渐变底色（保持深色文字高对比度）。"""
	if ret is None or not math.isfinite(ret) or abs(ret) < 1e-9:
		return "#f1f5f9"
	t = min(1.0, abs(ret) / max(scale, 1e-6))
	if ret > 0:
		c0, c1 = (254, 232, 232), (245, 118, 118)
	else:
		c0, c1 = (226, 247, 233), (88, 206, 126)
	rgb = tuple(round(a + (b - a) * t) for a, b in zip(c0, c1))
	return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def _format_tile_label(
	header: str,
	ret: float | None,
	bench_short: str,
	bench_ret: float | None,
	excess_ret: float | None,
) -> str:
	lines = [header, f"**{ret:+.2%}**" if ret is not None else "—"]
	if bench_short and bench_ret is not None:
		lines.append(f"{bench_short} {bench_ret:+.2%}")
	if excess_ret is not None:
		lines.append(f"超额 {excess_ret:+.2%}")
	return "\n\n".join(lines)


def _summary_card_html(
	title: str,
	ret: float | None,
	bench_short: str,
	bench_ret: float | None,
	excess_ret: float | None,
) -> str:
	if ret is None:
		tone_cls, val_cls, ret_text = "", "stpl-cal-flat", "—"
	elif ret > 1e-9:
		tone_cls, val_cls, ret_text = " stpl-cal-week-pos", "stpl-cal-pos", f"{ret:+.2%}"
	elif ret < -1e-9:
		tone_cls, val_cls, ret_text = " stpl-cal-week-neg", "stpl-cal-neg", f"{ret:+.2%}"
	else:
		tone_cls, val_cls, ret_text = "", "stpl-cal-flat", f"{ret:+.2%}"
	bench_html = (
		f'<div class="stpl-cal-week-sub">{escape(bench_short)} {bench_ret:+.2%}</div>'
		if bench_short and bench_ret is not None
		else ""
	)
	excess_html = (
		f'<div class="stpl-cal-week-sub">超额 {excess_ret:+.2%}</div>'
		if excess_ret is not None
		else ""
	)
	return (
		f'<div class="stpl-cal-week{tone_cls}">'
		f'<div class="stpl-cal-week-title">{escape(title)}</div>'
		f'<div class="stpl-cal-week-ret {val_cls}">{escape(ret_text)}</div>'
		f"{bench_html}"
		f"{excess_html}"
		f"</div>"
	)


def _snapshot(weights, records, day):
	targets = weights.loc[:day] if not weights.empty else weights
	actual = records.loc[[day]] if day in records.index else pd.DataFrame()
	if not targets.empty:
		row = targets.iloc[-1].drop(labels="权重合计", errors="ignore")
		values = pd.to_numeric(row, errors="coerce").dropna().sort_values(ascending=False)
		if not values.empty:
			if values.min() >= 0 and values.sum() <= 1 + 1e-8 and "现金" not in values:
				values.loc["现金"] = max(0, 1 - values.sum())
			frame = pd.DataFrame({"标的": values.index, "目标权重": values.values})
			if {"标的", "组合权重"}.issubset(actual):
				frame = frame.merge(actual, how="outer", on="标的")
				frame["组合权重"] = frame["组合权重"].fillna(0.)
				frame["组合持仓"] = frame["组合持仓"].fillna(0.)
				frame = frame.sort_values("组合权重", ascending=False, kind="stable")
			return targets.index[-1], frame
	if "组合总市值" in records:
		return (day if not actual.empty else None), actual
	data = records
	if not data.empty:
		data = data.loc[:day]
	if data.empty:
		return None, pd.DataFrame()
	stamp = data.index[-1]
	return stamp, data.loc[[stamp]]


def _choose_date(
	nav: pd.Series,
	bench_nav: pd.Series,
	bench_short: str,
	key: str,
	events: set[pd.Timestamp],
	*,
	frequency: str = "1d",
) -> tuple[pd.DatetimeIndex, str]:
	dates = nav.index
	daily_rets = _daily_return_map(nav)
	bench_daily_rets = _daily_return_map(bench_nav)

	head_left, head_mid, head_right = st.columns([2.6, 1.15, 1.15], vertical_alignment="bottom")
	with head_left:
		st.markdown(
			'<div class="stpl-section-eyebrow">历史回测</div>'
			'<div class="stpl-section-title">收益与持仓日历</div>',
			unsafe_allow_html=True,
		)
	with head_mid:
		mode = st.segmented_control(
			"查看周期",
			["日", "月", "年"],
			default="日",
			key=f"{key}_mode",
			label_visibility="collapsed",
		) or "日"

	labels = dates.strftime("%Y-%m" if mode == "日" else "%Y")
	periods = labels.unique().tolist()[::-1]
	with head_right:
		period = st.selectbox(
			"日历区间",
			periods,
			key=f"{key}_{mode}_period",
			label_visibility="collapsed",
		)

	visible = dates[labels == period]
	tile_css_rules: list[str] = []

	if mode == "年":
		years = dates.year.unique().tolist()
		selected_year = int(period)
		per_row = min(6, max(1, len(years)))
		for offset in range(0, len(years), per_row):
			row_years = years[offset : offset + per_row]
			cols = st.columns(6, gap="small")
			for col, yr in zip(cols, row_years):
				yr_dates = dates[dates.year == yr]
				yr_ret = _period_return(nav, yr_dates)
				yr_bench = _period_return(bench_nav, yr_dates)
				yr_excess = _relative_excess(yr_ret, yr_bench)
				btn_key = f"{key}_yr_{yr}"
				tile_css_rules.append(
					f".{_css_key_class(btn_key)} button {{ background: {_return_tile_bg(yr_ret, scale=0.30)} !important; }}"
				)
				col.button(
					_format_tile_label(f"{yr}年", yr_ret, bench_short, yr_bench, yr_excess),
					key=btn_key,
					width="stretch",
					type="primary" if yr == selected_year else "secondary",
					on_click=st.session_state.__setitem__,
					args=(f"{key}_{mode}_period", str(yr)),
				)
		if tile_css_rules:
			st.markdown(f"<style>{''.join(tile_css_rules)}</style>", unsafe_allow_html=True)
		return visible, mode

	if mode == "月":
		months = visible.month.unique().tolist()
		month_key = f"{key}_{period}_month"
		if st.session_state.get(month_key) not in months:
			st.session_state[month_key] = months[-1]
		selected_month = int(st.session_state[month_key])
		for row_start in (1, 7):
			cols = st.columns(6, gap="small")
			for col, m in zip(cols, range(row_start, row_start + 6)):
				m_dates = visible[visible.month == m]
				btn_key = f"{key}_{period}_m{m}"
				if len(m_dates) == 0:
					col.button(f"{m}月\n\n—", key=btn_key, disabled=True, width="stretch")
					continue
				m_ret = _period_return(nav, m_dates)
				m_bench = _period_return(bench_nav, m_dates)
				m_excess = _relative_excess(m_ret, m_bench)
				tile_css_rules.append(
					f".{_css_key_class(btn_key)} button {{ background: {_return_tile_bg(m_ret, scale=0.08)} !important; }}"
				)
				col.button(
					_format_tile_label(f"{m}月", m_ret, bench_short, m_bench, m_excess),
					key=btn_key,
					width="stretch",
					type="primary" if m == selected_month else "secondary",
					on_click=st.session_state.__setitem__,
					args=(month_key, m),
				)
		if tile_css_rules:
			st.markdown(f"<style>{''.join(tile_css_rules)}</style>", unsafe_allow_html=True)
		return visible[visible.month == selected_month], mode

	# 日视图：周一至周五热力卡片 + 周合计卡片
	selected_key = f"{key}_selected"
	if st.session_state.get(selected_key) not in visible:
		st.session_state[selected_key] = visible[-1]
	selected_day = st.session_state[selected_key]
	lookup = {date.day: date for date in visible}
	max_trading_day = max(lookup)
	has_weekend = any(dt.weekday() >= 5 for dt in visible)

	if not has_weekend:
		headers = ("周一", "周二", "周三", "周四", "周五", "周合计")
		for column, label in zip(st.columns(6, gap="small"), headers):
			column.markdown(f'<div class="stpl-cal-head">{label}</div>', unsafe_allow_html=True)

		for week in calendar.Calendar().monthdayscalendar(visible[-1].year, visible[-1].month):
			weekdays = week[:5]
			week_dates = pd.DatetimeIndex([lookup[num] for num in weekdays if num and num in lookup])
			if len(week_dates) == 0:
				continue
			cols = st.columns(6, gap="small")
			for column, number in zip(cols[:5], weekdays):
				if not number:
					continue
				dt = lookup.get(number)
				if dt is None:
					if frequency == "1d" and number < max_trading_day:
						column.button(
							f"{number}\n\n—",
							key=f"{key}_{period}_{number}",
							disabled=True,
							width="stretch",
						)
					continue
				day_ret = daily_rets.get(dt)
				day_bench = bench_daily_rets.get(dt)
				day_excess = (day_ret - day_bench) if (day_ret is not None and day_bench is not None) else None
				btn_key = f"{key}_{period}_{number}"
				tile_css_rules.append(
					f".{_css_key_class(btn_key)} button {{ background: {_return_tile_bg(day_ret)} !important; }}"
				)
				day_header = f"{number} ·" if dt in events else str(number)
				column.button(
					_format_tile_label(day_header, day_ret, bench_short, day_bench, day_excess),
					key=btn_key,
					width="stretch",
					type="primary" if dt == selected_day else "secondary",
					on_click=st.session_state.__setitem__,
					args=(selected_key, dt),
				)

			week_ret = _period_return(nav, week_dates)
			week_bench = _period_return(bench_nav, week_dates)
			week_excess = _relative_excess(week_ret, week_bench)
			week_title = "周合计" if len(week_dates) == 5 else "周合计(部分)"
			cols[5].markdown(
				_summary_card_html(week_title, week_ret, bench_short, week_bench, week_excess),
				unsafe_allow_html=True,
			)
	else:
		for column, label in zip(st.columns(7, gap="small"), ("周一", "周二", "周三", "周四", "周五", "周六", "周日")):
			column.markdown(f'<div class="stpl-cal-head">{label}</div>', unsafe_allow_html=True)
		for week in calendar.Calendar().monthdayscalendar(visible[-1].year, visible[-1].month):
			if not any(num and num in lookup for num in week):
				continue
			for column, number in zip(st.columns(7, gap="small"), week):
				if not number:
					continue
				dt = lookup.get(number)
				if dt is None:
					if number < max_trading_day:
						column.button(f"{number}\n\n—", key=f"{key}_{period}_{number}", disabled=True, width="stretch")
					continue
				day_ret = daily_rets.get(dt)
				day_bench = bench_daily_rets.get(dt)
				day_excess = (day_ret - day_bench) if (day_ret is not None and day_bench is not None) else None
				btn_key = f"{key}_{period}_{number}"
				tile_css_rules.append(
					f".{_css_key_class(btn_key)} button {{ background: {_return_tile_bg(day_ret)} !important; }}"
				)
				day_header = f"{number} ·" if dt in events else str(number)
				column.button(
					_format_tile_label(day_header, day_ret, bench_short, day_bench, day_excess),
					key=btn_key,
					width="stretch",
					type="primary" if dt == selected_day else "secondary",
					on_click=st.session_state.__setitem__,
					args=(selected_key, dt),
				)

	if tile_css_rules:
		st.markdown(f"<style>{''.join(tile_css_rules)}</style>", unsafe_allow_html=True)
	caption_parts = ["点击交易日查看持仓与成交明细", "红涨绿跌（颜色深浅表示涨跌幅）"]
	if bench_short:
		caption_parts.append(f"对比基准：{bench_short}")
	if events:
		caption_parts.append("圆点为目标权重记录日")
	st.caption(" · ".join(caption_parts))
	return visible[visible == selected_day], mode


def _table(frame):
	formatted = frame.copy()
	for column in formatted:
		if column in ("目标权重", "组合权重", "目标仓位"):
			formatted[column] = pd.to_numeric(formatted[column], errors="coerce").map("{:.2%}".format, na_action="ignore")
		elif column in ("组合持仓", "收盘价", "组合总市值", "现金", "估值价"):
			pattern = "¥{:,.4f}" if column in ("收盘价", "估值价") else "{:,.2f}"
			formatted[column] = pd.to_numeric(formatted[column], errors="coerce").map(pattern.format, na_action="ignore")
	if {"标的", "组合持仓"}.issubset(frame):
		cash = frame["标的"].eq("现金")
		formatted.loc[cash, "组合持仓"] = "¥" + formatted.loc[cash, "组合持仓"]
		formatted.loc[~cash, "组合持仓"] = formatted.loc[~cash, "组合持仓"].str.replace(r"\.00$", "", regex=True) + " 份"
	codes = formatted.pop("代码").fillna("") if "代码" in formatted else [""] * len(formatted)
	header = "".join(f"<th>{escape(str(name))}</th>" for name in formatted)
	rows = []
	for code, row in zip(codes, formatted.itertuples(index=False, name=None)):
		cells = [escape(str(value)) if pd.notna(value) else "—" for value in row]
		if code:
			cells[0] += f"<small>{escape(str(code))}</small>"
		rows.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
	return f'<table class="stpl-positions"><thead><tr>{header}</tr></thead><tbody>{"".join(rows)}</tbody></table>'


def _colored(value):
	if value is None:
		return "—"
	color = "#dc2626" if value >= 0 else "#16a34a"
	return f'<b style="color:{color}">{value:+.2%}</b>'


def render_strategy_calendar(
	key,
	cumulative,
	strategy_col,
	*,
	benchmark_col=None,
	weights=None,
	records=None,
	account=None,
	trades=None,
	frequency="1d",
):
	dated_cum = _dated(cumulative, "Date")
	nav = _clean_nav_series(dated_cum, strategy_col)
	if nav.empty:
		return
	bench_nav = _clean_nav_series(dated_cum, benchmark_col) if benchmark_col and benchmark_col != strategy_col else pd.Series(dtype="float64")
	bench_short = _short_benchmark_label(benchmark_col) if not bench_nav.empty else ""
	targets = _dated(weights, "Date")
	holdings = _dated(records, "Date")

	st.markdown(CALENDAR_HEATMAP_CSS, unsafe_allow_html=True)
	with st.container(border=True, key=f"calendar_{key}"):
		period, mode = _choose_date(nav, bench_nav, bench_short, key, set(targets.index), frequency=frequency)
		day = period[-1]
		change = _period_return(nav, period)
		bench_change = _period_return(bench_nav, period)
		if mode == "日" and change is not None and bench_change is not None:
			excess_change: float | None = change - bench_change
		else:
			excess_change = _relative_excess(change, bench_change)
		stamp, snapshot = _snapshot(targets, holdings, day)
		balances = holdings if "组合总市值" in holdings else _dated(account, "Date")
		deals = _dated(trades, "Date")

		st.markdown('<div class="stpl-cal-divider"></div>', unsafe_allow_html=True)
		st.markdown(f"#### {day:%Y-%m-%d}" + ("　·　期末" if mode != "日" else ""))
		value = f"组合净值 <b>{nav.loc[day]:.4f}</b>"
		if day in balances.index and "组合总市值" in balances:
			value = f'组合总市值 <b>¥{balances.loc[[day]]["组合总市值"].iloc[-1]:,.2f}</b>'
		unit = {"1w": "周", "1mon": "月"}.get(frequency, "日") if mode == "日" else mode
		bench_part = ""
		if bench_short and bench_change is not None:
			bench_part = f"　{escape(bench_short)} {_colored(bench_change)}　超额 {_colored(excess_change)}"
		st.html(
			f'<div class="stpl-balance">{value}　当{unit}收益 {_colored(change)}{bench_part}　累计收益 {_colored(nav.loc[day] - 1)}</div>'
		)
		if stamp is not None:
			label = "目标权重" if "目标权重" in snapshot else "持仓与信号"
			st.caption(f"{label}快照 · {stamp:%Y-%m-%d}" + (" · 沿用最近记录" if stamp < day else ""))
			snapshot = snapshot.drop(columns="组合总市值", errors="ignore")
			if "买卖" in snapshot:
				count = snapshot["组合持仓"].fillna(0).ne(0) & snapshot["标的"].ne("现金")
				changes = snapshot["买卖"].fillna("—").ne("—").sum()
				st.caption(f"当日成交 {changes} 个标的 · 持有 {count.sum()} 项 · 组合权重合计 {snapshot['组合权重'].sum():.2%}")
			st.html(f'<div class="stpl-scroll">{_table(snapshot)}</div>')
		else:
			st.caption("暂无截至该日的持仓快照")
		if not deals.empty:
			selected = deals.loc[period[0]:day]
			st.caption(f"当{mode}成交记录 · {len(selected)} 笔")
			if not selected.empty:
				st.html(f'<div class="stpl-scroll">{_table(selected.reset_index())}</div>')
