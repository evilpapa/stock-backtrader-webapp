"""Clock-specific development with a lagged R37 shadow portfolio."""

import json
import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import replay
from scripts.attack_husky.r34_route import append_bars
from scripts.attack_husky.r38_clock import DEST as ARCHIVE
from scripts.attack_husky.r38_replay import (
    DEV,
    history_book,
    market,
    orders,
    proposals,
    score,
    selected,
)
from scripts.archive.attack_husky.r39_review import check_scores
from scripts.attack_husky.r40_risk import (
    CLOCKS,
    DEST,
    KEY,
    POLICIES,
    allocate,
    risk_inputs,
)
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame


def winner(group):
    return json.loads((DEST / f"{group}.json").read_text())["chosen"]


def load_inputs(years, clock, directory):
    base, top, fc = proposals(years, clock)
    scored = score(base, top, clock)
    frames = {"r37": orders(base, scored, "r37"), "r38": orders(base, scored, selected("r38"))}
    wide = base.copy()
    deep = wide.slot.lt(0)
    wide.loc[deep, "limit"] = wide.loc[deep, "ceiling_bid"]
    frames["r32"] = wide
    book = history_book(years, clock, directory)
    for group in ("dev_r38_", "dev_r39_", "review_"):
        for y in years:
            path = ARCHIVE / "recovery" / (group + clock) / f"extra{y}.duckdb"
            if path.exists():
                append_bars(book, read_frame(path))
    return book, market(years), frames, fc


def execute(book, market_data, fc, directory, picks, stage, mode, **options):
    if picks.duplicated(KEY).any() or not picks.groupby("date").size().eq(5).all():
        raise ValueError("Invalid orders")
    checked = check_scores(picks, market_data[1].index, fc[0])
    stats, nav, log, trades = replay(book, picks, market_data, fc, "fee", extra_dir=directory, **options)
    if stats["missing_path_days"]:
        raise ValueError("Missing minute path")
    with atomic_file_batch(DEST / stage / mode) as batch:
        for name, frame in [
            ("nav", nav.reset_index()),
            ("picks", picks),
            ("orders", log),
            ("trades", trades),
        ]:
            frame.to_csv(batch.path(name + ".csv"), index=False)
    print(stage, mode, *(round(stats[k], 5) for k in ("annual", "drawdown", "score")), flush=True)
    stats.update(
        stage=stage,
        mode=mode,
        checked=checked,
        cut_days=picks.loc[picks.scale.lt(1), "date"].nunique(),
        swaps=int(picks.slot.eq(-35).sum()),
    )
    return stats


def nav_at(path):
    return pd.read_csv(path / "nav.csv", index_col="date", parse_dates=True, float_precision="round_trip")


def develop(group, clock):
    stage = f"dev_{group}_{clock}"
    directory = DEST / "recovery" / stage
    book, mkt, frames, fc = load_inputs(DEV, clock, directory)
    shadow = nav_at(ARCHIVE / f"dev_r38_{clock}" / "r37")
    risk = risk_inputs(clock, shadow)
    if group == "r40":
        selection = {k: allocate(frames["r37"], risk, k) for k in POLICIES}
    else:
        from scripts.archive.attack_husky.r41_fusion import ROUTES, alternatives, combine

        options = alternatives(frames, clock)
        policy = winner("r40")
        selection = {k: combine(options, risk, clock, k, policy) for k in ROUTES}
    results = []
    for name, picks in selection.items():
        row = execute(book, mkt, fc, directory, picks, stage, name)
        if name in ("r37", "r40"):
            expected = shadow if group == "r40" else nav_at(DEST / f"dev_r40_{clock}" / winner("r40"))
            pd.testing.assert_frame_equal(nav_at(DEST / stage / name), expected, atol=1e-6, rtol=0)
        results.append(row)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(results).to_csv(batch.path(stage + ".csv"), index=False)


def lock(group):
    rows = pd.concat([pd.read_csv(DEST / f"dev_{group}_{c}.csv").assign(clock=c) for c in CLOCKS])
    table = rows.pivot(index="mode", columns="clock", values="score").loc[rows["mode"].unique(), list(CLOCKS)]
    if not np.isfinite(table).all().all() or len(table) != (12 if group == "r40" else 10):
        raise ValueError("Incomplete development")
    table["combined"] = table["57"] * 0.5 + table["54"] * 0.25 + table["mix"] * 0.25
    table["eligible"] = rows[rows.clock.eq("57")].set_index("mode").drawdown.ge(-0.20)
    candidates = table.iloc[1:]
    if candidates.eligible.any():
        candidates = candidates[candidates.eligible]
    choice = candidates.combined.idxmax()
    print(choice, table.round(5), flush=True)
    with atomic_file_batch(DEST) as batch:
        table.to_csv(batch.path(f"{group}_scores.csv"))
        batch.path(f"{group}.json").write_text(json.dumps({"chosen": choice}))


if __name__ == "__main__":
    group, action = sys.argv[1:]
    if group not in ("r40", "r41") or action not in (*CLOCKS, "lock"):
        raise ValueError("Expected group and auction clock")
    if action == "lock":
        lock(group)
    else:
        develop(group, action)
