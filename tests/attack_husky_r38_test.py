"""Causality and execution boundaries for multi-clock auction research."""

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")
from scripts.attack_husky.r38_replay import orders
from scripts.attack_husky.r39_calibrate import adjusted, calibrate
from scripts.archive.attack_husky.r39_review import check_scores
from scripts.attack_husky_panel import KEY


def history():
    calendar = pd.bdate_range("2025-09-01", periods=65)
    return calendar, pd.DataFrame(
        {
            "date": calendar,
            "ts_code": "a.SZ",
            "prob_jump": 0.32,
            "upper_jump": 0.02,
            "jump": 0.045,
            "gap": -0.05,
        }
    )


def test_rolling_calibration_uses_only_previous_60_sessions():
    days, df = history()
    result = calibrate(df, days)
    assert result.loc[19, "prob_cal"] == 0.32
    assert result.loc[20, "prob_cal"] == pytest.approx((20 + 32) / 120)
    assert result.loc[64, "prob_cal"] == pytest.approx((60 + 32) / 160)
    assert result.loc[64, "upper_cal"] == pytest.approx(0.02 + 0.025 * 60 / 160)
    changed = df.copy()
    changed.loc[60:, "jump"] = -0.5
    cols = ["prob_cal", "upper_cal"]
    pd.testing.assert_frame_equal(result.loc[:60, cols], calibrate(changed, days).loc[:60, cols])
    changed = df.copy()
    changed.loc[:3, "jump"] = -0.5
    pd.testing.assert_series_equal(result.loc[64, cols], calibrate(changed, days).loc[64, cols])
    with pytest.raises(ValueError):
        calibrate(df.drop(index=7), days)


def test_groups_and_missing_prints_do_not_contaminate_rate():
    days, df = history()
    other = df.assign(ts_code="a.SH", jump=-0.02)
    deep = df.assign(ts_code="b.SZ", gap=-0.08, jump=-0.1)
    frame = pd.concat([df.assign(jump=np.nan), other, deep], ignore_index=True)
    final = calibrate(frame, days).groupby("ts_code").tail(1).set_index("ts_code")
    assert final.loc["a.SZ", "prob_cal"] == 0.32
    assert final.loc["a.SH", "prob_cal"] == pytest.approx(32 / 160)
    assert final.loc["b.SZ", "upper_cal"] < 0.02


def test_reprice_resets_old_wide_limit_and_caps_new_bid():
    data = pd.DataFrame(
        {
            "date": 1,
            "ts_code": list("abcd"),
            "limit": [10.8, 10.8, 10.2, 10.3],
            "slot": [-11, -35, -11, 4],
            "gap": [-0.07, -0.06, -0.05, -0.02],
            "indicative": 10.0,
            "ceiling_bid": 10.8,
            "jump": 0.035,
            "after_jump": 0.02,
        }
    )
    forecast = (
        data[KEY].assign(cal_price=10.0, prob_cal=[0.2, 0.25, 0.35, 0.8], upper_cal=0.11).set_index(KEY)
    )
    np.testing.assert_allclose(adjusted(data, forecast, "p35").limit, [10.2, 10.4, 10.8, 10.3])
    np.testing.assert_allclose(adjusted(data, forecast, "upper").limit, [10.8, 10.8, 10.8, 10.3])
    with pytest.raises(ValueError, match="Missing calibration"):
        adjusted(data, forecast.iloc[1:], "p35")


def test_joint_margin_is_strict_and_preserves_fifth_budget():
    base = pd.DataFrame(
        {
            "date": 1,
            "ts_code": list("abcde"),
            "position": range(1, 6),
            "budget_cap": np.inf,
            "budget_fraction": [0.12, 0.18, 0.21, 0.19, 0.3],
        }
    )
    top = pd.DataFrame({"date": [1], "required": 18, "ts_code": "f", "pooled": 0.01})
    assert orders(base, top, "strict").ts_code.iloc[-1] == "e"
    pick = orders(base, top.assign(pooled=0.01001), "strict")
    assert pick.ts_code.iloc[-1] == "f" and pick.budget_fraction.iloc[-1] == 0.3
    assert orders(base, top.assign(pooled=np.nan), "pooled").ts_code.iloc[-1] == "e"


def test_sell_score_coverage_includes_unfilled_tickets():
    days = pd.bdate_range("2025-01-02", periods=2)
    picks = pd.DataFrame({"date": [days[0]], "ts_code": "a.SH", "auction": 999})
    with pytest.raises(ValueError, match=r"T\+1"):
        check_scores(picks, days, {})
    assert check_scores(picks, days, {(days[1], "a.SH"): 0.0}) == 1
