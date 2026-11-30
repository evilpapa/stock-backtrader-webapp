from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from src.atomic_file import atomic_file_batch
from src.constants import INITIAL_CASH, default_backtest_end
from src.strategy import TurtleTradingStrategy
from src.strategy_evaluation import SCORE_COLUMNS, drawdown_from_nav
from src.utils.backtest_common import build_return_metrics, prepare_price_data, read_result_detail, run_strategy_backtest
from src.utils.schemas import DataSourceParams


STRATEGY_NAME = "海龟交易策略"
DEFAULT_OUTPUT_DIR = Path("examples") / "turtle_trading" / "backtest_results"
DEFAULT_SYMBOL = "600519"
DEFAULT_START_DATE = "2021-01-01"
DEFAULT_ENTRY_PERIOD = 20
DEFAULT_EXIT_PERIOD = 10
DEFAULT_ATR_PERIOD = 20
DEFAULT_MAX_UNITS = 4
DEFAULT_RISK_PCT = 0.01
DEFAULT_LOT_SIZE = 1
DEFAULT_INITIAL_CASH = INITIAL_CASH
DEFAULT_ALLOW_SHORT = True


@dataclass(frozen=True)
class TurtleBacktestConfig:
	"""海龟交易回测参数与示例默认值。"""

	symbol: str = DEFAULT_SYMBOL
	start_date: str = DEFAULT_START_DATE
	end_date: str = field(default_factory=default_backtest_end)
	entry_period: int = DEFAULT_ENTRY_PERIOD
	exit_period: int = DEFAULT_EXIT_PERIOD
	atr_period: int = DEFAULT_ATR_PERIOD
	max_units: int = DEFAULT_MAX_UNITS
	risk_pct: float = DEFAULT_RISK_PCT
	lot_size: int = DEFAULT_LOT_SIZE
	initial_cash: float = DEFAULT_INITIAL_CASH
	allow_short: bool = DEFAULT_ALLOW_SHORT
	output_dir: Path = Path(__file__).absolute().parents[2] / "examples" / "turtle_trading"


@dataclass(frozen=True)
class TurtleFrames:
	"""海龟策略回测生成的权益、交易和绩效结果表。"""

	equity: pd.DataFrame
	trades: pd.DataFrame
	metrics: pd.DataFrame


def run_turtle_strategy(df: pd.DataFrame, config: TurtleBacktestConfig) -> TurtleTradingStrategy:
	"""使用给定行情和配置运行海龟策略回测。"""
	return run_strategy_backtest(
		{config.symbol: df},
		[config.symbol],
		[config.symbol],
		TurtleTradingStrategy,
		STRATEGY_NAME,
		config.initial_cash,
		{
			"entry_period": config.entry_period,
			"exit_period": config.exit_period,
			"atr_period": config.atr_period,
			"max_units": config.max_units,
			"risk_pct": config.risk_pct,
			"lot_size": config.lot_size,
			"allow_short": config.allow_short,
		},
	)


def build_trade_frame(strategy: TurtleTradingStrategy) -> pd.DataFrame:
	"""将策略成交日志转换为 DataFrame。"""
	return pd.DataFrame(strategy.trade_log, columns=["date", "action", "price", "size", "units", "position"])


def build_equity_frame(strategy: TurtleTradingStrategy) -> pd.DataFrame:
	"""根据策略净值历史构建权益、收益率和回撤数据表。"""
	frame = pd.DataFrame(strategy.value_history, columns=["date", "value", "close", "position"])
	frame["date"] = pd.to_datetime(frame["date"])
	frame["returns"] = frame["value"].pct_change().fillna(0.0)
	frame["cummax"] = frame["value"].cummax()
	frame["drawdown"] = drawdown_from_nav(frame["value"])
	return frame


def build_turtle_metrics(equity: pd.DataFrame) -> pd.DataFrame:
	"""生成海龟策略的绩效指标和统一评分。"""
	returns = equity.get("returns", pd.Series(dtype=float))
	row = {"策略": STRATEGY_NAME} | build_return_metrics(returns)
	row["卡玛比率"] = row.pop("卡尔马比率")
	return pd.DataFrame([row])


def save_outputs(
	equity_df: pd.DataFrame,
	trades_df: pd.DataFrame,
	config: TurtleBacktestConfig,
	metrics_df: pd.DataFrame | None = None,
) -> None:
	"""保存海龟策略的权益、成交、图表与可选绩效输出，全部暂存后按次序原子替换。"""
	import matplotlib.pyplot as plt

	from src.charts.matplotlib_config import configure_matplotlib_chinese_font

	with atomic_file_batch(config.output_dir) as batch:
		trades_df.to_csv(batch.path("trade_log.csv"), index=False, encoding="utf-8-sig")

		with plt.rc_context():
			configure_matplotlib_chinese_font()
			fig, ax = plt.subplots(figsize=(12, 6))
			ax.plot(equity_df["date"], equity_df["close"], label="Close", color="#1f77b4")
			if not trades_df.empty:
				buys = trades_df[trades_df["action"] == "BUY"]
				sells = trades_df[trades_df["action"] == "SELL"]
				ax.scatter(pd.to_datetime(buys["date"]), buys["price"], marker="^", color="green", label="Buy")
				ax.scatter(pd.to_datetime(sells["date"]), sells["price"], marker="v", color="red", label="Sell")
			ax.set_title(f"{config.symbol} Price With Signals")
			ax.legend()
			ax.grid(True, alpha=0.3)
			fig.tight_layout()
			fig.savefig(batch.path("price_with_signals.png"), dpi=200, bbox_inches="tight")
			plt.close(fig)

			fig, ax = plt.subplots(figsize=(12, 6))
			ax.plot(equity_df["date"], equity_df["value"], color="#ff7f0e")
			ax.set_title("Equity Curve")
			ax.grid(True, alpha=0.3)
			fig.tight_layout()
			fig.savefig(batch.path("equity_curve.png"), dpi=200, bbox_inches="tight")
			plt.close(fig)

			fig, ax = plt.subplots(figsize=(12, 4))
			ax.step(equity_df["date"], equity_df["position"], where="post", color="#9467bd")
			ax.set_title("Position State")
			ax.grid(True, alpha=0.3)
			fig.tight_layout()
			fig.savefig(batch.path("position_state.png"), dpi=200, bbox_inches="tight")
			plt.close(fig)

		equity_df.to_csv(batch.path("equity_curve.csv"), index=False, encoding="utf-8-sig")
		if metrics_df is not None:
			metrics_df.to_csv(batch.path("performance_metrics.csv"), index=False, encoding="utf-8-sig")


def load_turtle_results(output_dir: Path = DEFAULT_OUTPUT_DIR) -> TurtleFrames | None:
	"""从输出目录加载海龟策略结果；缺少核心结果文件时返回空。"""
	equity_path = output_dir / "equity_curve.csv"
	trades_path = output_dir / "trade_log.csv"
	metrics_path = output_dir / "performance_metrics.csv"
	if not equity_path.exists() or not trades_path.exists():
		return None
	equity = read_result_detail(equity_path)
	if equity.empty:
		raise ValueError(f"海龟交易权益归档为空: {equity_path}")
	metrics = read_result_detail(metrics_path) if metrics_path.exists() else pd.DataFrame()
	if metrics.empty or not set(SCORE_COLUMNS).issubset(metrics.columns):
		metrics = build_turtle_metrics(equity)
	return TurtleFrames(
		equity=equity,
		trades=read_result_detail(trades_path),
		metrics=metrics,
	)


def run_turtle_backtest(
	symbol: str,
	start_date: str,
	end_date: str,
	entry_period: int,
	exit_period: int,
	atr_period: int,
	max_units: int,
	risk_pct: float,
	lot_size: int,
	initial_cash: float,
	allow_short: bool,
	output_dir: Path = DEFAULT_OUTPUT_DIR,
	price_data: dict[str, pd.DataFrame] | None = None,
	data_source_params: DataSourceParams | None = None,
) -> TurtleFrames:
	"""运行海龟交易策略回测，生成权益曲线、交易记录和绩效表。"""
	config = TurtleBacktestConfig(
		symbol=symbol,
		start_date=start_date,
		end_date=end_date,
		entry_period=entry_period,
		exit_period=exit_period,
		atr_period=atr_period,
		max_units=max_units,
		risk_pct=risk_pct,
		lot_size=max(lot_size, 1),
		initial_cash=initial_cash,
		allow_short=allow_short,
		output_dir=output_dir,
	)
	return run_configured_turtle_backtest(config, price_data=price_data, data_source_params=data_source_params)


def run_configured_turtle_backtest(
	config: TurtleBacktestConfig,
	*,
	price_data: dict[str, pd.DataFrame] | None = None,
	data_source_params: DataSourceParams | None = None,
) -> TurtleFrames:
	"""在页面和 CLI 之间共享取数、回测与产物导出。"""
	price_data = price_data or prepare_price_data(
		[config.symbol], config.start_date, config.end_date, STRATEGY_NAME, data_source_params,
	)
	df = price_data.get(config.symbol, pd.DataFrame())
	if df.empty:
		raise ValueError("未获取到可用数据")

	strategy = run_turtle_strategy(df, config)
	equity = build_equity_frame(strategy)
	trades = build_trade_frame(strategy)
	metrics = build_turtle_metrics(equity)
	save_outputs(equity, trades, config, metrics_df=metrics)
	return TurtleFrames(equity=equity, trades=trades, metrics=metrics)
