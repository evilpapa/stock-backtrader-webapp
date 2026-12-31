"""Point-in-time, auction and minute-volume boundaries for R26–28."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from scripts.archive.attack_husky.r26_dynamic import (
    CLOCK,
    PHASES,
    adjust,
    allocate_gap,
    mean_capacity,
    orders,
)
from scripts.attack_husky.r17_exit import ExtendedMinuteBook
from scripts.attack_husky.r26_intraday import (
    OBS,
    OPEN_FIELDS,
    clock_features,
    opening_features,
)

DAY = pd.Timestamp("2025-01-03")
KEY = (DAY, "600000.SH")
QUOTE = SimpleNamespace(open=10.0, pre_close=10.0, board20=False)


@pytest.mark.parametrize("n", OBS)
def test_intraday_features_exclude_unfinished_bar(n):
    rng = np.random.default_rng(42)
    p = rng.uniform(9, 11, size=(3, len(CLOCK)))
    v = rng.uniform(100, 5000, size=p.shape)
    old = clock_features(p, v, p * v, np.full(3, 10.0), np.full(3, 10.0), n)
    v[:, n:] = 0
    p[:, n:] = 20
    pd.testing.assert_frame_equal(old, clock_features(p, v, p * v, np.full(3, 10.0), np.full(3, 10.0), n))


def test_forecast_one_bar_delay_lock_and_monotonicity():
    close = np.full(len(CLOCK), 10.0)
    forecast = np.array([-0.004, 0.01, 0, 0, 0, 0, 0])

    def targets():
        return adjust(
            KEY,
            CLOCK * 0,
            5000,
            QUOTE,
            close,
            1,
            CLOCK * 0,
            flow="fee",
            timing="both_15",
            wait={KEY: forecast},
        )

    assert targets()[15] == 0
    assert np.all(targets()[16:] == 5000)
    close[15:19] = 11
    assert targets()[19] == 0 and targets()[20] == 5000
    forecast[:] = 0
    assert not targets().any()


def test_volume_path_passes_only_prior_capacity():
    days = pd.date_range(end=DAY, periods=2)
    book = object.__new__(ExtendedMinuteBook)
    capacity = CLOCK * 100
    prices = np.full(len(CLOCK), 10.0)
    book.paths = {KEY: (prices, prices, capacity, 10.0)}
    seen = []

    def observe(key, target, qty, quote, close, hold, prior):
        seen.append(prior)
        return target

    picks = pd.DataFrame({"ts_code": [KEY[1]], "date": [days[0]]})
    lot = SimpleNamespace(code=KEY[1], bought=days[0], qty=1000)
    plan = book.plan("ml_sell_t2late", picks, pd.Series(1.0, index=days), strict=True, adjust_target=observe)
    plan(DAY, lot, QUOTE)
    assert seen[0][0] == 0
    np.testing.assert_array_equal(seen[0][1:], capacity[:-1])
    assert mean_capacity(seen[0])[10] == capacity[5:10].mean()


def test_uncertain_fill_and_gap_models_cannot_see_auction_outcomes():
    p = pd.DataFrame({key: np.full(6, 0.1) for key in OPEN_FIELDS})
    p = p.assign(
        date=DAY,
        slot=[1, 2, 3, 4, 5, -11],
        ts_code=[f"{600000 + i}.SH" for i in range(6)],
        limit=11.0,
        indicative=10.0,
        pred_price=10.0,
        deep_ret=0.015,
        deep_sweet_ret=0.015,
        deep_drift=0.01,
        pred_tail=0.30,
        pred_gap=0.0,
        deep_jump2=0.60,
        auction=10.0,
        close=10.0,
        lots=200,
    )
    p["payoff"] = [0.02, 0.02, 0.02, 0.02, 0.008, 0.015]
    changed = p.assign(auction=11.0, close=9.0, lots=0)
    pd.testing.assert_frame_equal(opening_features(p), opening_features(changed))
    for variant in PHASES["deep"]:
        left = allocate_gap(orders(p, variant), "joint")
        right = allocate_gap(orders(changed, variant), "joint")
        columns = ["ts_code", "limit", "budget_fraction"]
        pd.testing.assert_frame_equal(left[columns], right[columns])
        assert len(left) == 5 and left.budget_fraction.sum() <= 1.00000001
    assert orders(p, "pay20").slot.min() == -11
    assert orders(p, "penalty05").slot.min() == 1
