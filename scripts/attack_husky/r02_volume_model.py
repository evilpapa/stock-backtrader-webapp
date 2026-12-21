"""Rolling volume study. Refit on completed labels with a five-year trailing window."""

import argparse

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky_execution import labels
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r01_research import FEATURES, select
from scripts.attack_husky.r02_volume import ROOT, load_period, report
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

VOLUME = FEATURES["depth"] + [
    "shrink",
    "surge",
    "vol_yday",
    "amount20",
    "free_cap",
    "pe",
    "turn_f",
    "turn_rank",
    "preceding_peak",
    "prev_gap",
    "limit_count",
    "matched",
    "increase",
    "base_gap",
    "free_intensity",
    "typical_intensity",
    "gap_floor",
    "demand",
    "buy_recovery",
    "hits",
    "rotation",
    "u1",
    "u2",
    "u3",
    "gap_rank",
    "strength_rank",
    "imbalance_rank",
]


def candidates(panel):
    frame = panel[panel.valid & panel.pool].copy().reset_index(drop=True)
    frame["limit"] = frame.wide_limit
    fields = ["gap", "typical_intensity", "imbalance"]
    frame[["gap_rank", "strength_rank", "imbalance_rank"]] = frame.groupby("date")[fields].rank(pct=True)
    return frame


def prepare_labels(year):
    data, exits, index = load_period(year)
    pool = candidates(data)
    train = volume_labels(pool, exits, index)
    write_frame(ROOT / f"train{year}.duckdb", train)


def volume_labels(pool, exits, index):
    pool = pool.copy()
    exits.loc[exits.fast, "weight"] = 1.0
    labels(pool, exits, index)
    pool["end_date"] = pool.date.map(index.index.to_series().shift(-1))
    print(index.index[-1].year, len(pool), pool.filled.sum(), pool.label.count(), flush=True)
    train = pool.loc[pool.label.notna(), KEY + VOLUME + ["label", "end_date"]].copy()
    # Cross-sectional excess is used only as a training target.
    train["relative"] = train.label - train.groupby("date").label.transform("mean")
    return train


def fit(history, date, base=False):
    fields = FEATURES["depth"] if base else VOLUME
    start = date - pd.DateOffset(years=5)
    sample = history.loc[(history.date >= start) & (history.end_date < date)]
    target = sample.label if base else sample.relative
    train = lgb.Dataset(sample[fields], label=target)
    params = {
        "objective": "regression",
        "learning_rate": 0.055,
        "num_leaves": 23,
        "min_data_in_leaf": 500,
        "feature_fraction": 0.85,
        "seed": 42,
        "deterministic": True,
        "force_col_wise": True,
        "num_threads": 5,
        "verbosity": -1,
    }
    return lgb.train(params, train, num_boost_round=120)


def predict(pool, models):
    assigned = pd.Series(np.nan, index=pool.index)
    for first in sorted(models, reverse=True):
        model = models[first]
        current = (pool.date >= first) & assigned.isna()
        if not current.any():
            continue
        assigned.loc[current] = model.predict(pool.loc[current, model.feature_name()], num_threads=5)
    if assigned.isna().any():
        raise ValueError("Missing rolling score")
    return assigned


def rolling(year):
    panel, exits, index = load_period(year)
    pool = candidates(panel)
    history = pd.concat(
        [read_frame(ROOT / f"train{y}.duckdb") for y in range(max(2020, year - 5), year + 1)],
        ignore_index=True,
    )
    starts = index.groupby(index.index.quarter).head(1).index
    base = fit(history, starts[0], base=True)
    models = {date: fit(history, date) for date in starts}
    pool["base"] = predict(pool, {starts[0]: base})
    pool["volume"] = predict(pool, {starts[0]: models[starts[0]]})
    pool["quarter"] = predict(pool, models)
    choices = {
        "base": select(pool, "base"),
        "volume": select(pool, "volume"),
        "core": select(pool[pool.gap >= -0.03000001], "volume"),
        "quarter": select(pool, "quarter"),
    }
    summaries = []
    with atomic_file_batch(ROOT / "models" / str(year)) as batch:
        base.save_model(str(batch.path("base.txt")))
        for date, model in models.items():
            model.save_model(str(batch.path(f"q{date.quarter}.txt")))
        for name, picks in choices.items():
            stats, equity, _, trades = report(picks, exits, index)
            summaries.append({"year": year, "variant": name, **stats})
            equity.to_csv(batch.path(name + "_ledger.csv"))
            trades.to_csv(batch.path(name + "_trades.csv"), index=False)
            print(
                year,
                name,
                round(stats["net"], 4),
                round(stats["drawdown"], 4),
                round(stats["trimmed"], 4),
                flush=True,
            )
        pd.DataFrame(summaries).to_csv(batch.path("summary.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["labels", "rolling"])
    parser.add_argument("years", type=int, nargs="+")
    args = parser.parse_args()
    for year in args.years:
        (prepare_labels if args.stage == "labels" else rolling)(year)
