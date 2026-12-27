import datetime
import logging
from functools import partial
from pathlib import Path

import pandas as pd
import streamlit as st

from src.backtest_ohlcv import to_backtrader_ohlcv
from src.charts import draw_multi_line, draw_pro_kline, draw_result_bar, draw_weight_area
from src.frames import (
	backtrader_selector_ui,
	cumulative_return_from_frame,
	market_data_selector_ui,
	market_data_source_ui,
	params_selector_ui,
	render_attack_husky_page,
	render_cycle_agnostic_page,
	render_free_cash_flow_page,
	render_index_timing_page,
	render_intraday_all_factor_page,
	render_micro_cap_timing_page,
	render_mysterious_spiral_page,
	render_sector_rotation_dual_page,
	render_small_cap_page,
	render_summary_from_metric_row,
	render_turnover_stability_page,
	risk_control_ui,
)
from src.frames.asset_management import render_asset_management
from src.frames.backtest_result import render_backtest_result
from src.frames.strategy_management import render_strategy_management
from src.frames.strategy_template import StrategyTemplateConfig, render_strategy_dashboard
from src.frames.ui_theme import inject_workspace_theme
from src.utils.datahub_client import to_chinese_ohlcv
from src.utils.etf_momentum_backtest import (
	BENCHMARK_NAME as ETF_BENCHMARK_NAME,
	DEFAULT_ASSETS as ETF_DEFAULT_ASSETS,
	EtfMomentumFrames,
	load_etf_momentum_results,
	run_etf_momentum_backtest,
)
from src.utils.load import load_strategy
from src.utils.logs import logger
from src.utils.processing import BACKTRADER_METRIC_COLUMNS, load_stock_ohlcv, run_backtrader
from src.utils.rotation_backtest import (
	ROTATION_SPECS,
	RotationFrames,
	RotationSpec,
	load_rotation_results,
	normalize_assets,
	run_rotation_backtest,
)
from src.strategy_catalog import APP_STRATEGY_LABELS as STRATEGY_LABELS
from src.strategy_evaluation import SCORE_VERSION
from src.utils.schemas import BacktraderParams, MarketDataParams, StrategyBase
from src.utils.turtle_backtest import (
	DEFAULT_ALLOW_SHORT,
	DEFAULT_ATR_PERIOD,
	DEFAULT_ENTRY_PERIOD,
	DEFAULT_EXIT_PERIOD,
	DEFAULT_INITIAL_CASH,
	DEFAULT_LOT_SIZE,
	DEFAULT_MAX_UNITS,
	DEFAULT_OUTPUT_DIR as TURTLE_OUTPUT_DIR,
	DEFAULT_RISK_PCT,
	DEFAULT_START_DATE,
	DEFAULT_SYMBOL,
	TurtleFrames,
	load_turtle_results,
	run_turtle_backtest,
)

st.set_page_config(
	page_title="backtrader",
	page_icon=":chart_with_upwards_trend:",
	layout="wide",
	initial_sidebar_state="collapsed",
)
logging.getLogger("streamlit.runtime.scriptrunner_utils").setLevel(logging.ERROR)

_cached_stock_df = st.cache_data(hash_funcs={MarketDataParams: MarketDataParams.model_dump})(load_stock_ohlcv)
_cached_backtrader = st.cache_data(hash_funcs={
	StrategyBase: lambda strategy: (strategy.model_dump(), SCORE_VERSION),
	BacktraderParams: BacktraderParams.model_dump,
})(run_backtrader)

def render_strategy_result_frames(frames: EtfMomentumFrames | RotationFrames) -> None:
	"""渲染 ETF 动量和轮动策略共用的结果区。"""
	if not frames.metrics.empty:
		strategy_row = frames.metrics.iloc[0]
		strategy_name = str(strategy_row.get("策略", ""))
		render_summary_from_metric_row(strategy_row, cumulative_return_from_frame(frames.cumulative, strategy_name))

	st.subheader("绩效指标")
	st.dataframe(frames.metrics, width="stretch")

	has_cumulative = not frames.cumulative.empty and "Date" in frames.cumulative.columns
	has_drawdown = not frames.drawdown.empty and "Date" in frames.drawdown.columns
	if has_cumulative or has_drawdown:
		left, right = st.columns(2)
		with left:
			if has_cumulative:
				st.echarts_chart(draw_multi_line(frames.cumulative, "累计净值"), height=420, alt="累计净值")
		with right:
			if has_drawdown:
				st.echarts_chart(draw_multi_line(frames.drawdown, "回撤"), height=420, alt="回撤")

	if not frames.weights.empty and "Date" in frames.weights.columns:
		st.echarts_chart(draw_weight_area(frames.weights), height=460, alt="每日持仓权重")

	tab_names = ["每日收益", "累计收益", "回撤明细", "每日权重"]
	optional_frames = []
	if getattr(frames, "selection_frequency", None) is not None:
		optional_frames.append(("入选频率", frames.selection_frequency))
	if getattr(frames, "rebalance_details", None) is not None:
		optional_frames.append(("调仓明细", frames.rebalance_details))
	# 启用风控的回测会额外输出风控统计与事件明细。
	risk_summary = getattr(frames, "risk_summary", None)
	if risk_summary is not None and not risk_summary.empty:
		optional_frames.append(("风控统计", risk_summary))
	risk_events = getattr(frames, "risk_events", None)
	if risk_events is not None and not risk_events.empty:
		optional_frames.append(("风控事件", risk_events))
	# 基础结果固定展示四个标签页，扩展结果按数据对象能力追加。
	tabs = st.tabs(tab_names + [name for name, _ in optional_frames])
	with tabs[0]:
		st.dataframe(frames.returns, width="stretch")
	with tabs[1]:
		st.dataframe(frames.cumulative, width="stretch")
	with tabs[2]:
		st.dataframe(frames.drawdown, width="stretch")
	with tabs[3]:
		st.dataframe(frames.weights, width="stretch")
	for tab, (_, frame) in zip(tabs[4:], optional_frames):
		with tab:
			st.dataframe(frame, width="stretch")


def _risk_status_note(risk_summary: pd.DataFrame | None) -> str:
	"""从风控摘要表中提取启用状态文案。"""
	if risk_summary is not None and not risk_summary.empty and {"指标", "数值"} <= set(risk_summary.columns):
		status_rows = risk_summary.loc[risk_summary["指标"].astype(str).str.contains("启用", na=False), "数值"]
		if not status_rows.empty:
			return str(status_rows.iloc[0])
	return "未启用"


def render_etf_momentum_page() -> None:
	"""渲染 ETF 动量策略的配置、回测触发和结果展示页面。"""
	strategy_name = "ETF动量"
	output_dir = Path("examples") / "etf_momentum"
	st.sidebar.markdown(f"#### {strategy_name} 配置")
	data_source_params = market_data_source_ui("ETF")
	start_date = st.sidebar.date_input("开始日期", datetime.date(2025, 1, 1))
	end_date = st.sidebar.date_input("结束日期", datetime.datetime.today())
	initial_cash = st.sidebar.number_input("起始资金", min_value=0.0, value=100000.0, step=10000.0)
	momentum_window = st.sidebar.number_input("动量窗口", min_value=1, value=20, step=1)
	rebalance_days = st.sidebar.number_input("再平衡日", min_value=1, value=5, step=1)
	benchmark_symbol = st.sidebar.text_input("基准代码", value="510300")
	benchmark_name = st.sidebar.text_input("基准名称", value=ETF_BENCHMARK_NAME)
	risk_config = risk_control_ui("ETF")

	current_assets = st.session_state.get("_etf_momentum_assets_normalized") or list(ETF_DEFAULT_ASSETS)

	frames = None
	if st.sidebar.button(f"重新运行 {strategy_name} 回测", type="primary", width="stretch"):
		try:
			with st.spinner(f"正在运行 {strategy_name} 回测..."):
				frames = run_etf_momentum_backtest(
					assets=current_assets,
					benchmark_symbol=benchmark_symbol.strip(),
					benchmark_name=benchmark_name.strip() or ETF_BENCHMARK_NAME,
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					initial_cash=float(initial_cash),
					momentum_window=int(momentum_window),
					rebalance_days=int(rebalance_days),
					output_dir=output_dir,
					data_source_params=data_source_params,
					risk_config=risk_config,
				)
			st.success(f"{strategy_name} 结果已更新: {output_dir}")
		except Exception as exc:
			logger.exception("%s backtest failed", strategy_name)
			st.error(f"{strategy_name} 回测失败: {exc}")
	frames = render_backtest_result(
		"etf_momentum_result",
		partial(load_etf_momentum_results, output_dir),
		result=frames,
	)

	if frames is None:
		st.subheader("ETF动量轮动")
		edited_df = st.data_editor(
			pd.DataFrame(current_assets),
			column_order=["symbol", "name"],
			num_rows="dynamic",
			width="stretch",
			key="etf_momentum_assets",
		)
		st.session_state["_etf_momentum_assets_normalized"] = normalize_assets(edited_df) or list(ETF_DEFAULT_ASSETS)
		st.info(f"未找到完整 {strategy_name} 结果，请点击左侧重新回测生成 {output_dir} 下的 CSV。")
		return

	bench_label = benchmark_name.strip() or ETF_BENCHMARK_NAME
	config = StrategyTemplateConfig(
		key="etf_momentum",
		title="ETF动量轮动",
		category="均衡",
		version="1.0.0",
		subtitle=(
			f"{len(current_assets)} 只跨资产 ETF 按 {int(momentum_window)} 日风险调整动量筛选正动量标的并归一配权，"
			f"每 {int(rebalance_days)} 个交易日调仓，无正动量时持有现金。"
		),
		description_md=(
			f"- **核心思想**：在跨资产 ETF 池中持续追踪相对强势资产，回避弱势资产的下行波动。\n"
			f"- **动量因子**：以过去 **{int(momentum_window)}** 个交易日收益率的均值与波动率之比（风险调整动量）打分。\n"
			f"- **配置规则**：仅保留动量得分为正的 ETF 并按得分比例归一化分配权重；全为非正时持有现金。\n"
			f"- **调仓节奏**：每 **{int(rebalance_days)}** 个交易日再平衡一次，默认基准 **{bench_label}**。\n"
			f"- **风控状态**：{_risk_status_note(frames.risk_summary)}（可在左侧栏调整参数或开启风控后重跑）。"
		),
		universe_items=current_assets,
		preferred_benchmarks=(bench_label,),
	)
	edited_df = render_strategy_dashboard(
		config,
		metrics=frames.metrics,
		cumulative=frames.cumulative,
		drawdown=frames.drawdown,
		weights=frames.weights,
		records=frames.positions,
		detail_tabs=[
			("每日收益", frames.returns),
			("累计收益", frames.cumulative),
			("回撤明细", frames.drawdown),
			("每日权重", frames.weights),
			("风控统计", frames.risk_summary),
			("风控事件", frames.risk_events),
		],
		universe_editor=lambda: st.data_editor(
			pd.DataFrame(current_assets),
			column_order=["symbol", "name"],
			num_rows="dynamic",
			width="stretch",
			key="etf_momentum_assets",
		),
		universe_editor_label="编辑标的池（增删或修改 ETF 后点击左侧重新运行回测）",
	)
	if edited_df is not None:
		st.session_state["_etf_momentum_assets_normalized"] = normalize_assets(edited_df) or list(ETF_DEFAULT_ASSETS)


def render_rotation_page(spec: RotationSpec) -> None:
	"""根据轮动策略规格渲染对应的配置和结果页面。"""
	st.sidebar.markdown(f"#### {spec.title} 配置")
	data_source_params = market_data_source_ui(spec.key)
	start_date = st.sidebar.date_input(
		f"{spec.key} 开始日期",
		datetime.date.fromisoformat(spec.default_start_date),
	)
	end_date = st.sidebar.date_input(f"{spec.key} 结束日期", datetime.datetime.today())
	initial_cash = st.sidebar.number_input(f"{spec.key} 起始资金", min_value=0.0, value=100000.0, step=10000.0)
	momentum_window = st.sidebar.number_input(
		f"{spec.key} 动量窗口",
		min_value=1,
		value=spec.default_momentum_window,
		step=1,
	)
	rebalance_days = st.sidebar.number_input(
		f"{spec.key} 再平衡日",
		min_value=1,
		value=spec.default_rebalance_days,
		step=1,
	)
	top_l = st.sidebar.number_input(f"{spec.key} top L", min_value=1, value=spec.default_top_l, step=1)
	benchmark_symbol = st.sidebar.text_input(f"{spec.key} 基准代码", value=spec.benchmark_symbol)
	benchmark_name = st.sidebar.text_input(f"{spec.key} 基准名称", value=spec.benchmark_name)
	risk_config = risk_control_ui(spec.key)

	assets_state_key = f"_{spec.key}_assets_normalized"
	current_assets = st.session_state.get(assets_state_key) or list(spec.assets)

	frames = None
	if st.sidebar.button(f"重新运行 {spec.title} 回测", type="primary", width="stretch"):
		try:
			with st.spinner(f"正在运行 {spec.title} 回测..."):
				frames = run_rotation_backtest(
					spec=spec,
					assets=current_assets,
					benchmark_symbol=benchmark_symbol.strip(),
					benchmark_name=benchmark_name.strip() or spec.benchmark_name,
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					initial_cash=float(initial_cash),
					momentum_window=int(momentum_window),
					rebalance_days=int(rebalance_days),
					top_l=int(top_l),
					data_source_params=data_source_params,
					risk_config=risk_config,
				)
			st.success(f"{spec.title} 结果已更新: {spec.output_dir}")
		except Exception as exc:
			logger.exception(f"{spec.key} backtest failed")
			st.error(f"{spec.title} 回测失败: {exc}")
	frames = render_backtest_result(f"{spec.key}_result", partial(load_rotation_results, spec), result=frames)

	if frames is None:
		st.subheader(spec.title)
		edited_df = st.data_editor(
			pd.DataFrame(current_assets),
			column_order=["symbol", "name"],
			num_rows="dynamic",
			width="stretch",
			key=f"{spec.key}_assets",
		)
		st.session_state[assets_state_key] = normalize_assets(edited_df) or list(spec.assets)
		st.info(f"未找到完整 {spec.title} 结果，请点击左侧重新回测生成 {spec.output_dir} 下的 CSV。")
		return

	bench_label = benchmark_name.strip() or spec.benchmark_name
	config = StrategyTemplateConfig(
		key=spec.key.lower(),
		title=spec.title,
		category="动量轮动",
		version="1.0.0",
		subtitle=(
			f"在 {len(current_assets)} 只候选标的池中按 {int(momentum_window)} 日风险调整动量精选前 {int(top_l)} 只正动量标的，"
			f"每 {int(rebalance_days)} 个交易日轮动调仓。"
		),
		description_md=(
			f"- **选样方式**：计算过去 **{int(momentum_window)}** 个交易日风险调整动量，保留正动量得分最高的前 **{int(top_l)}** 只标的。\n"
			f"- **权重分配**：按正风险调整动量比例归一配权；无正动量标的时持有现金。\n"
			f"- **调仓节奏**：每 **{int(rebalance_days)}** 个交易日评估调仓，基准对照 **{bench_label}**。\n"
			f"- **风控状态**：{_risk_status_note(frames.risk_summary)}。"
		),
		universe_items=current_assets,
		preferred_benchmarks=(bench_label,),
	)
	edited_df = render_strategy_dashboard(
		config,
		metrics=frames.metrics,
		cumulative=frames.cumulative,
		drawdown=frames.drawdown,
		weights=frames.weights,
		records=frames.positions,
		detail_tabs=[
			("每日收益", frames.returns),
			("累计收益", frames.cumulative),
			("回撤明细", frames.drawdown),
			("每日权重", frames.weights),
			("入选频率", frames.selection_frequency),
			("调仓明细", frames.rebalance_details),
			("风控统计", frames.risk_summary),
			("风控事件", frames.risk_events),
		],
		universe_editor=lambda: st.data_editor(
			pd.DataFrame(current_assets),
			column_order=["symbol", "name"],
			num_rows="dynamic",
			width="stretch",
			key=f"{spec.key}_assets",
		),
		universe_editor_label="编辑标的池（修改候选标的后点击左侧重新运行回测）",
	)
	if edited_df is not None:
		st.session_state[assets_state_key] = normalize_assets(edited_df) or list(spec.assets)


def _single_asset_records(equity: pd.DataFrame, symbol: str) -> pd.DataFrame:
	market_value = equity["position"] * equity["close"]
	return pd.DataFrame({
		"Date": equity["date"], "标的": symbol, "组合权重": market_value / equity["value"].replace(0, float("nan")),
		"组合持仓": equity["position"], "收盘价": equity["close"], "现金": equity["value"] - market_value,
	})


def render_turtle_frames(
	frames: TurtleFrames,
	*,
	symbol: str = DEFAULT_SYMBOL,
	entry_period: int = DEFAULT_ENTRY_PERIOD,
	exit_period: int = DEFAULT_EXIT_PERIOD,
	atr_period: int = DEFAULT_ATR_PERIOD,
	max_units: int = DEFAULT_MAX_UNITS,
	allow_short: bool = DEFAULT_ALLOW_SHORT,
) -> None:
	"""渲染海龟交易策略的指标、图表和明细表。"""
	equity = frames.equity.copy()
	equity["date"] = pd.to_datetime(equity["date"])
	date_strs = equity["date"].dt.strftime("%Y-%m-%d")

	first_val = float(equity["value"].iloc[0]) if not equity.empty and float(equity["value"].iloc[0]) != 0 else 1.0
	first_close = float(equity["close"].iloc[0]) if not equity.empty and float(equity["close"].iloc[0]) != 0 else 1.0
	cumulative = pd.DataFrame({
		"Date": date_strs,
		"海龟交易": equity["value"] / first_val,
		"标的买入持有": equity["close"] / first_close,
	})
	drawdown = pd.DataFrame({
		"Date": date_strs,
		"海龟交易": equity["drawdown"],
	})
	position = pd.DataFrame({"Date": date_strs, "Position": equity["position"]})

	config = StrategyTemplateConfig(
		key="turtle_trading",
		title="海龟交易",
		category="趋势跟踪",
		version="1.0.0",
		subtitle=(
			f"标的 {symbol}：采用 {entry_period} 日唐奇安通道突破入场、{exit_period} 日通道离场，"
			f"基于 {atr_period} 日 ATR 定仓（上限 {max_units} 个加仓单位）。"
		),
		description_md=(
			f"- **入场与离场**：突破过去 **{entry_period}** 日高低点入场，跌破 **{exit_period}** 日通道离场。\n"
			f"- **仓位与止损**：基于 **{atr_period}** 日 ATR 控制单笔风险，最多金字塔加仓 **{max_units}** 个单位，2N 止损。\n"
			f"- **方向模式**：{'允许双向交易（含做空）' if allow_short else '仅现金多头'}。"
		),
		universe_title="交易标的",
		universe_items=[{"symbol": symbol, "name": "海龟交易标的"}],
		strategy_col="海龟交易",
		preferred_benchmarks=("标的买入持有",),
	)
	render_strategy_dashboard(
		config,
		metrics=frames.metrics,
		cumulative=cumulative,
		drawdown=drawdown,
		records=_single_asset_records(equity, symbol),
		account=equity.rename(columns={"date": "Date", "value": "组合总市值"}),
		trades=frames.trades.rename(columns={"date": "Date", "action": "买卖", "price": "成交价", "size": "数量"}),
		extra_charts=[
			("仓位变化", "持仓状态", draw_multi_line(position, "持仓状态"), 340, "持仓状态"),
		],
		detail_tabs=[
			("权益曲线", frames.equity),
			("交易日志", frames.trades),
		],
		include_metrics_tab=False,
	)


def render_turtle_page() -> None:
	"""渲染海龟交易策略配置、回测触发和结果展示页面。"""
	st.sidebar.markdown("#### Turtle 交易配置")
	data_source_params = market_data_source_ui("Turtle")
	symbol = st.sidebar.text_input("股票代码", value=DEFAULT_SYMBOL)
	start_date = st.sidebar.date_input("开始日期", datetime.date.fromisoformat(DEFAULT_START_DATE))
	end_date = st.sidebar.date_input("结束日期", datetime.datetime.today())
	initial_cash = st.sidebar.number_input("起始资金", min_value=0.0, value=DEFAULT_INITIAL_CASH, step=10000.0)
	entry_period = st.sidebar.number_input("entry 周期", min_value=1, value=DEFAULT_ENTRY_PERIOD, step=1)
	exit_period = st.sidebar.number_input("退出周期", min_value=1, value=DEFAULT_EXIT_PERIOD, step=1)
	atr_period = st.sidebar.number_input("ATR 周期", min_value=1, value=DEFAULT_ATR_PERIOD, step=1)
	max_units = st.sidebar.number_input("max units", min_value=1, value=DEFAULT_MAX_UNITS, step=1)
	risk_pct = st.sidebar.number_input("risk pct", min_value=0.0, max_value=1.0, value=DEFAULT_RISK_PCT, step=0.001, format="%.3f")
	lot_size = st.sidebar.number_input("lot size", min_value=1, value=DEFAULT_LOT_SIZE, step=1)
	allow_short = st.sidebar.checkbox("allow short", value=DEFAULT_ALLOW_SHORT)

	frames = None
	if st.sidebar.button("重新运行 Turtle Trading 回测", type="primary", width="stretch"):
		try:
			with st.spinner("正在运行 Turtle Trading 回测..."):
				frames = run_turtle_backtest(
					symbol=symbol.strip(),
					start_date=start_date.isoformat(),
					end_date=end_date.isoformat(),
					entry_period=int(entry_period),
					exit_period=int(exit_period),
					atr_period=int(atr_period),
					max_units=int(max_units),
					risk_pct=float(risk_pct),
					lot_size=int(lot_size),
					initial_cash=float(initial_cash),
					allow_short=bool(allow_short),
					data_source_params=data_source_params,
				)
			st.success(f"Turtle Trading 结果已更新: {TURTLE_OUTPUT_DIR}")
		except Exception as exc:
			logger.exception("Turtle Trading backtest failed")
			st.error(f"Turtle Trading 回测失败: {exc}")
	frames = render_backtest_result("turtle_result", load_turtle_results, result=frames)

	if frames is None:
		st.subheader("海龟交易")
		st.info(f"未找到完整 Turtle Trading 结果，请点击左侧重新回测生成 {TURTLE_OUTPUT_DIR} 下的 CSV。")
		return
	render_turtle_frames(
		frames,
		symbol=symbol.strip() or DEFAULT_SYMBOL,
		entry_period=int(entry_period),
		exit_period=int(exit_period),
		atr_period=int(atr_period),
		max_units=int(max_units),
		allow_short=bool(allow_short),
	)


def render_single_symbol_strategy(name: str) -> None:
	"""渲染单标的 Backtrader 策略的数据选择、参数扫描和结果图表。"""
	market_data_params = market_data_selector_ui()
	bt_params = backtrader_selector_ui()
	if not market_data_params.symbol:
		return

	stock_df = _cached_stock_df(market_data_params)
	if stock_df.empty:
		st.error("Get stock data failed!")
		return

	st.subheader("K线")
	kline = draw_pro_kline(to_chinese_ohlcv(stock_df))
	st.echarts_chart(kline, height=500, alt="K线、均线与成交量")

	st.subheader("策略")
	submitted, params = params_selector_ui(strategy_dict[name])
	state_key = f"{name}_submitted_scan"
	inputs = (market_data_params.model_dump(exclude={"tushare_token"}), bt_params.model_dump(), params)
	if submitted:
		st.session_state[state_key] = inputs
	elif st.session_state.get(state_key) != inputs:
		return

	logger.info("market data: {}", market_data_params.model_dump(exclude={"tushare_token"}))
	logger.info(f"backtrader: {bt_params}")
	backtest_bars = to_backtrader_ohlcv(stock_df, require_unique_sessions=False)
	strategy = StrategyBase(name=name, params=params)
	ranked, equity = _cached_backtrader(backtest_bars, strategy, bt_params, period=market_data_params.period, with_history=True)
	if ranked.empty or equity.empty:
		st.info("没有可展示的回测结果")
		return
	chart_metrics = ["score", *BACKTRADER_METRIC_COLUMNS]
	bar = draw_result_bar(ranked[[*strategy.params, *chart_metrics]], n_scors=len(chart_metrics))
	symbol = market_data_params.symbol
	best = " · ".join(f"{param}={ranked[param].iloc[0]}" for param in params)
	config = StrategyTemplateConfig(
		key=f"scan_{name}", title=STRATEGY_LABELS.get(name, name), category="均线择时",
		frequency=market_data_params.period,
		subtitle=f"{symbol} · {market_data_params.period} · 最优参数 {best}",
		description_md=("收盘价高于均线时买入，低于均线时卖出。" if name == "Ma" else "快线上穿慢线时买入，下穿时卖出。")
			+ " 按评分、年化收益率降序排列，展示首组参数的回测结果。",
		universe_title="交易标的", universe_items=[{"symbol": symbol, "name": "回测标的"}], strategy_col="最优组合",
	)
	cumulative = pd.DataFrame({
		"Date": pd.to_datetime(equity["date"]).dt.strftime("%Y-%m-%d"),
		"最优组合": equity["value"] / bt_params.start_cash, "标的买入持有": equity["close"] / equity["close"].iloc[0],
	})
	render_strategy_dashboard(
		config, metrics=ranked, cumulative=cumulative, drawdown=pd.DataFrame(),
		records=_single_asset_records(equity, symbol), account=equity.rename(columns={"date": "Date", "value": "组合总市值"}),
		metrics_tab_label="参数排名", extra_charts=[("参数扫描", "评分与绩效", bar, 500, "各参数组合的回测评分与绩效")],
	)


CUSTOM_STRATEGY_RENDERERS = {
	"EtfMomentum": render_etf_momentum_page,
	"CycleAgnostic": render_cycle_agnostic_page,
	**{key: partial(render_rotation_page, spec) for key, spec in ROTATION_SPECS.items()},
	"TurtleTrading": render_turtle_page,
	"SmallCap": render_small_cap_page,
	"MysteriousSpiral": render_mysterious_spiral_page,
	"SectorRotationDual": render_sector_rotation_dual_page,
	"FreeCashFlow": render_free_cash_flow_page,
	"MicroCapTimingPlus": render_micro_cap_timing_page,
	"TurnoverStability": render_turnover_stability_page,
	"IntradayAllFactor": render_intraday_all_factor_page,
	"IndexTiming": render_index_timing_page,
	"AttackHusky": render_attack_husky_page,
}


APP_PAGE_LABELS = {
	"策略回测": ":material/candlestick_chart: 策略回测",
	"资产管理": ":material/account_balance_wallet: 资产管理",
	"策略管理": ":material/tune: 策略管理",
	"每日流程": ":material/schedule: 每日流程",
	"交易监控": ":material/monitor_heart: 交易监控",
}


def render_app_header() -> str:
	"""在页面顶部渲染应用标题与导航功能区，返回当前选中的页面名称。"""
	inject_workspace_theme()
	with st.container(
		border=False,
		horizontal=True,
		horizontal_alignment="distribute",
		vertical_alignment="center",
		key="app_header",
	):
		st.markdown(
			'**:material/monitoring: Stock Backtrader** <span class="stpl-brand-sub">· 量化研究与交易工作台</span>',
			unsafe_allow_html=True,
		)
		page = st.segmented_control(
			"页面导航",
			options=list(APP_PAGE_LABELS),
			default="策略回测",
			required=True,
			format_func=lambda item: APP_PAGE_LABELS[item],
			label_visibility="collapsed",
			key="app_page",
		)
	return page or "策略回测"


def main():
	"""根据顶部 header 导航选择分发页面。"""
	page = render_app_header()
	if page == "交易监控":
		from src.frames.trading_monitor import render_trading_monitor
		render_trading_monitor()
		return
	if page == "每日流程":
		from src.frames.daily_workflow import render_daily_workflow_page
		render_daily_workflow_page()
		return
	if page == "资产管理":
		render_asset_management()
		return
	if page == "策略管理":
		render_strategy_management({key: STRATEGY_LABELS.get(key, key) for key in strategy_dict})
		return
	name = st.sidebar.selectbox(
		"选择策略",
		list(strategy_dict.keys()),
		format_func=lambda key: STRATEGY_LABELS.get(key, key),
	)
	renderer = CUSTOM_STRATEGY_RENDERERS.get(name)
	if renderer is not None:
		renderer()
		return
	render_single_symbol_strategy(name)


strategy_dict = load_strategy(Path(__file__).resolve().parent / "src" / "config" / "strategy.yaml")

if __name__ == "__main__":
	main()
