"""Shared daily drifting-weight portfolio backtest for research strategies."""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
import pandas as pd


def backtest_weights(
    returns: pd.DataFrame,
    targets: Mapping[pd.Timestamp, pd.Series],
    commission: float = 0.0,
) -> pd.DataFrame:
    """按调仓日收盘目标权重建仓，下一交易日起计收益，期间权重随价格自然漂移。

    返回列：``return``（日收益率）、``turnover``（调仓当日双边换手率，非调仓日为 0）。
    ``returns`` 中停牌或缺失收益按 0 处理。
    """
    dates = sorted(targets)
    if not dates:
        return pd.DataFrame(index=returns.index[:0], columns=["return", "turnover"], dtype=float)

    out_ret = pd.Series(np.nan, index=returns.index, dtype=float)
    turnover = pd.Series(0.0, index=returns.index, dtype=float)
    holdings = pd.Series(dtype=float)

    for i, day in enumerate(dates):
        target = targets[day]
        end = dates[i + 1] if i + 1 < len(dates) else returns.index[-1]
        period = returns.loc[(returns.index > day) & (returns.index <= end)]
        if period.empty:
            continue

        aligned = pd.concat([holdings.rename("prev"), target.rename("next")], axis=1).fillna(0.0)
        trade = (
            float((aligned["next"] - aligned["prev"]).abs().sum())
            if not holdings.empty
            else float(target.abs().sum())
        )
        turnover.loc[period.index[0]] = trade

        if target.empty:
            out_ret.loc[period.index] = 0.0
            holdings = pd.Series(dtype=float)
            continue

        r = period.reindex(columns=target.index).fillna(0.0)
        value = (1.0 + r).cumprod().mul(target, axis=1)
        nav = value.sum(axis=1)
        prev_nav = np.concatenate([[1.0], nav.iloc[:-1].to_numpy(dtype=float)])
        daily = nav.to_numpy(dtype=float) / prev_nav - 1.0
        daily[0] -= trade * commission
        out_ret.loc[period.index] = daily
        holdings = value.iloc[-1] / float(nav.iloc[-1])

    return pd.DataFrame({"return": out_ret, "turnover": turnover}).dropna(subset=["return"])
