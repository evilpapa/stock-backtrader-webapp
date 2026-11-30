"""使用本地已缓存数据生成研究候选，不生成委托、不联网、不下单。"""
from __future__ import annotations

import argparse
from pathlib import Path
import pandas as pd

from src.atomic_file import atomic_file
from src.datahub.duckdb_frames import read_frame
from src.strategy.free_cash_flow import FreeCashFlowParams, candidate_pool
from src.strategy.free_cash_flow_execution import constrained_weights, select_with_buffer
from src.utils.free_cash_flow_data import (
    DATA_DIR,
    financials_as_of,
    load_financial_report_history,
    load_panels,
    load_stock_basic,
    market_snapshot,
)
from src.utils.industry_history import build_industry_matrix


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--as-of', required=True, help='信息截止日期，使用不晚于此日期的最近行情')
    parser.add_argument('--output', type=Path, default=Path('data/free_cash_flow/research_selection_30.csv'))
    args = parser.parse_args()
    panels = load_panels('2025-09-01')
    eligible = panels['returns'].index[panels['returns'].index <= pd.Timestamp(args.as_of)]
    if eligible.empty:
        raise ValueError('指定截止日前无行情')
    cutoff = eligible[-1]
    basic = load_stock_basic()
    members = read_frame(DATA_DIR / 'reference/citic_member_by_stock.duckdb')
    fundamentals, annual = financials_as_of(load_financial_report_history(), cutoff)
    matrix = build_industry_matrix(members, pd.DatetimeIndex([cutoff]))
    market = market_snapshot(panels, basic, cutoff, matrix.loc[cutoff])
    pool = candidate_pool(cutoff, market, fundamentals, annual, FreeCashFlowParams())
    chosen = select_with_buffer(pool, 30, set(), 30)
    weights = constrained_weights(chosen, .10)
    output = chosen.loc[weights.index, ['composite', 'fcf_ttm', 'industry']].copy()
    output.insert(0, 'rank', range(1, len(output) + 1))
    output['target_weight'] = weights
    output['information_cutoff'] = cutoff.date().isoformat()
    output.index.name = 'symbol'
    if args.output.exists():
        raise FileExistsError(f'为避免覆盖已有数据，请指定新输出文件: {args.output}')
    with atomic_file(args.output, replace=False, exist_ok=False) as staged:
        output.to_csv(staged)
    print(f'仅研究用途，行情及财务可见截止日 {cutoff.date()}，候选池 {len(pool)}，选中 {len(output)}；未生成订单')
    print(output.to_string())
    print(f'已保存: {args.output}')


if __name__ == '__main__':
    main()
