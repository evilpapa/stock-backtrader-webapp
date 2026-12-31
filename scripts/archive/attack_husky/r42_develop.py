"""Evaluate changes independently on the R37 ledger and freeze the two research arms."""

import json
import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import replay
from scripts.attack_husky.r34_route import append_bars
from scripts.attack_husky.r38_replay import (
    DEV,
    history_book,
    market,
    orders,
    proposals,
    score,
)
from scripts.archive.attack_husky.r39_review import check_scores
from scripts.archive.attack_husky.r40_develop import ARCHIVE, KEY
from scripts.attack_husky.r42_repair import CLOCKS, DEST, MODES, PRIOR, state, tilt
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame


def inputs(years, clock, directory):
    book = history_book(years, clock, directory)
    for root in (ARCHIVE, PRIOR):
        for path in sorted((root / "recovery").glob(f"*_{clock}/extra*.duckdb")):
            if int(path.stem[5:]) in years:
                append_bars(book, read_frame(path))
    base, top, fc = proposals(years, clock)
    scored = score(base, top, clock)
    return book, market(years), fc, base, scored, orders(base, scored, "r37")


def execute(book, mkt, fc, directory, frame, stage, mode, **options):
    if frame.duplicated(KEY).any() or not frame.groupby("date").size().eq(5).all():
        raise ValueError("Invalid picks")
    check_scores(frame, mkt[1].index, fc[0])
    stats, nav, log, trades = replay(book, frame, mkt, fc, "fee", extra_dir=directory, **options)
    if stats["missing_path_days"] or (nav.cash < -1e-6).any():
        raise ValueError("Incomplete ledger")
    with atomic_file_batch(DEST / stage / mode) as batch:
        for name, data in [("picks", frame), ("nav", nav.reset_index()), ("orders", log), ("trades", trades)]:
            data.to_csv(batch.path(name + ".csv"), index=False)
    if mode == "r37":
        source = stage.replace("dev_r42", "dev_r40").replace("dev_r43", "dev_r40")
        for name in ("nav", "trades", "orders"):
            path = f"{mode}/{name}.csv"
            pd.testing.assert_frame_equal(
                pd.read_csv(PRIOR / source / path), pd.read_csv(DEST / stage / path), rtol=0, atol=1e-6
            )
    print(stage, mode, round(stats["annual"], 5), round(stats["drawdown"], 5), flush=True)
    return dict(
        stats,
        mode=mode,
        stage=stage,
        swaps=frame.slot.eq(-35).sum(),
        cash_days=frame.budget_fraction.eq(0).sum(),
    )


def develop(group, clock):
    stage = f"dev_{group}_{clock}"
    directory = DEST / "recovery" / stage
    book, mkt, fc, base, scored, ref = inputs(DEV, clock, directory)
    if group == "r42":
        risk = state(clock)
        picks = {mode: tilt(ref, risk, mode) for mode in MODES}
    else:
        from scripts.attack_husky.r43_value import variants

        picks = variants(base, scored, ref, clock)
    results = []
    for mode, frame in picks.items():
        row = execute(book, mkt, fc, directory, frame, stage, mode)
        row["changes"] = int(
            (frame.ts_code.ne(ref.ts_code) | frame.budget_fraction.ne(ref.budget_fraction)).sum()
        )
        results.append(row)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(results).to_csv(batch.path(stage + ".csv"), index=False)


def lock(group):
    rows = pd.concat([pd.read_csv(DEST / f"dev_{group}_{clock}.csv").assign(clock=clock) for clock in CLOCKS])
    table = rows.pivot(index="mode", columns="clock", values="score").loc[rows["mode"].unique(), list(CLOCKS)]
    if not np.isfinite(table).all().all() or len(table) != (11 if group == "r42" else 10):
        raise ValueError("Incomplete development")
    table["combined"] = table["57"] * 0.5 + (table["54"] + table["mix"]) * 0.25
    table["changes"] = rows.groupby("mode").changes.sum()
    table["eligible"] = rows[rows.clock.eq("57")].set_index("mode").drawdown.ge(-0.20)
    candidates = table[table.changes.gt(0)]
    if candidates.eligible.any():
        candidates = candidates[candidates.eligible]
    winner = candidates.combined.idxmax()
    print(winner, table.round(4))
    with atomic_file_batch(DEST) as batch:
        table.to_csv(batch.path(group + "_scores.csv"))
        batch.path(group + ".json").write_text(json.dumps({"chosen": winner}))


if __name__ == "__main__":
    group, action = sys.argv[1:]
    if group not in ("r42", "r43") or action not in (*CLOCKS, "lock"):
        raise ValueError("Expected group and clock")
    if action == "lock":
        lock(group)
    else:
        develop(group, action)
