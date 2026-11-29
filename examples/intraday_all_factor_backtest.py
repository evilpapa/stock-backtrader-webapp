"""46 因子滚动历史 IC 定向、等权截面组合的周频研究回测。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.utils.intraday_all_factor_backtest import (
    DEFAULT_AUCTION_DIR,
    DEFAULT_COVERAGE_PATH,
    DEFAULT_FACTOR_DIR,
    DEFAULT_HISTORY_PATH,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_REFERENCE_DIR,
    DEFAULT_SNAPSHOTS_PATH,
    execute_intraday_backtest,
)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--factor-dir", type=Path, default=DEFAULT_FACTOR_DIR)
    parser.add_argument("--auction-dir", type=Path, default=DEFAULT_AUCTION_DIR)
    parser.add_argument("--coverage", type=Path, default=DEFAULT_COVERAGE_PATH)
    parser.add_argument("--history", type=Path, default=DEFAULT_HISTORY_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--snapshots", type=Path, default=DEFAULT_SNAPSHOTS_PATH)
    parser.add_argument("--reference-dir", type=Path, default=DEFAULT_REFERENCE_DIR)
    parser.add_argument("--calendar", dest="calendar_path", type=Path, help="参考准备脚本生成的交易所日历 DuckDB")
    parser.add_argument("--valuation-end", help="开盘估值结束日；默认取资格截止日或已缓存的下一交易日")
    metrics = execute_intraday_backtest(**vars(parser.parse_args(argv)))
    summary = {key: value for key, value in metrics.items() if key != "daily_source_versions"}
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
