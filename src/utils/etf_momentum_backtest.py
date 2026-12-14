from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from typing import Type

import backtrader as bt

from src.utils.backtest_common import (
	align_series,
	build_cumulative_frame,
	build_drawdown_frame,
	build_metrics,
	build_return_series,
	build_returns_frame,
	build_risk_frames,
	load_portfolio_snapshots,
	prepare_price_data,
	read_result_detail,
	restore_metric_scores,
	run_benchmark_backtest,
	run_equal_weight_backtest,
	run_strategy_backtest,
	save_results,
)
from src.risk import RiskConfig
from src.strategy import EtfMomentumStrategy
from src.utils.schemas import DataSourceParams


STRATEGY_NAME = "动量策略"
BENCHMARK_NAME = "沪深300ETF"
EQUAL_WEIGHT_NAME = "等权重组合"
DATA_CACHE_NAME = "ETF动量轮动策略"
DEFAULT_OUTPUT_DIR = Path("examples") / "etf_momentum"

DEFAULT_ASSETS = [
	{"symbol": "513100", "name": "纳指ETF"},
	{"symbol": "510300", "name": "沪深300ETF"},
	{"symbol": "518880", "name": "黄金ETF"},
	{"symbol": "515000", "name": "科技ETF华宝"},
]


@dataclass(frozen=True)
class EtfMomentumFrames:
	"""ETF 动量回测输出的各类结果表。"""

	metrics: pd.DataFrame
	returns: pd.DataFrame
	cumulative: pd.DataFrame
	drawdown: pd.DataFrame
	weights: pd.DataFrame
	risk_events: pd.DataFrame | None = None
	risk_summary: pd.DataFrame | None = None
	positions: pd.DataFrame | None = None


RESULT_FILES = {
	"metrics": "performance_metrics.csv",
	"returns": "daily_returns.csv",
	"cumulative": "cumulative_returns.csv",
	"drawdown": "drawdowns.csv",
	"weights": "daily_weights.csv",
}


def load_etf_momentum_results(output_dir: Path = DEFAULT_OUTPUT_DIR) -> EtfMomentumFrames | None:
	"""从输出目录读取已生成的 ETF 动量回测结果；文件不完整时返回空。"""
	if not all((output_dir / filename).exists() for filename in RESULT_FILES.values()):
		return None
	risk_events_path = output_dir / "risk_events.csv"
	risk_summary_path = output_dir / "risk_summary.csv"
	returns = pd.read_csv(output_dir / RESULT_FILES["returns"], encoding="utf-8-sig")
	metrics = pd.read_csv(output_dir / RESULT_FILES["metrics"], encoding="utf-8-sig")
	cumulative = pd.read_csv(output_dir / RESULT_FILES["cumulative"], encoding="utf-8-sig")
	drawdown = pd.read_csv(output_dir / RESULT_FILES["drawdown"], encoding="utf-8-sig")
	if metrics.empty and returns.empty and cumulative.empty:
		raise ValueError(f"ETF 动量结果归档为空: {output_dir}")
	return EtfMomentumFrames(
		metrics=restore_metric_scores(metrics, returns) if not returns.empty else metrics,
		returns=returns,
		cumulative=cumulative,
		drawdown=drawdown,
		weights=read_result_detail(output_dir / RESULT_FILES["weights"]),
		positions=load_portfolio_snapshots(output_dir),
		risk_events=read_result_detail(risk_events_path) if risk_events_path.exists() else None,
		risk_summary=read_result_detail(risk_summary_path) if risk_summary_path.exists() else None,
	)


def build_etf_momentum_weight_frame(rebalance_history: list[dict], names: list[str]) -> pd.DataFrame:
	"""根据调仓记录生成每日或每次调仓的 ETF 权重表。"""
	rows = []
	for snapshot in rebalance_history:
		weights = snapshot.get("target_weights", snapshot.get("weights"))
		if weights is None:
			continue
		row = {"Date": snapshot["date"]}
		for index, name in enumerate(names):
			row[name] = float(weights[index]) if index < len(weights) else 0.0
		row["权重合计"] = sum(row[name] for name in names)
		rows.append(row)
	return pd.DataFrame(rows, columns=["Date", *names, "权重合计"])


def run_etf_momentum_backtest(
	assets: list[dict[str, str]],
	benchmark_symbol: str,
	benchmark_name: str,
	start_date: str,
	end_date: str,
	initial_cash: float,
	momentum_window: int,
	rebalance_days: int,
	output_dir: Path = DEFAULT_OUTPUT_DIR,
	price_data: dict[str, pd.DataFrame] | None = None,
	data_source_params: DataSourceParams | None = None,
	strategy_class: Type[bt.Strategy] | None = None,
	strategy_params: dict | None = None,
	risk_config: RiskConfig | None = None,
) -> EtfMomentumFrames:
	"""执行 ETF 动量策略、基准和等权组合回测，并保存结果表。"""
	symbols = [asset["symbol"] for asset in assets]
	if not symbols:
		raise ValueError("ETF Momentum 至少需要一个可交易 ETF 标的")
	if benchmark_symbol not in symbols:
		raise ValueError("基准标的必须包含在 ETF 标的列表中")

	price_data = price_data or prepare_price_data(symbols, start_date, end_date, DATA_CACHE_NAME, data_source_params)
	if benchmark_symbol not in price_data:
		raise RuntimeError(f"缺少基准数据: {benchmark_symbol}")

	available_assets = [
		(asset["symbol"], asset["name"])
		for asset in assets
		if asset["symbol"] in price_data
	]
	if not available_assets:
		raise RuntimeError("ETF Momentum 回测缺少可用 ETF 数据")

	available_symbols = [symbol for symbol, _ in available_assets]
	available_names = [name for _, name in available_assets]
	strategy_result = run_strategy_backtest(
		price_data,
		available_symbols,
		available_names,
		strategy_class or EtfMomentumStrategy,
		STRATEGY_NAME,
		initial_cash,
		strategy_params or {
			"momentum_window": momentum_window,
			"rebalance_days": rebalance_days,
		},
		risk_config=risk_config,
	)
	benchmark_result = run_benchmark_backtest(
		price_data,
		benchmark_symbol,
		benchmark_name,
		initial_cash,
	)
	equal_result = run_equal_weight_backtest(
		price_data,
		available_symbols,
		available_names,
		initial_cash,
		EQUAL_WEIGHT_NAME,
	)

	strategy_returns = build_return_series(strategy_result)
	benchmark_returns = build_return_series(benchmark_result)
	equal_returns = build_return_series(equal_result)
	strategy_returns, benchmark_returns, equal_returns = align_series(
		strategy_returns,
		benchmark_returns,
		equal_returns,
	)

	# 风控事件与统计表独立于绩效指标，便于对比不同风控参数的触发情况。
	risk_events, risk_summary = build_risk_frames(strategy_result)

	frames = EtfMomentumFrames(
		metrics=build_metrics(
			strategy_returns,
			benchmark_returns,
			equal_returns,
			STRATEGY_NAME,
			benchmark_name,
			EQUAL_WEIGHT_NAME,
		),
		returns=build_returns_frame(
			strategy_returns,
			benchmark_returns,
			equal_returns,
			STRATEGY_NAME,
			benchmark_name,
			EQUAL_WEIGHT_NAME,
		),
		cumulative=build_cumulative_frame(
			strategy_returns,
			benchmark_returns,
			equal_returns,
			STRATEGY_NAME,
			benchmark_name,
			EQUAL_WEIGHT_NAME,
		),
		drawdown=build_drawdown_frame(
			strategy_returns,
			benchmark_returns,
			equal_returns,
			STRATEGY_NAME,
			benchmark_name,
			EQUAL_WEIGHT_NAME,
		),
		weights=build_etf_momentum_weight_frame(getattr(strategy_result, "rebalance_history", []), available_names),
		risk_events=risk_events,
		risk_summary=risk_summary,
		positions=strategy_result.analyzers.snapshots.get_analysis(),
	)
	save_results(
		output_dir,
		frames.metrics,
		frames.returns,
		frames.cumulative,
		frames.drawdown,
		frames.weights,
		risk_events_df=frames.risk_events,
		risk_summary_df=frames.risk_summary,
		positions_df=frames.positions,
	)
	return frames
