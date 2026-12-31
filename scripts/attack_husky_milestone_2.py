"""Frozen R42 + R44 + R45 decisions for the shared simulation wallet."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky import r35_history, r36_jump, r40_risk
from scripts.attack_husky.r23_batch import schedule
from scripts.attack_husky.r33_universe import TARGETS as TOUCH
from scripts.attack_husky.r33_universe import prior
from scripts.attack_husky.r35_seat import replace
from scripts.attack_husky.r36_quote import quote
from scripts.attack_husky.r37_capacity import BUDGETS
from scripts.attack_husky.r37_margin import compare
from scripts.attack_husky.r42_repair import tilt
from scripts.attack_husky.r43_value import features
from scripts.attack_husky.r44_exit import advance
from scripts.attack_husky.r45_budget import veto
from scripts.attack_husky_milestone_1 import select_orders
from scripts.attack_husky_panel import KEY
from src.datahub.duckdb_frames import file_sha256, frame_exists, read_frame
from src.utils import attack_husky_live as live

VERSION = "milestone-2"
STRATEGY = live.MILESTONE_2_STRATEGY_ID
ROOT = live.MILESTONE_2_STATE_DIR
START = "2026-12-30"
CAPITAL = 1_000_000
EXTRA = {
    **{n: f"r32/models/2026/{n}.txt" for n in TOUCH},
    **{n: f"r36/models/2026_57/{n}.txt" for n in r36_jump.TARGETS},
    "delta": "r36/margin/2026/delta.txt",
    "value": "r42/models/2026/value.txt",
}
MODEL_SHA = "5041c3e554d0b471fbfaa495d233cd475426f0cdf63ad2f6dc052d471c4551d4"
RELEASE_SHA = "9a36cd1d9cac81863feefe7eb4ef5cca52d48165237426d887eae1bb378faaf0"
HISTORY = ["max57", "last57", "bid_size157", "pre_close57", "md_time57"]


def load_models(day, keys):
    from scripts import attack_husky_rollover as rollover

    if keys == ("sell10",):
        # Carry exits must remain available even when a buy-side model is offline.
        return rollover.load_models(live.PAPER_STATE_DIR, day, keys)
    if pd.Timestamp(day).year == rollover.YEAR:
        from scripts.attack_husky_m2_rollover import annual_paths

        annual = annual_paths(ROOT, live.PAPER_STATE_DIR, day)
        requested = (*keys, *EXTRA) if "volume" in keys else keys
        return {k: lgb.Booster(model_file=str(annual[k])) for k in requested}
    paths = {
        k: live.DEFAULT_CACHE_DIR / v.format(year=2026) for k, v in {**live.MODEL_SPECS, **EXTRA}.items()
    }
    digest = hashlib.sha256(
        "".join(f"{k} {file_sha256(paths[k])}\n" for k in sorted(paths)).encode()
    ).hexdigest()
    if digest != MODEL_SHA:
        raise ValueError("milestone-2 model fingerprint mismatch")
    models = rollover.load_models(live.PAPER_STATE_DIR, day, keys)
    if "volume" in keys:
        models.update({k: lgb.Booster(model_file=str(paths[k])) for k in EXTRA})
    return models


def validate(args, day):
    from scripts import attack_husky_rollover as rollover

    if args.account != live.DEFAULT_SIM_ACCOUNT_ID or args.strategy != STRATEGY or args.capital != CAPITAL:
        raise ValueError("milestone-2 requires its own one-million simulation wallet")
    if (
        args.ledger.resolve() != live.DEFAULT_LEDGER_PATH.resolve()
        or args.state_dir.resolve() != ROOT.resolve()
    ):
        raise ValueError("milestone-2 requires the shared simulation ledger and isolated state")
    if (day < START and args.command not in {"status", "plan"}) or (
        args.enable_orders and args.command == "auction" and day > rollover.LAST_SESSION
    ):
        raise ValueError("Outside milestone-2 simulation dates")
    if args.model_year != 2026 or args.cache_dir.resolve() != live.DEFAULT_CACHE_DIR.resolve():
        raise ValueError("Unexpected milestone-2 model release")
    with live.PortfolioLedger.query_snapshot(args.ledger) as ledger:
        wallet = ledger.wallet(args.account, STRATEGY)
        if wallet["initial_cash"] != CAPITAL:
            raise ValueError("Incorrect milestone-2 allocation")


def auction_history(days):
    """Read the same normalized partitions as the main pool, preferring final annual archives."""
    root = live.DEFAULT_CACHE_DIR
    parts = []
    remaining = days
    paths = [root / f"auction{year}.duckdb" for year in days.year.unique()]
    paths.append(root / "volume/auction_dec.duckdb")
    for path in paths:
        if not frame_exists(path):
            continue
        frame = read_frame(path, columns=KEY + HISTORY)
        frame = frame.loc[frame.date.isin(remaining)]
        parts.append(frame)
        remaining = remaining.difference(frame.date)
    for date in remaining:
        path = root / "r22/auction_history" / f"{date:%Y%m%d}.duckdb"
        frame = read_frame(path, columns=KEY + HISTORY)
        if frame.empty or not frame.date.eq(date).all():
            raise ValueError(f"Wrong auction date {date}")
        parts.append(frame)
    ticks = pd.concat(parts, ignore_index=True)
    ticks = ticks[ticks.ts_code.str.startswith(("00", "30", "60", "688"))]
    if set(ticks.date) != set(days):
        raise ValueError("Incomplete market history")
    return ticks.set_index(KEY, verify_integrity=True).sort_index()


@dataclass
class Context:
    date: pd.Timestamp
    daily_symbols: set[str]
    touch: pd.DataFrame
    past: pd.DataFrame
    index: pd.Series


def context(day, daily, index, ticks):
    date = pd.Timestamp(day)
    days = index.index.append(pd.DatetimeIndex([date]))
    if len(index) < 90 or not days.is_monotonic_increasing or not days.is_unique:
        raise ValueError("Invalid milestone-2 calendar")
    signals = prior(daily, ticks.max57, days, date.year)
    signals = signals.loc[signals.index.get_level_values("date") == date]
    past = r40_risk.breadth(ticks.reset_index(), "57").tail(60)
    if list(past.index) != list(index.index[-60:]):
        raise ValueError("Missing prior auction session")
    window = ticks.loc[index.index[-20] :]
    amounts = (window.last57 * window.bid_size157 * 100).groupby(level="ts_code")
    signals = signals.reset_index()
    signals["available"] = signals.ts_code.map(amounts.count())
    signals["prior_matched_57"] = signals.ts_code.map(amounts.median()).where(signals.available.ge(15))
    return Context(date, set(daily.index.get_level_values("ts_code")), signals, past, index.tail(60))


def prepare(raw, signal_day, day):
    daily, index = live._load_trailing_daily_frames(raw, signal_day)
    return context(day, daily, index, auction_history(index.index[-60:]))


def market_today(ctx, frozen):
    today = r40_risk.breadth(frozen, "57")
    if len(today) != 1 or today.index[0] != ctx.date or today.quotes.iloc[0] < ctx.past.quotes.median() * 0.8:
        raise ValueError("Incomplete market breadth")
    panel = pd.concat([ctx.past, today])
    return r40_risk.market_state(panel, ctx.index.reindex(panel.index)).tail(1)


def proposals(ctx, frozen, base, models):
    # Use the precomputed 20-day medians instead of reshaping the entire market at 09:24:57.
    signals = ctx.touch.assign(pool=True, free_cap=np.nan, amount20=np.nan)
    panel = live._build_cutoff_panel(signals, frozen, 57)
    panel = panel.loc[panel.limit.gt(0)].copy()
    panel["ceiling_bid"] = panel.limit
    panel["direction"] = (-panel.gap).clip(lower=0) * panel.slope * np.log1p(panel.ratio)
    panel["hot_gap"] = panel.touches * panel.gap
    panel["sell_pressure"] = panel.sell_depth * panel.fade
    panel["board_sz"] = panel.ts_code.str.endswith(".SZ")
    panel["star"] = panel.ts_code.str.startswith("688")
    predicted = r35_history.predict(panel, {n: models[n] for n in TOUCH})
    top = r35_history.shortlist(predicted, base)
    extras = top.drop_duplicates(KEY)
    five = top.loc[top.required.eq(18)].copy()
    if len(five) != 5:
        raise ValueError("Missing 18-day alternatives")
    gap = frozen.last57 / frozen.pre_close57 - 1
    low = frozen.loc[gap.lt(r36_jump.DEEP) & frozen.last57.gt(0)]
    jumps = low[KEY].assign(jump_price=low.last57)
    if not low.empty:
        x = r36_jump.features(low, "57")
        for name in r36_jump.TARGETS:
            jumps[name] = models[name].predict(x, num_threads=3, validate_features=True)
    else:
        for name in r36_jump.TARGETS:
            jumps[name] = np.nan
    jumps = jumps.set_index(KEY)
    return quote(base, jumps, "prob"), quote(five, jumps, "prob"), extras


def choose(base, new, market, models, batch):
    """Apply the same fifth-seat proposal, whole-list sizing and budget veto as R45."""
    joint = pd.concat([base[base.position.eq(5)], new], ignore_index=True)
    tickets = pd.concat([joint.assign(budget=b) for b in BUDGETS], ignore_index=True)
    alt, _, x = compare(tickets)
    margin = models["delta"].predict(x, validate_features=True, num_threads=3)
    if not np.isfinite(margin).all():
        raise ValueError("Invalid R37 forecast")
    edge = alt.assign(edge=margin).groupby(KEY).edge.mean()
    proposed = replace(base, new.join(edge, on=KEY), "edge18_50")
    main = tilt(proposed, market, "liquid")
    old = tilt(base, market, "liquid")
    current, original = main.iloc[-1], old.iloc[-1]
    rejected = False
    if current.slot == -35:
        x = features(tickets, "57", market)
        estimate = models["value"].predict(x, num_threads=3, validate_features=True)
        if not np.isfinite(estimate).all():
            raise ValueError("Invalid R45 forecast")
        values = tickets.assign(value=estimate).pivot(index="ts_code", columns="budget", values="value")
        choice = (
            current.budget_fraction,
            original.budget_fraction,
            current.matched,
            values.loc[current.ts_code, list(BUDGETS)].to_numpy(),
            values.loc[original.ts_code, list(BUDGETS)].to_numpy(),
        )
        rejected = veto("margin25", batch, choice)
    return (old if rejected else main).assign(vetoed=rejected, tracked_batch=batch)


def score(ctx, premarket, frozen, path, models, batch, **kwargs):
    if "date" in frozen and not pd.to_datetime(frozen.date).eq(ctx.date).all():
        raise ValueError("Wrong trading date in auction quotes")
    frozen = frozen.assign(date=ctx.date)
    market = market_today(ctx, frozen)
    pool = live.score_auction_shortlist(premarket, frozen, path, models, **kwargs)
    if pool.empty or pool.slot.gt(0).sum() < 5:
        raise ValueError("Incomplete main pool")
    for k in ("deep_ret", "deep_sweet_ret"):
        if k not in pool:
            pool[k] = np.nan
    base = select_orders(pool.assign(ceiling_bid=pool.limit))
    base, new, extras = proposals(ctx, frozen, base, models)
    picked = choose(base, new, market, models, batch)
    picked["is_deep"] = picked.gap.lt(r36_jump.DEEP)
    picked["t0_log_matched"] = np.log1p(picked.matched.clip(lower=0))
    # R37 retains original sell predictions for overlapping names.
    universe = pool.drop_duplicates(KEY).copy()
    universe["sell_core"] = True
    extra = extras.loc[~extras.ts_code.isin(universe.ts_code)].assign(sell_core=False)
    universe = pd.concat([universe, extra], ignore_index=True)
    meta = universe.set_index("ts_code")
    for col in ("payoff", "loss"):
        picked["sell_" + col] = picked.ts_code.map(meta[col])
    return picked, universe


def sell_target(symbol, lot, history, minute, opening, reference, vwap, forecast):
    """Read only completed minutes. Both branches share the research schedule."""
    quote = SimpleNamespace(open=opening, pre_close=reference, board20=symbol.startswith(("30", "688")))
    qty = lot["qty"]
    hold = max(1, lot["hold_days"])
    close = np.full(live.MINUTES, np.nan)
    for i, (price, _, _) in history.items():
        if i <= minute:
            close[i] = price
    target = schedule(
        qty,
        quote,
        close,
        vwap,
        symbol.startswith("688"),
        batch="fee",
        hold_day=hold,
        forecast=forecast,
        early_forecast=None,
    )
    if minute >= 4 and 0 in history and 4 in history:
        target = advance(
            symbol, target, qty, quote, close, hold, None, lookup={symbol: (False, 0)}, mode="failed"
        )
    return int(target[min(minute + 1, len(target) - 1)])


def freeze():
    """Publish a byte-checked, standalone web archive or verify the existing release."""
    folder = live.DEFAULT_CACHE_DIR / VERSION
    if not folder.exists():
        source = folder.parent / "r44"
        names = [
            "comparison.csv",
            "comparison.png",
            "drawdowns.csv",
            "paired.csv",
            "decisions.csv",
            "sales.csv",
            "switching.csv",
        ]
        names.extend(f"full/joint/{name}.csv" for name in ("picks", "orders", "trades", "nav"))
        names.extend(
            f"{stage}/joint/nav.csv" for stage in ("capital5m", "recent", "early", "mixed", "pressure")
        )
        with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
            staged = Path(temp) / VERSION
            for name in names:
                target = staged / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / name, target)
            manifest = {
                "version": VERSION,
                "strategy_id": STRATEGY,
                "start": START,
                "capital": CAPITAL,
                "source": "r44",
                "arm": "joint",
                "clock": "57",
                "sizing": "liquid",
                "veto": "margin25",
                "exit": "failed",
                "model_sha256": MODEL_SHA,
                "files": {name: file_sha256(staged / name) for name in names},
            }
            release = staged / "release.json"
            release.write_text(json.dumps(manifest, indent=2) + "\n")
            if file_sha256(release) != RELEASE_SHA:
                raise ValueError("R44 archive differs from milestone-2")
            staged.rename(folder)
    release = folder / "release.json"
    if file_sha256(release) != RELEASE_SHA:
        raise ValueError("Unknown milestone-2 release")
    for name, expected in json.loads(release.read_text())["files"].items():
        if file_sha256(folder / name) != expected:
            raise ValueError(f"Corrupt milestone-2 archive: {name}")


if __name__ == "__main__":
    freeze()
    print(VERSION, RELEASE_SHA)
