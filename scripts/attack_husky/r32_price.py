"""R32 locked names, dynamic bid ceilings, and cash-constrained auction replay."""

import json

import numpy as np
import pandas as pd

from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r17_exit import load_sell_signals
from scripts.attack_husky.r23_batch import add_paths, replay
from scripts.attack_husky.r29_repair import read_pool
from scripts.attack_husky.r30_review import DEV, restore
from scripts.attack_husky_milestone_1 import select_orders
from scripts.attack_husky_panel import CACHE, KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

DEST = CACHE / "r32"
MODES = ("base", "deep_wide", "quantile", "guarded", "wide", "adaptive")


def cents(price):
    return np.floor(price * 100 + 1e-7) / 100


def price(picks, mode):
    if mode not in MODES:
        raise ValueError(mode)
    f = picks.copy()
    if mode == "base":
        return f
    deep = f.slot.lt(0)
    if mode in ("deep_wide", "wide"):
        mask = deep if mode == "deep_wide" else f.slot.notna()
        f.loc[mask, "limit"] = f.loc[mask, "ceiling_bid"]
        return f
    pad = (0.005 + (f.deep_q80 + f.jump80) * 0.5).clip(lower=0.02)
    if mode != "quantile":
        deep &= f.deep_ret_abs.gt(0) & f.loss.le(0.30)
    f.loc[deep, "limit"] = cents(f.indicative * (1 + pad))[deep]
    if mode == "adaptive":
        main = f.slot.gt(0)
        high = main & f.payoff.gt(0) & f.loss.le(0.20)
        low = main & f.loss.gt(0.35)
        f.loc[high, "limit"] = cents(f.pred_price[high] * 1.025)
        f.loc[low, "limit"] = cents(f.pred_price[low] * 1.005)
    f["limit"] = np.minimum(f.limit, f.ceiling_bid)
    if not f.limit.gt(0).all():
        raise ValueError("Invalid price")
    return f


def baseline(years, cutoff):
    pool = read_pool(years, cutoff)
    pool["ceiling_bid"] = pool.limit
    return select_orders(pool)


def book_for(years, directory=DEST):
    book = restore(years)
    for year in years:
        path = directory / f"extra{year}.duckdb"
        if path.exists():
            add_paths(book, read_frame(path))
    return book


def run(book, picks, mkt, signals, scenario, name, *, directory=DEST, **options):
    stats, nav, orders, trades = replay(book, picks, mkt, signals, "fee", extra_dir=directory, **options)
    if stats["missing_path_days"] or picks.duplicated(KEY).any():
        raise ValueError("Incomplete or duplicated tickets")
    with atomic_file_batch(DEST / scenario / name) as batch:
        for key, data in [
            ("nav", nav.reset_index()),
            ("orders", orders),
            ("trades", trades),
            ("picks", picks),
        ]:
            data.to_csv(batch.path(key + ".csv"), index=False)
    print(scenario, name, *(round(stats[k], 5) for k in ["annual", "drawdown", "score", "net"]), flush=True)
    return {"name": name, "scenario": scenario, **stats}, nav, trades


def lock(stage, rows):
    best = max(rows[1:], key=lambda x: x["score"])
    chosen = max(rows, key=lambda x: x["score"])
    result = {"best": best["name"], "chosen": chosen["name"], "baseline": rows[0]["name"]}
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path(stage + ".csv"), index=False)
        batch.path(stage + ".json").write_text(json.dumps(result, indent=2))
    print(result)


def develop():
    picks = baseline(DEV, 57)
    book = book_for(DEV)
    mkt = market(DEV)
    signals = load_sell_signals()
    rows = [run(book, price(picks, name), mkt, signals, "price", name)[0] for name in MODES]
    lock("price", rows)


if __name__ == "__main__":
    develop()
