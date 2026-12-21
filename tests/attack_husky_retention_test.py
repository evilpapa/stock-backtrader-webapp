"""Synthetic checks on pre-auction sizing, limits and the next-day reference price."""

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")

from scripts.attack_husky.r10_budget import allocate
from scripts.attack_husky_execution import simulate
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r08_retention import limit_orders, outcomes


def data():
    days = pd.bdate_range("2024-01-02", periods=2)
    picks = pd.DataFrame(
        {
            "date": days[0],
            "ts_code": [f"00000{i}.SZ" for i in range(1, 6)],
            "star": False,
            "volatility": [0.02, 0.03, 0.04, 0.05, 0.06],
            "pred_price": 10.0,
            "pred_amount": 300000.0,
            "pred_downside": 0.0,
            "pred_night": 0.0,
            "indicative": 10.0,
            "matched": 100000.0,
            "auction": 10.0,
            "lots": 10000.0,
            "limit": 10.30,
            "close": 11.0,
        }
    )
    exits = pd.DataFrame(
        {
            "date": days[1],
            "ts_code": picks.ts_code,
            "pre_close": 10.0,
            "open": 10.2,
            "close": 11.0,
            "weight": 0.5,
            "fast": False,
            "am": 11.0,
            "pm": 11.0,
            "am_cap": 50000,
            "pm_cap": 50000,
        }
    ).set_index(KEY)
    return picks, exits, pd.Series(1.0, index=days)


def test_limit_and_budget_never_use_actual_match_or_exit():
    picks, exits, index = data()
    targets = outcomes(picks, exits, index)
    np.testing.assert_allclose(targets.night, 0.02)
    assert (targets.end_date == index.index[1]).all()

    def plan(frame):
        return allocate(limit_orders(frame, 0.005), "combined")[["limit", "budget_fraction", "budget_cap"]]

    expected = plan(picks)
    assert expected.limit.eq(10.05).all()
    picks[["auction", "lots", "close"]] = [11.0, 0.0, 8.0]
    pd.testing.assert_frame_equal(expected, plan(picks))
    assert expected.budget_cap.eq(45000.0).all()


def test_missing_fills_leave_cash_and_overallocation_is_rejected():
    picks, exits, index = data()
    sized = allocate(picks, "front")
    sized.loc[0, "auction"] = 10.30
    _, log = simulate(sized, exits, index, count=5, weighted=True, buy_impact=10)
    buys = log[log.side == "buy"]
    assert buys.shares.iloc[0] == 0
    assert (buys.gross + buys.fees).sum() <= 330000
    assert (buys.gross + buys.fees <= 500000 * sized.budget_fraction).all()
    for invalid in [np.nan, -0.1, 0.9]:
        sized.loc[0, "budget_fraction"] = invalid
        with pytest.raises(ValueError, match="daily allocation"):
            simulate(sized, exits, index, count=5, weighted=True)
