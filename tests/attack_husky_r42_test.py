"""Regression checks for auction state, the cash alternative and annual label boundaries."""

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")
from scripts.attack_husky import r42_repair as repair
from scripts.attack_husky import r43_value as value


def panel():
    return pd.DataFrame(
        {
            "date": pd.Timestamp("2024-02-01"),
            "ts_code": list("abcde"),
            "position": range(1, 6),
            "slot": range(1, 6),
            "budget_cap": np.inf,
            "budget_fraction": 0.2,
            "gap": [-0.05, -0.02, -0.01, -0.01, -0.01],
            "slope": [0.05, -0.01, 0.01, 0.02, 0.03],
            "imbalance": [-0.01, -0.01, 0.01, 0.02, 0.03],
            "loss": [0.6, 0.6, 0.1, 0.1, 0.1],
            "pred_night": 0.0,
            "payoff": np.arange(5) * 0.01,
            "matched": [1, 3, 4, 5, 10],
            "limit": 10.0,
            "auction": 9.5,
            "lots": 100,
            "close": 10,
            "star": False,
            "volatility": 0.05,
            "ratio": 1.5,
            "available": 20,
            "reference": 10,
            "indicative": 9.5,
            "median_jump": 0,
            "upper_jump": 0,
            "prob_jump": 0,
            "after_jump": 0,
        }
    )


def market():
    return pd.DataFrame(
        {"weak": True, "stress": True, "advance": 0.15, "deep": 0.1}, index=panel().date.unique()
    )


def test_repair_protects_deep_bounce_and_caps_reallocation():
    f = panel()
    result = repair.tilt(f, market(), "transfer")
    assert result.at_risk.tolist() == [False, True, False, False, False]
    np.testing.assert_allclose(result.budget_fraction, [0.2, 0.1, *([0.2 + 0.1 / 3] * 3)])
    f.loc[2:3, "slope"] = -0.01
    f["budget_fraction"] = [0.2, 0.2, 0.1, 0.2, 0.3]
    assert repair.tilt(f, market(), "transfer").budget_fraction.iloc[-1] == 0.34
    with pytest.raises(ValueError, match="Missing preopen"):
        repair.tilt(f, market().iloc[:0], "support")


def test_decision_fields_exclude_realized_prices_and_fills():
    f = panel()
    future = f.assign(auction=20, lots=0, close=25, qty=10000, reward=0.15)
    for mode in repair.MODES:
        a = repair.tilt(f, market(), mode)
        b = repair.tilt(future, market(), mode)
        pd.testing.assert_series_equal(a.budget_fraction, b.budget_fraction)
    for clock in repair.CLOCKS:
        x = value.features(f.assign(budget=1e5), clock, market())
        pd.testing.assert_frame_equal(x, value.features(future.assign(budget=1e5), clock, market()))
    with pytest.raises(ValueError, match="label cutoff"):
        value.sample(f.assign(end_date=pd.Timestamp("2025-01-01")), "57", 2025)


def seats():
    base = panel()
    top = base.drop(columns=["budget_cap", "budget_fraction", "position"]).assign(
        ts_code=list("fghij"), slot=-35, required=18, mean=[0.011, 0.010, 0.001, 0, 0]
    )
    ref = value.replace(base, top.assign(edge=top["mean"]), "edge18_50")
    keys = pd.MultiIndex.from_frame(pd.concat([base.iloc[-1:], top])[["date", "ts_code"]])
    pred = pd.DataFrame(
        {"value": [0.001, -0.005, 0.01, 0.002, 0.002, 0.001], "used": 0.9, "downside": 0.01}, index=keys
    )
    return base, top, ref, pred


def test_veto_restores_original_and_cash_is_not_redistributed():
    args = seats()
    assert value.select(*args, "veto").ts_code.iloc[-1] == "e"
    assert value.select(*args, "value50").ts_code.iloc[-1] == "g"
    f = value.select(*args, "cash")
    assert f.ts_code.iloc[-1] == "f" and f.budget_fraction.iloc[-1] == 0
    for mode in repair.MODES:
        out = repair.tilt(f, market(), mode)
        assert out.budget_fraction.iloc[-1] == 0
        assert out.budget_fraction.sum() <= 0.8 + 1e-9


def test_strict_threshold_and_warmup():
    base, top, ref, pred = seats()
    pred["value"] = 0.0
    pred.iloc[1, 0] = 0.0025
    assert value.select(base, top, ref, pred, "value25").ts_code.iloc[-1] == "e"
    pred.iloc[1, 0] = 0.00251
    assert value.select(base, top, ref, pred, "value25").ts_code.iloc[-1] == "f"
    for mode in value.MODES[1:]:
        f = value.select(base, top.assign(mean=np.nan), base, pred.iloc[:0], mode)
        assert f.ts_code.tolist() == list("abcde")
        assert f.budget_fraction.sum() == pytest.approx(1)
