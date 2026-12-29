"""R36 paired development clocks, deep bid controls and execution ledgers."""

import json
import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r23_batch import replay
from scripts.attack_husky.r32_price import DEV, cents
from scripts.attack_husky.r34_route import (
    OUT,
    anchor,
    append_bars,
    book_for_clock,
    signals,
)
from scripts.attack_husky.r36_jump import DEEP, DEST, TARGETS
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

MODES = ("base", "deep_wide", "median", "upper", "profit", "book", "prob", "joint")


def predictions(years, clock):
    if clock not in ("57", "54", "mix"):
        raise ValueError(clock)
    parts = []
    for y in years:
        for stamp in ("57", "54") if clock == "mix" else (clock,):
            rows = read_frame(DEST / f"jump{y}_{stamp}.duckdb", columns=KEY + ["price", *TARGETS])
            if clock == "mix":
                rows = rows[rows.ts_code.str.endswith(".SZ" if stamp == "54" else ".SH")]
            parts.append(rows)
    return (
        pd.concat(parts, ignore_index=True)
        .rename(columns={"price": "jump_price"})
        .set_index(KEY, verify_integrity=True)
    )


def quote(frame, pred, mode):
    if mode not in MODES:
        raise ValueError(mode)
    f = frame.join(pred, on=KEY, validate="many_to_one")
    low = f.gap.lt(DEEP)
    if not np.isfinite(f.loc[low, list(TARGETS)]).all().all():
        raise ValueError("Missing deep forecast")
    np.testing.assert_allclose(f.loc[low, "jump_price"], f.loc[low, "indicative"], atol=1e-8, rtol=0)
    profit = f.after_jump.gt(0)
    book = f.imbalance.ge(0.03) & f.slope.gt(0)
    prob = f.prob_jump.ge(0.35)
    active = {
        "base": False,
        "deep_wide": True,
        "median": True,
        "upper": True,
        "profit": profit,
        "book": book,
        "prob": prob,
        "joint": profit & book & prob,
    }[mode]
    if mode in ("upper", "median", "joint"):
        jump = f.median_jump if mode == "median" else f.upper_jump
        limit = cents(f.indicative * (1 + (jump + 0.005).clip(0.02, 0.08)))
    else:
        limit = f.ceiling_bid
    mask = low & active
    f.loc[mask, "limit"] = np.minimum(f.ceiling_bid, np.maximum(f.limit, limit))[mask]
    if f.limit.gt(f.ceiling_bid + 1e-8).any():
        raise ValueError("Bid ceiling")
    return f


def load_book(years, clock, directory, expanded=False):
    book = book_for_clock(years, clock, directory)
    for y in years:
        for group in ("control", "expand") if expanded else ("control",):
            path = OUT / "recovery" / group / f"extra{y}.duckdb"
            if path.exists():
                append_bars(book, read_frame(path))
        if expanded:
            append_bars(book, read_frame(OUT / f"extra_bars{y}.duckdb"))
    return book


def run(book, picks, mkt, fc, stage, mode, directory, **options):
    stats, nav, orders, trades = replay(book, picks, mkt, fc, "fee", extra_dir=directory, **options)
    if stats["missing_path_days"] or picks.duplicated(KEY).any():
        raise ValueError("Incomplete execution")
    with atomic_file_batch(DEST / stage / mode) as batch:
        for name, data in [
            ("picks", picks),
            ("nav", nav.reset_index()),
            ("orders", orders),
            ("trades", trades),
        ]:
            data.to_csv(batch.path(name + ".csv"), index=False)
    print(stage, mode, *(round(stats[k], 5) for k in ("annual", "drawdown", "score")), flush=True)
    return {"stage": stage, "mode": mode, **stats}


def develop(clock):
    stage = "dev" + clock
    directory = DEST / "recovery" / stage
    pred = predictions(DEV, clock)
    base = anchor(DEV, clock)
    picks = {mode: quote(base, pred, mode) for mode in MODES}
    book = load_book(DEV, clock, directory)
    mkt = market(DEV)
    fc = signals(DEV, clock)
    rows = []
    for mode, frame in picks.items():
        row = run(book, frame, mkt, fc, stage, mode, directory)
        row["changed"] = frame.limit.ne(base.limit).sum()
        rows.append(row)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path(stage + ".csv"), index=False)


def lock():
    table = pd.concat([pd.read_csv(DEST / f"dev{clock}.csv") for clock in ("57", "54")])
    scores = table.pivot(index="mode", columns="stage", values="score").loc[list(MODES)]
    if scores.isna().any().any() or scores.shape != (8, 2):
        raise ValueError("Incomplete development")
    avg = scores.mean(axis=1)
    choice = avg.iloc[2:].idxmax()
    with atomic_file_batch(DEST) as batch:
        batch.path("quote.json").write_text(json.dumps({"chosen": choice, "scores": avg.to_dict()}, indent=2))
    print(choice, avg)


if __name__ == "__main__":
    if sys.argv[1] == "lock":
        lock()
    else:
        develop(sys.argv[1])
