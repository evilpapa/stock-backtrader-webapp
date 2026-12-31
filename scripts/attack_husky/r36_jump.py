"""Point-in-time jump and conditional day-return forecasts for low auction quotes."""

import sys

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky_panel import CACHE, KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

DEST = CACHE / "r36"
TARGETS = ("median_jump", "upper_jump", "prob_jump", "after_jump")
DEEP = -0.03000001


def features(q, clock):
    if clock not in ("54", "57"):
        raise ValueError(clock)
    p = q["last" + clock]
    v = q["bid_size1" + clock]
    buy = q["bid_size2" + clock]
    sell = q["ask_size2" + clock]
    ref = q["pre_close" + clock]
    x = pd.DataFrame(index=q.index)
    x["price"] = p
    x["gap"] = p / ref - 1
    x["floor_gap"] = p / q["min" + clock] - 1
    x["slope"] = p / q.lastbase - 1
    x["matched"] = p * v * 100
    x["growth"] = v / q.bid_size1base - 1
    x["imbalance"] = (buy - sell) / (buy + sell + v)
    x["pressure"] = (buy - sell) / v
    x["age"] = (92400000 + int(clock) * 1000 - q["md_time" + clock]) / 1000
    x["sz"] = q.ts_code.str.endswith(".SZ")
    x["board20"] = q.ts_code.str.startswith(("30", "688"))
    if clock == "57":
        x["change"] = p / q.last54 - 1
        x["volume_gain"] = v / q.bid_size154 - 1
        x["pressure_gain"] = x.pressure - (q.bid_size254 - q.ask_size254) / q.bid_size154
    if (x.age < 0).any():
        raise ValueError("Post-decision quote")
    return x.replace([np.inf, -np.inf], np.nan)


def dataset(y, clock):
    q = read_frame(CACHE / f"auction{y}.duckdb")
    close = read_frame(CACHE / f"daily{y}.duckdb", columns=KEY + ["close"]).set_index(
        KEY, verify_integrity=True
    )
    return training_rows(q, close, clock)


def training_rows(q, close, clock):
    price = q["last" + clock]
    gap = price / q["pre_close" + clock] - 1
    q = q.loc[price.gt(0) & gap.lt(DEEP) & q.ts_code.str.startswith(("60", "00", "30", "688"))].reset_index(
        drop=True
    )
    x = features(q, clock)
    x["jump"] = q.auction.where(q.auction.gt(0)) / x.price - 1
    x["gain"] = q.join(close, on=KEY).close / q.auction.where(q.auction.gt(0)) - 1
    return pd.concat([q[KEY], x], axis=1)


def forecast(train, current, clock, year):
    result = current[KEY + ["price", "jump", "gain"]].copy()
    if train.date.max() >= current.date.min():
        raise ValueError("Overlapping train and test")
    models = fit_sample(train, DEST / "models" / f"{year}_{clock}")
    for name, model in models.items():
        result[name] = model.predict(current[model.feature_name()], num_threads=4)
    if not np.isfinite(result[list(TARGETS)]).all().all():
        raise ValueError("Invalid predictions")
    return result


def fit_sample(train, directory):
    names = [k for k in train if k not in KEY + ["jump", "gain"]]
    valid = train.jump.notna()
    models = {}
    with atomic_file_batch(directory) as batch:
        for name in TARGETS:
            params = {
                "num_leaves": 15,
                "learning_rate": 0.05,
                "seed": 42,
                "num_threads": 4,
                "verbosity": -1,
                "force_col_wise": True,
            }
            mask = valid
            if name == "after_jump":
                mask = valid & train.jump.ge(0.02) & train.gain.notna()
                target = train.gain.clip(-0.2, 0.2)
                params["objective"] = "regression"
            elif name == "prob_jump":
                target = train.jump.ge(0.02).astype(float)
                params["objective"] = "binary"
            else:
                target = train.jump.clip(-0.2, 0.2)
                params.update(objective="quantile", alpha=0.5 if name == "median_jump" else 0.8)
            model = lgb.train(
                params, lgb.Dataset(train.loc[mask, names], label=target[mask]), num_boost_round=60
            )
            model.save_model(str(batch.path(name + ".txt")))
            models[name] = model
    return models


def run(clock):
    past = []
    stats = []
    for y in range(2020, 2027):
        f = dataset(y, clock)
        if past:
            train = pd.concat(past[-5:], ignore_index=True)
            out = forecast(train, f, clock, y)
            write_frame(DEST / f"jump{y}_{clock}.duckdb", out)
            valid = out.dropna(subset=["jump"])
            big = valid[valid.jump.ge(0.02)]
            row = {
                "year": y,
                "clock": clock,
                "n": len(f),
                "prints": len(valid),
                "fit_end": train.date.max(),
                "mae0": valid.jump.abs().mean(),
                "mae": (valid.jump - valid.median_jump).abs().mean(),
                "coverage": valid.jump.le(valid.upper_jump).mean(),
                "jumps": len(big),
                "recall": big.prob_jump.ge(0.35).mean(),
                "brier": ((valid.jump.ge(0.02).astype(float) - valid.prob_jump) ** 2).mean(),
            }
            stats.append(row)
            print(y, clock, len(out), row["mae"], flush=True)
        past.append(f)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(stats).to_csv(batch.path(f"quality{clock}.csv"), index=False)


if __name__ == "__main__":
    run(sys.argv[1])
