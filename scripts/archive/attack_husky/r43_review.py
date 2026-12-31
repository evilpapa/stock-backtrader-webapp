"""Verify locked individual and joint strategies with continuous and controlled budgets."""

import json
import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r35_review import YEARS
from scripts.archive.attack_husky.r37_review import STAGES
from scripts.archive.attack_husky.r40_develop import nav_at
from scripts.archive.attack_husky.r42_develop import execute, inputs
from scripts.attack_husky.r42_repair import DEST, PRIOR, state, tilt
from scripts.attack_husky.r43_value import predict, select
from src.atomic_file import atomic_file_batch

ARMS = ("r37", "r42", "r43", "joint")


def chosen(group):
    return json.loads((DEST / (group + ".json")).read_text())["chosen"]


def review(stage):
    clock = STAGES[stage]
    directory = DEST / "recovery" / stage
    years = [2026] if stage == "recent" else YEARS
    book, mkt, fc, base, scored, ref = inputs(years, clock, directory)
    policy = chosen("r42")
    market = state(clock)
    seat = select(base, scored, ref, predict(base, scored, clock), chosen("r43"))
    arms = {"r37": ref, "r42": tilt(ref, market, policy), "r43": seat, "joint": tilt(seat, market, policy)}
    settings = {}
    if stage == "capital5m":
        settings = {"capital": 5000000}
    elif stage == "pressure":
        settings = {"participation": 0.05, "slip": 30, "buy_impact": 10}
    rows = []
    for arm, picks in arms.items():
        rows.append(execute(book, mkt, fc, directory, picks, stage, arm, **settings))
    if stage == "full":
        nav = nav_at(PRIOR / "full" / "r37")
        budget = np.minimum(nav.nav / 2, nav.cash).shift(1, fill_value=500000)
        for arm in ("r42", "r43"):
            picks = arms[arm]
            controlled = picks.assign(budget_cap=picks.date.map(budget) * picks.budget_fraction)
            # Keep the exogenous ticket caps binding without magnifying cash roundoff.
            reserve = 100_000_000
            execute(book, mkt, fc, directory, controlled, "fixed", arm, capital=reserve)
            ledger = nav_at(DEST / "fixed" / arm)
            available = np.minimum(ledger.nav / 2, ledger.cash).shift(1, fill_value=reserve / 2)
            if (available < budget).any():
                raise ValueError("Counterfactual reserve constrained daily budget")
    with atomic_file_batch(DEST) as files:
        pd.DataFrame(rows).to_csv(files.path("review_" + stage + ".csv"), index=False)


if __name__ == "__main__":
    review(sys.argv[1])
