"""Rebuild the 2026 year-end R33, R36 and three-clock R38 training rows for milestone-2."""

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky import (
    r33_expand,
    r34_clock,
    r35_history,
    r36_quote,
    r37_capacity,
    r38_clock,
    r40_risk,
)
from scripts.attack_husky import r33_universe as touch
from scripts.attack_husky import r36_jump as jump
from scripts.attack_husky.r02_volume import eligible_panel
from scripts.attack_husky.r02_volume_data import quote_panel
from scripts.attack_husky.r04_repair_bars import price_minutes
from scripts.attack_husky.r12_path import extract
from scripts.attack_husky_milestone_1 import select_orders
from scripts.attack_husky_panel import KEY, daily_signals, execution
from scripts.attack_husky_year_data import MINUTES_ROOT, market_history
from src.datahub.intraday_windows import execution_bars, execution_windows


def jump_predictions(rows, stamp, year):
    directory = jump.DEST / "models" / f"{year}_{stamp}"
    out = rows[KEY + ["price"]].rename(columns={"price": "jump_price"})
    for name in jump.TARGETS:
        model = lgb.Booster(model_file=str(directory / f"{name}.txt"))
        out[name] = model.predict(rows[model.feature_name()], num_threads=3, validate_features=True)
    return out.set_index(KEY, verify_integrity=True)


def ticket_labels(pool, alternatives, predictions, days, ticks, sales, year):
    """Reconstruct both candidate sets before applying the T+1 price and capacity labels."""
    anchor = select_orders(pool.assign(ceiling_bid=pool.limit))
    top = r35_history.shortlist(alternatives, anchor)
    top = top.join(ticks[["auction", "lots"]], on=KEY).join(sales[["close"]], on=KEY)
    joint = pd.concat([pool, top], ignore_index=True).drop_duplicates(KEY)
    tomorrow = days.to_series().shift(-1)
    requested = joint[KEY].assign(date=joint.date.map(tomorrow))
    raw = execution_bars(MINUTES_ROOT, year, requested)
    code = sales.index.get_level_values("ts_code")
    fallback = (
        np.floor(sales.pre_close * np.where(code.str.startswith(("688", "30")), 80, 90) + 0.500001) / 100
    )
    floor = ticks.min57.reindex(sales.index).fillna(fallback)
    bars = price_minutes(raw, floor.rename("floor")).sort_values(KEY + ["minute"])
    if not np.array_equal(bars.minute, np.tile(np.arange(r37_capacity.MINUTES), len(requested))):
        raise ValueError("Incomplete milestone-2 minute grid")

    # R37 keeps the original sell breadth on overlap and uses the expanded one only for new names.
    forecasts = (
        pd.concat(
            [r33_expand.sales(frame, days, bars, sales, year) for frame in (pool, joint)], ignore_index=True
        )
        .drop_duplicates(KEY)
        .set_index(KEY)
        .forecast
    )
    fifth = pd.concat([anchor[anchor.position.eq(5)], top[top.required.eq(18)]], ignore_index=True)
    tickets = r36_quote.quote(fifth, predictions, "prob")
    tickets["end_date"] = tickets.date.map(tomorrow)
    keys = pd.MultiIndex.from_arrays([tickets.end_date, tickets.ts_code], names=KEY)
    if keys.has_duplicates or not np.isfinite(forecasts.reindex(keys)).all():
        raise ValueError("Invalid T+1 sales")
    paths = r37_capacity.arrays_from_bars(bars, keys)
    quotes = sales.assign(board20=code.str.startswith(("30", "688"))).reindex(keys)
    contexts = [(row, paths[k], forecasts[k]) for row, k in zip(quotes.itertuples(), keys, strict=True)]
    return pd.concat([r38_clock.targets(tickets, b, contexts) for b in r38_clock.BUDGETS], ignore_index=True)


def training_tail(root, days, models):
    """Include one already-archived signal as a boundary check, then 11/30 through 12/30."""
    year = days[-1].year
    history, index, ticks = market_history(root, year, days[-1], lookback=len(days) + 60)
    if not index.loc[days[0] :].index.equals(days):
        raise ValueError("Index disagrees with training calendar")
    history = history.loc[history.index.get_level_values("ts_code").str.startswith(("00", "30", "60", "688"))]
    minute = execution_windows(MINUTES_ROOT, year).set_index(KEY, verify_integrity=True)
    if not minute.bars.groupby(level="date").max().reindex(days).eq(201).all():
        raise ValueError("Incomplete minute archive")
    sales = execution(history, minute, ticks, year)
    signals = daily_signals(history, index, year, volume_study=True).loc[days[0] : days[-2]]
    signal_days = ticks.index.get_level_values("date").unique()
    prior = touch.prior(history, ticks.max57, index.index, year).loc[days[0] : days[-2]]
    strict = (
        touch.quotes(prior, ticks, 57).join(ticks[["auction", "lots"]]).join(sales[["close"]]).reset_index()
    )
    strict["end_date"] = strict.date.map(days.to_series().shift(-1))
    result = {"touch": touch.training_rows(strict, sales, index)}

    panels, touch_panels, jumps = {}, {}, {}
    raw = ticks.loc[days[0] :].reset_index()
    for stamp in (54, 57):
        rows = jump.training_rows(raw, sales[["close"]], str(stamp))
        if stamp == 57:
            result["jump"] = rows
        jumps[str(stamp)] = jump_predictions(rows, stamp, year)
        data = quote_panel(signals, ticks, sales, stamp).reset_index().replace([np.inf, -np.inf], np.nan)
        panels[stamp] = eligible_panel(data.sort_values(KEY).reset_index(drop=True))
        touch_panels[stamp] = r35_history.quote_panel(prior, ticks, stamp, signal_days).reset_index()
    jumps["mix"] = pd.concat(
        [
            jumps[c].loc[jumps[c].index.get_level_values("ts_code").str.endswith(venue)]
            for c, venue in (("57", ".SH"), ("54", ".SZ"))
        ],
        verify_integrity=True,
    )
    paths = pd.concat(
        [extract((day, tuple(g.ts_code))) for day, g in panels[57].groupby("date")], ignore_index=True
    )
    if not days[:-1].isin(paths.date).all():
        raise ValueError("Missing pre-auction paths")
    for clock in r38_clock.CLOCKS:
        data = r34_clock.combine(panels[57], panels[54], clock)
        pool = r34_clock.shortlist(data, paths, year, panels[54], clock)
        panel = r35_history.clock_panel(touch_panels, prior, ticks, clock)
        candidates = r35_history.predict(panel, {n: models[n] for n in touch.TARGETS})
        result[clock] = ticket_labels(pool, candidates, jumps[clock], days, ticks, sales, year)
        breadth = r40_risk.breadth(ticks.reset_index(), clock)
        state = r40_risk.market_state(breadth, index.loc[signal_days])
        result["state_" + clock] = state.loc[days[0] :]
        print("Rebuilt", clock, len(result[clock]), flush=True)
    return result
