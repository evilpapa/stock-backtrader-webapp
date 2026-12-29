"""Evaluate only locked variants with a separate recovery directory per branch."""

import json
import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r35_review import YEARS
from scripts.attack_husky.r36_quote import DEST, OUT, load_book, market, run
from scripts.attack_husky.r37_capacity import proposals
from src.atomic_file import atomic_file_batch

STAGES = {"full": "57", "capital5m": "57", "recent": "57", "early": "54", "mixed": "mix", "pressure": "mix"}


def review(arm):
    if arm not in ("r36", "r37"):
        raise ValueError(arm)
    if arm == "r37":
        from scripts.attack_husky.r37_margin import score, select

        mode = json.loads((DEST / "margin.json").read_text())["chosen"]
    directory = DEST / "recovery" / arm
    book = load_book(YEARS, "mix", directory, expanded=arm == "r37")
    full = market(YEARS)
    recent = market([2026])
    rows = []
    for clock in ("57", "54", "mix"):
        base, new, signals = proposals(YEARS, clock)
        picks = base
        if arm == "r37":
            picks = select(base, score(base, new), mode)
        for stage, stamp in STAGES.items():
            if stamp != clock:
                continue
            mkt = recent if stage == "recent" else full
            sub = picks.loc[picks.date.isin(mkt[1].index)].reset_index(drop=True)
            options = {}
            if stage == "pressure":
                options = {"participation": 0.05, "slip": 30, "buy_impact": 10}
            elif stage == "capital5m":
                options = {"capital": 5000000}
            rows.append(run(book, sub, mkt, signals, stage, arm, directory, **options))
            if stage == "full":
                reference = OUT / "full/base/nav.csv" if arm == "r36" else DEST / "full/r36/nav.csv"
                nav = pd.read_csv(reference, index_col="date", parse_dates=True)
                budget = np.minimum(nav.cash, nav.nav / 2).shift().fillna(5e5)
                fixed = sub.assign(budget_cap=sub.date.map(budget) * sub.budget_fraction)
                run(book, fixed, mkt, signals, "fixed", arm, directory, capital=1e9)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path(arm + ".csv"), index=False)


if __name__ == "__main__":
    review(sys.argv[1])
