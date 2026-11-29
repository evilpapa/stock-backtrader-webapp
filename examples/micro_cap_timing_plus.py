"""微盘股择时增强策略复现（华福证券 2026-08-11 研报）。

先缓存数据（Tushare 全市场日频，约 1 小时）：

    uv run python scripts/fetch_micro_cap_data.py
    uv run python examples/micro_cap_timing_plus.py

结果保存在 examples/micro_cap_timing_plus/。本脚本仅读取本地缓存并执行回测，不会下单。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from src.strategy.micro_cap_timing_plus import MicroCapTimingParams
from src.utils.research_strategy_backtest import (
    DEFAULT_MICRO_CAP_TIMING_DIR,
    export_micro_cap_timing_backtest,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="微盘股择时增强策略复现")
    parser.add_argument("--start", default="2016-01-04")
    parser.add_argument("--end", default="2026-06-30")
    parser.add_argument("--size", type=int, default=400, help="微盘成分数量")
    parser.add_argument("--min-listed-days", type=int, default=60)
    parser.add_argument("--large-code", default="000300.SH")
    parser.add_argument("--small-code", default="932000.CSI", help="小盘对照指数（与研报风格差对账后取中证2000）")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_MICRO_CAP_TIMING_DIR)
    args = parser.parse_args()

    metrics, signals = export_micro_cap_timing_backtest(
        start_date=args.start,
        end_date=args.end,
        size=args.size,
        min_listed_days=args.min_listed_days,
        large_code=args.large_code,
        small_code=args.small_code,
        params=MicroCapTimingParams(),
        output_dir=args.output_dir,
        encoding="utf-8",
    )
    with pd.option_context("display.float_format", "{:.4f}".format):
        print(metrics)
    print("底部/危机/顶部信号触发日数:", int(signals["bottom"].sum()), int(signals["crisis"].sum()), int(signals["top"].sum()))


if __name__ == "__main__":
    main()
