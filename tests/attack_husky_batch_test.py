"""R23–25: causal thresholds, lock priority, shared volume and lagged budgets."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from scripts.attack_husky.r23_batch import (
    BATCHES,
    CLOCK,
    MINUTES,
    release,
    risk_scale,
    schedule,
    size,
)
from scripts.attack_husky.r05_sell import allocate

QUOTE = SimpleNamespace(open=10.0, pre_close=10.0, board20=False)


def test_fee_release_flushes_small_positions_and_obeys_lock():
    target = np.full(MINUTES, 5800)
    target[40:90] = 5900
    target[90:] = 6300
    target[200:] = 6500
    target[220:] = 8000
    close = np.full(MINUTES, 10.0)
    close[108] = 11.0
    actual = release(target, 8000, QUOTE, close, 1, "fee")
    assert actual[39] == 0
    assert actual[40] == actual[109] == 5900
    assert actual[110] == actual[202] == 6300
    assert actual[203] == 6500
    assert actual[220] == 8000
    np.testing.assert_array_less(actual, target + 1)
    assert np.all(np.diff(actual) >= 0)


@pytest.mark.parametrize("batch", BATCHES)
def test_target_cannot_see_current_or_future_price(batch):
    close = np.full(MINUTES, 10.0)

    def targets():
        return schedule(
            4000, QUOTE, close, 10.0, False, batch=batch, hold_day=1, forecast=0.0, early_forecast=None
        )

    original = targets()
    close[85:88] = 11.0
    changed = targets()
    np.testing.assert_array_equal(original[:86], changed[:86])
    assert changed[89] < 4000 and changed[90] == 4000
    capacity = np.zeros(MINUTES, dtype=int)
    capacity[90:94] = [100, 300, 3500, 200]
    actual = allocate(changed, capacity, True, holding=4000)
    assert list(actual[90:94]) == [0, 300, 3500, 200]


@pytest.mark.parametrize("risk", ["vol20", "vol25", "drawdown", "night10"])
def test_exposure_uses_previous_close(risk):
    data = pd.DataFrame({"nav": 1e6 + CLOCK * 50, "first_night": -100.0, "drawdown": -0.02})
    before = risk_scale(data, risk)
    data.loc[50:] = [500000, -60000, -0.5]
    after = risk_scale(data, risk)
    np.testing.assert_array_equal(after[:51], before[:51])
    assert after[51] < before[51]
    assert after.between(0.5, 1).all()


def test_night_sizing_does_not_use_auction_or_close():
    picks = pd.DataFrame(
        {
            "date": ["2026-12-01"] * 5,
            "position": range(1, 6),
            "volatility": 0.03,
            "pred_night": [-0.03, -0.002, 0, 0.002, 0.02],
            "budget_fraction": 0.2,
            "auction": 10.0,
            "close": 10.0,
        }
    )
    changed = picks.assign(auction=12.0, close=11.0)
    for mode in ["night", "rank_night", "tail"]:
        w = size(picks, mode).budget_fraction
        pd.testing.assert_series_equal(w, size(changed, mode).budget_fraction)
        assert w.max() <= 0.34 and w.sum() <= 1 + 1e-12
    assert size(picks, "tail").budget_fraction.iloc[0] == 0.1
