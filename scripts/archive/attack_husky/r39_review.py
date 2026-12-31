"""Reproduce R37 and run frozen challenger ledgers, including exogenous fixed budgets."""

import sys
from itertools import pairwise

import numpy as np
import pandas as pd

from scripts.attack_husky.r35_review import YEARS
from scripts.archive.attack_husky.r37_review import STAGES
from scripts.attack_husky.r38_replay import (
    CLOCKS,
    DEST,
    PRIOR,
    execute,
    history_book,
    market,
    orders,
    proposals,
    score,
    selected,
)
from scripts.attack_husky.r39_calibrate import adjusted, calibration
from src.atomic_file import atomic_file_batch


def check_scores(picks, dates, forecasts):
    active = picks[picks.date.dt.year.gt(2021)]
    keys = zip(active.date.map(dict(pairwise(dates))), active.ts_code, strict=True)
    if not all(np.isfinite(forecasts.get(k, np.nan)) for k in keys):
        raise ValueError("T+1 prediction missing")
    return len(active)


def assert_ledger(stage):
    for file in ("nav", "orders", "trades"):
        old = pd.read_csv(PRIOR / stage / "r37" / (file + ".csv"))
        replay = pd.read_csv(DEST / stage / "r37" / (file + ".csv"))
        pd.testing.assert_frame_equal(old, replay, atol=1e-6, rtol=0)


def review(clock):
    if clock not in CLOCKS:
        raise ValueError(clock)
    directory = DEST / "recovery" / f"review_{clock}"
    base, top, fc = proposals(YEARS, clock)
    scored = score(base, top, clock)
    seats = orders(base, scored, selected("r38"))
    prices = adjusted(seats, calibration(clock), selected("r39"))
    arms = {"r37": orders(base, scored, "r37"), "r38": seats, "r39": prices}
    book = history_book(YEARS, clock, directory)
    full = market(YEARS)
    rows = []
    for stage, stamp in STAGES.items():
        if stamp != clock:
            continue
        mkt = market([2026]) if stage == "recent" else full
        options = {}
        if stage == "pressure":
            options = {"participation": 0.05, "slip": 30, "buy_impact": 10}
        if stage == "capital5m":
            options = {"capital": 5e6}
        for mode, frame in arms.items():
            sub = frame[frame.date.isin(mkt[1].index)].reset_index(drop=True)
            checked = check_scores(sub, mkt[1].index, fc[0])
            row = execute(book, sub, mkt, fc, stage, mode, directory, **options)
            rows.append({**row, "checked": checked})
            if mode == "r37":
                assert_ledger(stage)
            elif stage == "full":
                prior = "r37" if mode == "r38" else "r38"
                nav = pd.read_csv(DEST / "full" / prior / "nav.csv", index_col="date", parse_dates=True)
                batch = np.minimum(nav.cash, nav.nav / 2).shift().fillna(500000)
                fixed = sub.assign(budget_cap=sub.date.map(batch) * sub.budget_fraction)
                execute(book, fixed, mkt, fc, "fixed", mode, directory, capital=1e9)
    with atomic_file_batch(DEST) as files:
        pd.DataFrame(rows).to_csv(files.path(f"review_{clock}.csv"), index=False)


if __name__ == "__main__":
    review(sys.argv[1])
