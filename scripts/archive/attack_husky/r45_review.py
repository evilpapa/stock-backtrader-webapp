"""Reproduce R42 and compare locked arms under six execution scenarios."""

import json
import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r35_review import YEARS
from scripts.archive.attack_husky.r37_review import STAGES
from scripts.archive.attack_husky.r40_develop import nav_at
from scripts.archive.attack_husky.r44_develop import load, run
from scripts.attack_husky.r44_exit import forecasts, size
from scripts.attack_husky.r44_models import DEST, PRIOR
from scripts.attack_husky.r45_budget import capped, combine, policies, route, veto
from src.atomic_file import atomic_file_batch

ARMS = ("r42", "r44", "r45", "joint")


def choice(group):
    return json.loads((DEST / (group + ".json")).read_text())["chosen"]


def fixed(common, anchor, policy, signals, method, rule):
    nav = nav_at(PRIOR / "full" / "r42")
    amount = np.minimum(nav.nav / 2, nav.cash).shift(1, fill_value=500000)
    main, old, choices = policy
    changed = [d for d, c in choices.items() if rule != "cap" and veto(rule, amount.at[d], c)]
    fifth = combine(main, old, changed)
    if rule in ("cap", "cap_budget"):
        fifth = capped(fifth)
    rows = []
    for arm, frame, exit_mode in [
        ("r44", size(anchor, signals, method), method),
        ("r45", fifth, "r42"),
        ("sell_only", main, method),
    ]:
        limit = frame.date.map(amount) * frame.budget_fraction
        picks = frame.assign(budget_cap=np.minimum(frame.budget_cap, limit))
        reserve = 100_000_000
        run(*common, picks, "fixed", arm, exit_mode, capital=reserve)
        ledger = nav_at(DEST / "fixed" / arm)
        available = np.minimum(ledger.nav / 2, ledger.cash).shift(1, fill_value=reserve / 2)
        if available.lt(amount).any():
            raise ValueError("Fixed ticket budget exceeded reserve")
        rows.append(
            {
                "arm": arm,
                "reserve": reserve,
                "end_nav": ledger.nav.iloc[-1],
                "min_buffer": (available - amount).min(),
            }
        )
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path("reserve.csv"), index=False)


def review(stage):
    clock = STAGES[stage]
    directory = DEST / "recovery" / stage
    years = [2026] if stage == "recent" else YEARS
    book, mkt, fc, base, scored, ref, anchor = load(years, clock, directory)
    common = book, mkt, fc, directory
    settings = {}
    if stage == "capital5m":
        settings = {"capital": 5000000}
    elif stage == "pressure":
        settings = {"participation": 0.05, "slip": 30, "buy_impact": 10}
    method, rule = choice("r44"), choice("r45")
    signals = forecasts(clock)
    policy = policies(base, scored, ref, clock, signals, "r42")
    combined = policies(base, scored, ref, clock, signals, method)
    rows = []
    for arm in ARMS:
        exit_mode = method if arm in ("r44", "joint") else "r42"
        if arm in ("r42", "r44"):
            picks = size(anchor, signals, exit_mode)
        else:
            plan = policy if arm == "r45" else combined
            picks = route(*common, plan, rule, exit_mode, **settings)
        rows.append(run(*common, picks, stage, arm, exit_mode, **settings))
    if stage == "full":
        fixed(common, anchor, policy, signals, method, rule)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path("review_" + stage + ".csv"), index=False)


if __name__ == "__main__":
    review(sys.argv[1])
