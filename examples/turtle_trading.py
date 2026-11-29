"""
海龟交易策略回测脚本
使用:
	uv run python examples/turtle_trading.py
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from src.utils.turtle_backtest import (
	TurtleBacktestConfig,
	run_configured_turtle_backtest,
	run_turtle_strategy as run_backtest,
)


def parse_args(argv: list[str] | None = None) -> TurtleBacktestConfig:
	"""解析海龟交易示例的命令行参数。"""
	defaults = TurtleBacktestConfig()
	parser = argparse.ArgumentParser(description="运行海龟交易策略回测")
	parser.add_argument("--symbol", default=defaults.symbol, help="股票代码，例如 600519")
	parser.add_argument("--start-date", default=defaults.start_date, help="回测开始日期 YYYY-MM-DD")
	parser.add_argument("--end-date", default=defaults.end_date, help="回测结束日期 YYYY-MM-DD")
	parser.add_argument("--entry-period", type=int, default=defaults.entry_period, help="入场通道周期")
	parser.add_argument("--exit-period", type=int, default=defaults.exit_period, help="离场通道周期")
	parser.add_argument("--atr-period", type=int, default=defaults.atr_period, help="ATR 周期")
	parser.add_argument("--max-units", type=int, default=defaults.max_units, help="最大加仓单位数")
	parser.add_argument("--risk-pct", type=float, default=defaults.risk_pct, help="单单位风险比例")
	parser.add_argument("--lot-size", type=int, default=defaults.lot_size, help="交易单位取整手数。默认 1，便于小资金示例触发交易；A 股整手可设为 100。")
	parser.add_argument("--initial-cash", type=float, default=defaults.initial_cash, help="初始资金")
	parser.add_argument("--output-dir", type=Path, default=defaults.output_dir, help="结果输出目录")
	short_group = parser.add_mutually_exclusive_group()
	short_group.add_argument("--allow-short", dest="allow_short", action="store_true", default=defaults.allow_short)
	short_group.add_argument("--no-allow-short", dest="allow_short", action="store_false")
	args = parser.parse_args(argv)
	return TurtleBacktestConfig(
		symbol=args.symbol,
		start_date=args.start_date,
		end_date=args.end_date,
		entry_period=args.entry_period,
		exit_period=args.exit_period,
		atr_period=args.atr_period,
		max_units=args.max_units,
		risk_pct=args.risk_pct,
		lot_size=max(args.lot_size, 1),
		initial_cash=args.initial_cash,
		allow_short=args.allow_short,
		output_dir=args.output_dir,
	)


def print_stats(metrics: pd.DataFrame, trades_df: pd.DataFrame) -> None:
	"""打印海龟策略回测的核心绩效指标。"""
	wins = 0
	completed_trades = 0
	for idx in range(len(trades_df) - 1):
		current = trades_df.iloc[idx]
		next_trade = trades_df.iloc[idx + 1]
		if current["action"] == "BUY" and next_trade["action"] == "SELL":
			completed_trades += 1
			if next_trade["price"] > current["price"]:
				wins += 1
		if current["action"] == "SELL" and next_trade["action"] == "BUY":
			completed_trades += 1
			if next_trade["price"] < current["price"]:
				wins += 1

	win_rate = wins / completed_trades if completed_trades else 0.0
	print(metrics.to_string(index=False))
	print(f"总交易次数: {len(trades_df)}")
	print(f"胜率: {win_rate * 100:.2f}%")


def main(argv: list[str] | None = None) -> None:
	"""执行海龟交易策略示例回测。"""
	config = parse_args(argv)
	print("=" * 60)
	print("海龟交易策略回测 (Python版本)")
	print("=" * 60)
	print(f"回测期间: {config.start_date} 至 {config.end_date}")
	print(f"标的: {config.symbol}")
	print(
		"参数: "
		f"entry={config.entry_period}, exit={config.exit_period}, atr={config.atr_period}, "
		f"max_units={config.max_units}, risk_pct={config.risk_pct}, lot_size={config.lot_size}"
	)
	print(f"初始资金: {config.initial_cash:,.0f} 元")
	print("=" * 60)

	frames = run_configured_turtle_backtest(config)
	print_stats(frames.metrics, frames.trades)
	print(f"结果已保存到: {config.output_dir}")


if __name__ == "__main__":
	main()
