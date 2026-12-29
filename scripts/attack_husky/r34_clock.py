"""Re-score the single-snapshot branches and recompute T+1 breadth at each cutoff."""

import json

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky import r08_retention as retention
from scripts.attack_husky import r12_path as path
from scripts.attack_husky import r19_deep as deep
from scripts.attack_husky.r01_research import select
from scripts.attack_husky.r02_volume import eligible_panel, load_period, volume_scores
from scripts.attack_husky.r02_volume_audit import winner_scores
from scripts.attack_husky.r02_volume_data import ROOT
from scripts.attack_husky.r29_repair import read_pool
from scripts.attack_husky_panel import CACHE, KEY
from src.datahub.duckdb_frames import read_frame, write_frame

OUT = CACHE / "r34"
CLOCKS = ("57", "mix", "54")


def combine(late, early, clock):
    if clock not in CLOCKS:
        raise ValueError(clock)
    if clock == "mix":
        sh = late.loc[late.ts_code.str.endswith(".SH")]
        sz = early.loc[early.ts_code.str.endswith(".SZ")].copy()
        sz["age"] += 3
        result = pd.concat([sh, sz], ignore_index=True)
    else:
        result = (early if clock == "54" else late).copy()
    result["gap_relative"] = result.gap - result.groupby("date").gap.transform("median")
    return result.sort_values(KEY).reset_index(drop=True)


def shortlist(data, paths, year, early, clock):
    def apply(frame, directory, names):
        for key in names:
            booster = lgb.Booster(model_file=str(directory / "models" / str(year) / f"{key}.txt"))
            frame[key] = booster.predict(frame[booster.feature_name()], num_threads=4)

    panel = eligible_panel(data.sort_values(KEY).reset_index(drop=True))
    current = winner_scores(panel, year, json.loads((ROOT / "frozen.json").read_text()))
    # Use the 54s full-market score only where a second update is allowed.
    joint = winner_scores(early, year, json.loads((ROOT / "frozen.json").read_text()))
    dual = (
        current.ts_code.str.endswith(".SH")
        if clock == "mix"
        else pd.Series(clock == "57", index=current.index)
    )
    earlier = early[early.ts_code.str.endswith(".SH")] if clock == "mix" else early
    frame = retention.trajectory(current, earlier if clock != "54" else earlier.iloc[:0])
    old = joint.set_index(KEY).score.reindex(pd.MultiIndex.from_frame(frame[KEY])).to_numpy()
    frame.loc[dual, "score"] = ((frame.score + old) / 2)[dual]
    frame["shared"] = frame.score.notna()
    apply(frame, retention.OUT, retention.TARGETS)
    for key in retention.TARGETS:
        frame["pred_" + key] = frame.pop(key)
    frame["pred_price"] = (
        (frame.indicative * (1 + frame.pred_drift)).clip(lower=frame.floor, upper=frame.ceiling).round(2)
    )
    frame["pred_amount"] = frame.matched * np.exp(frame.pred_liquidity)
    frame["adjusted"] = frame.pred_day - frame.pred_drift
    frame = path.join_path(frame, paths)
    apply(frame, path.DEST, ["payoff", "loss", "jump80"])
    frame = frame[frame.price.ge(2) & frame.shared]
    core = volume_scores(frame[frame.gap.ge(path.DEEP) & frame.old_pool])
    ranks = core.groupby("date")[["score", "mix", "adjusted"]].rank(pct=True)
    core["priority"] = 0.75 * ranks[["score", "mix"]].mean(axis=1) + 0.25 * ranks.adjusted
    main = select(core, "priority", 20).copy()
    main["slot"] = main.groupby("date").cumcount() + 1
    low = deep.add_deep_features(frame[frame.gap.lt(path.DEEP)].reset_index(drop=True))
    apply(
        low,
        deep.DEEP_DIR,
        ["deep_ret", "deep_ret_abs", "deep_sweet_ret", "deep_jump2", "deep_jump3", "deep_drift", "deep_q80"],
    )
    rank = low.groupby("date")[["deep_ret", "deep_sweet_ret", "deep_jump3"]].rank(pct=True)
    low["deep_score"] = 0.65 * rank.deep_ret + 0.20 * rank.deep_sweet_ret + 0.15 * (1 - rank.deep_jump3)
    top = select(low, "deep_score", 5).copy()
    top["slot"] = -(top.groupby("date").cumcount() + 1)
    confirm = select(low[low.slope.gt(0) & low.imbalance.gt(0)], "deep_score", 3).copy()
    confirm["slot"] = -(confirm.groupby("date").cumcount() + 11)
    fields = KEY + [
        "slot",
        "priority",
        "payoff",
        "loss",
        "jump80",
        "deep_ret",
        "deep_ret_abs",
        "deep_sweet_ret",
        "deep_jump2",
        "deep_jump3",
        "deep_drift",
        "deep_q80",
        "deep_score",
        "market_deep",
        "market_gap",
        "gap",
        "volatility",
        "star",
        "pred_price",
        "limit",
        "auction",
        "lots",
        "close",
        "indicative",
        "reference",
        "matched",
        "pred_amount",
        "pred_night",
        "pred_downside",
        "imbalance",
        "slope",
        "ratio",
        "free_intensity",
    ]
    return pd.concat([main, top, confirm], ignore_index=True)[fields]


def build(year):
    late = load_period(year)[0]
    early = load_period(year, 54)[0]
    paths = read_frame(path.DEST / f"paths{year}.duckdb")
    for clock in CLOCKS if year == 2026 else ("mix",):
        data = combine(late, early, clock)
        result = shortlist(data, paths, year, early, clock)
        if clock != "mix":
            ref = read_pool([year], int(clock))
            pd.testing.assert_frame_equal(result, ref[result.columns], check_dtype=False, rtol=0, atol=1e-10)
        else:
            write_frame(OUT / f"mix{year}.duckdb", result)
        print(year, clock, len(result), flush=True)


if __name__ == "__main__":
    import sys

    for arg in sys.argv[1:]:
        build(int(arg))
