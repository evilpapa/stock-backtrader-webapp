"""R16. Vary price protection on high-risk orders with a fixed candidate order."""

import json

import pandas as pd

from scripts.attack_husky.r10_budget import DEV
from scripts.attack_husky.r13_defense import instructions, read_pool, run_ledger
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r12_path import DEST, ROOT
from scripts.attack_husky.r08_retention import limit_orders
from scripts.attack_husky.r05_sell import MinuteBook, market
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame


def risk_pool(periods, cutoff):
    pool = read_pool(periods, cutoff)
    pool = pool[pool.slot.gt(0)].copy()
    pool["high_loss"] = pool.groupby("date").loss.rank(pct=True, method="first").gt(0.8)
    books = pd.concat(
        [
            read_frame(ROOT / f"panel{str(p)[:4]}_{cutoff}.duckdb", columns=KEY + ["imbalance"])
            for p in periods
        ],
        ignore_index=True,
    )
    return pool.merge(books, on=KEY, how="left", validate="one_to_one")


def protect(pool, count, rule):
    group = pool[pool.slot.le(count)]
    picks = instructions(group, "none", "original", "three" if count == 3 else "inverse_vol")
    if rule != "fixed":
        tighten = picks.high_loss
        if rule == "pressure":
            tighten = tighten & picks.imbalance.le(0)
        picks.loc[tighten, "limit"] = limit_orders(picks, 0.005).limit
    return picks


def compare():
    book = MinuteBook(DEV, DEST)
    exits, index = market(DEV)
    pool = risk_pool(DEV, 57)
    rows = []
    for count in [5, 4, 3]:
        for rule in ["fixed", "risk", "pressure"]:
            group = protect(pool, count, rule)
            stats, _, _, _, _ = run_ledger(group, book, exits, index)
            rows.append({"count": count, "rule": rule, **stats})
            print(
                count,
                rule,
                round(stats["annual"], 4),
                round(stats["drawdown"], 4),
                round(stats["score"], 4),
                flush=True,
            )
    best = max(rows, key=lambda r: r["score"])
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path("guard.csv"), index=False)
        batch.path("guard.json").write_text(json.dumps({k: best[k] for k in ["count", "rule"]}))


if __name__ == "__main__":
    compare()
