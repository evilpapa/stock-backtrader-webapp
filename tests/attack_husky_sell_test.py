"""Minute replay regressions for the optional LightGBM research environment."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")

from scripts.attack_husky_execution import Lot
from scripts.attack_husky.r05_sell import MINUTES, MinuteBook, allocate, schedule
from scripts.attack_husky.r07_ten import features


def test_10am_features_and_sell_trigger_cannot_see_later_minutes():
    prices = np.full((1, MINUTES), 10.0)
    volumes = np.full_like(prices, 10000.0)
    daily = pd.DataFrame(
        {"pre_close": [10.0], "open": [10.0]},
        index=pd.MultiIndex.from_tuples(
            [(pd.Timestamp("2025-01-02"), "000001.SZ")], names=["date", "ts_code"]
        ),
    )
    before = features(prices, volumes, prices * volumes, daily)
    quote = SimpleNamespace(pre_close=10.0, open=10.0, board20=False, weight=0.5, fast=False)
    original = schedule("take", 10000, quote, prices[0], 10.0, False)
    prices[0, 30:] = 10.95
    volumes[0, 30:] *= 5
    pd.testing.assert_frame_equal(before, features(prices, volumes, prices * volumes, daily))
    changed = schedule("take", 10000, quote, prices[0], 10.0, False)
    np.testing.assert_array_equal(original[:32], changed[:32])
    assert changed[32] == 10000 and original[32] < 10000
    quote.board20 = True
    np.testing.assert_array_equal(original, schedule("take", 10000, quote, prices[0], 10.0, False))


def test_minute_backlog_and_star_child_lots():
    target = np.array([0, 100, 300, 400, 500, 500])
    cap = np.array([500, 0, 100, 300, 100, 200])
    np.testing.assert_array_equal(allocate(target, cap, False), [0, 0, 100, 300, 100, 0])
    np.testing.assert_array_equal(allocate(target, cap, True), [0, 0, 0, 300, 0, 200])


def test_repeat_lots_share_same_minute_capacity():
    days = pd.bdate_range("2025-01-06", periods=3)
    book = MinuteBook([])
    prices = np.full(MINUTES, 10.0)
    capacities = np.zeros(MINUTES, dtype=int)
    capacities[118] = 500
    book.paths[days[2], "000001.SZ"] = (prices, prices, capacities, 10.0)
    picks = pd.DataFrame({"date": [days[1]], "ts_code": ["000001.SZ"]})
    plan = book.plan("morning", picks, pd.Series(1.0, index=days))
    quote = SimpleNamespace(weight=0.5, fast=False)
    one = plan(days[2], Lot("000001.SZ", days[0], 300, 10.0), quote)
    two = plan(days[2], Lot("000001.SZ", days[1], 300, 10.0), quote)
    assert one[0][2] == 300 and two[0][2] - one[0][2] == 200
    assert capacities.sum() == 500
