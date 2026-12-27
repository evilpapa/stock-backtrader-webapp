"""Daily performance of unitized strategy wallets, including legacy CSV rows."""
from __future__ import annotations

import pandas as pd


def nav_fields(summary: dict) -> dict:
    equity = round(float(summary["equity"]), 2)
    return {"equity": equity, "initial_cash": summary["initial_cash"],
            "units": summary["units"], "net_flow": summary["net_flow"],
            "nav": round(equity / summary["units"], 6)}


def daily_profit(rows: pd.DataFrame, initial_cash: float) -> pd.DataFrame:
    """Subtract net subscriptions from P&L and use unrounded unit NAV for returns."""
    rows["trade_date"] = pd.to_datetime(rows["trade_date"], format="%Y-%m-%d")
    rows = rows.drop_duplicates("trade_date", keep="last").sort_values("trade_date").reset_index(drop=True)
    equity = pd.to_numeric(rows["equity"])
    if rows["trade_date"].isna().any() or not equity.between(0, float("inf"), inclusive="left").all():
        raise ValueError("归档日期或账户权益无效")
    capital = rows.reindex(columns=["initial_cash", "units", "net_flow"]).apply(pd.to_numeric)
    # Pre-upgrade rows may only precede the first complete unit record.
    legacy = capital.isna().all(axis=1)
    if (legacy & (~legacy).cummax()).any():
        raise ValueError("份额归档中断")
    capital.loc[legacy] = [initial_cash, initial_cash, 0.]
    units, flow = capital["units"], capital["net_flow"]
    if (not capital["initial_cash"].eq(initial_cash).all()
            or not units.between(0, float("inf"), inclusive="neither").all()
            or not flow.abs().lt(float("inf")).all()):
        raise ValueError("初始资金、份额或净划入无效")
    nav = equity / units
    if not (nav - pd.to_numeric(rows["nav"])).abs().le(0.000001).all():
        raise ValueError("净值与模拟盘份额不匹配")
    previous_nav = nav.shift(fill_value=1.)
    rows["total_profit"] = (equity - initial_cash - flow).round(2)
    rows["profit"] = rows["total_profit"].diff().fillna(rows["total_profit"]).round(2)
    rows["return_pct"] = (nav / previous_nav.where(previous_nav > 0) - 1) * 100
    rows["period"] = "单日"
    rows.loc[0, "period"] = "自启动"
    return rows
