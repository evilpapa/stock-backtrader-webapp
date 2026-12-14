from __future__ import annotations

from pathlib import Path

import backtrader as bt
import numpy as np
import pandas as pd

from src.atomic_file import atomic_file_batch
from src.strategy import CustomAnalyzer
from src.strategy import EqualWeightStrategy
from src.strategy import JustBuyHoldStrategy
from src.strategy_evaluation import SCORE_COLUMNS, drawdown_from_returns, evaluate_returns, supplementary_return_metrics
from src.risk.report import build_risk_event_frame, build_risk_summary_frame, format_risk_summary
from src.utils.datahub_client import DataHubClient, to_upper_ohlcv
from src.utils.commission import ChinaStockCommission
from src.utils.schemas import DataSourceParams


def prepare_price_data(
	symbols: list[str],
	start_date: str,
	end_date: str,
	strategy_name: str,
	data_source_params: DataSourceParams | None = None,
) -> dict[str, pd.DataFrame]:
	"""拉取并清洗多标的行情数据，返回可用于 Backtrader回测引擎 的开高低收量数据。"""
	data_source_params = data_source_params or DataSourceParams()
	data_source = data_source_params.data_source.lower().strip()
	if data_source not in {"tushare", "qmt", "cache"}:
		raise ValueError(f"不支持的 ETF 数据源模式: {data_source_params.data_source}")
	client = DataHubClient(
		token=data_source_params.tushare_token or None,
		timeout=data_source_params.tushare_timeout,
		data_source=data_source,
		cache_path=data_source_params.cache_path if data_source == "cache" else None,
	)
	print(f"正在通过 DataHub/{data_source} 获取{strategy_name}历史数据...")
	prepared: dict[str, pd.DataFrame] = {}

	try:
		for symbol in symbols:
			try:
				history = client.history_ohlcv(
					symbol,
					start_date,
					end_date,
					period="1d",
					dividend_type=data_source_params.dividend_type,
				)
				df = to_upper_ohlcv(history)
				source = history.attrs.get("source")
				if source:
					version = history.attrs.get("data_version", "")
					print(
						f"  {symbol}: provider={source} records={len(history)}"
						f" version={version or 'n/a'}"
					)
			except Exception as exc:
				print(f"  SKIP {symbol}: 获取失败 - {exc}")
				continue

			required = ["Open", "High", "Low", "Close", "Volume"]
			if not all(column in df.columns for column in required):
				print(f"  SKIP {symbol}: 缺少必要列")
				continue

			# 仅保留必要行情列，并删除不完整或无效价格记录。回测引擎的
			# 百分比变化指标会以此前收盘价为除数，因此收盘价为 0 会在预计算阶段
			# 触发 ZeroDivisionError；其余 OHLC 非正值同样不构成有效 K 线。
			df = df[required].apply(pd.to_numeric, errors="coerce").dropna().sort_index()
			duplicate_count = int(df.index.duplicated(keep="last").sum())
			if duplicate_count:
				print(f"  WARN {symbol}: 已合并 {duplicate_count} 条重复日期记录")
				df = df.loc[~df.index.duplicated(keep="last")]
			valid_price = df[["Open", "High", "Low", "Close"]].gt(0).all(axis=1)
			invalid_count = int((~valid_price).sum())
			if invalid_count:
				print(f"  WARN {symbol}: 已剔除 {invalid_count} 条 OHLC 非正值记录")
				df = df.loc[valid_price]
			if df.empty:
				print(f"  SKIP {symbol}: 清洗后无可用数据")
				continue
			df.attrs.update(history.attrs)
			prepared[symbol] = df
	finally:
		client.close()

	return prepared


def build_cerebro(initial_cash: float) -> bt.Cerebro:
	"""创建带统一初始资金、佣金模型和分析器的回测引擎。"""
	# 统一初始化回测引擎，保证策略、基准和等权组合使用相同资金与手续费。
	cerebro = bt.Cerebro()
	# 设置初始资金
	cerebro.broker.setcash(initial_cash)
	# 直接实例化，自动启用万 0.854、最低 5 元的默认配置，加载到经纪商对象中。
	comminfo = ChinaStockCommission()
	cerebro.broker.addcommissioninfo(comminfo)
	# 添加自定义分析器，用于提取每日收益率和交易日期
	cerebro.addanalyzer(CustomAnalyzer, _name="custom")
	return cerebro


def add_named_price_data(
	cerebro: bt.Cerebro,
	price_data: dict[str, pd.DataFrame],
	symbols: list[str],
	names: list[str],
) -> int:
	"""按标的名称把可用行情数据注册到回测引擎。"""
	# 将可用行情按名称注册到回测引擎，返回实际添加的数据源数量。
	data_count = 0
	for symbol, name in zip(symbols, names):
		data = price_data.get(symbol)
		if data is None:
			continue
		cerebro.adddata(bt.feeds.PandasData(dataname=data), name=name)
		data_count += 1
		print(f"  OK 已添加数据: {name}")
	return data_count


class PortfolioSnapshots(bt.Analyzer):
	"""记录多标的模拟账户的收盘持仓和当日成交。"""

	params = (("symbols", None),)

	def __init__(self):
		self.rows = []
		self.fills = {}

	def notify_order(self, order):
		if order.status == order.Completed:
			self.fills.setdefault(order.data, []).append(f"{order.executed.size:+,} @ {order.executed.price:.4f}")

	def next(self):
		broker = self.strategy.broker
		value = broker.getvalue()
		day = self.datas[0].datetime.date().isoformat()
		for data in self.datas:
			quantity = broker.getposition(data).size
			if not quantity and data not in self.fills:
				continue
			price = data.close[0] if len(data) else None
			weight = quantity * price / value if value and price is not None else None
			self.rows.append((day, data._name, self.p.symbols[data._name], weight, quantity, price,
			                  " / ".join(self.fills.get(data, [])) or "—", value))
		cash = broker.getcash()
		self.rows.append((day, "现金", "", cash / value if value else None, cash, 1., "—", value))
		self.fills.clear()

	def get_analysis(self):
		return pd.DataFrame(self.rows, columns=["Date", "标的", "代码", "组合权重", "组合持仓", "收盘价", "买卖", "组合总市值"])


def load_portfolio_snapshots(output_dir: Path) -> pd.DataFrame | None:
	path = output_dir / "daily_positions.csv"
	if path.exists():
		return pd.read_csv(path, encoding="utf-8-sig", dtype={"代码": str}, keep_default_na=False, na_values=[""])
	return None


def run_strategy_backtest(
	price_data: dict[str, pd.DataFrame],
	symbols: list[str],
	names: list[str],
	strategy_cls,
	strategy_display_name: str,
	initial_cash: float,
	strategy_kwargs: dict | None = None,
	risk_config=None,
):
	"""运行普通多标的策略回测并返回策略实例。"""
	print(f"\n==> 运行{strategy_display_name}回测...")
	cerebro = build_cerebro(initial_cash)
	data_count = add_named_price_data(cerebro, price_data, symbols, names)
	cerebro.addanalyzer(PortfolioSnapshots, _name="snapshots", symbols=dict(zip(names, symbols)))

	if data_count == 0:
		raise RuntimeError(f"{strategy_display_name}回测缺少可用数据")

	kwargs = dict(strategy_kwargs or {})
	if risk_config is not None:
		# 风控参数通过策略参数注入，未启用时保持原有回测路径不变。
		kwargs["risk_config"] = risk_config
	cerebro.addstrategy(strategy_cls, **kwargs)
	print(f"  初始资金: {cerebro.broker.getvalue():.2f}")
	result = cerebro.run()[0]
	print(f"  期末资金: {cerebro.broker.getvalue():.2f}")
	print(f"  {format_risk_summary(result)}")
	return result


def run_rotation_strategy_backtest(
	price_data: dict[str, pd.DataFrame],
	symbols: list[str],
	names: list[str],
	benchmark_name: str,
	strategy_cls,
	strategy_display_name: str,
	initial_cash: float,
	momentum_window: int,
	rebalance_days: int,
	top_l: int,
	risk_config=None,
):
	"""运行带基准索引参数的轮动策略回测。"""
	print(f"\n==> 运行{strategy_display_name}回测...")
	cerebro = build_cerebro(initial_cash)
	add_named_price_data(cerebro, price_data, symbols, names)
	cerebro.addanalyzer(PortfolioSnapshots, _name="snapshots", symbols=dict(zip(names, symbols)))

	# 策略内部需要知道基准数据在数据列表中的位置，用于相对动量等计算。
	benchmark_index = next(
		(index for index, data in enumerate(cerebro.datas) if data._name == benchmark_name),
		None,
	)
	cerebro.addstrategy(
		strategy_cls,
		momentum_window=momentum_window,
		rebalance_days=rebalance_days,
		top_l=top_l,
		benchmark_index=benchmark_index,
		risk_config=risk_config,
	)
	print(f"  初始资金: {cerebro.broker.getvalue():.2f}")
	result = cerebro.run()[0]
	print(f"  期末资金: {cerebro.broker.getvalue():.2f}")
	print(f"  {format_risk_summary(result)}")
	return result


def run_benchmark_backtest(
	price_data: dict[str, pd.DataFrame],
	benchmark_symbol: str,
	benchmark_name: str,
	initial_cash: float,
):
	"""运行单一基准标的的买入持有回测。"""
	print(f"\n==> 运行基准策略回测: {benchmark_name}")
	cerebro = build_cerebro(initial_cash)
	data = price_data[benchmark_symbol]
	cerebro.adddata(bt.feeds.PandasData(dataname=data), name=benchmark_name)
	# 基准使用买入并持有，便于和轮动策略的主动择时效果对比。
	cerebro.addstrategy(JustBuyHoldStrategy)
	print(f"  初始资金: {cerebro.broker.getvalue():.2f}")
	result = cerebro.run()[0]
	print(f"  期末资金: {cerebro.broker.getvalue():.2f}")
	return result


def run_equal_weight_backtest(
	price_data: dict[str, pd.DataFrame],
	symbols: list[str],
	names: list[str],
	initial_cash: float,
	equal_weight_name: str,
	exclude_names: set[str] | None = None,
):
	"""运行等权组合回测，可排除基准或不参与配置的标的。"""
	print(f"\n==> 运行{equal_weight_name}回测")
	cerebro = build_cerebro(initial_cash)
	# 可排除基准或不参与等权配置的标的，只保留组合资产池。
	exclude_names = exclude_names or set()
	filtered = [
		(symbol, name)
		for symbol, name in zip(symbols, names)
		if name not in exclude_names
	]
	filtered_symbols = [symbol for symbol, _ in filtered]
	filtered_names = [name for _, name in filtered]
	data_count = add_named_price_data(cerebro, price_data, filtered_symbols, filtered_names)

	if data_count == 0:
		raise RuntimeError(f"{equal_weight_name}回测缺少可用数据")

	cerebro.addstrategy(EqualWeightStrategy)
	print(f"  初始资金: {cerebro.broker.getvalue():.2f}")
	result = cerebro.run()[0]
	print(f"  期末资金: {cerebro.broker.getvalue():.2f}")
	return result


def build_return_series(result) -> pd.Series:
	"""从策略分析器结果中提取清洗后的日收益率序列。"""
	# 从自定义分析器中提取日收益率，并清理无穷值和缺失值。
	dates = pd.to_datetime(result.analyzers.custom.dates)
	returns = pd.Series(result.analyzers.custom.returns, index=dates, dtype=float)
	return returns.replace([np.inf, -np.inf], np.nan).dropna()


def align_series(*series: pd.Series) -> list[pd.Series]:
	"""将多个收益序列按共同交易日对齐。"""
	# 多个策略收益序列按共同交易日对齐，确保后续绩效指标可横向比较。
	# 防御性地合并重复日期：外部策略或分析器也可能提供日内多条记录，
	# 最后一条代表该交易日的日终收益。
	normalized = [current.groupby(level=0).last() for current in series]
	common_index = normalized[0].index
	for current in normalized[1:]:
		common_index = common_index.intersection(current.index)
	return [current.reindex(common_index).dropna() for current in normalized]


def build_metrics(
	strategy_returns: pd.Series,
	benchmark_returns: pd.Series,
	equal_returns: pd.Series,
	strategy_name: str,
	benchmark_name: str,
	equal_weight_name: str,
) -> pd.DataFrame:
	"""构建策略、基准和等权组合的绩效指标表。"""
	# 汇总三组收益序列的核心绩效指标，输出为便于保存和打印的表格。
	rows = []
	for name, returns in [
		(strategy_name, strategy_returns),
		(benchmark_name, benchmark_returns),
		(equal_weight_name, equal_returns),
	]:
		rows.append(
			{"策略": name}
			| build_return_metrics(returns)
			| supplementary_return_metrics(returns)
			| {
				"正收益天数": int((returns > 0).sum()),
				"总交易天数": int(len(returns)),
			}
		)

	return pd.DataFrame(rows)


def build_return_metrics(returns: pd.Series) -> dict:
	"""将统一日频评价转换为示例和页面使用的字段。"""
	evaluation = evaluate_returns(returns)
	metrics = evaluation.metrics
	return {
		"累计收益率": metrics["total_return"],
		"年化收益率": metrics["annual_return"],
		"年化波动率": metrics["annual_volatility"],
		"夏普比率": metrics["sharpe"],
		"最大回撤": metrics["max_drawdown"],
		"卡尔马比率": metrics["calmar"],
	} | evaluation.scoring


def restore_metric_scores(metrics: pd.DataFrame, returns: pd.DataFrame) -> pd.DataFrame:
	"""读取旧结果时用原有日收益补算评分与对应指标。"""
	if metrics.empty or set(SCORE_COLUMNS).issubset(metrics.columns):
		return metrics
	rows = []
	for row in metrics.to_dict("records"):
		name = row.get("策略")
		if name in returns:
			row.update(build_return_metrics(returns[name]))
		else:
			row.update(evaluate_returns([]).scoring)
		rows.append(row)
	return pd.DataFrame(rows)


def read_result_detail(path: Path) -> pd.DataFrame:
	"""读取权重或交易明细，兼容没有记录时生成的空 CSV。"""
	try:
		return pd.read_csv(path, encoding="utf-8-sig")
	except pd.errors.EmptyDataError:
		return pd.DataFrame()


def build_weight_frame(strategy_result) -> pd.DataFrame:
	"""把策略调仓历史转换为每日权重宽表。"""
	# 将每次调仓后的目标权重展开为宽表，便于查看每日组合配置。
	rows = []
	for snapshot in strategy_result.rebalance_history:
		row = {"Date": snapshot["date"]}
		row.update(snapshot["target_weights_by_name"])
		row["权重合计"] = sum(snapshot["target_weights_by_name"].values())
		rows.append(row)
	return pd.DataFrame(rows)


def build_trade_log_weight_frame(trade_log: list[dict], names: list[str]) -> pd.DataFrame:
	"""把交易日志中的权重记录转换为轮动结果一致的宽表。"""
	# 兼容只记录日期和权重的策略日志，生成和轮动结果一致的权重宽表。
	rows = []
	for snapshot in trade_log:
		weights = snapshot.get("weights")
		if weights is None:
			continue
		row = {"Date": snapshot["date"]}
		for index, name in enumerate(names):
			row[name] = float(weights[index]) if index < len(weights) else 0.0
		row["权重合计"] = sum(row[name] for name in names)
		rows.append(row)
	return pd.DataFrame(rows)


def build_rebalance_detail_frame(strategy_result, asset_label: str) -> pd.DataFrame:
	"""构建每次调仓的入选状态、目标权重和动量得分明细。"""
	# 输出每次调仓时各标的是否入选、目标权重以及动量得分。
	rows = []
	for snapshot in strategy_result.rebalance_history:
		selected_set = set(snapshot["selected_names"])
		all_names = set(snapshot["target_weights_by_name"])
		for name in sorted(all_names):
			rows.append(
				{
					"Date": snapshot["date"],
					asset_label: name,
					"Selected": name in selected_set,
					"Weight": snapshot["target_weights_by_name"].get(name, 0.0),
					"Momentum": snapshot["momentum_by_name"].get(name, np.nan),
					"AdjMomentum": snapshot["adj_momentum_by_name"].get(name, np.nan),
				}
			)
	return pd.DataFrame(rows)


def build_selection_frequency_frame(strategy_result, asset_label: str) -> pd.DataFrame:
	"""统计各标的在回测期内被选中的次数。"""
	# 统计每个标的在调仓历史中被选中的次数，用于观察轮动偏好。
	counts: dict[str, int] = {}
	for snapshot in strategy_result.rebalance_history:
		for name in snapshot["selected_names"]:
			counts[name] = counts.get(name, 0) + 1
	rows = [{asset_label: name, "SelectedCount": count} for name, count in counts.items()]
	frame = pd.DataFrame(rows)
	if frame.empty:
		return frame
	return frame.sort_values(["SelectedCount", asset_label], ascending=[False, True]).reset_index(drop=True)


def build_returns_frame(
	strategy_returns: pd.Series,
	benchmark_returns: pd.Series,
	equal_returns: pd.Series,
	strategy_name: str,
	benchmark_name: str,
	equal_weight_name: str,
) -> pd.DataFrame:
	"""构建每日收益率明细表。"""
	# 合并每日收益率，作为后续分析和 CSV 导出的基础明细表。
	return pd.DataFrame(
		{
			"Date": strategy_returns.index,
			strategy_name: strategy_returns.values,
			benchmark_name: benchmark_returns.values,
			equal_weight_name: equal_returns.values,
		}
	)


def build_cumulative_frame(
	strategy_returns: pd.Series,
	benchmark_returns: pd.Series,
	equal_returns: pd.Series,
	strategy_name: str,
	benchmark_name: str,
	equal_weight_name: str,
) -> pd.DataFrame:
	"""构建累计净值曲线数据表。"""
	# 将每日收益率累乘为累计净值曲线。
	return pd.DataFrame(
		{
			"Date": strategy_returns.index,
			strategy_name: (1 + strategy_returns).cumprod().values,
			benchmark_name: (1 + benchmark_returns).cumprod().values,
			equal_weight_name: (1 + equal_returns).cumprod().values,
		}
	)


def build_drawdown_frame(
	strategy_returns: pd.Series,
	benchmark_returns: pd.Series,
	equal_returns: pd.Series,
	strategy_name: str,
	benchmark_name: str,
	equal_weight_name: str,
) -> pd.DataFrame:
	"""构建各策略的回撤曲线数据表。"""
	# 计算各策略回撤序列，用于绘制净值下方的风险区间。
	return pd.DataFrame(
		{
			"Date": strategy_returns.index,
			strategy_name: drawdown_from_returns(strategy_returns).values,
			benchmark_name: drawdown_from_returns(benchmark_returns).values,
			equal_weight_name: drawdown_from_returns(equal_returns).values,
		}
	)


def save_results(
	output_dir: Path,
	metrics_df: pd.DataFrame,
	returns_df: pd.DataFrame,
	cumulative_df: pd.DataFrame,
	drawdown_df: pd.DataFrame,
	weights_df: pd.DataFrame,
	selection_frequency_df: pd.DataFrame | None = None,
	rebalance_detail_df: pd.DataFrame | None = None,
	risk_events_df: pd.DataFrame | None = None,
	risk_summary_df: pd.DataFrame | None = None,
	positions_df: pd.DataFrame | None = None,
) -> None:
	"""保存回测结果、收益、回撤、权重、调仓明细和风控结果文件。"""
	# 所有文件在同一暂存目录写完后再按次序原子替换，绩效表最后发布。
	with atomic_file_batch(Path(output_dir)) as batch:
		if positions_df is not None:
			positions_df.to_csv(batch.path("daily_positions.csv"), index=False, encoding="utf-8-sig")
		if selection_frequency_df is not None:
			selection_frequency_df.to_csv(batch.path("selection_frequency.csv"), index=False, encoding="utf-8-sig")
		if rebalance_detail_df is not None:
			rebalance_detail_df.to_csv(batch.path("rebalance_details.csv"), index=False, encoding="utf-8-sig")
		if risk_events_df is not None:
			risk_events_df.to_csv(batch.path("risk_events.csv"), index=False, encoding="utf-8-sig")
		if risk_summary_df is not None:
			risk_summary_df.to_csv(batch.path("risk_summary.csv"), index=False, encoding="utf-8-sig")
		weights_df.to_csv(batch.path("daily_weights.csv"), index=False, encoding="utf-8-sig")
		drawdown_df.to_csv(batch.path("drawdowns.csv"), index=False, encoding="utf-8-sig")
		returns_df.to_csv(batch.path("daily_returns.csv"), index=False, encoding="utf-8-sig")
		cumulative_df.to_csv(batch.path("cumulative_returns.csv"), index=False, encoding="utf-8-sig")
		metrics_df.to_csv(batch.path("performance_metrics.csv"), index=False, encoding="utf-8-sig")


def build_risk_frames(strategy_result) -> tuple[pd.DataFrame, pd.DataFrame]:
	"""从策略实例构建风控事件表和风控统计表。"""
	events = getattr(strategy_result, "risk_events", None) or []
	return build_risk_event_frame(events), build_risk_summary_frame(strategy_result)
