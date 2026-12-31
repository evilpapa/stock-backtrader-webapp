"""Recovery signals cannot use later L1 events, day bars, or execution outcomes."""

import numpy as np
import pandas as pd

from scripts.attack_husky.r29_repair import (
    BASE,
    EXTENDED,
    board,
    prior_features,
    rerank,
)
from scripts.archive.attack_husky.r31_clock import frozen


def test_window_excludes_buy_day_and_touch_twenty_one_days_back():
    dates = pd.bdate_range("2025-02-03", periods=22)
    idx = pd.MultiIndex.from_product([dates, ["600001.SH"]], names=["date", "ts_code"])
    frame = pd.DataFrame({"high": 10.0, "close": 10.0, "amount": 100.0}, index=idx)
    upper = pd.Series(11.0, index=idx)
    keys = idx.to_frame(index=False).tail(1)
    frame.iloc[[0, -1], 0] = 11
    before = prior_features(frame, upper, keys)
    assert before.recency.item() == 0 and before.fade.item() == 0
    frame.iloc[-1] = [900, 1, 10]
    pd.testing.assert_frame_equal(before, prior_features(frame, upper, keys))
    frame.iloc[-2, 0] = 11
    after = prior_features(frame, upper, keys)
    assert after.recency.item() == 1 and after.breaks.item() == 1
    assert np.isclose(after.fade.item(), 0.1)


def test_l1_cutoff_and_stale_rows():
    ticks = pd.DataFrame(
        {
            "md_time": [92001000, 92432000, 92448000, 92448001, 92451000, 92500000],
            "security_id": "000001.SZ",
            "last": [9.0, 9.1, 9.3, 8.0, 8.4, 10.0],
            "bid_size1": 10,
            "ask_size1": 10,
            "bid_size2": 2,
            "ask_size2": 0,
            "pre_close": 10.0,
            "min": 9.0,
            "max": 11.0,
        }
    )
    ticks["bid1"] = ticks["ask1"] = ticks["last"]
    actual = frozen(ticks)
    pd.testing.assert_frame_equal(actual, frozen(ticks.iloc[:3]))
    assert actual.last48.item() == 9.3 and actual.ticks.item() == 3
    assert np.isclose(actual.worst_gap.item(), -0.1)
    assert pd.isna(frozen(ticks.iloc[:2]).last48.item())


def test_board_routing_and_model_fields():
    assert list(board(pd.Series(["600001.SH", "002000.SZ", "300001.SZ", "688001.SH"]))) == [
        "SH",
        "SZ",
        "GEM",
        "STAR",
    ]
    assert not set(BASE + EXTENDED).intersection(
        {"auction", "lots", "close", "label", "target", "filled", "end_date"}
    )


def test_reordering_does_not_depend_on_execution():
    slot = np.arange(1, 11)
    pool = pd.DataFrame(
        {
            "date": pd.Timestamp("2026-01-05"),
            "ts_code": [f"60{i:04d}.SH" for i in slot],
            "slot": slot,
            "recency": slot,
            "fade": slot,
            "repair": slot,
            "slope": 0.0,
            "ratio": 1.0,
            "increment": 1.0,
            "interaction": 0.0,
            "limit": 12.0,
            "indicative": 10.0,
            "pred_price": 10.0,
            "pred_night": 0.0,
            "pred_downside": 0.0,
            "volatility": 0.02,
            "deep_ret": np.nan,
            "deep_sweet_ret": np.nan,
            "payoff": 0.005,
            "auction": 10.0,
            "close": 10.0,
            "lots": 100.0,
        }
    )
    for variant in ("history", "auction_flow", "joint"):
        fields = ["ts_code", "position", "budget_fraction", "limit"]
        pd.testing.assert_frame_equal(
            rerank(pool, variant)[fields],
            rerank(pool.assign(auction=1.0, lots=1.0, close=20.0), variant)[fields],
        )
