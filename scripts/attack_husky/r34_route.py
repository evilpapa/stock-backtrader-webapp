"""Venue-aware R34 quote controls with independent signal and minute caches."""

import argparse
import json
from itertools import pairwise

import numpy as np
import pandas as pd

from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from scripts.attack_husky.r04_repair_bars import minute_paths
from scripts.attack_husky.r05_sell import MINUTES, market
from scripts.attack_husky.r17_exit import load_sell_signals
from scripts.attack_husky.r23_batch import add_paths, replay
from scripts.attack_husky.r29_repair import read_pool
from scripts.attack_husky.r32_price import DEV, book_for, cents, price
from scripts.attack_husky.r33_expand import sales
from scripts.attack_husky.r34_clock import OUT
from scripts.attack_husky_milestone_1 import select_orders
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

MODES = ("base", "deep_wide", "fresh", "plus", "minus", "cash", "redistribute", "night")


def dates_for(year):
    return benchmark().loc[f"{year}-01-01" : min("2026-11-30", f"{year}-12-31")].index


def pool_for(years, clock):
    if clock == "mix":
        return pd.concat([read_frame(OUT / f"mix{y}.duckdb") for y in years], ignore_index=True)
    return read_pool(years, int(clock))


def prepare(year):
    dates = dates_for(year)
    t0 = pool_for([year], "mix").drop_duplicates(KEY)
    wanted = t0[KEY].copy()
    wanted.date = wanted.date.map(dict(pairwise(dates)))
    # Carry paths for all potential orders are independent of future fills.
    subset = select_orders(pool_for([year], "mix"))[KEY]
    pieces = [wanted]
    for step in range(2, 6):
        part = subset.copy()
        part.date = part.date.map(dict(zip(dates[:-step], dates[step:], strict=True)))
        pieces.append(part.dropna())
    bars = minute_paths(year, pd.concat(pieces).drop_duplicates()).sort_values(KEY + ["minute"])
    daily = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY)
    if not np.array_equal(bars.minute, np.tile(np.arange(MINUTES), len(bars) // MINUTES)):
        raise ValueError("Minute sequence")
    write_frame(OUT / f"bars{year}.duckdb", bars)
    if year >= 2022:
        scores = sales(t0, dates, bars, daily, year)
        write_frame(OUT / f"sell{year}.duckdb", scores)
    print(year, len(bars), len(wanted), flush=True)


def route(base, mode, clock):
    if mode not in MODES:
        raise ValueError(mode)
    if mode in ("base", "deep_wide"):
        return price(base, mode)
    stale = base.ts_code.str.endswith(".SZ") if clock == "mix" else pd.Series(clock == "54", index=base.index)
    f = base.copy()
    active = ~stale & f.slot.lt(0)
    f.loc[active, "limit"] = f.ceiling_bid[active]
    if mode in ("plus", "minus"):
        pad = 1.02 if mode == "plus" else 1.01
        eligible = stale & f.slot.gt(0)
        f.loc[eligible, "limit"] = np.minimum(f.ceiling_bid, cents(f.pred_price * pad))[eligible]
    if mode == "cash":
        f.loc[stale, "budget_fraction"] *= 0.65
    elif mode in ("redistribute", "night"):
        w = 1 / f.volatility.clip(0.015, 0.10).fillna(0.05)
        w = (
            w.where(~stale, w * 0.65)
            if mode == "redistribute"
            else w * np.exp((f.pred_night / 0.03).clip(-0.5, 0.5))
        )
        f["budget_fraction"] = (w / w.groupby(f.date).transform("sum")).clip(upper=0.34)
    return f


def anchor(years, clock):
    p = pool_for(years, clock)
    return select_orders(p.assign(ceiling_bid=p.limit))


def append_bars(book, bars):
    keys = pd.MultiIndex.from_frame(bars.iloc[::MINUTES][KEY])
    mask = ~keys.isin(book.paths.keys())
    add_paths(book, bars.loc[np.repeat(mask, MINUTES)])


def book_for_clock(years, clock, directory):
    book = book_for(years, directory)
    if clock == "mix":
        for year in years:
            append_bars(book, read_frame(OUT / f"bars{year}.duckdb"))
    return book


def signals(years, clock):
    if clock != "mix":
        return load_sell_signals(cutoff=int(clock))
    fc = pd.concat([read_frame(OUT / f"sell{y}.duckdb") for y in years if y >= 2022]).set_index(
        KEY, verify_integrity=True
    )
    return fc.forecast.to_dict(), {}


def simulate(book, picks, mkt, fc, stage, mode, directory, **options):
    stats, nav, orders, trades = replay(book, picks, mkt, fc, "fee", extra_dir=directory, **options)
    if stats["missing_path_days"] or picks.duplicated(KEY).any():
        raise ValueError("Execution quality")
    print(stage, mode, *(round(stats[k], 5) for k in ("annual", "drawdown", "score")), flush=True)
    with atomic_file_batch(OUT / stage / mode) as batch:
        for name, rows in [
            ("picks", picks),
            ("nav", nav.reset_index()),
            ("orders", orders),
            ("trades", trades),
        ]:
            rows.to_csv(batch.path(name + ".csv"), index=False)
    return {"stage": stage, "mode": mode, **stats}


def develop(clock):
    directory = OUT / "recovery" / clock
    book = book_for_clock(DEV, clock, directory)
    base = anchor(DEV, clock)
    mkt = market(DEV)
    fc = signals(DEV, clock)
    rows = []
    known = {}
    for mode in MODES:
        picks = route(base, mode, clock)
        signature = picks[["limit", "budget_fraction"]].to_numpy().round(12).tobytes()
        if signature not in known:
            known[signature] = simulate(book, picks, mkt, fc, "dev_" + clock, mode, directory)
        row = known[signature]
        rows.append({**row, "ledger": row["mode"], "mode": mode})
    with atomic_file_batch(OUT) as batch:
        pd.DataFrame(rows).to_csv(batch.path(f"dev_{clock}.csv"), index=False)


def lock():
    table = pd.concat([pd.read_csv(OUT / f"dev_{c}.csv") for c in ("57", "mix")])
    scores = table.groupby("mode", sort=False).score.mean()
    if not table.groupby("mode").size().eq(2).all():
        raise ValueError("Incomplete development")
    choice = scores.idxmax()
    print(choice, scores)
    with atomic_file_batch(OUT) as batch:
        batch.path("route.json").write_text(
            json.dumps({"chosen": choice, "scores": scores.to_dict()}, indent=2)
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "57", "mix", "lock"])
    parser.add_argument("years", nargs="*", type=int)
    args = parser.parse_args()
    if args.action == "prepare":
        for year in args.years:
            prepare(year)
    elif args.action == "lock":
        lock()
    else:
        develop(args.action)
