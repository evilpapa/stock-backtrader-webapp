"""回测交易日、区间收益和持仓快照。"""

import calendar
from html import escape

import pandas as pd
import streamlit as st


def _dated(frame, column):
	if frame is None or column not in frame:
		return pd.DataFrame()
	dates = pd.to_datetime(frame[column].astype(str), errors="coerce").dt.normalize()
	return frame.drop(columns=column).set_axis(dates).loc[dates.notna().to_numpy()].sort_index(kind="stable")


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


def _choose_date(dates, key, events):
	mode = st.segmented_control("查看周期", ["日", "月", "年"], default="日", key=f"{key}_mode", label_visibility="collapsed") or "日"
	labels = dates.strftime("%Y-%m" if mode == "日" else "%Y")
	periods = labels.unique().tolist()[::-1]
	period = st.selectbox("日历区间", periods, key=f"{key}_{mode}_period", label_visibility="collapsed")
	visible = dates[labels == period]
	if mode == "年":
		return visible, mode
	if mode == "月":
		months = visible.month.unique().tolist()
		month = st.pills("月份", months, format_func=lambda number: f"{number}月", default=months[-1], key=f"{key}_{period}_month")
		return visible[visible.month == (month or months[-1])], mode
	selected_key = f"{key}_selected"
	if st.session_state.get(selected_key) not in visible:
		st.session_state[selected_key] = visible[-1]
	lookup = {date.day: date for date in visible}
	for column, label in zip(st.columns(7, gap=None), "一二三四五六日"):
		column.markdown(f"<center>{label}</center>", unsafe_allow_html=True)
	for week in calendar.Calendar().monthdayscalendar(visible[-1].year, visible[-1].month):
		for column, number in zip(st.columns(7, gap=None), week):
			if not number:
				continue
			date = lookup.get(number)
			column.button(
				f"{number}{'·' if date in events else ''}", key=f"{key}_{period}_{number}",
				disabled=date is None, width="stretch", type="primary" if date == st.session_state[selected_key] else "secondary",
				on_click=st.session_state.__setitem__, args=(selected_key, date),
			)
	st.caption("灰色为无净值记录日期" + (" · 圆点为目标权重记录日" if events else ""))
	return visible[visible == st.session_state[selected_key]], mode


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
	color = "#dc382e" if value >= 0 else "#078663"
	return f'<b style="color:{color}">{value:+.2%}</b>'


def render_strategy_calendar(key, cumulative, strategy_col, *, weights=None, records=None, account=None, trades=None, frequency="1d"):
	nav = pd.to_numeric(_dated(cumulative, "Date")[strategy_col], errors="coerce").dropna()
	nav = nav[~nav.index.duplicated(keep="last")]
	if nav.empty:
		return
	targets = _dated(weights, "Date")
	holdings = _dated(records, "Date")
	with st.container(border=True, key=f"calendar_{key}"):
		st.markdown('<div class="stpl-section-eyebrow">历史回测</div><div class="stpl-section-title">收益与持仓日历</div>', unsafe_allow_html=True)
		left, right = st.columns([2, 3])
		with left:
			period, mode = _choose_date(nav.index, key, set(targets.index))
		day = period[-1]
		start = nav.index.get_loc(period[0])
		base = nav.iloc[start - 1] if start else 1.0
		change = nav.loc[day] / base - 1 if base else None
		stamp, snapshot = _snapshot(targets, holdings, day)
		balances = holdings if "组合总市值" in holdings else _dated(account, "Date")
		deals = _dated(trades, "Date")
		with right:
			st.markdown(f"### {day:%Y-%m-%d}" + ("　·　期末" if mode != "日" else ""))
			value = f"组合净值 <b>{nav.loc[day]:.4f}</b>"
			if day in balances.index and "组合总市值" in balances:
				value = f'组合总市值 <b>¥{balances.loc[[day]]["组合总市值"].iloc[-1]:,.2f}</b>'
			unit = {"1w": "周", "1mon": "月"}.get(frequency, "日") if mode == "日" else mode
			st.html(f'<div class="stpl-balance">{value}　当{unit}收益 {_colored(change)}　累计收益 {_colored(nav.loc[day] - 1)}</div>')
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
