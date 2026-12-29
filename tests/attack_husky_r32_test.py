"""R32/33 order, market information and training boundaries."""

import numpy as np
import pandas as pd
import pytest

from scripts.attack_husky.r32_price import MODES, price
from scripts.attack_husky.r33_expand import replace_ticket, select_challengers
from scripts.attack_husky.r33_universe import FIELDS, prior


def picks():
    return pd.DataFrame(
        {
            "date": pd.Timestamp("2026-01-05"),
            "ts_code": [f"60000{i}.SH" for i in range(5)],
            "position": np.arange(1, 6),
            "slot": [1, 2, 3, -11, -12],
            "limit": [9.95, 10.0, 10.0, 9.18, 9.18],
            "ceiling_bid": 10.3,
            "pred_price": 10.0,
            "indicative": [9.9, 9.9, 10.0, 9.0, 9.0],
            "jump80": 0.035,
            "deep_q80": 0.035,
            "deep_ret_abs": 0.01,
            "payoff": 0.01,
            "loss": [0.15, 0.28, 0.41, 0.12, 0.35],
            "volatility": 0.02,
            "pred_downside": 0.0,
            "pred_night": 0.0,
            "auction": 10.0,
            "lots": 100.0,
            "close": 11.0,
        }
    )


def test_price_scenarios_and_caps():
    f = picks()
    np.testing.assert_allclose(price(f, "guarded").limit, [9.95, 10.0, 10.0, 9.36, 9.18])
    np.testing.assert_allclose(price(f, "adaptive").limit, [10.25, 10.0, 10.05, 9.36, 9.18])
    for mode in MODES:
        a = price(f, mode)
        b = price(f.assign(auction=2.0, lots=0.0, close=6.0), mode)
        pd.testing.assert_series_equal(a.limit, b.limit)
        assert a.limit.le(f.ceiling_bid).all()
        assert np.allclose(a.limit * 100, (a.limit * 100).round())
    with pytest.raises(ValueError):
        price(f, "typo")


def test_pool_challenge_uses_predictions_and_preserves_other_tickets():
    base = picks()
    pool = (
        base.iloc[:4]
        .copy()
        .assign(expected=[0.30, 0.02, 0.03, 0.01], jump=0.06, risk=0.2, gap=-0.08, gap_floor=0.0)
    )
    pool["ts_code"] = ["600000.SH", "600008.SH", "600009.SH", "600010.SH"]
    ranked = select_challengers(pool, base, pool.iloc[[2]])
    again = select_challengers(pool.assign(close=-1.0, auction=20.0, lots=0.0), base, pool.iloc[[2]])
    assert list(ranked.ts_code) == list(again.ts_code)
    assert ranked.set_index("group").at["outside", "ts_code"] == "600008.SH"
    result = replace_ticket(base, ranked, "all_dynamic")
    assert list(result.ts_code) == [*base.ts_code.iloc[:4], "600009.SH"]
    assert result.limit.iloc[-1] == 10.3 and result.budget_fraction.sum() <= 1.0000001
    assert select_challengers(pool.assign(expected=0.01), base, base).empty


def test_history_does_not_peek_at_current_or_future_sessions():
    days = pd.bdate_range("2025-10-01", periods=100)
    ix = pd.MultiIndex.from_product([days, ["600001.SH"]], names=["date", "ts_code"])
    d = pd.DataFrame(
        {
            "high": 10.0,
            "close": 10.0,
            "amount": 100.0,
            "pre_close": 10.0,
            "turnover_rate": 1.0,
            "circ_mv": 1.0,
            "st": False,
        },
        index=ix,
    )
    upper = pd.Series(11.0, index=ix)
    d.iloc[-3, 0] = 11.0
    before = prior(d, upper, days, 2026)
    assert before.index.get_level_values(0).min() == days[-2]
    d.iloc[-2:, 0] = 3.0
    d.iloc[-2:, 1] = 2.0
    upper.iloc[-2:] = 1.0
    after = prior(d, upper, days, 2026)
    pd.testing.assert_frame_equal(before.iloc[:1], after.iloc[:1])
    assert not set(FIELDS).intersection(
        {"auction", "lots", "end_date", "expected", "label", "close", "filled", "risk", "jump"}
    )
