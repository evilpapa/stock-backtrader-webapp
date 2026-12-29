"""Synthetic checks for venue boundaries and fixed-seat research."""

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")
from scripts.attack_husky.r34_clock import combine
from scripts.attack_husky.r34_route import route
from scripts.attack_husky.r35_history import medians, shortlist
from scripts.attack_husky.r35_seat import features, replace


def test_mix_excludes_late_sz_and_recomputes_cross_section():
    late = pd.DataFrame({"date": [1, 1], "ts_code": ["a.SH", "b.SZ"], "gap": [0.02, 0.91], "age": [1.0, 0.0]})
    early = late.assign(gap=[0.0, -0.02])
    result = combine(late, early, "mix")
    late.loc[1, ["gap", "age"]] = [-0.9, 42.0]
    pd.testing.assert_frame_equal(result, combine(late, early, "mix"))
    np.testing.assert_allclose(result.gap_relative, [0.02, -0.02])
    np.testing.assert_allclose(result.age, [1.0, 3.0])
    with pytest.raises(ValueError):
        combine(late, early, "late")


def test_incomplete_history_never_includes_current_session():
    days = pd.date_range("2024-01-01", periods=21)
    values = pd.DataFrame(1.0, index=days, columns=list("abcd")).rename_axis("date")
    for name, count in zip("abcd", [0, 2, 5, 6], strict=True):
        values.loc[days[:count], name] = np.nan
    values.iloc[-1] = 9999
    series = values.stack(future_stack=True).dropna()
    median, count = medians(series, days)
    np.testing.assert_equal(count.iloc[-1].to_numpy(), [20, 18, 15, 14])
    np.testing.assert_allclose(median.iloc[-1], [1.0, 1.0, 1.0, np.nan])
    with pytest.raises(ValueError, match="calendar"):
        medians(series.drop(index=days[1], level=0), days)


def test_venue_routing_preserves_ceiling_and_capital():
    base = pd.DataFrame(
        {
            "date": 1,
            "ts_code": ["a.SH", "b.SZ", "c.SZ", "d.SH"],
            "slot": [-12, -11, 1, 2],
            "limit": [9.0, 9.0, 10.0, 10.0],
            "pred_price": 10.0,
            "ceiling_bid": 10.08,
            "budget_fraction": 0.25,
            "volatility": 0.06,
        }
    )
    np.testing.assert_allclose(route(base, "plus", "mix").limit, [10.08, 9, 10.08, 10])
    np.testing.assert_allclose(route(base, "cash", "mix").budget_fraction, [0.25, 0.1625, 0.1625, 0.25])
    assert route(base, "redistribute", "mix").budget_fraction.sum() == pytest.approx(1.0)


def test_seat_comparison_preserves_budget_and_excludes_holdings():
    base = pd.DataFrame(
        {
            "date": 1,
            "ts_code": list("abcde"),
            "position": range(1, 6),
            "budget_fraction": [0.1, 0.2, 0.2, 0.2, 0.3],
            "budget_cap": 1234,
        }
    )
    top = shortlist(
        pd.DataFrame(
            {
                "date": 1,
                "ts_code": list("afgh"),
                "available": [20, 20, 19, 15],
                "expected": [0.9, 0.01, 0.02, 0.03],
                "edge": [0.2, 0.005, 0.009, 0.011],
            }
        ),
        base,
    )
    for mode, code in [
        ("raw20", "e"),
        ("raw18", "g"),
        ("raw15", "h"),
        ("edge18_50", "g"),
        ("edge18_100", "e"),
        ("edge15_100", "h"),
    ]:
        out = replace(base, top, mode)
        assert out.ts_code.tolist() == list("abcd" + code)
        np.testing.assert_array_equal(out.budget_fraction, base.budget_fraction)
        assert out.budget_cap.eq(1234).all()
    assert replace(base, top.assign(edge=np.nan), "edge15_50").ts_code.tolist() == list("abcde")


def test_execution_outcomes_are_not_features():
    data = pd.DataFrame(
        {
            "ts_code": ["a.SZ"],
            "slot": -35,
            "gap": 0.0,
            "slope": 0.01,
            "ratio": 2.0,
            "imbalance": 0.2,
            "volatility": 0.03,
            "matched": 12345,
            "payoff": 0.01,
            "loss": 0.12,
            "star": False,
            "limit": 9.0,
            "indicative": 8.99,
        }
    )
    pd.testing.assert_frame_equal(
        features(data), features(data.assign(auction=100, lots=20, close=2, label=-1))
    )
