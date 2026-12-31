"""Regression checks for the last visible tick, replacement timing and drawdown attribution."""

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")

from scripts.attack_husky.r13_defense import instructions
from scripts.archive.attack_husky.r16_guard import protect
from scripts.attack_husky.r12_path import snapshot_path
from scripts.attack_husky.r16_path_review import attribution, drawdown


def test_path_excludes_later_ticks_and_pre_lock_quotes():
    prices = [9.6, 9.3, 9.4, 9.5, 10.5]
    ticks = pd.DataFrame(
        {
            "security_id": "000001.SZ",
            "md_time": [91959000, 92001000, 92430000, 92451000, 92452000],
            "bid1": prices,
            "ask1": prices,
            "last": prices,
            "pre_close": 10.0,
            "bid_size1": 10,
            "ask_size1": 10,
            "bid_size2": 2,
            "ask_size2": 0,
        }
    )
    expected = snapshot_path(ticks.iloc[1:4])
    pd.testing.assert_frame_equal(snapshot_path(ticks.iloc[::-1]), expected)
    assert expected.ticks.item() == 3
    assert expected.recovery51.item() == pytest.approx(0.02)
    assert expected.underwater.item() == 1


def sample():
    return pd.DataFrame(
        {
            "date": pd.Timestamp("2025-01-02"),
            "ts_code": list("abcdefg"),
            "slot": [1, 2, 3, 4, 5, 6, -2],
            "priority": [1, 0.9, 0.8, 0.7, 0.6, 0.5, np.nan],
            "payoff": [0] * 6 + [0.006],
            "market_gap": -0.02,
            "market_deep": 0.1,
            "loss": 0.1,
            "volatility": 0.03,
            "pred_downside": 0.01,
            "pred_night": 0.0,
            "pred_price": 10.0,
            "limit": 10.3,
            "indicative": 9.0,
            "jump80": 0.02,
            "auction": 10.0,
            "close": 10.0,
            "lots": 100,
            "high_loss": [True, True, False, False, False, False, False],
            "imbalance": [-1, 1, 1, 1, 1, 1, 1],
        }
    )


def test_replacement_and_market_gate_ignore_future_outcomes():
    pool = sample()

    def plan():
        return instructions(pool, "strict_q80", "original", "weak")[["ts_code", "budget_fraction", "limit"]]

    chosen = plan()
    assert chosen.ts_code.tolist() == list("abcdg")
    assert chosen.limit.iloc[-1] == 9.18
    assert chosen.budget_fraction.sum() == pytest.approx(0.5)
    pool[["auction", "close", "lots"]] = [11, 5, 0]
    pd.testing.assert_frame_equal(plan(), chosen)
    pool.loc[pool.slot.lt(0), "payoff"] = 0.005
    assert plan().ts_code.iloc[-1] == "e"
    guarded = protect(pool[pool.slot.gt(0)], 4, "pressure")
    assert guarded.limit.tolist() == [10.05, 10.15, 10.15, 10.15]


def test_first_night_uses_ex_date_reference_and_peak_nav():
    dates = pd.bdate_range("2024-03-05", periods=2)
    nav = pd.DataFrame({"nav": [1100000.0, 990000.0], "drawdown": [0.0, -0.1]}, index=dates)
    orders = pd.DataFrame(
        {
            "date": [dates[0]],
            "ts_code": ["x"],
            "shares": [10000],
            "close": [20.0],
            "gross": [99995.0],
            "fees": [5.0],
        }
    )
    quotes = pd.DataFrame(
        {"open": [9.0], "pre_close": [10.0]}, index=pd.MultiIndex.from_tuples([(dates[1], "x")])
    )
    parts = attribution(nav, orders, quotes)
    assert parts.first_night.iloc[1] == pytest.approx(-20000.0)
    assert drawdown(nav, parts)["other"] == pytest.approx(-90000 / 1100000)
