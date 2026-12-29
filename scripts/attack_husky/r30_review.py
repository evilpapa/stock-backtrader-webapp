"""Pre-registered R29 development, R30 ranking and R31 locked replay."""

import argparse
import json

import numpy as np
import pandas as pd

from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r17_exit import block_bootstrap_diff, load_sell_signals
from scripts.attack_husky.r23_batch import add_paths, load_book, replay
from scripts.attack_husky.r23_batch_review import STRESSES, daily
from scripts.attack_husky.r29_repair import (
    DEST,
    LEARNED,
    LINEAR,
    fit,
    learned,
    linear,
    read_pool,
    rerank,
)
from scripts.attack_husky_milestone_1 import DEST as FROZEN
from scripts.attack_husky_milestone_1 import YEARS
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

DEV = range(2022, 2026)


def restore(years):
    book = load_book(years)
    for year in years:
        path = DEST / f"extra{year}.duckdb"
        if path.exists():
            add_paths(book, read_frame(path))
    return book


def evaluate(book, mkt, picks, signals, variant, scenario, stress=None):
    stats, nav, orders, trades = replay(book, picks, mkt, signals, "fee", extra_dir=DEST, **(stress or {}))
    if stats["missing_path_days"] or picks.duplicated(KEY).any():
        raise ValueError("Incomplete execution or duplicate orders")
    print(scenario, variant, *(f"{stats[k]:.4f}" for k in ["annual", "drawdown", "score"]), flush=True)
    with atomic_file_batch(DEST / scenario / variant) as batch:
        nav.to_csv(batch.path("nav.csv"))
        orders.to_csv(batch.path("orders.csv"), index=False)
        picks.to_csv(batch.path("picks.csv"), index=False)
        trades.to_csv(batch.path("trades.csv"), index=False)
    return dict(variant=variant, scenario=scenario, **stats), nav


def develop():
    book = restore(DEV)
    mkt = market(DEV)
    signals = load_sell_signals()
    pool = read_pool(DEV, 57)
    core = pool[pool.slot.gt(0)]
    rows = []
    for names, calc in [(("base", *LINEAR), linear), (LEARNED, learned)]:
        if calc is learned:
            for year in range(2022, 2027):
                fit(year)
        scores = calc(core)
        for name in names:
            picks = rerank(pool, name, scores)
            row, _ = evaluate(book, mkt, picks, signals, name, "development")
            rows.append(row)
    choice = max(rows[1:], key=lambda r: r["score"])
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path("development.csv"), index=False)
        batch.path("choice.json").write_text(
            json.dumps(
                {"variant": choice["variant"], "score": choice["score"], "baseline": rows[0]["score"]},
                indent=2,
            )
        )


def verify_base(nav):
    ref = pd.read_csv(FROZEN / "pay20/base_nav.csv", index_col="date", parse_dates=True)
    pd.testing.assert_index_equal(nav.index, ref.index, check_names=False)
    np.testing.assert_allclose(nav[ref.columns], ref, atol=1e-6, rtol=0)


def review():
    choice = json.loads((DEST / "choice.json").read_text())["variant"]
    book = restore(YEARS)
    add_paths(book, read_frame(DEST / "bars48.duckdb"))
    full = market(YEARS)
    recent = market([2026])
    rows = []
    paired = []
    for cutoff in (57, 54, 48):
        pool = read_pool([2026] if cutoff == 48 else YEARS, cutoff)
        if cutoff == 48:
            fc = read_frame(DEST / "forecast48.duckdb").set_index(KEY).forecast
            signals = (fc.to_dict(), {})
        else:
            signals = load_sell_signals(cutoff=cutoff)
        orders = {name: rerank(pool, name) for name in ("base", choice)}
        cases = [("recent", recent)]
        if cutoff != 48:
            cases.insert(0, ("full", full))
        if cutoff == 54:
            cases.append(("combined", full))
        for period, mkt in cases:
            scenario = f"{period}_{cutoff}"
            returns = {}
            for name, picks in orders.items():
                sub = picks[picks.date.isin(mkt[1].index)].reset_index(drop=True)
                stress = STRESSES["combined"] if period == "combined" else {}
                row, nav = evaluate(book, mkt, sub, signals, name, scenario, stress)
                if scenario == "full_57" and name == "base":
                    verify_base(nav)
                returns[name] = daily(nav)
                rows.append(row)
            paired.append(dict(scenario=scenario, **block_bootstrap_diff(returns[choice], returns["base"])))
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path("comparison.csv"), index=False)
        pd.DataFrame(paired).to_csv(batch.path("paired.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["develop", "review"])
    args = parser.parse_args()
    (develop if args.stage == "develop" else review)()
