"""Synthetic causality probes for exposure controls and complete-list routing."""

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")
from scripts.attack_husky import r40_risk as risk
from scripts.archive.attack_husky.r41_fusion import combine, route_dates


def test_breadth_masks_the_missing_venue_packet():
    ticks = pd.DataFrame(
        {
            "ts_code": ["600001.SH", "000001.SZ"],
            "date": 1,
            "last54": [10.0, 9.0],
            "last57": [11.0, 12.0],
            "pre_close54": 10.0,
            "pre_close57": 10.0,
            "md_time54": 92454000,
            "md_time57": 92457000,
        }
    )
    expected = risk.breadth(ticks, "mix")
    assert expected.loc[1, "advance"] == 0.5 and expected.loc[1, "deep"] == 0.5
    ticks.loc[1, ["last57", "md_time57"]] = [0, 92500000]
    pd.testing.assert_frame_equal(expected, risk.breadth(ticks, "mix"))
    with pytest.raises(ValueError, match="Late"):
        risk.breadth(ticks, "57")


def test_market_state_excludes_current_close_and_future_panel():
    idx = pd.bdate_range("2025-02-01", periods=70)
    close = pd.Series(np.arange(100, 30, -1), index=idx)
    quotes = pd.DataFrame({"advance": 0.52, "deep": 0.04, "quotes": 100}, index=idx)
    quotes.loc[idx[-3], ["advance", "deep"]] = [0.1, 0.3]
    state = risk.market_state(quotes, close)
    assert state.iloc[-3].stress and state.iloc[-3].weak
    close.iloc[-3:] = 10000
    quotes.iloc[-2:] = 1.0
    pd.testing.assert_frame_equal(state.iloc[:-2], risk.market_state(quotes, close).iloc[:-2])
    with pytest.raises(ValueError, match="Missing"):
        risk.market_state(quotes.drop(index=idx[10]), close)


def portfolio():
    return pd.DataFrame(
        {
            "date": [1] * 5 + [2] * 5,
            "ts_code": list("abcde") * 2,
            "position": list(range(1, 6)) * 2,
            "slot": [1, 2, 3, 4, -35] * 2,
            "edge": [0.0, 0.0, 0.0, 0.0, 0.01, 0.0, 0.0, 0.0, 0.0, 0.011],
            "budget_fraction": 0.2,
            "payoff": np.arange(10),
            "loss": 0.25,
            "pred_night": 0.0,
            "limit": 10.0,
            "ceiling_bid": 11.0,
        }
    )


def test_drawdown_lags_and_exposure_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(risk, "DEST", tmp_path)
    idx = pd.bdate_range("2025-01-02", periods=2, name="date")
    pd.DataFrame({"stress": True, "weak": False}, index=idx).to_csv(tmp_path / "breadth_57.csv")
    state = risk.risk_inputs("57", pd.DataFrame({"drawdown": [-0.15, 0.0]}, index=idx))
    assert state.brake.tolist() == [False, True]
    state.index = [1, 2]
    for policy in risk.POLICIES:
        out = risk.allocate(portfolio(), state, policy)
        assert out.budget_fraction.max() <= 0.34
        assert out.groupby("date").budget_fraction.sum().le(1.0000001).all()
    np.testing.assert_allclose(
        risk.allocate(portfolio(), state, "drawdown").groupby("date").budget_fraction.sum(), [1, 0.4]
    )


def test_router_is_causal_and_selects_whole_portfolio():
    old = portfolio()
    fifth = old[old.position.eq(5)].set_index("date")
    state = pd.DataFrame({"weak": [True, False], "stress": [True, False]}, index=[1, 2])
    assert route_dates(fifth, state, "57", "edge").tolist() == ["r39", "r37"]
    assert route_dates(fifth, state, "mix", "clock").tolist() == ["r39", "r39"]
    assert route_dates(fifth, state, "57", "stress32").tolist() == ["r32", "r37"]
    frames = {"r37": old, "r39": old.assign(limit=10.5)}
    out = combine(frames, state, "57", "edge", "trend")
    assert out.limit.tolist() == [10.5] * 5 + [10.0] * 5
    np.testing.assert_allclose(out.groupby("date").budget_fraction.sum(), [0.7, 1])
    frames["r37"] = old.assign(auction=13, close=99, lots=0)
    again = combine(frames, state, "57", "edge", "trend")
    for col in ("date", "ts_code", "route", "limit", "budget_fraction"):
        pd.testing.assert_series_equal(out[col], again[col])
