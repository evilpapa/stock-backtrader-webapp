"""未内置于 app.py 的各类策略 Streamlit 页面渲染函数。"""

from __future__ import annotations

import datetime
from functools import partial
import json
from pathlib import Path

import pandas as pd
import streamlit as st

from src.charts import draw_multi_line
from src.frames.backtest_result import render_backtest_result
from src.frames.risk import risk_control_ui
from src.frames.sidebar import market_data_source_ui
from src.frames.strategy_template import (
	StrategyTemplateConfig,
	render_strategy_dashboard,
)
from src.utils.attack_husky_live import (
	DEFAULT_SIM_ACCOUNT_ID,
	MILESTONE_1_STRATEGY_ID,
	MILESTONE_2_STATE_DIR,
	MILESTONE_2_STRATEGY_ID,
	PAPER_STATE_DIR,
	PAPER_VERSION,
	SHADOW_V2_VOL50_STATE_DIR,
	SHADOW_V2_VOL50_VERSION,
	load_attack_husky_daily_profit,
	load_attack_husky_shadow_comparison,
)
from src.utils.attack_husky_results import (
	ATTACK_HUSKY_VIEWS,
	load_attack_husky_panel_results,
	read_attack_husky_trades,
)
from src.utils.attack_husky_results import DEFAULT_OUTPUT_DIR as ATTACK_HUSKY_OUTPUT_DIR
from src.utils.cycle_agnostic_backtest import (
	DEFAULT_BAND as CYCLE_AGNOSTIC_BAND,
	DEFAULT_CYCLE_AGNOSTIC_ASSETS,
	DEFAULT_INITIAL_CASH as CYCLE_AGNOSTIC_INITIAL_CASH,
	DEFAULT_OUTPUT_DIR as CYCLE_AGNOSTIC_OUTPUT_DIR,
	DEFAULT_START_DATE as CYCLE_AGNOSTIC_START_DATE,
	DEFAULT_TARGET_VOL as CYCLE_AGNOSTIC_TARGET_VOL,
	STRATEGY_NAME as CYCLE_AGNOSTIC_STRATEGY_NAME,
	load_cycle_agnostic_results,
	run_cycle_agnostic_backtest,
)
from src.utils.logs import logger
from src.utils.mysterious_spiral_backtest import (
	DEFAULT_ASSETS as MYSTERIOUS_DEFAULT_ASSETS,
)
from src.utils.mysterious_spiral_backtest import DEFAULT_END_DATE as MYSTERIOUS_END_DATE
from src.utils.mysterious_spiral_backtest import (
	DEFAULT_INITIAL_CASH as MYSTERIOUS_INITIAL_CASH,
)
from src.utils.mysterious_spiral_backtest import (
	DEFAULT_OUTPUT_DIR as MYSTERIOUS_OUTPUT_DIR,
)
from src.utils.mysterious_spiral_backtest import (
	DEFAULT_RPS_WINDOW,
	DEFAULT_TD_BONUS,
	DEFAULT_TD_LOOKBACK,
	load_mysterious_spiral_results,
	run_mysterious_spiral_backtest,
)
from src.utils.mysterious_spiral_backtest import (
	DEFAULT_START_DATE as MYSTERIOUS_START_DATE,
)
from src.utils.mysterious_spiral_backtest import DEFAULT_TOP_N as MYSTERIOUS_TOP_N
from src.utils.research_strategy_backtest import (
	DEFAULT_FREE_CASH_FLOW_DIR,
	DEFAULT_INDEX_TIMING_DIR,
	DEFAULT_INTRADAY_BACKTEST_DIR,
	DEFAULT_INTRADAY_ROOT,
	DEFAULT_MICRO_CAP_TIMING_DIR,
	DEFAULT_SECTOR_ROTATION_DUAL_DIR,
	DEFAULT_TURNOVER_STABILITY_DIR,
	discover_free_cash_flow_account_dirs,
	discover_intraday_result_dirs,
	load_free_cash_flow_account_results,
	load_free_cash_flow_results,
	load_index_timing_results,
	load_intraday_all_factor_results,
	load_micro_cap_timing_results,
	load_sector_rotation_dual_results,
	load_turnover_stability_results,
	run_free_cash_flow_backtest,
	run_index_timing_backtest,
	run_intraday_all_factor_backtest,
	run_micro_cap_timing_backtest,
	run_sector_rotation_dual_backtest,
	run_turnover_stability_backtest,
)
from src.utils.rotation_backtest import normalize_assets
from src.utils.small_cap_backtest import DEFAULT_OUTPUT_DIR as SMALL_CAP_OUTPUT_DIR
from src.utils.small_cap_live import load_v5_daily_profit
from src.utils.small_cap_results import load_small_cap_panel_results


def _render_nav_and_drawdown(
	cumulative: pd.DataFrame,
	drawdown: pd.DataFrame,
	*,
	columns: list[str] | None = None,
	nav_title: str = "累计净值",
	dd_title: str = "回撤",
) -> None:
	"""并排渲染累计净值与动态回撤折线图。"""
	if cumulative.empty or "Date" not in cumulative.columns:
		return
	available = [col for col in (columns if columns is not None else [c for c in cumulative.columns if c != "Date"]) if col in cumulative.columns]
	if not available:
		return
	nav_plot = cumulative[["Date", *available]]
	dd_cols = [col for col in available if col in drawdown.columns]
	left, right = st.columns(2)
	with left:
		st.echarts_chart(draw_multi_line(nav_plot, nav_title), height=420, alt=nav_title)
	with right:
		if not drawdown.empty and dd_cols:
			st.echarts_chart(draw_multi_line(drawdown[["Date", *dd_cols]], dd_title), height=420, alt=dd_title)


def _select_summary_row(metrics: pd.DataFrame, name_col: str, preferred_names: tuple[str, ...]) -> tuple[pd.Series, str]:
	"""按优先级在绩效表中选择用于顶部摘要卡片的主策略行。"""
	if name_col in metrics.columns:
		for preferred in preferred_names:
			matched = metrics[metrics[name_col].astype(str) == preferred]
			if not matched.empty:
				return matched.iloc[0], preferred
	row = metrics.iloc[0]
	return row, str(row.get(name_col, ""))


def _select_result_curves(cumulative: pd.DataFrame, key: str, preferred_names: tuple[str, ...]) -> list[str]:
	"""按结果更新可选曲线，保留用户仍有效的选择。"""
	available = [name for name in cumulative.columns if name != "Date"]
	if key in st.session_state:
		selected = st.session_state[key]
		valid = [name for name in selected if name in available]
		if valid != selected:
			st.session_state[key] = valid
	defaults = [name for name in preferred_names if name in available]
	default = None if key in st.session_state else defaults or available[:5]
	return st.multiselect("对比曲线", available, default=default, key=key)


def _render_optional_tabs(named_frames: list[tuple[str, pd.DataFrame]]) -> None:
	"""只渲染非空的结果明细标签页。"""
	valid = [(label, frame) for label, frame in named_frames if frame is not None and not frame.empty]
	if not valid:
		return
	tabs = st.tabs([label for label, _ in valid])
	for tab, (_, frame) in zip(tabs, valid):
		with tab:
			st.dataframe(frame, width="stretch")


def _items_from_frame(
	df: pd.DataFrame | None,
	symbol_cols: tuple[str, ...],
	name_cols: tuple[str, ...] = (),
) -> list[dict[str, str]]:
	"""从持仓/成分/股票池表中提取公共模板芯片所需的 symbol/name 列表。"""
	if df is None or df.empty:
		return []
	sym_col = next((col for col in symbol_cols if col in df.columns), None)
	if sym_col is None:
		return []
	name_col = next((col for col in name_cols if col in df.columns), None)
	items: list[dict[str, str]] = []
	for _, row in df.iterrows():
		sym = str(row[sym_col]).strip()
		if not sym or sym.lower() == "nan":
			continue
		name = str(row[name_col]).strip() if name_col is not None and pd.notna(row[name_col]) else ""
		items.append({"symbol": sym, "name": name})
	return items


# ---------------------------------------------------------------------------
# 1. Small Cap 小市值选股策略
# ---------------------------------------------------------------------------


_SMALL_CAP_PANELS = {
	"V3 全市场": ("v3_panel", "panel --ablation", ()),
	"V4 微盘择时": ("v4_panel", "v4-research", ("V4_C2_PureMicroTiming_NoMonth",)),
	"V5 价值增强": ("v5_panel", "v5-research", ("V5_Blend50_QE(S1+S4)", "V5_Blend50_QE(D2+D3)")),
	"跨版本对比": ("v31_panel", "v31-research", ("V5_Blend50_QE(S1+S4)", "V4_Blend50_QE(V3+C2)", "V3_Base")),
}

_SMALL_CAP_HIGHLIGHTED_STRATEGIES: dict[str, frozenset[str]] = {
	"v3_panel": frozenset({"小市值策略(Small Cap V3)", "V3_Base"}),
	"v4_panel": frozenset({
		"V4_C2_PureMicroTiming_NoMonth",
		"V4_B2_MicroBottomUnionPanic",
		"V3_Base",
	}),
	"v5_panel": frozenset({
		"V5_Blend50_QE(S1+S4)",
		"V5_S1_ValInd_OnV3",
		"V5_S4_ValInd_OnC2",
		"V5_Blend60_40_QE(S1+S4)",
		"V5_TriSleeve40_40_20_QE(S1+S4+Div)",
		"V4_Blend50_QE(V3+C2)",
		"V5_Barbell75_25_QE(V3+Div)",
		"V5_V1_ValueScore_OnV3",
		"V5_I1_IndCap15_OnV3",
	}),
	"v31_panel": frozenset({
		"V5_Blend50_QE(S1+S4)",
		"V4_Blend50_QE(V3+C2)",
		"V5_S1_Base",
		"V5_S4_Base",
		"V3_Base",
	}),
}

_ATTACK_HUSKY_HIGHLIGHTED_STRATEGIES: dict[str, frozenset[str]] = {
	"milestone-2": frozenset({"joint"}),
	"overview": frozenset({
		"milestone-2 (joint)",
		"R44-45 联合方案 (joint)",
		"R42-43 组合方案 (joint)",
		"R36-37 容量换票 (r37)",
		"R23-25 锁定方案 (selected)",
		"R23-25 分层限价 (pos345_batch)",
		"R26-28 严格修复 (repair)",
		"R26-28 分层限价 (defensive)",
		"R17-21 低回撤均衡 (K5_ens20_pos345)",
	}),
	"milestone-1": frozenset({"pay20"}),
	"r44": frozenset({"joint", "r45", "r44"}),
	"r42": frozenset({"joint", "r42"}),
	"r40": frozenset({"r37", "r40"}),
	"r38": frozenset({"r37", "r39"}),
	"r36": frozenset({"r37"}),
	"r34": frozenset({"deep_wide", "raw18"}),
	"r32": frozenset({"deep_wide"}),
	"r29": frozenset({"history", "base"}),
	"r26": frozenset({"repair", "selected", "no_deep", "defensive"}),
	"r23": frozenset({"selected", "night", "pos345_batch", "drawdown"}),
	"r22": frozenset({"K5_deep_pay20", "K5_ens20_pos345"}),
	"r17_combine": frozenset({"K5_ens20_pos345", "K5_deep_ens20", "K5_ml_exit"}),
	"r12_path": frozenset({"strict", "strict_q80", "base"}),
	"r8_retention": frozenset({"adjusted_fixed_vol", "adjusted_three", "price05"}),
	"r4_repair": frozenset({"blend5_take", "blend5_buffer"}),
	"r2_volume": frozenset({"consensus_blend"}),
	"r1_baseline": frozenset({"union_fast", "union_depth"}),
}

MILESTONE_2_VERSION = "milestone-2"

_SMALL_CAP_PERCENT = ("累计收益率", "年化收益率", "最大回撤", "年化波动率")


def _small_cap_highlighted_options(folder: str, names: list[str]) -> list[str]:
	"""返回当前 Small Cap 研究阶段中表现突出的策略列表，用于下拉列表粗体标识。"""
	targets = _SMALL_CAP_HIGHLIGHTED_STRATEGIES.get(folder, frozenset())
	return [name for name in names if name in targets]


def _attack_husky_highlighted_options(view_key: str, names: list[str]) -> list[str]:
	"""返回当前 Attack Husky 研究阶段中表现突出的策略列表，用于下拉列表粗体标识。"""
	targets = _ATTACK_HUSKY_HIGHLIGHTED_STRATEGIES.get(view_key, frozenset())
	return [name for name in names if name in targets]


def _inject_primary_dropdown_highlights(scope_class_prefix: str, highlighted: list[str]) -> None:
	"""在指定策略页的主策略下拉列表中将优胜策略以粗体标识，不影响其他页面同名控件。"""
	prefix_json = json.dumps(scope_class_prefix, ensure_ascii=False).replace("</", "<\\/")
	payload = json.dumps(highlighted, ensure_ascii=False).replace("</", "<\\/")
	st.html(
		(
			"<style>"
			'[data-testid="stSelectboxVirtualDropdown"] [role="listbox"][aria-label="主策略"] '
			'[role="option"][data-stpl-bold-opt="true"],'
			'[data-testid="stSelectboxVirtualDropdown"] [role="listbox"][aria-label="主策略"] '
			'[role="option"][data-stpl-bold-opt="true"] [data-item-hl]{'
			"font-weight:700 !important;color:#0f172a !important;"
			"}"
			"</style>"
			"<script>"
			"(()=>{"
			f"window.__stplPrimaryHighlights={{prefix:{prefix_json},items:new Set({payload})}};"
			"const sync=()=>{"
			"const cfg=window.__stplPrimaryHighlights;"
			'const inScope=!!(cfg&&cfg.prefix&&document.querySelector(`[class*="${cfg.prefix}"]`));'
			"const targets=inScope?(cfg.items||new Set()):new Set();"
			'const boxes=document.querySelectorAll(\'[data-testid="stSelectboxVirtualDropdown"] [role="listbox"][aria-label="主策略"]\');'
			"for(const box of boxes){"
			'const opts=box.querySelectorAll(\'[role="option"]\');'
			"for(const opt of opts){"
			'const hit=targets.has((opt.textContent||"").trim())?"true":"false";'
			'if(opt.getAttribute("data-stpl-bold-opt")!==hit){opt.setAttribute("data-stpl-bold-opt",hit);}'
			"}"
			"}"
			"};"
			"window.__stplPrimarySync=sync;"
			"if(!window.__stplPrimaryHighlightBound){"
			"window.__stplPrimaryHighlightBound=true;"
			"const observer=new MutationObserver(()=>{if(window.__stplPrimarySync)window.__stplPrimarySync();});"
			"observer.observe(document.body,{childList:true,subtree:true});"
			"}"
			"sync();"
			"})();"
			"</script>"
		),
		unsafe_allow_javascript=True,
	)


def _small_cap_columns(tab: str, frame: pd.DataFrame) -> dict:
	"""只格式化显示。V4 回放的 % 列已乘过 100，V5 回放和研究面板保留原始比率。"""
	labels = {
		"Date": "日期", "score": "评分", "score_grade": "评级", "grade": "评级", "scenario": "回放场景",
		"total_ret": "累计收益率", "ann_ret": "年化收益率", "ann_vol": "年化波动率", "mdd": "最大回撤",
		"sharpe": "夏普比率", "calmar": "卡尔马比率", "rep_cum%": "回放累计收益率",
		"rep_ann%": "回放年化收益率", "rep_mdd%": "回放最大回撤", "orders": "订单数",
		"target_exposure": "目标仓位", "actual_exposure": "实际仓位",
	}
	ratios = {
		*_SMALL_CAP_PERCENT, "日均双边换手", "平均实际仓位", "小市值均仓", "红利均仓", "次日胜率", "5日胜率",
		"target_exposure", "actual_exposure", "total_ret", "ann_ret", "ann_vol", "mdd", "est_net_ann", "est_drag", "avg_pos",
	}
	if tab in ("年度收益", "每日收益", "回撤明细"):
		ratios = set(frame.columns) - {"Date", "年份"}
	columns = {}
	for col in frame.columns:
		if col in ratios or col.startswith("ytd_"):
			columns[col] = st.column_config.NumberColumn(labels.get(col), format="percent")
		elif col.endswith("%"):
			columns[col] = st.column_config.NumberColumn(labels.get(col, col[:-1]), format="%.2f%%")
		elif col in labels:
			columns[col] = labels[col]
	return columns


def _render_small_cap_comparison(metrics: pd.DataFrame, names: tuple[str, ...]) -> None:
	"""仅横比同一研究批次内的版本基线，避免跨区间比较。"""
	rows = metrics.set_index("策略", drop=False).filter(items=names, axis="index")
	if len(rows) < 2:
		return
	rows = rows.filter(items=["策略", *_SMALL_CAP_PERCENT, "夏普比率", "卡尔马比率", "score", "score_grade"])
	st.dataframe(rows, hide_index=True, width="stretch", column_config=_small_cap_columns("绩效对比", rows))


def render_small_cap_page() -> None:
	"""展示小市值各版本研究归档和 V5 模拟盘盘后盈亏。"""
	view = st.segmented_control(
		"小市值策略", [*_SMALL_CAP_PANELS, "V5 模拟盘盈亏"],
		default="V3 全市场", required=True, key="small_cap_view", label_visibility="collapsed",
	)
	if view == "V5 模拟盘盈亏":
		st.sidebar.button("刷新盘后归档", key="small_cap_profit_refresh")
		st.sidebar.caption("北京时间每日 16:00 刷新盘后归档，休市日跳过。此页每分钟自动读取最新归档。")
		_render_small_cap_profit()
		return

	folder, mode, preferred = _SMALL_CAP_PANELS[view]
	directory = SMALL_CAP_OUTPUT_DIR / folder
	key = f"small_cap_{folder}"
	frames = render_backtest_result(f"{key}_result", partial(load_small_cap_panel_results, directory))
	if frames is None:
		st.info(f"暂无可展示的{view}结果。可用以下命令生成 {directory} 归档。")
		st.code(f"uv run python examples/small_cap.py --mode {mode}", language="bash")
		return

	metrics = frames.metrics
	meta = frames.manifest
	nav = frames.cumulative
	source = [str(directory)]
	if not nav.empty:
		source.extend([f"{nav['Date'].iloc[0]} 至 {nav['Date'].iloc[-1]}", f"{len(nav):,} 个交易日"])
	elif meta.get("start_date") and meta.get("end_date"):
		source.append(f"{meta['start_date']} 至 {meta['end_date']}")
	if isinstance(meta.get("initial_cash"), (int, float)):
		source.append(f"初始资金 {meta['initial_cash']:,.0f} 元")
	if meta.get("split_date"):
		source.append(f"样本外起点 {meta['split_date']}")
	st.caption(" · ".join(source))
	names = metrics["策略"].tolist()
	if folder == "v31_panel":
		_render_small_cap_comparison(metrics, preferred[::-1])
	if folder == "v5_panel" and preferred[0] not in names:
		st.caption("本期 V5 绩效表未包含 S1+S4 季调组合。该组合的研究曲线请查看「跨版本对比」。")
	version = folder.removesuffix("_panel").upper()
	default = next((name for name in names if name.startswith(f"{version}_")), names[0])
	main = next((name for name in preferred if name in names), default)
	if len(names) > 1:
		highlighted = _small_cap_highlighted_options(folder, names)
		_inject_primary_dropdown_highlights("st-key-small_cap_", highlighted)
		main = st.selectbox("主策略", names, index=names.index(main), key=f"{key}_primary")
	row = metrics.loc[metrics["策略"] == main].iloc[0]
	if main not in nav.columns:
		st.warning(f"归档中缺少 {main} 的净值曲线，仅展示已有指标和明细。")
		nav = pd.DataFrame()
	description = row.get("说明")
	if pd.isna(description):
		description = "主板小市值五份错峰轮动，叠加常规风控、恐慌层与逐只止盈。" if folder == "v3_panel" else ""
	config = StrategyTemplateConfig(
		key=key, category="小市值", version="V3.1" if folder == "v31_panel" else version,
		title=main, status="研究回测", subtitle=str(description), strategy_col=main, initial_nav=1.0,
		preferred_benchmarks=("V4_Blend50_QE(V3+C2)", "V3_Base") if folder == "v31_panel" else ("V3_Base",),
	)
	details = frames.details
	records = details.get("rebalances")
	if records is not None:
		records = records.rename(columns={"调仓日期": "Date"})
	extra_charts = []
	risk = details.get("risk")
	if risk is not None and not risk.empty and {"date", "target_exposure", "actual_exposure"} <= set(risk):
		exposure = risk[["date", "target_exposure", "actual_exposure"]].copy()
		exposure.columns = ["Date", "目标仓位", "实际仓位"]
		title = "目标仓位与实际仓位"
		extra_charts.append(("风控", title, draw_multi_line(exposure), 300, title))
	render_strategy_dashboard(
		config, metrics=metrics, cumulative=nav, drawdown=frames.drawdown, summary_row=row,
		records=records, extra_charts=extra_charts, metrics_tab_label="绩效对比",
		detail_column_config=_small_cap_columns,
		detail_tabs=[
			("年度收益", details.get("yearly")), ("样本内外", details.get("split")),
			("消融实验", details.get("ablation")), ("风控日志", risk), ("调仓历史", details.get("rebalances")),
			("冻结名单诊断", details.get("frozen")), ("执行回放", details.get("replay")),
			("组合回放", details.get("blend_replay")), ("每日收益", frames.returns),
			("累计净值", frames.cumulative), ("回撤明细", frames.drawdown),
		],
	)
	if meta:
		with st.expander("回测配置与数据来源"):
			st.json(meta)


@st.fragment(run_every="60s")
def _render_small_cap_profit() -> None:
	"""仅重读本地模拟盘归档，实际对账由后台定时器负责。"""
	st.subheader("Small Cap V5 模拟盘盈亏")
	try:
		history = load_v5_daily_profit()
	except (OSError, ValueError, KeyError) as exc:
		st.error(f"无法读取模拟盘净值归档：{exc}")
		return
	if history.empty:
		st.info("暂无模拟盘净值记录，首次盘后对账归档后可查看盈亏。")
		return
	latest = history.iloc[-1]
	updated_at = history.attrs.pop("archive_updated_at", None)
	archive_time = f" · 归档于 {updated_at:%Y-%m-%d %H:%M:%S}（北京时间）" if updated_at is not None else ""
	st.caption(f"截至 {latest.trade_date:%Y-%m-%d} 收盘{archive_time} · 含持仓浮盈亏 · 金额单位为元")
	if history["status"].ne("已对账").any():
		st.warning("部分日期存在未决委托或对账异常，相关盈亏为暂估值。")
	missing = "、".join(filter(None, history.pop("missing_close")))
	if history["period"].str.endswith("收盘").any():
		reason = f"缺少 {missing} 的收盘净值" if missing else "归档日期有间隔"
		st.info(f"{reason}，跨期盈亏的起点见明细中的「计算区间」。")
	profit, rate, total, equity = st.columns(4)
	period = "当日" if latest.period == "单日" else latest.period
	profit.metric(f"{period}盈亏", f"{latest.profit:+,.2f}")
	rate.metric(f"{period}收益率", f"{latest.return_pct:+.2f}%" if pd.notna(latest.return_pct) else "—")
	total.metric("累计盈亏", f"{latest.total_profit:+,.2f}")
	equity.metric("收盘权益", f"{latest.equity:,.2f}")
	history["trade_date"] = history["trade_date"].dt.strftime("%Y-%m-%d")
	chart = history[["trade_date", "profit"]].copy()
	chart.columns = ["交易日", "盈亏（元）"]
	chart["颜色"] = history["profit"].ge(0).map({True: "#CF4242", False: "#168365"})
	st.bar_chart(chart, x="交易日", y="盈亏（元）", color="颜色", height=240)
	history.columns = ["交易日", "计算区间", "盈亏（元）", "收益率", "累计盈亏（元）", "收盘权益（元）", "净值", "对账状态"]
	st.dataframe(history.iloc[::-1], hide_index=True, width="stretch", column_config={
		"收益率": st.column_config.NumberColumn(format="%+.2f%%"),
		"净值": st.column_config.NumberColumn(format="%.6f"),
		**{name: st.column_config.NumberColumn(format="%.2f") for name in ("盈亏（元）", "累计盈亏（元）", "收盘权益（元）")},
	})


# ---------------------------------------------------------------------------
# 2. 神秘螺旋策略 (MysteriousSpiral)
# ---------------------------------------------------------------------------


def render_mysterious_spiral_page() -> None:
	"""渲染神秘螺旋（RPS60 + TD Sequential 月度轮动）页面。"""
	st.sidebar.markdown("#### Mysterious Spiral 配置")
	data_source_params = market_data_source_ui("MysteriousSpiral")
	start_date = st.sidebar.date_input("开始日期", datetime.date.fromisoformat(MYSTERIOUS_START_DATE))
	end_date = st.sidebar.date_input("结束日期", datetime.date.fromisoformat(MYSTERIOUS_END_DATE))
	initial_cash = st.sidebar.number_input("初始金额", min_value=10000.0, value=MYSTERIOUS_INITIAL_CASH, step=100000.0)
	rps_window = st.sidebar.number_input("RPS 窗口", min_value=5, max_value=250, value=DEFAULT_RPS_WINDOW, step=5)
	td_lookback = st.sidebar.number_input("TD lookback", min_value=1, max_value=60, value=DEFAULT_TD_LOOKBACK, step=1)
	td_bonus = st.sidebar.number_input("TD bonus", min_value=0.0, max_value=100.0, value=DEFAULT_TD_BONUS, step=5.0)
	top_n = st.sidebar.number_input("Top N", min_value=1, max_value=10, value=MYSTERIOUS_TOP_N, step=1)
	require_perfected = st.sidebar.checkbox("Require perfected TD setup", value=True)
	risk_config = risk_control_ui("MysteriousSpiral")

	current_assets = st.session_state.get("_mysterious_spiral_assets_normalized") or list(MYSTERIOUS_DEFAULT_ASSETS)

	frames = None
	if st.sidebar.button("重新运行 MysteriousSpiral 回测", type="primary", width="stretch"):
		try:
			with st.spinner("正在运行神秘螺旋回测..."):
				frames = run_mysterious_spiral_backtest(
					assets=current_assets,
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					initial_cash=float(initial_cash),
					rps_window=int(rps_window),
					td_lookback=int(td_lookback),
					td_bonus=float(td_bonus),
					top_n=int(top_n),
					require_perfected_setup=bool(require_perfected),
					output_dir=MYSTERIOUS_OUTPUT_DIR,
					data_source_params=data_source_params,
					risk_config=risk_config,
				)
			st.success(f"神秘螺旋结果已更新: {MYSTERIOUS_OUTPUT_DIR}")
		except Exception as exc:
			logger.exception("MysteriousSpiral backtest failed")
			st.error(f"神秘螺旋回测失败: {exc}")
	frames = render_backtest_result(
		"mysterious_spiral_result", partial(load_mysterious_spiral_results, MYSTERIOUS_OUTPUT_DIR), result=frames,
	)

	if frames is None:
		st.subheader("神秘螺旋月度轮动")
		edited_df = st.data_editor(
			pd.DataFrame(current_assets),
			column_order=["symbol", "name"],
			num_rows="dynamic",
			width="stretch",
			key="mysterious_spiral_assets",
		)
		st.session_state["_mysterious_spiral_assets_normalized"] = normalize_assets(edited_df) or list(MYSTERIOUS_DEFAULT_ASSETS)
		st.info(f"未找到神秘螺旋回测结果，请点击左侧按钮运行回测生成 {MYSTERIOUS_OUTPUT_DIR} 下的结果文件。")
		return

	summary_row, summary_name = (
		_select_summary_row(frames.metrics, "策略", ("神秘螺旋策略",)) if not frames.metrics.empty else (None, "")
	)
	config = StrategyTemplateConfig(
		key="mysterious_spiral",
		title="神秘螺旋月度轮动",
		category="动量择时",
		version="1.0.0",
		subtitle=(
			f"在 {len(current_assets)} 只核心标的池中结合 RPS{int(rps_window)} 相对强度与近 {int(td_lookback)} 日 TD 低九转加分，"
			f"每月初开盘精选前 {int(top_n)} 只等权轮动。"
		),
		description_md=(
			f"- **相对强度**：按过去 **{int(rps_window)}** 个交易日收益计算截面 RPS 排名得分。\n"
			f"- **TD 序列加分**：近 **{int(td_lookback)}** 日出现买入 Setup（{'要求 Perfection' if require_perfected else '不要求 Perfection'}）额外加 **{td_bonus:.0f}** 分。\n"
			f"- **调仓机制**：自然月首个交易日开盘等权持有得分最高的前 **{int(top_n)}** 只标的。"
		),
		universe_items=current_assets,
		strategy_col=summary_name or None,
	)
	edited_df = render_strategy_dashboard(
		config,
		metrics=frames.metrics,
		cumulative=frames.cumulative,
		drawdown=frames.drawdown,
		summary_row=summary_row,
		weights=frames.weights,
		records=frames.positions,
		trades=frames.trades.rename(columns={"date": "Date", "symbol": "标的", "action": "买卖", "size": "数量", "price": "成交价"}),
		detail_tabs=[
			("月度调仓记录", frames.rebalance_history),
			("交易明细", frames.trades),
			("每日收益", frames.returns),
			("累计净值", frames.cumulative),
			("每日权重", frames.weights),
			("风控统计", frames.risk_summary),
			("风控事件", frames.risk_events),
		],
		universe_editor=lambda: st.data_editor(
			pd.DataFrame(current_assets),
			column_order=["symbol", "name"],
			num_rows="dynamic",
			width="stretch",
			key="mysterious_spiral_assets",
		),
		universe_editor_label="编辑标的池（增删或修改标的后点击左侧重新运行回测）",
	)
	if edited_df is not None:
		st.session_state["_mysterious_spiral_assets_normalized"] = normalize_assets(edited_df) or list(MYSTERIOUS_DEFAULT_ASSETS)


# ---------------------------------------------------------------------------
# 3. 双轮配置行业 ETF 策略 (SectorRotationDual)
# ---------------------------------------------------------------------------


def render_sector_rotation_dual_page() -> None:
	"""渲染双轮配置行业 ETF 策略页面。"""
	st.sidebar.markdown("#### Sector Rotation Dual 配置")
	data_source_params = market_data_source_ui("DualRotation")
	start_date = st.sidebar.date_input("开始日期", datetime.date(2017, 9, 1))
	end_date = st.sidebar.date_input("结束日期", datetime.date.today())
	top_n = st.sidebar.number_input("正/反向各持仓数量 (top_n)", min_value=1, max_value=20, value=6, step=1)
	top_k = st.sidebar.number_input("每行业候选指数数 (top_k)", min_value=1, max_value=10, value=3, step=1)
	rebalance_every = st.sidebar.number_input("调仓周期（周）", min_value=1, max_value=8, value=1, step=1)
	trend_ma_weeks = st.sidebar.number_input("趋势均线窗口（周）", min_value=5, max_value=60, value=25, step=5)
	gap_mean_weeks = st.sidebar.number_input("风格差均值窗口（周）", min_value=4, max_value=26, value=12, step=2)
	norm_weeks = st.sidebar.number_input("标准化窗口（周）", min_value=12, max_value=104, value=52, step=4)
	heat = st.sidebar.selectbox("热度来源", ("ths_etf", "none", "ths_stock", "etf_amount", "index_amount"))
	fee_model = st.sidebar.selectbox("手续费模型", ("commission", "flat"))
	use_dtw = st.sidebar.checkbox("启用 DTW 历史相似性", value=True)
	refresh_pool = st.sidebar.checkbox("重建 ETF 池（覆盖 pool.csv）", value=False)

	frames = None
	if st.sidebar.button("重新运行双轮行业 ETF 回测", type="primary", width="stretch"):
		try:
			with st.spinner("正在拉取行业 ETF 数据并运行双轮配置回测..."):
				frames = run_sector_rotation_dual_backtest(
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					top_k=int(top_k),
					top_n=int(top_n),
					rebalance_every=int(rebalance_every),
					trend_ma_weeks=int(trend_ma_weeks),
					gap_mean_weeks=int(gap_mean_weeks),
					norm_weeks=int(norm_weeks),
					heat=heat,
					use_dtw=bool(use_dtw),
					fee_model=fee_model,
					refresh_pool=bool(refresh_pool),
					output_dir=DEFAULT_SECTOR_ROTATION_DUAL_DIR,
					data_source_params=data_source_params,
				)
			st.success(f"双轮配置行业 ETF 结果已更新: {DEFAULT_SECTOR_ROTATION_DUAL_DIR}")
		except Exception as exc:
			logger.exception("SectorRotationDual backtest failed")
			st.error(f"双轮配置行业 ETF 回测失败: {exc}")
	frames = render_backtest_result(
		"sector_rotation_dual_result", partial(load_sector_rotation_dual_results, DEFAULT_SECTOR_ROTATION_DUAL_DIR), result=frames,
	)

	if frames is None:
		st.subheader("双轮配置行业 ETF 策略")
		st.info(f"未找到双轮行业 ETF 结果，请点击左侧按钮运行回测生成 {DEFAULT_SECTOR_ROTATION_DUAL_DIR} 下的文件。")
		return

	if frames.source_flags:
		st.caption(" · ".join(f"{k}: {v}" for k, v in frames.source_flags.items()))

	summary_row, summary_name = (
		_select_summary_row(frames.metrics, "策略", ("双轮配置",)) if not frames.metrics.empty else (None, "")
	)
	extra_charts = []
	if not frames.weights.empty and {"Date", "w"}.issubset(frames.weights.columns):
		w_cols = [c for c in ("w", "heat_active") if c in frames.weights.columns]
		title = "正向配置权重 w 与热度覆盖"
		extra_charts.append(("动态配比", title, draw_multi_line(frames.weights[["Date", *w_cols]], title), 340, title))

	config = StrategyTemplateConfig(
		key="sector_rotation_dual",
		title="双轮配置行业 ETF",
		category="行业轮动",
		version="1.0.0",
		subtitle=(
			f"结合正向动量趋势篮子与反向低关注/低申赎冷门篮子（各 {int(top_n)} 只），"
			f"每 {int(rebalance_every)} 周动态调整正反向配置权重。"
		),
		description_md=(
			f"- **双轮结构**：正向篮子捕捉强势行业趋势，反向篮子布局低关注/净申赎冷门行业，各持有 **{int(top_n)}** 只 ETF。\n"
			f"- **动态配置**：综合 **{int(trend_ma_weeks)}** 周趋势乖离、**{int(gap_mean_weeks)}** 周风格差与{' DTW 历史相似性' if use_dtw else '无 DTW'}计算正向配置比例 `w`。\n"
			f"- **热度与成本**：热度代理 `{heat}`，手续费模型 `{fee_model}`。"
		),
		universe_title="行业 ETF 池",
		universe_items=_items_from_frame(frames.pool, ("etf", "symbol"), ("industry", "name")),
		strategy_col=summary_name or None,
		preferred_benchmarks=("行业等权", "50/50固定混合"),
	)
	render_strategy_dashboard(
		config,
		metrics=frames.metrics,
		cumulative=frames.cumulative,
		drawdown=frames.drawdown,
		summary_row=summary_row,
		extra_charts=extra_charts,
		records=frames.weights.rename(columns={"w": "正向配置比例", "heat_active": "热度信号"}),
		detail_tabs=[
			("配置权重与信号", frames.weights),
			("行业 ETF 池", frames.pool),
			("累计净值", frames.cumulative),
			("回撤明细", frames.drawdown),
		],
		fallback_image=(
			(str(frames.nav_image), "历史回测净值与正向权重图（点击左侧重新运行可生成交互式图表）")
			if frames.nav_image is not None
			else None
		),
	)


# ---------------------------------------------------------------------------
# 4. 增强型自由现金流策略 (FreeCashFlow)
# ---------------------------------------------------------------------------


def render_free_cash_flow_page() -> None:
	"""渲染增强型自由现金流策略（研报复现 + 约束账户模拟）页面。"""
	view_mode = st.sidebar.radio("FCF 视图模式", ("研报策略复现", "约束账户模拟"))

	if view_mode == "约束账户模拟":
		account_dirs = discover_free_cash_flow_account_dirs(DEFAULT_FREE_CASH_FLOW_DIR)
		if not account_dirs:
			st.subheader("增强型自由现金流 · 约束账户模拟")
			st.info("未找到约束账户模拟结果目录，请先运行 `python -m examples.free_cash_flow_account`。")
			return
		chosen = st.sidebar.selectbox(
			"账户模拟目录",
			account_dirs,
			format_func=lambda p: p.name,
		)
		try:
			acc = load_free_cash_flow_account_results(chosen)
		except Exception as exc:
			logger.exception("Failed to read FreeCashFlow account result: {}", chosen)
			st.error(f"读取约束账户结果失败: {exc}")
			return
		if acc is None:
			st.info(f"无法读取 {chosen} 下的约束账户结果。")
			return
		scenarios = acc.metrics["scenario"].astype(str).tolist() if not acc.metrics.empty and "scenario" in acc.metrics.columns else []
		focus = st.sidebar.selectbox("摘要卡片聚焦方案", scenarios) if scenarios else ""
		summary_row, summary_name = (
			_select_summary_row(acc.metrics, "scenario", (focus,) if focus else ()) if not acc.metrics.empty else (None, "")
		)
		config = StrategyTemplateConfig(
			key="fcf_account",
			title="增强型自由现金流 · 约束账户模拟",
			category="基本面因子",
			version="1.0.0",
			subtitle=f"方案目录 `{chosen.name}`：含整手成交、个股/行业上限、排名缓冲与逐笔交易费用约束。",
			description_md=(
				"- **账户约束**：按 100 股整手、次日开盘成交、单股/行业上限与排名缓冲模拟真实账户演进。\n"
				"- **数据口径**：财报按公告日截断后计算 TTM 自由现金流与盈利质量。"
			),
			universe_title="最新建仓清单",
			universe_items=_items_from_frame(acc.latest_initial_orders, ("symbol", "ts_code", "code"), ("name", "industry")),
			strategy_col=summary_name or None,
		)
		def scenario_records(frame):
			if "scenario" not in frame:
				return pd.DataFrame()
			return frame.loc[frame["scenario"].astype(str) == summary_name].rename(columns={
				"date": "Date", "symbol": "标的", "shares": "组合持仓", "price": "估值价", "weight": "组合权重",
			})

		render_strategy_dashboard(
			config,
			records=scenario_records(acc.positions),
			metrics=acc.metrics,
			cumulative=acc.cumulative,
			drawdown=acc.drawdown,
			summary_row=summary_row,
			metrics_tab_label="各方案账户绩效",
			detail_tabs=[
				("分年度收益", acc.yearly),
				("最新建仓清单", acc.latest_initial_orders),
				("行业权重", acc.industry_weights),
				("持仓明细", acc.positions),
				("调仓订单", acc.orders),
			],
		)
		return

	st.sidebar.markdown("#### 自由现金流配置")
	start_date = st.sidebar.date_input("开始日期", datetime.date(2014, 1, 1))
	end_date = st.sidebar.date_input("结束日期", datetime.date(2026, 10, 30))
	size = st.sidebar.number_input("成分数量 (size)", min_value=10, max_value=300, value=100, step=10)
	weight_cap = st.sidebar.number_input("单股权重上限", min_value=0.01, max_value=1.0, value=0.10, step=0.01, format="%.2f")
	liquidity_keep = st.sidebar.number_input("流动性保留比例", min_value=0.2, max_value=1.0, value=0.80, step=0.05, format="%.2f")
	quality_keep = st.sidebar.number_input("盈利质量保留比例", min_value=0.2, max_value=1.0, value=0.80, step=0.05, format="%.2f")
	ocf_years = st.sidebar.number_input("连续正经营现金流年数", min_value=1, max_value=10, value=5, step=1)
	commission = st.sidebar.number_input("单边佣金率", min_value=0.0, max_value=0.01, value=0.0000854, step=0.00005, format="%.7f")

	frames = None
	if st.sidebar.button("基于本地缓存重新运行自由现金流回测", type="primary", width="stretch"):
		try:
			with st.spinner("正在读取本地全市场行情与财报缓存并运行自由现金流回测..."):
				frames = run_free_cash_flow_backtest(
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					size=int(size),
					weight_cap=float(weight_cap),
					liquidity_keep=float(liquidity_keep),
					quality_keep=float(quality_keep),
					ocf_years=int(ocf_years),
					commission=float(commission),
					output_dir=DEFAULT_FREE_CASH_FLOW_DIR,
				)
			st.success(f"增强型自由现金流结果已更新: {DEFAULT_FREE_CASH_FLOW_DIR}")
		except Exception as exc:
			logger.exception("FreeCashFlow backtest failed")
			st.error(f"自由现金流回测失败: {exc}")
	frames = render_backtest_result(
		"free_cash_flow_result", partial(load_free_cash_flow_results, DEFAULT_FREE_CASH_FLOW_DIR), result=frames,
	)

	if frames is None:
		st.subheader("增强型自由现金流策略")
		st.info("未找到自由现金流回测结果，请先准备本地缓存并点击左侧按钮运行。")
		return

	summary_row, summary_name = (
		_select_summary_row(frames.metrics, "策略", ("增强-FCF加权", "增强-等权", "复现指数"))
		if not frames.metrics.empty
		else (None, "")
	)
	latest_holdings = (
		frames.holdings[frames.holdings["date"] == frames.holdings["date"].max()]
		if frames.holdings is not None and not frames.holdings.empty and "date" in frames.holdings.columns
		else frames.holdings
	)
	config = StrategyTemplateConfig(
		key="free_cash_flow",
		title="增强型自由现金流策略",
		category="基本面因子",
		version="1.0.0",
		subtitle=(
			f"国泰海通研报复现：精选 {int(size)} 只高自由现金流与高盈利质量股票，"
			f"单股上限 {weight_cap * 100:.0f}%，季度调仓。"
		),
		description_md=(
			f"- **筛选条件**：剔除金融地产，保留连续 **{int(ocf_years)}** 年经营现金流为正、流动性前 **{liquidity_keep * 100:.0f}%** 与盈利质量前 **{quality_keep * 100:.0f}%** 的股票。\n"
			f"- **加权与约束**：按自由现金流复合因子选出 **{int(size)}** 只成分股，单股权重上限 **{weight_cap * 100:.0f}%**。\n"
			f"- **多基准对照**：可在下方收益曲线多选框同时叠加 `增强-等权`、`复现指数`、`中证现金流全收益`、`沪深300全收益` 等基准。"
		),
		universe_title="最新一期持仓",
		universe_items=_items_from_frame(latest_holdings, ("symbol", "ts_code", "code"), ("industry", "name")),
		universe_note="全市场 A 股动态季度选样（剔除金融与房地产行业）。",
		strategy_col=summary_name or None,
		preferred_benchmarks=("中证现金流全收益", "沪深300全收益"),
	)
	render_strategy_dashboard(
		config,
		metrics=frames.metrics,
		cumulative=frames.cumulative,
		drawdown=frames.drawdown,
		summary_row=summary_row,
		detail_tabs=[
			("分年度收益", frames.yearly),
			("单因子与复合分组年化", frames.groups),
			("增强策略持仓记录", frames.holdings),
			("候选池规模", frames.pool_size),
			("官方成分重合度", frames.official_overlap),
			("累计净值明细", frames.cumulative),
		],
		records=frames.holdings.rename(columns={"date": "Date", "symbol": "标的", "weight": "目标权重", "industry": "行业"})
		if summary_name == "增强-FCF加权" else None,
	)


# ---------------------------------------------------------------------------
# 5. 微盘股择时增强策略 (MicroCapTimingPlus)
# ---------------------------------------------------------------------------


def render_micro_cap_timing_page() -> None:
	"""渲染微盘股择时增强策略页面。"""
	st.sidebar.markdown("#### 微盘股择时增强配置")
	start_date = st.sidebar.date_input("开始日期", datetime.date(2016, 1, 4))
	end_date = st.sidebar.date_input("结束日期", datetime.date(2026, 6, 30))
	size = st.sidebar.number_input("微盘成分数量", min_value=50, max_value=1000, value=400, step=50)
	min_listed_days = st.sidebar.number_input("最低上市天数", min_value=1, max_value=365, value=60, step=10)
	ma_window = st.sidebar.number_input("趋势均线窗口 (MA)", min_value=3, max_value=120, value=15, step=1)
	bottom_hold_days = st.sidebar.number_input("底部持有天数", min_value=1, max_value=60, value=20, step=1)
	top_lock_days = st.sidebar.number_input("顶部空仓锁定天数", min_value=1, max_value=60, value=10, step=1)
	cost = st.sidebar.number_input("单边交易成本", min_value=0.0, max_value=0.01, value=0.001, step=0.0005, format="%.4f")
	large_code = st.sidebar.text_input("大盘对照指数", value="000300.SH")
	small_code = st.sidebar.text_input("小盘对照指数（留空使用微盘指数）", value="932000.CSI")

	frames = None
	if st.sidebar.button("基于本地缓存重新运行微盘股择时回测", type="primary", width="stretch"):
		try:
			with st.spinner("正在重建微盘指数并运行择时增强回测..."):
				frames = run_micro_cap_timing_backtest(
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					size=int(size),
					min_listed_days=int(min_listed_days),
					ma_window=int(ma_window),
					bottom_hold_days=int(bottom_hold_days),
					top_lock_days=int(top_lock_days),
					cost=float(cost),
					large_code=large_code,
					small_code=small_code or None,
					output_dir=DEFAULT_MICRO_CAP_TIMING_DIR,
				)
			st.success(f"微盘股择时增强结果已更新: {DEFAULT_MICRO_CAP_TIMING_DIR}")
		except Exception as exc:
			logger.exception("MicroCapTimingPlus backtest failed")
			st.error(f"微盘股择时回测失败: {exc}")
	frames = render_backtest_result(
		"micro_cap_timing_result", partial(load_micro_cap_timing_results, DEFAULT_MICRO_CAP_TIMING_DIR), result=frames,
	)

	if frames is None:
		st.subheader("微盘股择时增强策略")
		st.info("未找到微盘股择时结果，请先缓存数据并点击左侧按钮运行回测。")
		return

	summary_row, summary_name = (
		_select_summary_row(frames.metrics, "策略", ("MA15+底部+顶部", "MA15+底部", "MA15"))
		if not frames.metrics.empty
		else (None, "")
	)
	extra_charts = []
	if not frames.signals.empty and {"Date", "position"}.issubset(frames.signals.columns):
		pos_cols = [c for c in ("position", "diffusion") if c in frames.signals.columns]
		title = "择时仓位与扩散度"
		extra_charts.append(("择时状态", title, draw_multi_line(frames.signals[["Date", *pos_cols]], title), 340, title))

	config = StrategyTemplateConfig(
		key="micro_cap_timing",
		title="微盘股择时增强策略",
		category="择时增强",
		version="1.0.0",
		subtitle=(
			f"华福证券研报复现：最小市值 {int(size)} 只合成微盘指数，融合 MA{int(ma_window)} 趋势、"
			f"底部反转持有（{int(bottom_hold_days)} 日）与顶部空仓锁（{int(top_lock_days)} 日）。"
		),
		description_md=(
			f"- **指数构建**：每日按前日最小市值筛选 **{int(size)}** 只上市满 **{int(min_listed_days)}** 日的股票等权合成微盘指数。\n"
			f"- **三层择时**：底部强制持有优先（**{int(bottom_hold_days)}** 日），其次顶部空仓锁定（**{int(top_lock_days)}** 日），常态跟随 **MA{int(ma_window)}** 趋势。\n"
			f"- **多变体对比**：可在收益曲线多选框同时叠加 `买入持有`、`MA15`、`MA15+底部` 等变体。"
		),
		universe_note=f"全市场最小市值前 **{int(size)}** 只股票（上市满 {int(min_listed_days)} 交易日）；风格对照指数 `{large_code}` vs `{small_code or '微盘指数'}`。",
		strategy_col=summary_name or None,
		preferred_benchmarks=("买入持有",),
	)
	render_strategy_dashboard(
		config,
		metrics=frames.metrics,
		cumulative=frames.cumulative,
		drawdown=frames.drawdown,
		summary_row=summary_row,
		extra_charts=extra_charts,
		metrics_tab_label="各择时变体绩效对比",
		records=frames.signals.rename(columns={"position": "目标仓位"}) if summary_name == "MA15+底部+顶部" else None,
		detail_tabs=[
			("逐日择时信号", frames.signals),
			("自建微盘指数", frames.micro_index),
			("累计净值明细", frames.cumulative),
			("回撤明细", frames.drawdown),
		],
	)


# ---------------------------------------------------------------------------
# 6. 量稳换手率选股策略 (TurnoverStability)
# ---------------------------------------------------------------------------


def render_turnover_stability_page() -> None:
	"""渲染量稳换手率选股策略（东吴证券 STR / SCR）页面。"""
	st.sidebar.markdown("### Turnover Stability 配置")
	start_date = st.sidebar.date_input("开始日期", datetime.date(2013, 1, 1))
	end_date = st.sidebar.date_input("结束日期", datetime.date(2026, 10, 30))
	k_window = st.sidebar.number_input("当期窗口 K（日）", min_value=5, max_value=120, value=20, step=5)
	x_window = st.sidebar.number_input("基期窗口 X（日）", min_value=10, max_value=180, value=40, step=10)
	min_listed_days = st.sidebar.number_input("最低上市天数", min_value=30, max_value=365, value=120, step=30)
	top_fraction = st.sidebar.number_input("Top 分位比例", min_value=0.05, max_value=0.50, value=0.10, step=0.05, format="%.2f")
	top_n = st.sidebar.number_input("精选持股数 (Top N)", min_value=10, max_value=200, value=50, step=10)
	include_index_universes = st.sidebar.checkbox("包含沪深300/中证500子样本（耗时增加）", value=False)
	include_param_grid = st.sidebar.checkbox("包含 K×X 参数敏感性网格（耗时增加）", value=False)

	frames = None
	if st.sidebar.button("基于本地缓存重新运行量稳换手率回测", type="primary", width="stretch"):
		try:
			with st.spinner("正在计算全 A 换手率截面因子与纯多头组合回测..."):
				frames = run_turnover_stability_backtest(
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					k_window=int(k_window),
					x_window=int(x_window),
					min_listed_days=int(min_listed_days),
					top_fraction=float(top_fraction),
					top_n=int(top_n),
					include_index_universes=bool(include_index_universes),
					include_param_grid=bool(include_param_grid),
					output_dir=DEFAULT_TURNOVER_STABILITY_DIR,
				)
			st.success(f"量稳换手率结果已更新: {DEFAULT_TURNOVER_STABILITY_DIR}")
		except Exception as exc:
			logger.exception("TurnoverStability backtest failed")
			st.error(f"量稳换手率回测失败: {exc}")
	frames = render_backtest_result(
		"turnover_stability_result", partial(load_turnover_stability_results, DEFAULT_TURNOVER_STABILITY_DIR), result=frames,
	)

	if frames is None:
		st.subheader("量稳换手率选股策略")
		st.info("未找到量稳换手率回测结果，请先准备本地日频缓存并点击左侧按钮运行。")
		return

	if frames.metadata:
		data_range = frames.metadata.get("data_range", {})
		st.caption(
			f"数据范围 {data_range.get('start', '?')} ~ {data_range.get('end', '?')} · "
			f"调仓月数 {frames.metadata.get('rebalance_months', '?')} · "
			f"最新信号日 {frames.metadata.get('latest_signal_date', '?')}"
		)

	metrics_view = frames.metrics
	if not metrics_view.empty and "区间" in metrics_view.columns:
		periods = metrics_view["区间"].dropna().unique().tolist()
		if periods:
			if st.session_state.get("turnover_period") not in periods:
				st.session_state["turnover_period"] = periods[0]
			selected_period = st.selectbox("统计区间", periods, index=0, key="turnover_period")
			period_df = metrics_view[metrics_view["区间"] == selected_period]
		else:
			period_df = metrics_view.iloc[:0]
	else:
		period_df = metrics_view

	summary_row, summary_name = (
		_select_summary_row(period_df, "组合", ("全A_SCR_Top10%", "全A_SCR_Top50", "全A_STR_Top10%"))
		if not period_df.empty
		else (None, "")
	)
	config = StrategyTemplateConfig(
		key="turnover_stability",
		title="量稳换手率选股 (STR / SCR)",
		category="量价因子",
		version="1.0.0",
		subtitle=(
			f"东吴证券研报复现：当期 {int(k_window)} 日 vs 基期 {int(x_window)} 日换手率稳定性因子，"
			f"月末截面筛选低 SCR 组合（Top {top_fraction * 100:.0f}% / Top {int(top_n)}）。"
		),
		description_md=(
			f"- **核心因子**：衡量过去 **{int(k_window)}** 日相对前 **{int(x_window)}** 日的换手率变化与稳定性（STR / SCR / PureSCR）。\n"
			f"- **选样与调仓**：剔除上市不足 **{int(min_listed_days)}** 日个股，月末截面精选低分位组合等权持有。\n"
			f"- **多基准对照**：可在收益曲线多选框同时叠加 `全A_SCR_Top50`、`全A_STR_Top10%`、`中证全指` 等曲线。"
		),
		universe_title="最新 SCR Top50",
		universe_items=_items_from_frame(frames.latest_top, ("ts_code", "symbol", "code"), ("name",)),
		universe_note=f"全市场 A 股（上市满 {int(min_listed_days)} 日），按 SCR 标准化分数升序筛选。",
		strategy_col=summary_name or None,
		preferred_benchmarks=("中证全指", "全A_SCR_Top50"),
	)
	render_strategy_dashboard(
		config,
		metrics=period_df,
		cumulative=frames.cumulative,
		drawdown=frames.drawdown,
		summary_row=summary_row,
		metrics_tab_label="纯多头组合绩效",
		detail_tabs=[
			("因子 IC 与多空汇总", frames.factor_summary),
			("10分组年化收益", frames.decile_annual),
			("组内收益离散度", frames.group_dispersion),
			("SCR 分年度表现", frames.yearly_scr),
			("STR 分年度表现", frames.yearly_str),
			("纯净 SCR 分年度", frames.yearly_pure_scr),
			("沪深300/中证500子样本", frames.index_universe_summary),
			("参数敏感性(样本内)", frames.param_sensitivity_is),
			("参数敏感性(样本外)", frames.param_sensitivity_oos),
			("最新 SCR Top50", frames.latest_top),
		],
	)


# ---------------------------------------------------------------------------
# 7. 高频价量 46 因子中证 500 策略 (IntradayAllFactor)
# ---------------------------------------------------------------------------


def render_intraday_all_factor_page() -> None:
	"""渲染高频价量 46 因子中证 500 周频回测页面。"""
	st.sidebar.markdown("#### Intraday 46-Factor 配置")
	result_selector = st.sidebar.container()

	factor_dir = st.sidebar.text_input("分钟因子目录", value="data/intraday_factors/local_minute_factors")
	auction_dir = st.sidebar.text_input("竞价因子目录", value="data/intraday_factors/auction_history/daily")
	coverage_path = st.sidebar.text_input("资格覆盖表", value="examples/intraday_factors/auction_history/coverage.duckdb")
	history_path = st.sidebar.text_input("历史周度 IC 表", value="examples/intraday_factors/local_minute_research/weekly_research.csv")
	output_dir_text = st.sidebar.text_input("重跑输出目录", value=str(DEFAULT_INTRADAY_BACKTEST_DIR))

	frames = None
	if st.sidebar.button("重新运行高频 46 因子周频回测", type="primary", width="stretch"):
		try:
			with st.spinner("正在加载 46 个高频因子并运行周频组合回测..."):
				frames = run_intraday_all_factor_backtest(
					output_dir=Path(output_dir_text),
					factor_dir=Path(factor_dir),
					auction_dir=Path(auction_dir),
					coverage=Path(coverage_path),
					history=Path(history_path),
				)
			st.session_state["intraday_result_dir"] = frames.result_dir
			st.success(f"高频 46 因子回测结果已更新: {frames.result_dir}")
		except Exception as exc:
			logger.exception("IntradayAllFactor backtest failed")
			st.error(f"高频 46 因子回测失败: {exc}")
	result_dirs = discover_intraday_result_dirs(DEFAULT_INTRADAY_ROOT)
	session_result = st.session_state.get("intraday_result")
	for result in (frames, session_result):
		if result is not None and result.result_dir not in result_dirs:
			result_dirs.append(result.result_dir)
	previous_dir = st.session_state.get("intraday_result_dir")
	for candidate in (Path(output_dir_text), previous_dir):
		if candidate is not None and (candidate / "nav.csv").is_file() and candidate not in result_dirs:
			result_dirs.append(candidate)
	if result_dirs:
		if previous_dir not in result_dirs:
			st.session_state["intraday_result_dir"] = result_dirs[0]
		with result_selector:
			selected_dir = st.selectbox(
				"结果目录", result_dirs, key="intraday_result_dir",
				format_func=lambda path: str(path.relative_to(DEFAULT_INTRADAY_ROOT))
				if path.is_relative_to(DEFAULT_INTRADAY_ROOT) else str(path),
			)
		if session_result is not None and session_result.result_dir != selected_dir:
			st.session_state.pop("intraday_result", None)
		frames = render_backtest_result(
			"intraday_result",
			partial(load_intraday_all_factor_results, selected_dir),
			result=frames if frames is not None and frames.result_dir == selected_dir else None,
		)
	else:
		st.session_state.pop("intraday_result_dir", None)

	if frames is None:
		st.subheader("高频价量 46 因子中证 500 策略")
		st.info("未找到高频 46 因子回测结果，请点击左侧按钮基于本地因子缓存运行回测。")
		return

	result_caption = f"结果目录: {frames.result_dir}"
	if frames.raw_metrics:
		result_caption += (
			" · "
			f"区间 {frames.raw_metrics.get('first_trade_date', '?')} ~ {frames.raw_metrics.get('end_date', '?')} · "
			f"最新信号日 {frames.raw_metrics.get('latest_signal_date', '?')} · "
			f"调仓次数 {frames.raw_metrics.get('rebalance_count', '?')}"
		)
	st.caption(result_caption)

	summary_row, summary_name = (
		_select_summary_row(frames.metrics, "策略", ("46因子策略",)) if not frames.metrics.empty else (None, "")
	)
	config = StrategyTemplateConfig(
		key="intraday_all_factor",
		title="高频价量 46 因子中证 500",
		category="高频多因子",
		version="1.0.0",
		subtitle="融合 39 个分钟级连续竞价因子与 7 个集合竞价因子，滚动 52 周 RankIC 定向并在中证 500 内周频选股。",
		description_md=(
			"- **因子体系**：39 个分钟级价量/流动性因子 + 7 个集合竞价因子，连续 5 交易日平滑。\n"
			"- **防前视定向**：每因子仅用截至信号日已结束的最近 52 期有效周度 RankIC 确定多空方向。\n"
			"- **组合构建**：在中证 500 成分股内周频等权持有综合评分前 10% 标的。"
		),
		universe_title="最新选股清单",
		universe_items=_items_from_frame(frames.latest_selection, ("symbol", "ts_code", "code"), ("name",)),
		universe_note="中证 500 动态月度成分股空间。",
		strategy_col=summary_name or None,
	)
	render_strategy_dashboard(
		config,
		metrics=frames.metrics,
		cumulative=frames.cumulative,
		drawdown=frames.drawdown,
		summary_row=summary_row,
		detail_tabs=[
			("最新选股清单", frames.latest_selection),
			("期末持仓明细", frames.latest_holdings),
			("净值与持仓数明细", frames.nav_detail),
			("单因子研究汇总", frames.factor_summary),
			("因子滚动方向", frames.directions),
			("调仓目标", frames.targets),
			("成交记录", frames.trades),
		],
		records=frames.targets.rename(columns={"trade_date": "Date", "symbol": "标的", "target_weight": "目标权重"}),
		account=frames.nav_detail.rename(columns={"equity": "组合总市值"}),
		trades=frames.trades.rename(columns={"date": "Date", "symbol": "标的", "side": "买卖", "notional": "成交额", "fee": "费用"}),
	)


# ---------------------------------------------------------------------------
# 8. 指数择时策略 MA / SMA / RSRS (IndexTiming)
# ---------------------------------------------------------------------------


def render_index_timing_page() -> None:
	"""渲染指数择时（华泰 MA/SMA 与光大 RSRS）策略页面。"""
	st.sidebar.markdown("#### Index Timing 配置")
	data_source_params = market_data_source_ui("IndexTiming")
	symbol = st.sidebar.text_input("指数代码", value="000300.SH")
	start_date = st.sidebar.date_input("开始日期", datetime.date(2020, 1, 1))
	end_date = st.sidebar.date_input("结束日期", datetime.date(2025, 12, 31))
	ma_window = st.sidebar.number_input("MA 慢线周期", min_value=5, max_value=250, value=20, step=1)
	fast_ma = st.sidebar.number_input("SMA 快线周期", min_value=2, max_value=120, value=10, step=1)
	rsrs_window = st.sidebar.number_input("RSRS 斜率回归窗口", min_value=5, max_value=60, value=18, step=1)
	zscore_window = st.sidebar.number_input("RSRS 标准分滚动窗口", min_value=60, max_value=1200, value=600, step=30)
	slope_buy = st.sidebar.number_input("RSRS 斜率买入阈值", value=1.0, step=0.05, format="%.2f")
	slope_sell = st.sidebar.number_input("RSRS 斜率卖出阈值", value=0.8, step=0.05, format="%.2f")
	zscore_buy = st.sidebar.number_input("RSRS 标准分买入阈值", value=0.7, step=0.05, format="%.2f")
	zscore_sell = st.sidebar.number_input("RSRS 标准分卖出阈值", value=-0.7, step=0.05, format="%.2f")

	frames = st.session_state.get("index_timing_result")
	if st.sidebar.button("运行自定义参数指数择时回测", type="primary", width="stretch"):
		try:
			with st.spinner("正在通过 DataHub 读取指数行情并运行择时回测..."):
				frames = run_index_timing_backtest(
					symbol=symbol.strip(),
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					ma_window=int(ma_window),
					fast_ma=int(fast_ma),
					rsrs_window=int(rsrs_window),
					zscore_window=int(zscore_window),
					slope_buy=float(slope_buy),
					slope_sell=float(slope_sell),
					zscore_buy=float(zscore_buy),
					zscore_sell=float(zscore_sell),
					output_dir=DEFAULT_INDEX_TIMING_DIR,
					data_source_params=data_source_params,
				)
			st.session_state["index_timing_result"] = frames
			st.success("自定义参数指数择时回测完成")
		except Exception as exc:
			logger.exception("IndexTiming backtest failed")
			st.error(f"指数择时回测失败: {exc}")
	if frames is not None and st.sidebar.button("清除自定义回测，恢复归档结果", width="stretch"):
		st.session_state.pop("index_timing_result", None)
		frames = None
	if frames is None:
		try:
			frames = load_index_timing_results(DEFAULT_INDEX_TIMING_DIR)
		except Exception as exc:
			logger.exception("Failed to read IndexTiming archive: {}", DEFAULT_INDEX_TIMING_DIR)
			st.error(f"读取指数择时归档失败: {exc}")
			return

	if frames is None or not frames.periods:
		st.subheader("指数择时策略（MA / SMA / RSRS）")
		st.info("未找到指数择时复现结果，请点击左侧按钮运行回测。")
		return

	result_source = "当前会话自定义回测" if st.session_state.get("index_timing_result") is not None else "已保存复现结果"
	st.caption(f"结果来源: {result_source}")
	if frames.metadata:
		st.caption(
			f"标的 {frames.metadata.get('symbol', '?')} · "
			f"数据源 {frames.metadata.get('source', '?')} · "
			f"数据范围 {frames.metadata.get('data_start', '?')} ~ {frames.metadata.get('data_end', '?')}"
		)

	period_names = list(frames.periods.keys())
	if st.session_state.get("index_timing_period") not in period_names:
		st.session_state["index_timing_period"] = period_names[0]
	selected_period = st.selectbox("回测区间", period_names, index=0, key="index_timing_period")
	bundle = frames.periods[selected_period]
	metrics_df = bundle["metrics"]
	cumulative = bundle["cumulative"]
	drawdown = bundle["drawdown"]
	daily = bundle["daily"]

	if not metrics_df.empty:
		ranked = metrics_df.sort_values("score", ascending=False, na_position="last") if "score" in metrics_df.columns else metrics_df
		summary_row, summary_name = _select_summary_row(ranked, "策略", ())
	else:
		summary_row, summary_name = None, ""

	active_symbol = str((frames.metadata or {}).get("symbol") or symbol.strip() or "000300.SH")
	config = StrategyTemplateConfig(
		key=f"index_timing_{selected_period}",
		title="指数择时 (MA / SMA / RSRS)",
		category="指数择时",
		version="1.0.0",
		subtitle=f"标的 {active_symbol} · 区间 {selected_period}：对比 MA{int(ma_window)}、双均线 SMA({int(fast_ma)}/{int(ma_window)}) 与 RSRS 斜率/标准分择时规则。",
		description_md=(
			f"- **均线规则**：单均线 **MA{int(ma_window)}** 与双均线交叉 **SMA({int(fast_ma)}/{int(ma_window)})**。\n"
			f"- **RSRS 规则**：滚动 **{int(rsrs_window)}** 日高低价回归斜率（阈值 {slope_buy:.2f}/{slope_sell:.2f}）及 **{int(zscore_window)}** 日标准分（阈值 {zscore_buy:.2f}/{zscore_sell:.2f}）。\n"
			f"- **执行口径**：收盘信号滞后一日开盘生效，可在下方收益曲线多选框同时对比多条择时规则。"
		),
		universe_title="择时标的",
		universe_items=[{"symbol": active_symbol, "name": "目标指数"}],
		strategy_col=summary_name or None,
		preferred_benchmarks=("BuyHold", "买入持有", "沪深300"),
	)
	render_strategy_dashboard(
		config,
		metrics=metrics_df,
		cumulative=cumulative,
		drawdown=drawdown,
		summary_row=summary_row,
		metrics_tab_label="各择时规则绩效对比",
		records=daily[["Date", f"position_{summary_name}"]].rename(columns={f"position_{summary_name}": "目标仓位"})
		if {"Date", f"position_{summary_name}"}.issubset(daily) else None,
		detail_tabs=[
			("每日指标与持仓", daily),
			("累计净值明细", cumulative),
			("回撤明细", drawdown),
		],
	)


# ---------------------------------------------------------------------------
# 9. 进击的哈士奇 (AttackHusky)
# ---------------------------------------------------------------------------


_ATTACK_HUSKY_PERCENT = (
	"累计收益率", "年化收益率", "最大回撤", "年化波动率", "已平仓胜率", "平均收盘仓位", "年化Alpha", "日均超额",
)


def _attack_husky_columns(tab: str, frame: pd.DataFrame) -> dict:
	"""只格式化展示，保留原始比率精度。"""
	labels = {
		"Date": "日期", "score": "评分", "score_grade": "评级", "variant": "方案", "scenario": "情景", "case": "情景",
		"stage": "情景", "arm": "方案", "mode": "方案", "ref": "对照基准", "control": "对照基准",
		"swaps": "换票数", "es5": "尾部ES5", "cut_days": "减仓日数", "cash_days": "现金日数",
		"jan22_entry": "22年1月新仓", "jan22_first_night": "22年1月首夜", "jan22_other": "22年1月其余",
		"method": "卖法", "year": "年份", "period": "区间", "peak": "峰值日期", "trough": "谷底日期",
		"net": "累计收益率", "annual": "年化收益率", "drawdown": "最大回撤", "sharpe": "夏普比率", "calmar": "卡尔马比率",
		"wins": "已平仓胜率", "exposure": "平均收盘仓位", "alpha": "年化Alpha", "excess": "日均超额", "benchmark": "基准收益",
		"filled": "成交笔数", "orders": "入选次数", "partial": "部分成交", "overdue": "延期批次", "inventory": "期末余仓",
		"fees": "总费用", "trimmed": "去尾账面收益", "daily_diff_bp": "日均差(bp)", "mean_bp": "日均差(bp)",
		"t_stat": "t值", "ci_lo_bp": "95% CI下界(bp)", "ci_hi_bp": "95% CI上界(bp)", "lower_bp": "95% CI下界(bp)",
		"upper_bp": "95% CI上界(bp)", "entry": "当日新仓", "first_night": "首个隔夜", "other": "旧仓其余",
		"dec_net": "2026-12收益", "deep_orders": "深低开订单", "hot_rate": "热榜命中率", "overnight": "隔夜均值",
		"entry_day": "当日收益", "crash": "大亏占比", "settled": "已平仓数", "retention": "隔夜留存",
		"retained": "隔夜留存", "night_crash": "隔夜大跌占比", "ticket_net": "单笔均收益", "exit_mean": "开盘至回款",
		"gap": "冻结涨幅", "drift": "竞价漂移", "rebound": "开盘前修复", "still_deep": "开盘仍深低开",
		"entry_gain": "开盘至收盘", "net_return": "单笔净收益", "pnl": "盈亏(元)", "win_rate": "胜率",
		"mean_return": "平均净收益", "y2021": "2021", "y2022": "2022", "y2023": "2023", "y2024": "2024",
		"y2025": "2025", "y2026": "2026",
		"name": "方案", "reference": "对照基准", "batch": "分片步长", "weight": "权重", "risk": "仓位风控",
		"flow": "分片节奏", "timing": "盘中择时", "deep": "深低开", "sell_slices": "卖出分片",
		"sell_fee_bp": "卖费(bp)", "slices_per_fill": "均分片数", "entry_bp": "入场日(bp)",
		"first_night_bp": "首夜(bp)", "later_bp": "后续夜(bp)", "all_bp": "全部隔夜(bp)",
		"all_nights_bp": "全部隔夜(bp)", "other_bp": "其余(bp)", "worst_bp": "最差夜(bp)",
		"es5_bp": "最差5%隔夜(bp)", "all_es5_bp": "全隔夜ES5(bp)", "carry_weight": "后续夜仓位",
		"fee_saving": "节约卖费(元)", "saving": "节约卖费(元)", "gross_delta": "毛回款变化(元)",
		"proceeds_delta": "毛回款变化(元)", "net_delta": "净变化(元)", "residual_delta": "库存变化(元)",
		"deep_fills": "深低开成交", "deep_net": "深低开均收益", "deep_pnl": "深低开净利(元)",
		"ic": "秩相关IC", "model": "模型", "cutoff": "时点", "last_train_exit": "训练末次退出",
		"delta": "相对第五名差", "per_order": "单笔委托收益", "control_per_order": "第五名收益",
		"control_net_return": "第五名净收益",
	}
	ratios = {
		*_ATTACK_HUSKY_PERCENT, "net", "annual", "drawdown", "wins", "exposure", "alpha", "excess", "benchmark",
		"trimmed", "hot_rate", "overnight", "entry_day", "crash", "retention", "retained", "night_crash",
		"ticket_net", "exit_mean", "dec_net", "gap", "drift", "rebound", "still_deep", "entry_gain",
		"net_return", "win_rate", "mean_return", "entry", "first_night", "other", "growth", "worst",
		"y2021", "y2022", "y2023", "y2024", "y2025", "y2026", "blend", "blend_dd", "random", "random_dd",
		"daily", "daily_dd", "quotes", "quotes_dd", "depth", "depth_dd", "loss_rate", "coverage",
		"carry_weight", "deep_net", "per_order", "control_per_order", "control_net_return", "delta",
		"es5", "jan22_entry", "jan22_first_night", "jan22_other", "回撤",
	}
	if tab in ("年度收益", "每日收益", "回撤明细"):
		ratios = set(frame.columns) - {"Date", "年份"}
	bp_cols = {
		"daily_diff_bp", "mean_bp", "ci_lo_bp", "ci_hi_bp", "lower_bp", "upper_bp",
		"entry_bp", "first_night_bp", "later_bp", "all_bp", "all_nights_bp", "other_bp",
		"worst_bp", "es5_bp", "all_es5_bp", "sell_fee_bp",
	}
	columns = {}
	for col in frame.columns:
		if col in ratios:
			columns[col] = st.column_config.NumberColumn(labels.get(col), format="percent")
		elif col in ("期末净值",):
			columns[col] = st.column_config.NumberColumn(col, format="%.2fx")
		elif col in ("夏普比率", "卡尔马比率", "sharpe", "calmar", "score", "t_stat", "beta", "auc", "slices_per_fill"):
			columns[col] = st.column_config.NumberColumn(labels.get(col), format="%.2f")
		elif col in ("ic",):
			columns[col] = st.column_config.NumberColumn(labels.get(col), format="%.3f")
		elif col in bp_cols:
			columns[col] = st.column_config.NumberColumn(labels.get(col), format="%+.2f")
		elif col in labels:
			columns[col] = labels[col]
	return columns


def _style_attack_husky_comparison(rows: pd.DataFrame):
	"""在跨版本对比表中将优胜里程碑整行以粗体标识。"""
	highlights = _ATTACK_HUSKY_HIGHLIGHTED_STRATEGIES["overview"]

	def _highlight_row(row: pd.Series) -> list[str]:
		style = "font-weight: 700; color: #0f172a" if str(row.get("策略", "")) in highlights else ""
		return [style] * len(row)

	return rows.reset_index(drop=True).style.apply(_highlight_row, axis=1)


def _render_attack_husky_comparison(metrics: pd.DataFrame) -> None:
	"""在跨版本对比视图顶部展示全版本演进里程碑对比表。"""
	if len(metrics) < 2:
		return
	cols = [
		"策略", "版本", "累计收益率", "期末净值", "年化收益率", "最大回撤",
		"年化波动率", "夏普比率", "卡尔马比率", "已平仓胜率", "score", "score_grade",
	]
	rows = metrics.filter(items=cols)
	st.dataframe(
		_style_attack_husky_comparison(rows),
		hide_index=True,
		width="stretch",
		column_config=_attack_husky_columns("绩效对比", rows),
	)


def render_attack_husky_page() -> None:
	"""展示进击的哈士奇（Attack Husky）各研究版本的回测指标、曲线、审计明细与模拟盘盈亏。"""
	view = st.segmented_control(
		"进击的哈士奇策略版本",
		[*ATTACK_HUSKY_VIEWS, "模拟盘盈亏"],
		default=MILESTONE_2_VERSION,
		required=True,
		key="attack_husky_view",
		label_visibility="collapsed",
	)
	if view == "模拟盘盈亏":
		st.sidebar.button("刷新盘后归档", key="attack_husky_profit_refresh")
		st.sidebar.caption("交易日按北京时间对账。milestone-2 为 15:18 和 16:08，milestone-1 为 15:15 和 16:05。页面每分钟读取最新归档。")
		_render_attack_husky_profit()
		return
	spec = ATTACK_HUSKY_VIEWS[view]
	view_key = spec["key"]
	key = f"attack_husky_{view_key}"
	frames = render_backtest_result(
		f"{key}_result",
		partial(load_attack_husky_panel_results, ATTACK_HUSKY_OUTPUT_DIR, view_key),
	)
	if frames is None:
		st.info(f"暂无可展示的「{view}」归档结果，请先在仓库根目录生成 {ATTACK_HUSKY_OUTPUT_DIR} 下的研究产物。")
		st.code(spec["rerun_hint"], language="bash")
		return

	metrics = frames.metrics
	meta = frames.metadata
	nav = frames.cumulative
	source = [str(meta.get("root", ATTACK_HUSKY_OUTPUT_DIR))]
	if not nav.empty:
		source.extend([f"{nav['Date'].iloc[0]} 至 {nav['Date'].iloc[-1]}", f"{len(nav):,} 个交易日"])
	if isinstance(meta.get("initial_cash"), (int, float)):
		source.append(f"初始资金 {meta['initial_cash']:,.0f} 元")
	if meta.get("periods_per_year"):
		source.append(f"{meta['periods_per_year']} 日年化")
	st.caption(" · ".join(source))
	if meta.get("note"):
		st.caption(str(meta["note"]))

	if view_key == "overview":
		_render_attack_husky_comparison(metrics)

	names = metrics["策略"].tolist()
	preferred = spec["preferred"]
	main = next((name for name in preferred if name in names), names[0])
	if len(names) > 1:
		highlighted = _attack_husky_highlighted_options(view_key, names)
		_inject_primary_dropdown_highlights("st-key-attack_husky_", highlighted)
		main = st.selectbox("主策略", names, index=names.index(main), key=f"{key}_primary")
	row = metrics.loc[metrics["策略"] == main].iloc[0]
	if main not in nav.columns:
		st.warning(f"归档中缺少 {main} 的净值曲线，仅展示已有指标和明细。")
		nav = pd.DataFrame()
	description = row.get("说明")
	if pd.isna(description):
		description = ""
	config = StrategyTemplateConfig(
		key=key,
		category="短线竞价反抽",
		version=str(spec["version"]),
		title=main,
		status="研究回测",
		subtitle=str(description),
		description_md=str(spec["description"]),
		universe_title="选股范围",
		universe_note=(
			"- **基础范围**：沪深 A 股（00/30/60/688），剔除前日 ST、流通市值后 10%、缺换手与无成交额标的。\n"
			"- **候选池**：U1 活跃回调池 ∪ U2 放量分歧池 ∪ U3 相对中证 500 超跌池（R2 起扩展池另并入高换手活跃回调股）。\n"
			"- **盘前竞价资格**：取上海时间 09:24:54/57 有效 L1 虚拟报价；主池限定冻结涨跌幅 ±3%，深低开独立子池筛选跌幅超 3% 且前收 ≥ 2 元标的。"
		),
		strategy_col=main,
		initial_nav=1.0,
		preferred_benchmarks=tuple(spec["benchmarks"]),
	)
	details = frames.details
	trades = read_attack_husky_trades(frames.trade_paths.get(main))
	render_strategy_dashboard(
		config,
		metrics=metrics,
		cumulative=nav,
		drawdown=frames.drawdown,
		summary_row=row,
		account=frames.accounts.get(main),
		trades=trades if not trades.empty else None,
		metrics_tab_label="绩效对比",
		detail_column_config=_attack_husky_columns,
		detail_tabs=[
			("年度收益", details.get("yearly")),
			("压力测试", details.get("stress")),
			("方案消融对照", details.get("milestone_arms")),
			("2026 近期重置", details.get("recent_nav")),
			("配对检验", details.get("paired")),
			("回撤归因", details.get("drawdown_attr")),
			("固定买单归因", details.get("fixed")),
			("隔夜损益分解", details.get("nights")),
			("第五名配对", details.get("pairs")),
			("期末余仓追踪", details.get("runoff")),
			("卖出消融", details.get("exit_ablation")),
			("融合对照", details.get("r21_full")),
			("七种卖法对照", details.get("exit_methods")),
			("卖法回款排名", details.get("exit_ranking")),
			("买入筛选", details.get("entry_scores")),
			("深低开修复分解", details.get("gaps")),
			("限价归因", details.get("limit_attr")),
			("R10 选股对照", details.get("entry_eval")),
			("R10 分配对照", details.get("alloc_eval")),
			("R11 选型评分", details.get("pricing_sel")),
			("开发阶段对照", details.get("development")),
			("R16 报价保护", details.get("guard")),
			("模型质量", details.get("quality")),
			("12月留出", details.get("december") if details.get("december") is not None else details.get("holdout")),
			("尾部敏感性", details.get("tail")),
			("筛选评分", details.get("selection")),
			("分年对照", details.get("yearly_grid")),
			("R1 2025 验证", details.get("summary_2025")),
			("R1 2026 检验", details.get("summary_2026")),
			("R1 独立年起资", details.get("r1_reference") if details.get("r1_reference") is not None else details.get("candidate_stress")),
			("披露案例反查", details.get("examples")),
			("每日收益", frames.returns),
			("累计净值", frames.cumulative),
			("回撤明细", frames.drawdown),
		],
	)
	if meta:
		with st.expander("回测配置与数据来源"):
			st.json(meta)


@st.fragment(run_every="60s")
def _render_attack_husky_profit() -> None:
	"""仅重读本地模拟盘归档，后台定时器负责竞价与卖出试算及对账。"""
	version = st.selectbox(
		"模拟账本",
		[PAPER_VERSION, MILESTONE_2_VERSION, SHADOW_V2_VOL50_VERSION, "R22 历史"],
		key="attack_husky_paper_version",
	)
	st.subheader(f"Attack Husky · {version} 模拟盘盈亏")
	paired_df = pd.DataFrame()
	paired_summary: dict[str, object] = {}
	try:
		if version == PAPER_VERSION:
			st.caption(f"接入 QMT 模拟账号 {DEFAULT_SIM_ACCOUNT_ID} 自动委托与盘后对账（策略 ID：{MILESTONE_1_STRATEGY_ID}）。")
			history = load_attack_husky_daily_profit(
				PAPER_STATE_DIR,
				account_id=DEFAULT_SIM_ACCOUNT_ID,
				strategy_id=MILESTONE_1_STRATEGY_ID,
			)
			if history.empty:
				history = load_attack_husky_daily_profit(PAPER_STATE_DIR, paper=True)
		elif version == MILESTONE_2_VERSION:
			st.caption("QMT 模拟账户 · 独立资金 100 万元 · 2026-12-30 起运行 · 与 milestone-1 共用模拟账户")
			history = load_attack_husky_daily_profit(
				MILESTONE_2_STATE_DIR,
				account_id=DEFAULT_SIM_ACCOUNT_ID,
				strategy_id=MILESTONE_2_STRATEGY_ID,
			)
		elif version == SHADOW_V2_VOL50_VERSION:
			st.caption("2027 独立影子/双轨对照账本（保留逆波动 × 主池收盘涨停概率排名 ±50% 倾斜，不发真实/模拟券商委托）。")
			history = load_attack_husky_daily_profit(
				SHADOW_V2_VOL50_STATE_DIR,
				paper=True,
				account_id="shadow",
				strategy_id=SHADOW_V2_VOL50_VERSION,
			)
			paired_df, paired_summary = load_attack_husky_shadow_comparison(SHADOW_V2_VOL50_STATE_DIR)
		else:
			history = load_attack_husky_daily_profit()
	except (OSError, ValueError, KeyError) as exc:
		st.error(f"无法读取模拟盘净值归档：{exc}")
		return
	if history.empty:
		if version == MILESTONE_2_VERSION:
			st.info("milestone-2 模拟盘待运行（2026-12-30 开跑），首个交易日盘后对账归档后可查看盈亏（基准资金 1,000,000 元）。")
		elif version == SHADOW_V2_VOL50_VERSION:
			st.info("暂无 2027 V2_vol50 影子净值记录（2027-01-04 首个交易日盘后对账后自动开始积累独立样本，评审窗口 60 个交易日）。")
		else:
			st.info("暂无模拟盘净值记录，首次盘后对账归档后可查看盈亏（基准资金 1,000,000 元）。")
		return
	latest = history.iloc[-1]
	updated_at = history.attrs.pop("archive_updated_at", None)
	archive_time = f" · 归档于 {updated_at:%Y-%m-%d %H:%M:%S}（北京时间）" if updated_at is not None else ""
	st.caption(f"截至 {latest.trade_date:%Y-%m-%d} 收盘{archive_time} · 基准 1,000,000 元 · 含持仓浮盈亏 · 金额单位为元")
	if history["status"].eq("未冻结竞价").any():
		st.warning("部分交易日未能冻结竞价委托，当日仅处理隔夜持仓。")
	if history["status"].isin(["委托未决", "对账异常"]).any():
		st.warning("部分日期存在未决委托或对账异常，相关盈亏为暂估值。")
	profit, rate, total, equity = st.columns(4)
	period = "当日" if latest.period == "单日" else latest.period
	profit.metric(f"{period}盈亏", f"{latest.profit:+,.2f}")
	rate.metric(f"{period}收益率", f"{latest.return_pct:+.2f}%" if pd.notna(latest.return_pct) else "—")
	total.metric("累计盈亏", f"{latest.total_profit:+,.2f}")
	equity.metric("收盘权益", f"{latest.equity:,.2f}")
	history["trade_date"] = history["trade_date"].dt.strftime("%Y-%m-%d")
	chart = history[["trade_date", "profit"]].copy()
	chart.columns = ["交易日", "盈亏（元）"]
	chart["颜色"] = history["profit"].ge(0).map({True: "#CF4242", False: "#168365"})
	st.bar_chart(chart, x="交易日", y="盈亏（元）", color="颜色", height=240)
	history.columns = ["交易日", "计算区间", "盈亏（元）", "收益率", "累计盈亏（元）", "收盘权益（元）", "净值", "对账状态"]
	st.dataframe(history.iloc[::-1], hide_index=True, width="stretch", column_config={
		"收益率": st.column_config.NumberColumn(format="%+.2f%%"),
		"净值": st.column_config.NumberColumn(format="%.6f"),
		**{name: st.column_config.NumberColumn(format="%.2f") for name in ("盈亏（元）", "累计盈亏（元）", "收盘权益（元）")},
	})
	if version == SHADOW_V2_VOL50_VERSION and not paired_df.empty:
		st.markdown("#### 双轨配对对照（V2_vol50 影子 vs milestone-1）")
		contig_days = int(paired_summary.get("longest_contiguous_valid_days", paired_summary.get("valid_paired_days", 0)))
		valid_days = int(paired_summary.get("valid_paired_days", contig_days))
		total_days = int(paired_summary.get("paired_days", len(paired_df)))
		target_days = int(paired_summary.get("review_target_days", 60))
		c1, c2, c3, c4 = st.columns(4)
		c1.metric(
			"连续有效配对",
			f"{contig_days} / {target_days} 日",
			delta=f"累计有效 {valid_days} / 共 {total_days} 日" if (valid_days != contig_days or total_days != contig_days) else None,
		)
		c2.metric("连续段相对超额", f"{float(paired_summary.get('contiguous_excess_return', paired_summary.get('excess_return', 0.0))) * 100:+.2f}%")
		c3.metric("连续段日均超额", f"{float(paired_summary.get('mean_diff_bp', 0.0)):+.2f} bp")
		if "bootstrap_ci_lo_bp" in paired_summary and "bootstrap_ci_hi_bp" in paired_summary:
			c4.metric(
				f"5日块自举 ({int(paired_summary.get('bootstrap_window_days', contig_days))}日)",
				f"[{float(paired_summary['bootstrap_ci_lo_bp']):+.1f}, {float(paired_summary['bootstrap_ci_hi_bp']):+.1f}] bp",
			)
		else:
			c4.metric("5日块自举 95% CI", "需 ≥10 个连续日")
		disp_cols = ["trade_date", "base_ret", "shadow_ret", "diff_bp", "rel_cum"]
		if "valid_pair" in paired_df.columns:
			disp_cols.append("valid_pair")
		disp = paired_df[disp_cols].copy()
		disp["trade_date"] = disp["trade_date"].dt.strftime("%Y-%m-%d")
		disp["base_ret"] = disp["base_ret"] * 100.0
		disp["shadow_ret"] = disp["shadow_ret"] * 100.0
		disp["rel_cum"] = disp["rel_cum"] * 100.0
		if "valid_pair" in disp.columns:
			disp["valid_pair"] = disp["valid_pair"].map({True: "有效", False: "排除"})
			disp.columns = ["交易日", "milestone-1 日收益(%)", "V2_vol50 日收益(%)", "单日超额(bp)", "累计相对超额(%)", "配对状态"]
		else:
			disp.columns = ["交易日", "milestone-1 日收益(%)", "V2_vol50 日收益(%)", "单日超额(bp)", "累计相对超额(%)"]
		st.dataframe(disp.iloc[::-1], hide_index=True, width="stretch", column_config={
			"milestone-1 日收益(%)": st.column_config.NumberColumn(format="%+.2f%%"),
			"V2_vol50 日收益(%)": st.column_config.NumberColumn(format="%+.2f%%"),
			"单日超额(bp)": st.column_config.NumberColumn(format="%+.2f"),
			"累计相对超额(%)": st.column_config.NumberColumn(format="%+.2f%%"),
		})


# ---------------------------------------------------------------------------
# 10. 周期无关全天候多资产配置 (CycleAgnostic)
# ---------------------------------------------------------------------------

_CYCLE_RATES_PRESETS: dict[str, list[dict[str, str]]] = {
	"5Y 国债 (511010.SH)": [{"symbol": "511010.SH", "name": "国债ETF", "bucket": "rates"}],
	"5Y+30Y 久期拼盘 (511010+511090)": [
		{"symbol": "511010.SH", "name": "国债ETF", "bucket": "rates"},
		{"symbol": "511090.SH", "name": "30年国债ETF", "bucket": "rates"},
	],
	"30Y 国债 (511090.SH)": [{"symbol": "511090.SH", "name": "30年国债ETF", "bucket": "rates"}],
}

_CYCLE_EQUITY_PRESETS: dict[str, dict[str, str]] = {
	"标普500 (513500.SH)": {"symbol": "513500.SH", "name": "标普500ETF", "bucket": "growth_equity"},
	"纳指100 (159941.SZ)": {"symbol": "159941.SZ", "name": "纳指100ETF", "bucket": "growth_equity"},
	"沪深300 (510300.SH)": {"symbol": "510300.SH", "name": "沪深300ETF", "bucket": "growth_equity"},
}


def _cycle_agnostic_assets_for_presets(rates_preset: str, equity_preset: str) -> list[dict[str, str]]:
	"""按利率久期与进攻权益预设拼装六类全天候 ETF 池。"""
	rates_items = _CYCLE_RATES_PRESETS.get(rates_preset, _CYCLE_RATES_PRESETS["5Y 国债 (511010.SH)"])
	equity_item = _CYCLE_EQUITY_PRESETS.get(equity_preset, _CYCLE_EQUITY_PRESETS["标普500 (513500.SH)"])
	result: list[dict[str, str]] = [dict(item) for item in rates_items]
	for asset in DEFAULT_CYCLE_AGNOSTIC_ASSETS:
		if asset["bucket"] == "rates":
			continue
		if asset["bucket"] == "growth_equity":
			result.append(dict(equity_item))
		else:
			result.append(dict(asset))
	return result


def render_cycle_agnostic_page() -> None:
	"""渲染周期无关全天候多资产配置（CycleAgnostic）研究页。"""
	st.sidebar.markdown("# 周期无关全天候 配置")
	data_source_params = market_data_source_ui("CycleAgnostic")
	start_default = datetime.date.fromisoformat(CYCLE_AGNOSTIC_START_DATE)
	start_date = st.sidebar.date_input("开始日期", start_default, key="cycle_agnostic_start")
	end_date = st.sidebar.date_input("结束日期", datetime.date.today(), key="cycle_agnostic_end")
	initial_cash = st.sidebar.number_input(
		"起始资金", min_value=10_000.0, value=float(CYCLE_AGNOSTIC_INITIAL_CASH), step=100_000.0, key="cycle_agnostic_cash"
	)
	allocator = st.sidebar.selectbox(
		"配置器",
		("risk_budget", "hrp", "inv_vol", "fixed"),
		index=0,
		key="cycle_agnostic_allocator",
	)
	cov_method = st.sidebar.selectbox(
		"协方差估计",
		("ledoit_wolf_cc", "sample", "ewma"),
		index=0,
		key="cycle_agnostic_cov_method",
	)
	rates_preset = st.sidebar.selectbox(
		"利率债久期预设",
		tuple(_CYCLE_RATES_PRESETS),
		index=0,
		key="cycle_agnostic_rates_preset",
	)
	equity_preset = st.sidebar.selectbox(
		"进攻权益腿预设",
		tuple(_CYCLE_EQUITY_PRESETS),
		index=0,
		key="cycle_agnostic_equity_preset",
	)
	lookback_days = st.sidebar.number_input(
		"协方差回看天数", min_value=20, max_value=504, value=126, step=21, key="cycle_agnostic_lookback"
	)
	band = st.sidebar.number_input(
		"相对漂移带 (band)", min_value=0.05, max_value=0.95, value=float(CYCLE_AGNOSTIC_BAND), step=0.05, key="cycle_agnostic_band"
	)
	target_vol = st.sidebar.number_input(
		"目标年化波动（0 关闭）", min_value=0.0, max_value=0.30, value=float(CYCLE_AGNOSTIC_TARGET_VOL), step=0.01, key="cycle_agnostic_target_vol"
	)
	trigger_scope = st.sidebar.selectbox(
		"漂移触发粒度",
		("bucket", "asset"),
		index=0,
		key="cycle_agnostic_trigger_scope",
	)
	risk_config = risk_control_ui("CycleAgnostic")

	current_assets = _cycle_agnostic_assets_for_presets(rates_preset, equity_preset)

	frames = None
	if st.sidebar.button("重新运行周期无关全天候回测", type="primary", width="stretch"):
		try:
			with st.spinner("正在经 DataHub 拉取 ETF 行情并运行周期无关全天候回测..."):
				frames = run_cycle_agnostic_backtest(
					assets=current_assets,
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					initial_cash=float(initial_cash),
					output_dir=CYCLE_AGNOSTIC_OUTPUT_DIR,
					data_source_params=data_source_params,
					risk_config=risk_config,
					strategy_kwargs={"lookback_days": int(lookback_days)},
					allocator=allocator,
					cov_method=cov_method,
					target_vol=float(target_vol) if float(target_vol) > 0 else None,
					band=float(band),
					trigger_scope=trigger_scope,
				)
			st.success(f"周期无关全天候回测已更新: {CYCLE_AGNOSTIC_OUTPUT_DIR}")
		except Exception as exc:
			logger.exception("CycleAgnostic backtest failed")
			st.error(f"周期无关全天候回测失败: {exc}")

	frames = render_backtest_result(
		"cycle_agnostic_result",
		partial(load_cycle_agnostic_results, CYCLE_AGNOSTIC_OUTPUT_DIR),
		result=frames,
	)

	if frames is None:
		st.subheader("周期无关全天候多资产配置 (CycleAgnostic)")
		st.info(f"未找到周期无关全天候回测结果，请点击左侧按钮运行回测生成 {CYCLE_AGNOSTIC_OUTPUT_DIR} 下的归档文件。")
		return

	summary_row, summary_name = (
		_select_summary_row(frames.metrics, "策略", (CYCLE_AGNOSTIC_STRATEGY_NAME,))
		if not frames.metrics.empty
		else (None, "")
	)
	vol_label = f"{float(target_vol) * 100:.1f}%" if float(target_vol) > 0 else "关闭"
	config = StrategyTemplateConfig(
		key="cycle_agnostic",
		title="周期无关全天候多资产配置",
		category="全天候配置",
		version="1.0.0",
		subtitle=(
			f"六大经济风险源（{len(current_assets)} 只 ETF），采用 {allocator} + {cov_method} 协方差、"
			f"目标波动 {vol_label} 与 {trigger_scope} 级 ±{float(band) * 100:.0f}% 相对漂移带，次日开盘整手执行。"
		),
		description_md=(
			"- **跨周期六桶框架**：覆盖利率债、货币现金缓冲、现金流权益（红利低波）、进攻权益、贵金属（黄金）与三商品等权篮子。\n"
			f"- **风险预算与防债券过载**：现金桶独立保留缓冲，其余五风险桶按 **{allocator}**（**{cov_method}**，窗口 **{int(lookback_days)}** 日）分配并施加单桶上下限（利率债上限 40%）。\n"
			f"- **事前降波与低换手**：纯多头目标波动 **{vol_label}**（超标自动转入货币桶，拒绝机械回撤止损），结合 **{trigger_scope}** 级 **±{float(band) * 100:.0f}%** 相对漂移带与严格 T-1 收盘 → T 开盘显式估值整手执行。\n"
			"- **研究文档**：`docs/strategies/cycle_agnostic/RESEARCH_PLAN.md`。"
		),
		universe_items=[{"symbol": a["symbol"], "name": f"{a['name']} ({a['bucket']})"} for a in current_assets],
		strategy_col=summary_name or None,
	)
	detail_tabs: list[tuple[str, pd.DataFrame | None]] = [
		("连续三段切片", frames.segment_metrics),
		("9组消融对比", frames.ablation),
		("调仓记录", frames.rebalance_history),
		("交易明细", frames.trades),
		("每日收益", frames.returns),
		("累计净值", frames.cumulative),
		("每日权重", frames.weights),
		("风控统计", frames.risk_summary),
		("风控事件", frames.risk_events),
	]
	trades_view = (
		frames.trades.rename(columns={"date": "Date", "symbol": "标的", "action": "买卖", "size": "数量", "price": "成交价"})
		if frames.trades is not None and not frames.trades.empty
		else frames.trades
	)
	render_strategy_dashboard(
		config,
		metrics=frames.metrics,
		cumulative=frames.cumulative,
		drawdown=frames.drawdown,
		summary_row=summary_row,
		weights=frames.weights,
		records=frames.positions,
		trades=trades_view,
		detail_tabs=detail_tabs,
	)
