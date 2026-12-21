"""Regression tests for causal T+1/T+2 limit-up lock exits and standalone deep-low-open models."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")

from scripts.attack_husky.r21_combine import build_portfolio
from scripts.attack_husky.r19_deep import add_deep_features
from scripts.attack_husky_execution import simulate
from scripts.attack_husky.r17_exit import ExtendedMinuteBook, causal_schedule
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r05_sell import AM_END, MINUTES, allocate


def _quote(pre_close=10.0, open_p=10.0, board20=False):
    return SimpleNamespace(
        pre_close=pre_close,
        open=open_p,
        close=open_p,
        board20=board20,
        weight=0.5,
        fast=False,
        am=open_p,
        pm=open_p,
        am_cap=100000,
        pm_cap=100000,
    )


def test_causal_lock_freezes_on_limit_up_and_clears_on_break():
    q10 = _quote(pre_close=10.0, open_p=10.0, board20=False)

    # 1. Sealed at limit-up (+10%) all day -> target stays 0 (holds to T+2)
    sealed = np.full(MINUTES, 11.0)
    t_sealed = causal_schedule("lock_midday_t2late", 10000, q10, sealed, 11.0, False)
    assert t_sealed.max() == 0

    # 2. Causal invariance: mutating minutes > 70 cannot alter target[:71]
    path_a = np.full(MINUTES, 10.2)
    path_a[50:60] = 11.0  # hits limit-up
    path_a[60:] = 10.85  # breaks below +9% (10.90) at minute 60 -> clears from minute 62
    path_b = path_a.copy()
    path_b[71:] = 9.0
    ta = causal_schedule("ml_sell_t2late", 10000, q10, path_a, 10.2, False, forecast=0.0)
    tb = causal_schedule("ml_sell_t2late", 10000, q10, path_b, 10.2, False, forecast=0.0)
    np.testing.assert_array_equal(ta[:71], tb[:71])
    assert ta[61] < 10000 and ta[62] == 10000

    # 3. Board20 stock (+20% limit) does NOT lock or break at +10%
    q20 = _quote(pre_close=10.0, open_p=10.0, board20=True)
    t20 = causal_schedule("ml_sell_t2late", 10000, q20, sealed, 11.0, True, forecast=0.0)
    assert t20[-1] == 10000


def test_overlapping_t1_and_t2_same_symbol_never_produces_negative_shares():
    """Exact regression for overlapping T+1 and T+2 lots of the same symbol on one day."""
    days = pd.bdate_range("2024-06-17", periods=4)
    # Buy same stock on day 0 AND day 1; day 1 seals at limit-up (carries day 0 lot to day 2);
    # day 2 seals at limit-up OR opens with limited capacity for BOTH lots!
    picks = pd.DataFrame(
        {
            "date": [days[0], days[1]],
            "ts_code": ["600171.SH", "600171.SH"],
            "star": [False, False],
            "limit": [10.5, 11.5],
            "auction": [10.0, 11.0],
            "lots": [10000.0, 10000.0],
            "close": [10.0, 11.0],
            "budget_fraction": [0.2, 0.2],
            "budget_cap": [np.inf, np.inf],
        }
    )
    exits = pd.DataFrame(
        {
            "date": [days[1], days[2], days[3]],
            "ts_code": "600171.SH",
            "pre_close": [10.0, 11.0, 12.1],
            "open": [11.0, 11.8, 12.2],
            "close": [11.0, 12.0, 12.2],
            "weight": 0.5,
            "fast": False,
            "am": [11.0, 11.9, 12.2],
            "pm": [11.0, 12.0, 12.2],
            "am_cap": [5000, 5000, 50000],
            "pm_cap": [5000, 5000, 50000],
            "board20": False,
        }
    ).set_index(KEY)
    index = pd.Series(1.0, index=days)

    book = ExtendedMinuteBook([])
    # Day 1: sealed limit-up all day (11.0), cap=100/min -> day 0 lot locks and holds to Day 2
    book.paths[(days[1], "600171.SH")] = (
        np.full(MINUTES, 11.0),
        np.full(MINUTES, 11.0),
        np.full(MINUTES, 100, dtype=np.int64),
        11.0,
    )
    # Day 2: normal trading (11.9), tight total AM cap = 10000 shares shared across BOTH lots
    cap2 = np.zeros(MINUTES, dtype=np.int64)
    cap2[31:119] = 100
    cap2[119:214] = 200
    book.paths[(days[2], "600171.SH")] = (
        np.full(MINUTES, 11.9),
        np.full(MINUTES, 11.9),
        cap2.copy(),
        11.9,
    )
    # Day 3: ample liquidity
    book.paths[(days[3], "600171.SH")] = (
        np.full(MINUTES, 12.2),
        np.full(MINUTES, 12.2),
        np.full(MINUTES, 1000, dtype=np.int64),
        12.2,
    )

    plan = book.plan("ml_sell_t2late", picks, index)
    nav, log = simulate(picks, exits, index, count=5, weighted=True, sell_plan=plan)
    assert (log.shares >= 0).all()
    day2_am = log[(log.date == days[2]) & (log.side == "am")].shares.sum()
    assert day2_am <= cap2[:AM_END].sum()
    assert (nav.cash >= -1e-6).all()


def test_star_200_lot_and_limit_down_zero_capacity():
    q_star = _quote(pre_close=20.0, open_p=20.0, board20=True)
    close = np.full(MINUTES, 20.0)
    target = causal_schedule("ml_sell_t2late", 500, q_star, close, 20.0, True, hold_day=2)
    # Zero capacity (limit-down) -> zero fills
    zero_cap = np.zeros(MINUTES, dtype=np.int64)
    assert allocate(target, zero_cap, True).sum() == 0
    # 100-share per minute cap on STAR -> cannot fill 100-share child orders
    tiny_cap = np.full(MINUTES, 100, dtype=np.int64)
    assert allocate(target, tiny_cap, True).sum() == 0


def test_deep_features_and_ind20_limit_are_strictly_causal():
    pool = pd.DataFrame(
        {
            "date": pd.Timestamp("2025-03-03"),
            "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ", "000006.SZ"],
            "slot": [1, 2, 3, 4, 5, -11],
            "priority": [1.0, 0.9, 0.8, 0.7, 0.6, np.nan],
            "payoff": [0.02, 0.015, 0.01, 0.005, 0.001, 0.020],
            "deep_ret": [np.nan] * 5 + [0.018],
            "deep_ret_abs": [np.nan] * 5 + [0.015],
            "deep_sweet_ret": [np.nan] * 5 + [0.016],
            "deep_jump3": [np.nan] * 5 + [0.15],
            "deep_drift": [np.nan] * 5 + [0.012],
            "deep_q80": [np.nan] * 5 + [0.022],
            "volatility": 0.03,
            "pred_downside": 0.01,
            "pred_night": 0.0,
            "pred_price": [10.0, 10.0, 10.0, 10.0, 10.0, 9.2],
            "limit": [10.3] * 6,
            "indicative": [10.0, 10.0, 10.0, 10.0, 10.0, 9.0],
            "auction": [10.05, 10.05, 10.05, 10.05, 10.05, 9.36],  # deep jumps +4% (>2%)
            "close": 10.5,
            "lots": 10000.0,
            "star": False,
            "gap": [-0.01, 0.0, 0.01, -0.01, 0.0, -0.08],
            "worst_gap": -0.09,
            "underwater": 1.0,
            "recovery51": 0.01,
            "late_flow": 0.1,
            "tail_volume": 0.05,
            "pressure_end": 0.05,
            "ticks": 50.0,
            "turn_f": 5.0,
            "free_intensity": 0.01,
            "typical_intensity": 0.05,
            "ratio": 3.0,
            "slope": 0.01,
            "imbalance": 0.05,
            "limit_count": 2.0,
            "r10": 0.15,
            "r1": -0.05,
            "board20": False,
        }
    )

    df_feat_a = add_deep_features(pool.iloc[[5]])
    mut = pool.copy()
    mut[["auction", "close", "lots"]] = [12.0, 6.0, 0.0]
    df_feat_b = add_deep_features(mut.iloc[[5]])
    pd.testing.assert_frame_equal(df_feat_a.drop(columns=["auction", "close", "lots"]), df_feat_b.drop(columns=["auction", "close", "lots"]))

    p_a = build_portfolio(pool, k=5, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="inverse_vol")
    p_b = build_portfolio(mut, k=5, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="inverse_vol")
    pd.testing.assert_frame_equal(p_a[["ts_code", "limit", "budget_fraction"]], p_b[["ts_code", "limit", "budget_fraction"]])
    # Deep stock replaces 5th slot and is capped at indicative * 1.020 = 9.18
    assert p_a.ts_code.iloc[-1] == "000006.SZ"
    assert p_a.limit.iloc[-1] == pytest.approx(9.18)
    assert p_a.budget_fraction.sum() == pytest.approx(1.0)
