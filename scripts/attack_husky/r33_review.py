"""R32–33 frozen replays. Run one arm per process with isolated minute recovery caches."""

import argparse

import numpy as np
import pandas as pd

from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r17_exit import load_sell_signals
from scripts.attack_husky.r23_batch_review import STRESSES, stress_picks
from scripts.attack_husky.r30_review import verify_base
from scripts.attack_husky.r32_price import DEST, baseline, book_for, price, run
from scripts.attack_husky.r33_expand import (
    choice,
    extended_book,
    inputs,
    replace_ticket,
)
from scripts.attack_husky_milestone_1 import YEARS
from src.atomic_file import atomic_file_batch


def review(arm):
    expand = arm == "expand"
    name = {"base": "base", "price": choice(field="best")}.get(arm)
    if expand:
        name = choice("expand", "best")
    directory = DEST / "recovery" / arm
    book = extended_book(YEARS) if expand else book_for(YEARS, directory)
    full = market(YEARS)
    recent = market([2026])
    rows = []
    closed = None
    for cutoff in (57, 54):
        original = baseline(YEARS, cutoff)
        if expand:
            entries, signals = inputs(YEARS, cutoff)
            picks = replace_ticket(price(original, choice()), entries, name)
        else:
            signals = load_sell_signals(cutoff=cutoff)
            picks = price(original, name)
        scenarios = ("base", "2026", "capital5m", "trim") if cutoff == 57 else ("early", "combined")
        for scenario in scenarios:
            mkt = recent if scenario == "2026" else full
            sub = picks[picks.date.isin(mkt[1].index)].reset_index(drop=True)
            if scenario == "trim":
                sub = stress_picks(sub, "trim", closed, None)
            row, nav, trades = run(
                book, sub, mkt, signals, scenario, name, directory=directory, **STRESSES[scenario]
            )
            rows.append(row)
            if scenario == "base":
                closed = trades
                if arm == "base":
                    verify_base(nav)
                if arm == "price":
                    # Exogenous ticket budgets from original NAV. Extra capital never enters the sizing rule.
                    frozen = pd.read_csv(
                        DEST / "base" / "base" / "nav.csv", index_col="date", parse_dates=True
                    )
                    batch = np.minimum(frozen.cash, frozen.nav / 2).shift().fillna(5e5)
                    fixed = sub.assign(budget_cap=sub.date.map(batch) * sub.budget_fraction)
                    run(book, fixed, mkt, signals, "fixed", name, directory=directory, capital=1e8)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path(f"review_{arm}.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=["base", "price", "expand"])
    review(parser.parse_args().arm)
