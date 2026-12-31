"""Compare pre-registered candidates at three clocks under the R42 execution model."""

import json
import sys

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import replay
from scripts.attack_husky.r34_route import append_bars
from scripts.archive.attack_husky.r39_review import check_scores
from scripts.archive.attack_husky.r42_develop import DEV, inputs
from scripts.attack_husky.r42_repair import CLOCKS, state, tilt
from scripts.attack_husky.r44_exit import MODES, adjustment, forecasts, size
from scripts.attack_husky.r44_models import DEST, PRIOR
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame


def load(years, clock, directory):
    book, mkt, fc, base, scored, ref = inputs(years, clock, directory)
    for path in sorted((PRIOR / "recovery").glob("*/extra*.duckdb")):
        if int(path.stem[5:]) in years:
            append_bars(book, read_frame(path))
    return book, mkt, fc, base, scored, ref, tilt(ref, state(clock), "liquid")


def run(book, mkt, fc, directory, picks, stage, arm, method, **options):
    check_scores(picks, mkt[1].index, fc[0])
    stats, nav, orders, trades = replay(
        book, picks, mkt, fc, "fee", extra_dir=directory, adjust_target=adjustment(picks, method), **options
    )
    if stats["missing_path_days"] or not picks.groupby("date").size().eq(5).all():
        raise ValueError("Incomplete execution")
    if "tracked_batch" in picks:
        opening = np.minimum(nav.nav / 2, nav.cash).shift(1, fill_value=options.get("capital", 1e6) / 2)
        np.testing.assert_allclose(picks.tracked_batch, picks.date.map(opening), atol=1e-6, rtol=0)
    if arm == "r42":
        source = f"dev_r42_{stage.split('_')[-1]}/liquid" if stage.startswith("dev_") else stage + "/r42"
        for name, frame in [("nav", nav.reset_index()), ("orders", orders), ("trades", trades)]:
            expected = pd.read_csv(PRIOR / source / (name + ".csv"))
            for field in ("date", "entry", "end"):
                if field in expected and pd.api.types.is_datetime64_any_dtype(frame[field]):
                    expected[field] = pd.to_datetime(expected[field])
            pd.testing.assert_frame_equal(
                expected, frame.reset_index(drop=True), rtol=0, atol=1e-6, check_dtype=False
            )
    with atomic_file_batch(DEST / stage / arm) as batch:
        for name, frame in [
            ("picks", picks),
            ("nav", nav.reset_index()),
            ("orders", orders),
            ("trades", trades),
        ]:
            frame.to_csv(batch.path(name + ".csv"), index=False)
    print(stage, arm, round(stats["annual"], 6), round(stats["drawdown"], 6), flush=True)
    return {**stats, "stage": stage, "arm": arm, "swaps": picks.slot.eq(-35).sum()}


def develop(group, clock):
    stage = f"dev_{group}_{clock}"
    directory = DEST / "recovery" / stage
    book, mkt, fc, base, scored, ref, anchor = load(DEV, clock, directory)
    signals = forecasts(clock)
    common = book, mkt, fc, directory
    rows = []
    if group == "r44":
        for mode in MODES:
            picks = size(anchor, signals, mode)
            rows.append(run(*common, picks, stage, mode, mode))
    else:
        from scripts.attack_husky.r45_budget import RULES, policies, route

        policy = policies(base, scored, ref, clock, signals, "r42")
        for name in RULES:
            picks = route(*common, policy, name, "r42")
            rows.append(run(*common, picks, stage, name, "r42"))
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path(stage + ".csv"), index=False)


def lock(group):
    rows = pd.concat([pd.read_csv(DEST / f"dev_{group}_{c}.csv").assign(clock=c) for c in CLOCKS])
    ranking = rows.pivot(index="arm", columns="clock", values="score").loc[rows.arm.unique(), list(CLOCKS)]
    if not np.isfinite(ranking).all().all() or len(ranking) != (10 if group == "r44" else 9):
        raise ValueError("Incomplete comparison")
    ranking["combined"] = 0.5 * ranking["57"] + 0.25 * (ranking["54"] + ranking["mix"])
    ranking["eligible"] = rows[rows.clock.eq("57")].set_index("arm").drawdown.ge(-0.20)
    ranking["changed"] = ranking[list(CLOCKS)].ne(ranking.loc["r42", list(CLOCKS)]).any(axis=1)
    new = ranking.loc[ranking.changed & ~ranking.index.isin(["r42", "joint"])]
    if new.eligible.any():
        new = new.loc[new.eligible]
    winner = new.combined.idxmax()
    with atomic_file_batch(DEST) as batch:
        ranking.to_csv(batch.path(group + "_scores.csv"))
        batch.path(group + ".json").write_text(json.dumps({"chosen": winner}))
    print(winner, ranking.round(5))


if __name__ == "__main__":
    group, action = sys.argv[1:]
    if group not in ("r44", "r45") or action not in (*CLOCKS, "lock"):
        raise ValueError("Expected group and clock")
    if action == "lock":
        lock(group)
    else:
        develop(group, action)
