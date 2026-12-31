"""Re-run frozen R37 and assess adjusted sizing, routing and fixed daily counterfactuals."""

import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r35_review import YEARS
from scripts.archive.attack_husky.r37_review import STAGES
from scripts.archive.attack_husky.r40_develop import (
    ARCHIVE,
    CLOCKS,
    DEST,
    allocate,
    execute,
    load_inputs,
    market,
    nav_at,
    risk_inputs,
    winner,
)
from scripts.archive.attack_husky.r41_fusion import alternatives, combine
from src.atomic_file import atomic_file_batch


def confirm(stage):
    for name in ("nav", "orders", "trades"):
        file = name + ".csv"
        observed = pd.read_csv(DEST / stage / "r37" / file)
        expected = pd.read_csv(ARCHIVE / stage / "r37" / file)
        pd.testing.assert_frame_equal(observed, expected, rtol=0, atol=1e-6)


def review(clock):
    if clock not in CLOCKS:
        raise ValueError(clock)
    directory = DEST / "recovery" / f"review_{clock}"
    book, full, frames, fc = load_inputs(YEARS, clock, directory)
    frames = alternatives(frames, clock)
    rows = []
    for stage, stamp in STAGES.items():
        if stamp != clock:
            continue
        mkt = market([2026]) if stage == "recent" else full
        settings = {}
        if stage == "pressure":
            settings = {"participation": 0.05, "slip": 30, "buy_impact": 10}
        elif stage == "capital5m":
            settings = {"capital": 5000000}
        shadow = nav_at(ARCHIVE / stage / "r37")
        risk = risk_inputs(clock, shadow)
        subset = {k: f.loc[f.date.isin(shadow.index)].reset_index(drop=True) for k, f in frames.items()}
        policy = winner("r40")
        portfolios = {
            "r37": allocate(subset["r37"], risk, "r37"),
            "r40": allocate(subset["r37"], risk, policy),
            "r41": combine(subset, risk, clock, winner("r41"), policy),
        }
        with atomic_file_batch(DEST / stage) as batch:
            risk.to_csv(batch.path("risk.csv"))
        for mode, picks in portfolios.items():
            rows.append(execute(book, mkt, fc, directory, picks, stage, mode, **settings))
            if mode == "r37":
                confirm(stage)
            elif stage == "full":
                reference = shadow if mode == "r40" else nav_at(DEST / stage / "r40")
                batch_budget = np.minimum(reference.cash, reference.nav / 2).shift(1, fill_value=500000)
                fixed = picks.assign(budget_cap=picks.date.map(batch_budget) * picks.budget_fraction)
                execute(book, mkt, fc, directory, fixed, "fixed", mode, capital=1e9)
    with atomic_file_batch(DEST) as files:
        pd.DataFrame(rows).to_csv(files.path(f"review_{clock}.csv"), index=False)


if __name__ == "__main__":
    review(sys.argv[1])
