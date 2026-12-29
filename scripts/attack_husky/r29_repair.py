"""R29–30: causal auction repair and board-specific reranking of the frozen shortlist."""

from itertools import pairwise

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from scripts.attack_husky.r08_retention import limit_orders
from scripts.attack_husky.r12_path import DEST as PATH
from scripts.attack_husky.r21_combine import read_deep_pool
from scripts.attack_husky_execution import labels
from scripts.attack_husky_milestone_1 import YEARS, select_orders
from scripts.attack_husky_panel import CACHE, KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

DEST = CACHE / "r29"
BASE = [
    "slot",
    "priority",
    "payoff",
    "loss",
    "jump80",
    "gap",
    "market_gap",
    "volatility",
    "pred_night",
    "pred_downside",
    "imbalance",
    "slope",
    "ratio",
    "free_intensity",
]
A = ["recency", "fade", "breaks", "decay"]
B = ["repair", "slope", "ratio", "increment", "interaction"]
EXTENDED = BASE + A + ["repair", "increment", "interaction", "cross"]
LINEAR = ("history", "auction_flow", "joint")
LEARNED = ("original", "pooled", "separate")


def board(codes):
    return np.select(
        [codes.str.startswith(x) for x in ("60", "00", "30", "688")],
        ["SH", "SZ", "GEM", "STAR"],
        default="unknown",
    )


def prior_features(daily, upper, keys):
    """Gather the previous 20 market sessions, excluding the decision date even when suspended."""
    days = pd.DatetimeIndex(daily.index.get_level_values("date").unique()).sort_values()
    row = days.get_indexer(keys.date)
    if (row < 20).any():
        raise ValueError("Missing warmup or decision date")
    window = days.to_numpy()[row[:, None] - np.arange(1, 21)]
    sample = pd.MultiIndex.from_arrays([window.ravel(), np.repeat(keys.ts_code.to_numpy(), 20)], names=KEY)
    raw = daily.reindex(sample)
    high = raw.high.to_numpy().reshape(-1, 20)
    close = raw.close.to_numpy().reshape(-1, 20)
    amount = raw.amount.to_numpy().reshape(-1, 20)
    bound = upper.reindex(sample).to_numpy().reshape(-1, 20)
    hit = high >= bound - 0.0001
    recent = hit.argmax(axis=1)
    any_hit = hit.any(axis=1)
    result = keys.copy()
    result["recency"] = np.where(any_hit, np.exp(-recent / 5), 0)
    result["breaks"] = (hit & (close < bound - 0.0001))[:, :10].sum(axis=1)
    result["fade"] = np.nanmax((high / close - 1)[:, :10], axis=1)
    last_amount = amount[np.arange(len(keys)), recent]
    result["decay"] = np.where(any_hit, amount[:, :3].mean(axis=1) / np.maximum(last_amount, 1), np.nan)
    return result


def features(pool, daily, upper, path, ticks):
    keys = pool[KEY].drop_duplicates()
    static = prior_features(daily, upper, keys)
    f = pool.merge(static, on=KEY, validate="many_to_one").merge(
        path[KEY + ["worst_gap"]], on=KEY, how="left", validate="many_to_one"
    )
    base = ticks.lastbase * ticks.bid_size1base * 100
    f["increment"] = f.matched - base.reindex(pd.MultiIndex.from_frame(f[KEY])).to_numpy()
    f["repair"] = ((1 + f.gap) / (1 + f.worst_gap) - 1).clip(lower=0)
    f["interaction"] = (-f.gap).clip(lower=0) * f.repair * np.log1p(f.ratio)
    f["cross"] = f.recency * f.fade * f.repair * np.log1p(f.ratio)
    f["board"] = board(f.ts_code)
    if f.board.eq("unknown").any() or not f.increment.notna().all():
        raise ValueError("Missing board or base snapshot")
    return f


def history(year):
    daily = pd.concat(
        [
            read_frame(CACHE / f"daily{y}.duckdb", columns=KEY + ["high", "pre_close", "amount", "close"])
            for y in (year - 1, year)
        ]
    ).set_index(KEY, verify_integrity=True)
    ticks = pd.concat(
        [
            read_frame(CACHE / f"auction{y}.duckdb", columns=KEY + ["lastbase", "bid_size1base", "max57"])
            for y in (year - 1, year)
        ]
    ).set_index(KEY, verify_integrity=True)
    code = daily.index.get_level_values("ts_code")
    fallback = (
        np.floor(daily.pre_close * np.where(code.str.startswith(("688", "30")), 120, 110) + 0.500001) / 100
    )
    return daily, ticks.max57.reindex(daily.index).fillna(fallback), ticks


def panels():
    days = benchmark()
    for year in YEARS:
        daily, upper, ticks = history(year)
        path = read_frame(PATH / f"paths{year}.duckdb", columns=KEY + ["worst_gap"])
        dates = days.loc[days.index.year == year]
        exits = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY)
        for cutoff in (57, 54):
            data = features(read_deep_pool([year], cutoff), daily, upper, path, ticks)
            if cutoff == 57:
                core = data.loc[data.slot.gt(0)].copy().reset_index(drop=True)
                outcome = labels(limit_orders(core, 0.015), exits, dates)
                core["target"] = outcome.label.fillna(-0.10).where(outcome.filled, 0.0).clip(-0.15, 0.15)
                core["end_date"] = core.date.map(dict(pairwise(dates.index)))
                if core.end_date.isna().any() or (core.end_date.dt.year != year).any():
                    raise ValueError("Label boundary")
                write_frame(
                    DEST / f"train{year}.duckdb", core[KEY + EXTENDED + ["board", "end_date", "target"]]
                )
                print(
                    year,
                    len(core),
                    int(outcome.filled.sum()),
                    int((outcome.filled & outcome.label.isna()).sum()),
                    flush=True,
                )
            write_frame(DEST / f"pool{year}_{cutoff}.duckdb", data)


def linear(core):
    ranks = core.groupby("date")[["recency", "fade", *B]].rank(pct=True).fillna(0.5)
    result = pd.DataFrame(index=core.index)
    result["history"] = ranks[["recency", "fade"]].mean(axis=1)
    result["auction_flow"] = ranks[B].mean(axis=1)
    result["joint"] = result.mean(axis=1)
    return result


def fit(year):
    data = pd.concat([read_frame(DEST / f"train{y}.duckdb") for y in range(max(2021, year - 5), year)])
    if not (data.end_date.lt(pd.Timestamp(year, 1, 1)) & data.end_date.gt(data.date)).all():
        raise ValueError("Training crosses forecast boundary")
    with atomic_file_batch(DEST / "models" / str(year)) as batch:
        for name in ("original", "pooled", "SH", "SZ", "GEM", "STAR"):
            part = data if name in LEARNED else data.loc[data.board.eq(name)]
            if len(part) < 500:
                continue
            fields = BASE if name == "original" else EXTENDED
            model = lgb.train(
                {
                    "objective": "regression",
                    "num_leaves": 15,
                    "learning_rate": 0.04,
                    "seed": 42,
                    "num_threads": 4,
                    "verbosity": -1,
                    "force_col_wise": True,
                },
                lgb.Dataset(part[fields], label=part.target),
                num_boost_round=80,
            )
            model.save_model(str(batch.path(f"{name}.txt")))
            print(year, name, len(part), data.end_date.max().date(), flush=True)


def learned(core):
    result = pd.DataFrame(index=core.index)
    for year, group in core.groupby(core.date.dt.year):
        if year == 2021:
            result.loc[group.index, list(LEARNED)] = 0.0
            continue
        for name in ("original", "pooled", "SH", "SZ", "GEM", "STAR"):
            target = name if name in LEARNED else "separate"
            part = group if name in LEARNED else group[group.board.eq(name)]
            if part.empty:
                continue
            path = DEST / "models" / str(year) / f"{name}.txt"
            if not path.exists() and target == "separate":
                result.loc[part.index, target] = result.loc[part.index, "pooled"]
                continue
            model = lgb.Booster(model_file=str(path))
            result.loc[part.index, target] = model.predict(part[model.feature_name()], num_threads=4)
    if not np.isfinite(result.to_numpy()).all():
        raise ValueError("Missing prediction")
    return result


def rerank(pool, name, scores=None):
    if name == "base":
        return select_orders(pool)
    core = pool.loc[pool.slot.gt(0)].copy()
    if scores is None:
        scores = linear(core) if name in LINEAR else learned(core)
    bonus = scores[name].groupby(core.date).rank(pct=True)
    core["new_rank"] = (20 - core.slot) / 19 + 0.25 * bonus
    core = core.sort_values(["date", "new_rank", "slot"], ascending=[True, False, True])
    core["old_slot"] = core.slot
    core["slot"] = core.groupby("date").cumcount() + 1
    return select_orders(pd.concat([core, pool.loc[pool.slot.lt(0)]], ignore_index=True))


def read_pool(years, cutoff):
    return pd.concat([read_frame(DEST / f"pool{y}_{cutoff}.duckdb") for y in years], ignore_index=True)


if __name__ == "__main__":
    panels()
