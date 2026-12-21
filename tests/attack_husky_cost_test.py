"""R22 regression tests: causal minute lock, per-fill fee accounting, and strict path gaps."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from scripts.attack_husky_execution import Lot, fees, order_size, simulate
from scripts.attack_husky.r17_exit import MINUTES, ExtendedMinuteBook, _apply_causal_lock


def test_fees_minimum_per_fill_and_commission_rate():
    date = pd.Timestamp("2023-06-01")
    # Buy side (no stamp tax): min ¥5 commission + transfer only.
    assert fees(1000.0, date, commission_rate=0.00025) == pytest.approx(5.0 + 1000.0 * 0.00001)
    # A per-minute vector charges the ¥5 minimum on every non-zero minute.
    minute = fees(np.array([1000.0, 1000.0, 0.0]), date, sell=True, commission_rate=0.00025)
    assert minute[0] == pytest.approx(5.0 + 1000.0 * (0.00001 + 0.001))
    assert minute[1] == pytest.approx(5.0 + 1000.0 * (0.00001 + 0.001))
    assert minute[2] == 0.0
    # Aggregating the same turnover into one fill undercharges the ¥5 minimums.
    assert minute.sum() > fees(2000.0, date, sell=True, commission_rate=0.00025)
    # Custom commission rate applies above the ¥5 floor.
    assert fees(1_000_000.0, date, commission_rate=0.0000854) == pytest.approx(
        1_000_000.0 * 0.0000854 + 1_000_000.0 * 0.00001
    )


def test_order_size_backward_compat_and_rate():
    legacy = np.floor((100000 - 5) / (1.00027 * 10.0) / 100) * 100
    assert order_size(10.0, 100000.0, False) == legacy
    assert order_size(10.0, 100000.0, False, 0.0000854) >= order_size(10.0, 100000.0, False)


def test_causal_lock_uses_prior_close():
    quote = SimpleNamespace(pre_close=10.0, board20=False, open=10.0)
    lim_up = 10.95
    take_thr = 10.90
    close = np.full(MINUTES, 10.0)
    close[5] = 11.0  # minute 5 seals at limit-up
    base = np.full(MINUTES, 100, dtype=np.int64)
    base[5:] = 200
    out = _apply_causal_lock(base, 1000, quote, close, lim_up, take_thr)
    assert out[4] == 100
    # Minute 5 is decided by close[4] == 10.0, not minute 5's own LU close.
    assert out[5] == 200

    # Break-board timing stays t+2: break at minute 6 -> clear at 8.
    close2 = np.full(MINUTES, 10.0)
    close2[5] = 11.0
    close2[6] = 10.0
    out2 = _apply_causal_lock(base, 1000, quote, close2, lim_up, take_thr)
    assert out2[7] == 200
    assert out2[8] == 1000


def _single_pick_world():
    d0 = pd.Timestamp("2023-06-01")
    d1 = pd.Timestamp("2023-06-02")
    d2 = pd.Timestamp("2023-06-05")
    index = pd.Series([1.0, 1.0, 1.0], index=pd.DatetimeIndex([d0, d1, d2]))
    picks = pd.DataFrame(
        {
            "date": [d0],
            "ts_code": ["600000"],
            "limit": [10.0],
            "auction": [9.9],
            "lots": [1000],
            "star": [False],
            "close": [10.0],
        }
    )
    exits = pd.DataFrame(
        {
            "date": [d1, d2],
            "ts_code": ["600000", "600000"],
            "close": [10.5, 10.5],
            "pre_close": [10.0, 10.0],
            "am": [10.2, 10.2],
            "pm": [10.4, 10.4],
            "am_cap": [5000, 5000],
            "pm_cap": [5000, 5000],
            "weight": [0.5, 0.5],
            "fast": [False, False],
        }
    ).set_index(["date", "ts_code"])
    return picks, exits, index, d0, d1


def _slice_sell_plan(date, lot, quote):
    # Sell the whole lot in 100-share minute slices so every non-zero minute is
    # its own commissionable order (min ¥5 per slice).
    fills = np.full(lot.qty // 100, 100)
    prices = np.full(len(fills), 10.0)
    return [("am", lot.qty, lot.qty, 10.0, (fills, prices))]


def test_simulate_per_minute_fees():
    picks, exits, index, _, d1 = _single_pick_world()
    _, log = simulate(picks, exits, index, sell_plan=_slice_sell_plan, slip=0, count=1)
    sells = log[log.side == "am"]
    assert len(sells) == 1
    row = sells.iloc[0]
    assert row.shares == 15000
    assert row.gross == pytest.approx(150000.0)
    expected = float(fees(np.full(150, 1000.0), d1, True, 0.00025).sum())
    assert row.fees == pytest.approx(expected)
    # Per-minute ¥5 minimums must exceed the single aggregated fill charge.
    assert expected > float(fees(150000.0, d1, True, 0.00025))


def test_simulate_commission_rate_applies_to_buy_and_sell():
    picks, exits, index, d0, d1 = _single_pick_world()
    _, log_default = simulate(picks, exits, index, sell_plan=_slice_sell_plan, slip=0, count=1)
    _, log_cheap = simulate(
        picks, exits, index, sell_plan=_slice_sell_plan, slip=0, count=1, commission_rate=0.0000854
    )
    buy_default = log_default[log_default.side == "buy"].iloc[0]
    buy_cheap = log_cheap[log_cheap.side == "buy"].iloc[0]
    assert buy_cheap.fees < buy_default.fees
    assert buy_cheap.fees == pytest.approx(float(fees(buy_cheap.gross, d0, commission_rate=0.0000854)))
    sell_cheap = log_cheap[log_cheap.side == "am"].iloc[0]
    assert sell_cheap.fees == pytest.approx(float(fees(np.full(150, 1000.0), d1, True, 0.0000854).sum()))


def test_strict_missing_path_no_fallback():
    d0 = pd.Timestamp("2023-06-01")
    d1 = pd.Timestamp("2023-06-02")
    d2 = pd.Timestamp("2023-06-05")
    index = pd.Series([1.0, 1.0, 1.0], index=pd.DatetimeIndex([d0, d1, d2]))
    picks = pd.DataFrame({"date": [d0], "ts_code": ["600000"]})

    book = object.__new__(ExtendedMinuteBook)
    book.paths = {
        (d1, "600000"): (
            np.full(MINUTES, 10.0),
            np.full(MINUTES, 10.0),
            np.full(MINUTES, 10000),
            np.full(MINUTES, 10.0),
        )
    }

    plan = book.plan("flip10", picks, index, strict=True)
    lot = Lot("600000", d0, 1000, 10.0)
    quote = SimpleNamespace(close=10.5, pre_close=10.0)

    # Missing minute path must hold, not fall back to the two-stage exit.
    assert plan(d2, lot, quote) == []
    assert (d2, "600000") in plan.missing_keys
    assert len(book.missing_keys) == 1

    # Non-strict keeps the legacy fallback (None -> simulate's two-stage default).
    loose = book.plan("flip10", picks, index, strict=False)
    assert loose(d2, lot, quote) is None
    assert len(book.missing_keys) == 0
