"""Three-clock development and frozen execution for R38 and R39."""

import json
import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import replay
from scripts.attack_husky.r34_route import append_bars
from scripts.attack_husky.r35_seat import replace
from scripts.attack_husky.r36_quote import DEV, load_book, market
from scripts.attack_husky.r37_capacity import proposals
from scripts.attack_husky.r38_clock import CLOCKS, DEST, PRIOR, score
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

CLOCK_MODES = ("r36", "r37", "pooled", "local", "consensus", "minimum", "blend", "strict")
PRICE_MODES = ("r38", "p35", "p25", "p45", "upper", "hybrid", "profit")
GROUPS = {"r38": CLOCK_MODES, "r39": PRICE_MODES}


def selected(group):
    return json.loads((DEST / f"{group}.json").read_text())["chosen"]


def orders(base, scored, mode):
    if mode == "r36":
        return base.copy()
    if mode not in CLOCK_MODES:
        raise ValueError(mode)
    name = {"strict": "pooled", "r37": "mean"}.get(mode, mode)
    return replace(base, scored.assign(edge=scored[name]), "edge18_100" if mode == "strict" else "edge18_50")


def execute(book, picks, mkt, fc, stage, mode, directory, **options):
    stats, nav, log, trades = replay(book, picks, mkt, fc, "fee", extra_dir=directory, **options)
    if (
        stats["missing_path_days"]
        or picks.duplicated(KEY).any()
        or not picks.groupby("date").size().eq(5).all()
    ):
        raise ValueError("Execution coverage")
    with atomic_file_batch(DEST / stage / mode) as batch:
        for name, data in [("picks", picks), ("nav", nav.reset_index()), ("orders", log), ("trades", trades)]:
            data.to_csv(batch.path(name + ".csv"), index=False)
    print(stage, mode, *(round(stats[k], 5) for k in ("annual", "drawdown", "score")), flush=True)
    return {"stage": stage, "mode": mode, "swaps": int(picks.slot.eq(-35).sum()), **stats}


def history_book(years, clock, directory):
    book = load_book(years, clock, directory, expanded=True)
    for y in years:
        for group in ("r37", "margin"):
            path = PRIOR / "recovery" / group / f"extra{y}.duckdb"
            if path.exists():
                append_bars(book, read_frame(path))
    return book


def develop(group, clock):
    stage = f"dev_{group}_{clock}"
    directory = DEST / "recovery" / stage
    base, top, fc = proposals(DEV, clock)
    scored = score(base, top, clock)
    if group == "r38":
        selections = {mode: orders(base, scored, mode) for mode in CLOCK_MODES}
    else:
        from scripts.attack_husky.r39_calibrate import adjusted, calibration

        chosen = orders(base, scored, selected("r38"))
        forecast = calibration(clock)
        selections = {mode: adjusted(chosen, forecast, mode) for mode in PRICE_MODES}
    mkt = market(DEV)
    book = history_book(DEV, clock, directory)
    rows = []
    for mode, picks in selections.items():
        row = execute(book, picks, mkt, fc, stage, mode, directory)
        rows.append(row)
        if group == "r39" and mode == "r38":
            other = DEST / f"dev_r38_{clock}" / selected("r38") / "nav.csv"
            pd.testing.assert_frame_equal(
                pd.read_csv(other), pd.read_csv(DEST / stage / mode / "nav.csv"), rtol=0, atol=1e-6
            )
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path(stage + ".csv"), index=False)


def lock(group):
    modes = GROUPS[group]
    rows = pd.concat([pd.read_csv(DEST / f"dev_{group}_{c}.csv").assign(clock=c) for c in CLOCKS])
    scores = rows.pivot(index="mode", columns="clock", values="score").loc[list(modes), list(CLOCKS)]
    if not np.isfinite(scores).all().all():
        raise ValueError("Incomplete development results")
    combined = scores["57"] * 0.5 + scores["54"] * 0.25 + scores["mix"] * 0.25
    winner = combined.iloc[2 if group == "r38" else 1 :].idxmax()
    print(winner, combined)
    with atomic_file_batch(DEST) as batch:
        batch.path(f"{group}.json").write_text(
            json.dumps({"chosen": winner, "scores": combined.to_dict()}, indent=2)
        )


if __name__ == "__main__":
    group, action = sys.argv[1:]
    if group not in GROUPS or action not in (*CLOCKS, "lock"):
        raise ValueError("Expected r38 or r39 and a clock or lock")
    if action == "lock":
        lock(group)
    else:
        develop(group, action)
