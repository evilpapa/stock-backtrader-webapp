"""根据历史行业成员区间构造时点行业矩阵。

成员区间使用 [in_date, out_date)；缺少入选日期不推测，缺少剔除日期视为仍在。
同一证券同日存在不同一级行业的重叠记录时标记缺失，不用未来信息猜测。
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def build_industry_matrix(members: pd.DataFrame, dates: pd.DatetimeIndex) -> pd.DataFrame:
    required = {'ts_code', 'l1_name', 'in_date', 'out_date'}
    missing = required - set(members.columns)
    if missing:
        raise ValueError(f'行业成员数据缺少字段: {sorted(missing)}')
    data = members[list(required)].copy()
    data['in_date'] = pd.to_datetime(data['in_date'], errors='coerce')
    data['out_date'] = pd.to_datetime(data['out_date'], errors='coerce')
    data = data.dropna(subset=['ts_code', 'l1_name', 'in_date']).drop_duplicates()
    dates = pd.DatetimeIndex(dates).normalize().sort_values().unique()
    symbols = sorted(data['ts_code'].unique())
    if not len(dates) and not symbols:
        return pd.DataFrame(index=dates.rename('date')).rename_axis(columns='symbol')
    starts = dates.searchsorted(data.in_date)
    stops = dates.searchsorted(data.out_date)
    codes, names = pd.factorize(data.l1_name)
    unseen, conflict = 0, 1
    states = np.zeros((len(symbols), len(dates)), dtype=np.int32)
    positions = pd.Index(symbols).get_indexer(data.ts_code)
    for position, start, stop, code in zip(positions, starts, stops, codes + 2):
        active = states[position, start:stop]
        active[active == unseen] = code
        active[active != code] = conflict
    labels = np.concatenate(([np.nan, np.nan], names.to_numpy(dtype=object)))
    present = (states > conflict).any(axis=1)
    values = states if present.all() else states[present]
    matrix = pd.DataFrame(labels[values].T, index=dates, columns=pd.Index(symbols)[present], dtype=object)
    if not present.all():
        matrix = matrix.reindex(columns=symbols)
    matrix.index = pd.DatetimeIndex(dates, name='date')
    matrix.columns.name = 'symbol'
    return matrix
