"""Synthetic probes for early release and opening-cash routing."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")
from scripts.attack_husky import r44_exit as exit_rule
from scripts.attack_husky import r45_budget as budget
from scripts.attack_husky.r44_models import morning


def test_morning_excludes_future_closes_and_auction_plan_excludes_next_morning():
    pool = pd.DataFrame({"close": [11.0], "auction": [10.0]})
    opening = pd.Series([10.0])
    data = np.full((1, 229), 10.0)
    features = morning(pd.DataFrame(index=pool.index), pool, opening, opening, data, data)
    data[:, 5:] = 20
    pd.testing.assert_frame_equal(
        features, morning(pd.DataFrame(index=pool.index), pool, opening, opening, data, data)
    )
    panel = pd.DataFrame(
        {"date": pd.Timestamp("2023-01-03"), "ts_code": list("abcde"), "budget_fraction": 0.2}
    )
    next_day = panel.set_index(["date", "ts_code"])[[]].assign(
        tail=np.arange(5) / 10, wait=0.1, end=pd.Timestamp("2023-01-04")
    )
    for mode in exit_rule.MODES:
        a = exit_rule.size(panel, next_day, mode)
        b = exit_rule.size(panel, next_day.assign(wait=-0.1), mode)
        pd.testing.assert_series_equal(a.budget_fraction, b.budget_fraction)


def test_early_release_is_delayed_and_preserves_seals():
    quote = SimpleNamespace(open=9.7, pre_close=10.0, board20=False)
    prices = np.full(229, 9.5)
    prices[0] = 9.8
    target = np.zeros(229, dtype=int)
    target[60:] = 240000

    def sell(day=1):
        return exit_rule.advance(
            "x", target, 240000, quote, prices, day, None, lookup={"x": (False, 0)}, mode="failed"
        )

    original = sell()
    assert not original[:6].any() and original[6] > 0 and original[29] == 240000
    prices[6:] = 1
    np.testing.assert_array_equal(sell(), original)
    prices[5] = 11
    assert sell()[6] == 0
    np.testing.assert_array_equal(sell(2), target)
    prices[4] = 9.9
    np.testing.assert_array_equal(sell(), target)


def test_budget_interpolates_by_actual_ticket_and_limits_extrapolation():
    example = (0.2, 0.3, 500000.0, np.array([0.012, 0.002, -0.01]), np.array([0.007, 0.007, 0.007]))
    assert not budget.veto("budget", 500000, example)
    assert budget.veto("budget", 2000000, example)
    assert not budget.veto("margin25", 1600000, example)
    assert budget.veto("inside", 9000000, example)
    assert not budget.veto("both", 9000000, example)
    assert not budget.veto("inside", 11000000, example)
    assert budget.veto("short", 2000000, example)
    assert not budget.veto("short", 2000000, (0.2, 0.3, 2000000.0, *example[3:]))


def test_only_visible_liquidity_caps_the_ticket():
    f = pd.DataFrame({"budget_cap": [np.inf, 5000.0], "matched": [1e5, 2e5], "lots": [1, 2]})
    np.testing.assert_allclose(budget.capped(f).budget_cap, [15000, 5000])
    np.testing.assert_allclose(budget.capped(f.assign(lots=1e9)).budget_cap, [15000, 5000])
