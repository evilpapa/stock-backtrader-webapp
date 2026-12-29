"""Choose the fifth seat from cash available at each auction and replay the resulting ledger."""

from functools import partial

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import RATE, recover, schedule
from scripts.attack_husky.r37_capacity import BUDGETS
from scripts.attack_husky.r42_repair import state, tilt
from scripts.attack_husky.r43_value import features
from scripts.attack_husky.r44_exit import adjustment, size
from scripts.attack_husky.r44_models import KEY, PRIOR
from scripts.attack_husky_execution import PortfolioState, simulate

RULES = ("r42", "joint", "budget", "margin25", "inside", "both", "short", "cap", "cap_budget")


def values(tickets, clock):
    frames = []
    market = state(clock)
    for year, rows in tickets.groupby(tickets.date.dt.year):
        if year == 2021:
            continue
        model = lgb.Booster(model_file=str(PRIOR / "models" / str(year) / "value.txt"))
        frame = rows[KEY].copy()
        for b in BUDGETS:
            x = features(rows.assign(budget=b), clock, market)
            frame[b] = model.predict(x, num_threads=3, validate_features=True)
        frames.append(frame)
    predictions = pd.concat(frames).set_index(KEY, verify_integrity=True)
    if not np.isfinite(predictions).all().all():
        raise ValueError("Missing value model")
    return predictions


def policies(base, scored, ref, clock, signals, method):
    original = base.sort_values(["date", "position"]).reset_index(drop=True)
    v = values(pd.concat([base[base.position.eq(5)], scored], ignore_index=True), clock)
    proposals = []
    for f in (ref, original):
        picks = size(tilt(f, state(clock), "liquid"), signals, method)
        proposals.append(picks.reset_index(drop=True))
    main, old = proposals
    pd.testing.assert_frame_equal(main[["date", "position"]], old[["date", "position"]])
    choices = {}
    for i in np.flatnonzero(main.slot.eq(-35)):
        current = main.iloc[i]
        prior = old.iloc[i]
        if current.position != 5 or prior.position != 5:
            raise ValueError("Unexpected substitution")
        choices[current.date] = (
            current.budget_fraction,
            prior.budget_fraction,
            current.matched,
            v.loc[(current.date, current.ts_code)].to_numpy(),
            v.loc[(current.date, prior.ts_code)].to_numpy(),
        )
    return main, old, choices


def veto(rule, batch, choice):
    fraction, original, matched, new, old = choice
    bid = batch * fraction
    ref = batch * original
    if rule == "joint":
        return new.mean() <= old.mean()
    if rule in ("inside", "both") and not BUDGETS[0] <= bid <= BUDGETS[-1]:
        return False
    if rule == "both" and not BUDGETS[0] <= ref <= BUDGETS[-1]:
        return False
    if rule == "short" and matched * 0.15 >= bid * 0.5:
        return False
    diff = np.interp(bid, BUDGETS, new) - np.interp(ref, BUDGETS, old)
    return diff < -0.0025 if rule == "margin25" else diff <= 0


def combine(main, old, days):
    return (
        pd.concat([main.loc[~main.date.isin(days)], old.loc[old.date.isin(days)]], ignore_index=True)
        .sort_values(["date", "position"])
        .reset_index(drop=True)
    )


def capped(frame):
    return frame.assign(budget_cap=np.minimum(frame.budget_cap, frame.matched * 0.15))


def trace(book, mkt, fc, policy, rule, method, options):
    main, old, choices = policy
    daily, index = mkt
    capital = options.get("capital", 1e6)
    account = PortfolioState(capital, capital)
    union = pd.concat([main, old], ignore_index=True).drop_duplicates(KEY)
    plan = book.plan(
        partial(schedule, batch="fee"),
        union,
        index,
        forecasts=fc[0],
        early_forecasts=fc[1],
        strict=True,
        adjust_target=adjustment(union, method),
    )
    # Simulate up to (but excluding) each possible switch. The plan retains the full exchange calendar.
    starts = sorted({0, *index.index.get_indexer(list(choices))})
    if starts[0] < 0:
        raise ValueError("Decision outside trading calendar")
    decisions = []
    cash = {}
    for start, stop in zip(starts, [*starts[1:], len(index)], strict=True):
        date = index.index[start]
        batch = min(account.cash, account.nav / 2)
        block = index.iloc[start:stop]
        sub = main.loc[main.date.isin(block.index)]
        if date in choices and veto(rule, batch, choices[date]):
            decisions.append(date)
            sub = pd.concat([old.loc[old.date.eq(date)], sub.loc[sub.date.ne(date)]], ignore_index=True)
        nav, _ = simulate(
            sub,
            daily,
            block,
            dynamic=True,
            weighted=True,
            commission_rate=RATE,
            stale_days=20,
            count=5,
            state=account,
            sell_plan=plan,
            **options,
        )
        cash.update(np.minimum(nav.cash, nav.nav / 2).shift(1, fill_value=batch).to_dict())
    if plan.missing_keys:
        return None
    chosen = combine(main, old, decisions)
    return chosen.assign(tracked_batch=chosen.date.map(cash), vetoed=chosen.date.isin(decisions))


def route(book, mkt, fc, directory, policy, rule, method, **options):
    if rule not in RULES:
        raise ValueError(rule)
    main, old, choices = policy
    if rule == "r42":
        return main
    if rule == "joint":
        return combine(main, old, [d for d, c in choices.items() if veto(rule, 0, c)])
    if rule == "cap":
        return capped(main)
    if rule == "cap_budget":
        policy = capped(main), capped(old), choices
    for _ in range(12):
        picks = trace(book, mkt, fc, policy, rule, method, options)
        if picks is not None:
            return picks
        recover(book, book.missing_keys, directory)
    raise ValueError("Unresolved capacity path")
