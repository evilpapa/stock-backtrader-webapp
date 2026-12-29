"""Offline checks of the installed paper decision and restart paths against the release ledgers."""

import numpy as np
import pandas as pd

from scripts.attack_husky_milestone_1 import (
    AUDIT_DIR,
    DEST,
    YEARS,
    check_reference,
    load_book,
    load_sell_signals,
    market,
    read_deep_pool,
    select_orders,
)
from scripts.attack_husky_panel import KEY
from scripts.attack_husky_paper_book import (
    CAPITAL,
    PortfolioState,
    check_models,
    close_day,
    decode,
    encode,
    instructions,
    shortlist,
)
from scripts.attack_husky.r12_path import DEST as PATH_ROOT
from scripts.attack_husky.r02_volume_data import ROOT, benchmark, records
from src.datahub.duckdb_frames import read_frame
from src.utils.attack_husky_live import load_frozen_models


def verify_entries():
    # Replay from the historical T-1 factors and cut-off quotes, without the opening match or daily outcome.
    models = load_frozen_models()
    expected = read_deep_pool([2026, "2026dec"], 57)
    daily = read_frame(ROOT / "panel2026_57.duckdb").loc[:, :"limit_count"].copy()
    daily["star"] = daily.ts_code.str.startswith("688")
    daily["hits"] = daily[["u1", "u2", "u3"]].sum(axis=1)
    daily["old_pool"] = daily.hits.gt(0) & daily.observations.eq(90)
    daily["pool"] = daily.hits.gt(0) | daily.rotation
    dates = benchmark().index
    ticks = records("auction", 2026, dates[dates >= "2025-11-01"])
    for suffix in ("54", "57"):
        matched = ticks["last" + suffix] * ticks["bid_size1" + suffix] * 100
        prior = matched.unstack().shift().rolling(20).median().stack(future_stack=True)
        daily["prior_matched_" + suffix] = prior.reindex(pd.MultiIndex.from_frame(daily[KEY])).to_numpy()
    paths = read_frame(PATH_ROOT / "paths2026.duckdb").groupby("date")
    candidates = daily.groupby("date")
    for date, pool in expected.groupby("date"):
        actual = shortlist(
            candidates.get_group(date), ticks.loc[date].reset_index(), paths.get_group(date), models
        )
        pd.testing.assert_frame_equal(
            actual[["ts_code", "slot", "payoff"]],
            pool[["ts_code", "slot", "payoff"]].reset_index(drop=True),
            check_dtype=False,
            atol=1e-12,
            rtol=0,
        )
        fields = ["ts_code", "position", "limit", "budget_fraction"]
        pd.testing.assert_frame_equal(
            select_orders(actual)[fields], select_orders(pool)[fields], check_dtype=False, atol=1e-12, rtol=0
        )
    print("Verified decision sessions", expected.date.nunique(), flush=True)


def verify_restarts():
    book = load_book(YEARS)
    quotes, index = market(YEARS)
    forecasts, _ = load_sell_signals(AUDIT_DIR, 57)
    pools = read_deep_pool(YEARS, 57)
    groups = pools.groupby("date")
    state = PortfolioState(CAPITAL, CAPITAL)
    frames, logs = [], []
    slices = 0
    for i, day in enumerate(index.index):
        days = index.index[: i + 1]
        picks = instructions(groups.get_group(day) if day in groups.indices else pools.iloc[:0], state)
        equity, orders = close_day(state, days, picks, quotes, book, forecasts)
        slices += orders.attrs["sell_slices"]
        frames.append(equity)
        logs.append(orders)
        state, _ = decode(encode(state, days), day)
    folder = DEST / "pay20"
    nav = pd.concat(frames)
    expected = pd.read_csv(folder / "base_nav.csv", index_col=0, parse_dates=True)
    pd.testing.assert_frame_equal(
        nav, expected[nav.columns], atol=1e-6, rtol=0, check_dtype=False, check_freq=False
    )
    ledger = pd.read_csv(folder / "orders.csv", parse_dates=["date", "entry"])
    pd.testing.assert_frame_equal(
        pd.concat(logs, ignore_index=True), ledger, atol=1e-6, rtol=0, check_dtype=False
    )
    stats = pd.read_csv(DEST / "comparison.csv").set_index("scenario").loc["base"]
    np.testing.assert_equal(slices, int(stats.sell_slices))
    print("Verified restarts, ledger rows and slices", len(nav), len(ledger), slices)


if __name__ == "__main__":
    check_models()
    check_reference(DEST / "pay20")
    verify_entries()
    verify_restarts()
