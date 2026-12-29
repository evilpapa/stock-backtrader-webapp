"""Incremental milestone-1 paper account. No broker, market connection or order submission."""

import hashlib
import json
from dataclasses import asdict
from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import RATE, schedule
from scripts.attack_husky_execution import Lot, PortfolioState, order_size, simulate
from scripts.attack_husky.r17_exit import sell_features
from scripts.attack_husky_milestone_1 import VERSION, select_orders
from scripts.attack_husky_panel import KEY
from src.datahub.duckdb_frames import file_sha256
from src.utils import attack_husky_live as live

CAPITAL = 1_000_000.0
MODEL_SHA = "7c16aee157317261cc25c1f8072e1330e1685ac15006de6f03d2256ac71ef1bb"


def check_models():
    paths = live.verify_frozen_models()
    manifest = "".join(f"{key}:{file_sha256(Path(path))}\n" for key, path in sorted(paths.items()))
    if hashlib.sha256(manifest.encode()).hexdigest() != MODEL_SHA:
        raise ValueError("milestone-1 model bundle changed")


def shortlist(premarket, frozen, path, models):
    pool = live.score_auction_shortlist(premarket, frozen, path, models)
    if pool.empty:
        raise ValueError("No valid auction candidates")
    for name in ("deep_ret", "deep_sweet_ret"):
        if name not in pool:
            pool[name] = np.nan
    return pool


def instructions(pool, state):
    if pool.empty:
        return pd.DataFrame(columns=KEY + ["budget_fraction", "budget_cap", "wanted"])
    picks = select_orders(pool)
    budget = np.minimum(min(state.cash, state.nav / 2) * picks.budget_fraction, picks.budget_cap)
    picks["wanted"] = order_size(picks.limit, budget, picks.star, RATE).astype(int)
    return picks


def predict_sell(previous, bars, quotes, model):
    """Keep the entire deduplicated T0 shortlist in the 10:00 cross-section."""
    if previous.empty:
        return {}
    prior = previous.drop_duplicates(KEY).copy()
    morning = bars.loc[bars.minute.lt(30) & bars.ts_code.isin(prior.ts_code)].sort_values(KEY + ["minute"])
    if len(morning) != 30 * len(prior) or not np.array_equal(
        morning.minute, np.tile(np.arange(30), len(prior))
    ):
        raise ValueError("Incomplete sell10 cross-section")
    keys = pd.MultiIndex.from_frame(morning.iloc[::30][KEY])
    if set(keys.get_level_values("ts_code")) != set(prior.ts_code) or keys.duplicated().any():
        raise ValueError("Invalid sell10 minute keys")
    prior["t1_date"] = morning.date.iloc[0]
    features = sell_features(morning, quotes.loc[keys], prior)
    scores = model.predict(features[model.feature_name()], num_threads=4)
    if not np.isfinite(scores).all():
        raise ValueError("Invalid sell10 prediction")
    return dict(zip(keys, scores, strict=True))


def close_day(state, days, picks, quotes, book, forecasts):
    """Advance the same simulation by one session. Unfilled lots retain their original entry dates."""
    today = days[-1]
    if not picks.date.eq(today).all() or not days.is_monotonic_increasing or not days.is_unique:
        raise ValueError("Invalid paper session dates")
    pending = [lot for lot in state.holdings if (today, lot.code) in quotes.index]
    for lot in pending:
        key = today, lot.code
        if key not in book.paths or lot.bought not in days[:-1]:
            raise ValueError(f"Missing minute path or entry date for {key}")
        if lot.bought == days[-2] and today.year >= 2022 and not np.isfinite(forecasts.get(key, np.nan)):
            raise ValueError(f"Missing T+1 forecast for {key}")
    # No new T+1 paths are due for today's buys. The calendar still determines age for every old lot.
    calendar = pd.DataFrame(index=days)
    plan = book.plan(
        partial(schedule, batch="fee"), picks.iloc[:0], calendar, forecasts=forecasts, strict=True
    )
    equity, orders = simulate(
        picks,
        quotes,
        calendar.tail(1),
        state=state,
        count=5,
        weighted=True,
        stale_days=20,
        commission_rate=RATE,
        sell_plan=plan,
        participation=0.15,
        slip=15,
    )
    if book.missing_keys:
        raise ValueError("Incomplete minute ledger")
    if not np.array_equal(orders.loc[orders.side.eq("buy"), "wanted"], picks.wanted):
        raise ValueError("Opening instructions changed")
    return equity, orders


def encode(state, days):
    lots = [dict(asdict(lot), bought=lot.bought.date().isoformat()) for lot in state.holdings]
    return json.dumps(
        {
            "version": VERSION,
            "cash": state.cash,
            "nav": state.nav,
            "holdings": lots,
            "days": days.strftime("%Y-%m-%d").tolist(),
        },
        allow_nan=False,
    )


def decode(payload, previous):
    data = json.loads(payload)
    days = pd.DatetimeIndex(data["days"])
    if data["version"] != VERSION or days.empty or days[-1] != pd.Timestamp(previous):
        raise ValueError("Paper version or previous session mismatch")
    lots = [Lot(**dict(item, bought=pd.Timestamp(item["bought"]))) for item in data["holdings"]]
    state = PortfolioState(data["cash"], data["nav"], lots)
    expected = state.cash + sum(lot.mark * lot.qty for lot in lots if lot.missing_days < 20)
    if (
        not np.isfinite(expected)
        or state.cash < -1e-6
        or not np.isclose(expected, state.nav, atol=1e-6, rtol=0)
    ):
        raise ValueError("Invalid paper balance")
    if any(lot.bought not in days or lot.qty <= 0 or lot.qty % 100 or not lot.mark > 0 for lot in lots):
        raise ValueError("Invalid paper holdings")
    return state, days
