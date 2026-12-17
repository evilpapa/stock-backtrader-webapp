"""Synthetic regression checks for the auction freeze and T+1 lot accounting."""

import numpy as np
import pandas as pd
import pytest

from scripts.attack_husky_execution import fees, simulate
from scripts.attack_husky_panel import KEY
from scripts.prepare_attack_husky import snapshots


def test_future_auction_changes_only_execution():
    ticks = pd.DataFrame(
        {
            "security_id": "000001.SZ",
            "md_time": [92400000, 92454000, 92457000, 92500000],
            "last": [10.0, 10.01, 10.02, 10.03],
            "pre_close": 10.0,
            "min": 9.0,
            "max": 11.0,
            "open": [0.0, 0.0, 0.0, 10.03],
            "total_volume_trade": [0, 0, 0, 500],
            "total_value_trade": [0, 0, 0, 501500],
            "bid_size1": 200,
            "ask_size1": 200,
            "bid_size2": 30,
            "ask_size2": 0,
        }
    )
    ticks["bid1"] = ticks["ask1"] = ticks["last"]
    before = snapshots(ticks)
    ticks.loc[3, ["open", "last", "total_volume_trade", "total_value_trade"]] = [9.0, 9.0, 900, 810000]
    after = snapshots(ticks)
    features = before.columns.difference(["auction", "lots", "value"])
    pd.testing.assert_frame_equal(before[features], after[features])
    assert before.last57.item() == 10.02 and before.last54.item() == 10.01
    assert before.auction.item() != after.auction.item()


def test_partial_fills_locked_exit_repeat_name_and_cash():
    days = pd.bdate_range("2025-01-06", periods=4)
    picks = pd.DataFrame(
        {
            "date": days[:3],
            "ts_code": "000001.SZ",
            "star": False,
            "limit": 10.05,
            "auction": [10.0, 10.0, 10.05],
            "lots": 20,
            "close": 10.0,
        }
    )
    exits = pd.DataFrame(
        {
            "date": days,
            "ts_code": "000001.SZ",
            "pre_close": 10.0,
            "close": 10.0,
            "am_cap": [0, 0, 200, 500],
            "pm_cap": [0, 0, 100, 500],
            "am": 10.0,
            "pm": 10.0,
            "fast": False,
            "weight": 0.5,
        }
    ).set_index(KEY)
    nav, log = simulate(picks, exits, pd.Series(1.0, index=days))
    buys = log[log.side == "buy"]
    sales = log[log.side != "buy"]
    assert buys.shares.tolist() == [300, 300, 0]
    assert (sales.date > sales.entry).all()
    assert sales.groupby("date").shares.sum().tolist() == [0, 300, 300]
    # Day three sells 100 shares from each lot in the morning and another
    # 100 from the oldest lot in the afternoon. Both lots still have stock.
    assert nav.overdue.tolist() == [0, 1, 2, 0]
    assert (log.cash >= 0).all() and nav.lots.iloc[-1] == 0
    assert np.isclose(nav.nav.iloc[-1], 1_000_000 - log.fees.sum() - 6000 * 0.0015)
    assert np.isclose(fees(10000.0, pd.Timestamp("2023-08-25"), True), 15.1)
    assert np.isclose(fees(10000.0, pd.Timestamp("2023-08-28"), True), 10.1)


def test_stale_haircut_does_not_create_cash_and_recovery_is_sellable():
    days = pd.bdate_range("2025-01-06", periods=4)
    index = pd.Series(1.0, index=days)
    picks = pd.DataFrame(
        [
            {
                "date": days[0],
                "ts_code": "000001.SZ",
                "star": False,
                "limit": 10.01,
                "auction": 10.0,
                "lots": 20,
                "close": 10.0,
            }
        ]
    )
    quote = {
        "date": days[-1],
        "ts_code": "000001.SZ",
        "pre_close": 10.0,
        "close": 10.0,
        "am_cap": 500,
        "pm_cap": 500,
        "am": 10.0,
        "pm": 10.0,
        "fast": True,
        "weight": 0.5,
    }
    exits = pd.DataFrame([quote]).set_index(KEY)
    nav, log = simulate(picks, exits, index, stale_days=2, buy_impact=10, dynamic=True)
    assert log.shares.tolist() == [300, 300]
    assert np.isclose(log.fees.iloc[0], 5 + 0.03 + 3)
    assert nav.cash.iloc[:3].nunique() == 1
    np.testing.assert_allclose(nav.nav - nav.cash, [3000, 3000, 0, 0])
    assert nav.lots.tolist() == [1, 1, 1, 0]
    assert np.isclose(nav.nav.iloc[-1], 1_000_000 - log.fees.sum() - 4.5)
    with pytest.raises(ValueError, match="count buys"):
        simulate(pd.concat([picks, picks.assign(ts_code="000002.SZ")]), exits, index, count=1)


def test_volume_features_do_not_depend_on_entry_day_bars():
    from scripts.attack_husky_panel import daily_signals

    days = pd.bdate_range("2025-01-06", periods=100)
    index = pd.Series(1.0, index=days)
    daily = pd.DataFrame(
        {
            "date": days,
            "ts_code": "000001.SZ",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.6,
            "pre_close": 10.0,
            "amount": 100.0,
            "turnover_rate": 1.0,
            "circ_mv": 100.0,
            "st": False,
            "large": 1.0,
            "net": 1.0,
            "vol": 100.0,
            "free_share": 20.0,
            "pe_ttm": 10.0,
            "turnover_rate_f": 2.0,
            "limit_hit": 0.0,
        }
    ).set_index(KEY)
    before = daily_signals(daily, index, 2025, volume_study=True)
    daily.loc[(days[-1], "000001.SZ"), ["vol", "amount", "pe_ttm", "close", "limit_hit"]] = [
        1e7,
        1e9,
        0,
        6,
        1,
    ]
    after = daily_signals(daily, index, 2025, volume_study=True)
    assert before.index[-1][0] == days[-1]
    pd.testing.assert_frame_equal(before, after)
