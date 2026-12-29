"""Replay frozen combinations under venue delay and execution stress."""

import json
import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r30_review import verify_base
from scripts.attack_husky.r34_route import (
    OUT,
    anchor,
    book_for_clock,
    market,
    route,
    signals,
    simulate,
)
from src.atomic_file import atomic_file_batch

YEARS = range(2021, 2027)
STAGES = {"full": "57", "mixed": "mix", "pressure": "mix", "early": "54", "recent": "57"}


def review(group):
    choice = json.loads((OUT / "route.json").read_text())["chosen"]
    directory = OUT / "recovery" / group
    book = book_for_clock(YEARS, "mix", directory)
    modes = list(dict.fromkeys(["base", "deep_wide", choice]))
    if group == "expand":
        from scripts.attack_husky.r35_seat import extend, inputs, replace

        extend(book, YEARS)
        modes = [json.loads((OUT / "seat.json").read_text())["chosen"]]
    mkt = market(YEARS)
    rows = []
    for stage, clock in STAGES.items():
        if stage == "recent":
            mkt = market([2026])
        years = [2026] if stage == "recent" else YEARS
        base = anchor(years, clock)
        if group == "expand":
            original = route(base, choice, clock)
            top, fc = inputs(original, years, clock)
        else:
            fc = signals(years, clock)
        opts = {"participation": 0.05, "slip": 30, "buy_impact": 10} if stage == "pressure" else {}
        for mode in modes:
            if group == "expand":
                picks = replace(original, top, mode)
            else:
                picks = route(base, mode, clock)
            rows.append(simulate(book, picks, mkt, fc, stage, mode, directory, **opts))
            if mode == "base" and stage == "full":
                verify_base(pd.read_csv(OUT / stage / mode / "nav.csv", index_col="date", parse_dates=True))
            if stage == "full" and group == "expand":
                nav = pd.read_csv(OUT / stage / choice / "nav.csv", index_col="date", parse_dates=True)
                prev = nav.shift().fillna(1e6)
                budget = np.minimum(prev.nav / 2, prev.cash)
                fixed = picks.copy()
                fixed["budget_cap"] = np.minimum(
                    fixed.budget_cap, fixed.budget_fraction * fixed.date.map(budget)
                )
                if fixed.budget_cap.isna().any():
                    raise ValueError("Missing fixed budget")
                simulate(book, fixed, mkt, fc, "fixed", mode, directory, capital=1e9)
    with atomic_file_batch(OUT) as batch:
        pd.DataFrame(rows).to_csv(batch.path(group + ".csv"), index=False)


if __name__ == "__main__":
    if sys.argv[1] not in ("control", "expand"):
        raise ValueError("Expected control or expand")
    review(sys.argv[1])
