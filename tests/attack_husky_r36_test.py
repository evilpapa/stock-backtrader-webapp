"""Synthetic invariants for the R36 and R37 rolling experiments."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")
from scripts.attack_husky.r36_jump import features
from scripts.attack_husky.r36_quote import quote
from scripts.attack_husky.r37_capacity import exit_value
from scripts.attack_husky.r37_margin import compare, day_weights, select
from scripts.attack_husky_panel import KEY


def test_early_snapshot_ignores_later_data():
    q = pd.DataFrame(
        {
            "ts_code": ["a.SZ"],
            "lastbase": 10,
            "bid_size1base": 20,
            "last54": 9,
            "bid_size154": 25,
            "bid_size254": 1,
            "ask_size254": 0,
            "pre_close54": 10,
            "min54": 9,
            "md_time54": 92454000,
        }
    )
    x = features(q, "54")
    pd.testing.assert_frame_equal(x, features(q.assign(last57=14, auction=16, close=99), "54"))
    with pytest.raises(ValueError, match="Post-decision"):
        features(q.assign(md_time54=92454001), "54")


def test_probability_preserves_non_deep_and_price_cap():
    f = pd.DataFrame(
        {
            "date": 1,
            "ts_code": list("abc"),
            "gap": [-0.08, -0.05, -0.02],
            "indicative": 10.0,
            "limit": 10.2,
            "ceiling_bid": 10.55,
            "imbalance": 0.06,
            "slope": 0.05,
        }
    )
    pred = (
        f[KEY]
        .assign(
            prob_jump=[0.349, 0.35, 0.7], median_jump=0.04, upper_jump=0.09, after_jump=0.03, jump_price=10.0
        )
        .set_index(KEY)
    )
    np.testing.assert_allclose(quote(f, pred, "prob").limit, [10.2, 10.55, 10.2])
    np.testing.assert_allclose(quote(f, pred, "upper").limit, [10.55, 10.55, 10.2])
    with pytest.raises(ValueError, match="Missing deep"):
        quote(f, pred.iloc[1:], "prob")


def test_partial_exit_marks_unsold_and_fees_per_slice():
    row = SimpleNamespace(star=False, close=10.0, auction=10.0, end_date=pd.Timestamp("2026-01-02"))
    daily = SimpleNamespace(close=10.0, open=10.0, pre_close=10.0, board20=False)
    price = np.full(229, 10.0)
    cap = np.zeros(229, dtype=int)
    cap[-2:] = 100
    proceeds, sold, cost = exit_value(row, 500, daily, (price, price, cap, 10.0), 0.0)
    assert sold == 200
    assert cost == pytest.approx(10 + 2000 * 0.9985 * 0.00051)
    assert proceeds == pytest.approx(2000 * 0.9985 - cost + 3000 * 0.99)
    row.star = True
    assert exit_value(row, 500, daily, (price, price, cap, 10.0), 0.0)[1] == 0


def test_labels_cannot_enter_features_and_weight_is_daily():
    base = pd.DataFrame(
        {
            "date": 1,
            "ts_code": list("abcdef"),
            "slot": [5] + [-35] * 5,
            "gap": -0.02,
            "slope": 0.0,
            "ratio": 1.2,
            "imbalance": 0.04,
            "volatility": 0.04,
            "matched": 1e6,
            "payoff": 0.01,
            "loss": 0.1,
            "star": False,
            "limit": 10.0,
            "indicative": 9.8,
            "reference": 10.0,
            "available": 19,
            "median_jump": 0.01,
            "upper_jump": 0.02,
            "prob_jump": 0.1,
            "after_jump": 0.01,
        }
    )
    data = pd.concat([base.assign(budget=b) for b in [1e5, 5e5, 2e6]], ignore_index=True)
    data = pd.concat([data, data.assign(date=2)], ignore_index=True)
    new, old, x = compare(data)
    assert len(new) == 30 and old.slot.eq(5).all()
    assert day_weights(new).groupby(new.date).sum().eq(1).all()
    pd.testing.assert_frame_equal(
        x, compare(data.assign(auction=90.0, close=12.0, utilization=0.2, unit=1, reward=-99))[2]
    )
    with pytest.raises(ValueError):
        compare(data.iloc[:-1])


def test_replacement_threshold_and_cold_start():
    base = pd.DataFrame(
        {
            "date": 1,
            "ts_code": list("abcde"),
            "position": range(1, 6),
            "budget_cap": np.inf,
            "budget_fraction": [0.12, 0.18, 0.21, 0.19, 0.30],
        }
    )
    alt = pd.DataFrame({"date": [1], "ts_code": ["f"], "required": 18, "mean": [np.nan]})
    assert select(base, alt, "mean50").ts_code.iloc[-1] == "e"
    assert select(base, alt.assign(mean=0.005), "mean50").ts_code.iloc[-1] == "e"
    new = select(base, alt.assign(mean=0.006), "mean50")
    assert new.ts_code.iloc[-1] == "f" and new.budget_fraction.iloc[-1] == 0.30
    assert select(base, alt.assign(mean=0.006), "mean100").ts_code.iloc[-1] == "e"
