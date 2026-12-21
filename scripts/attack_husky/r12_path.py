"""Build causal auction paths from local L1 ticks and fit yearly T+1 models."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from itertools import pairwise

import lightgbm as lgb
import numpy as np
import pandas as pd
import pyarrow as pa

from scripts.attack_husky_execution import labels
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r08_retention import (
    FIELDS,
    OUT,
    ROOT,
    candidates,
    load_period,
    trajectory,
)
from src.atomic_file import atomic_file_batch
from src.datahub import DataRequest
from src.datahub.auction_tick_repository import AuctionTickRepository
from src.datahub.duckdb_frames import read_frame, write_frame

DEST = OUT.parent / "path"
DEEP = -0.03000001
PATH = [
    "ticks",
    "first_gap",
    "worst_gap",
    "underwater",
    "bid_share",
    "pressure_mean",
    "pressure_end",
    "recovery51",
    "late_flow",
    "late_move",
    "tail_move",
    "tail_volume",
    "tail_pressure",
    "from_low",
    "market_deep",
    "market_gap",
]
FEATURES = FIELDS + PATH


def snapshot_path(ticks):
    live = ticks.loc[
        ticks.md_time.between(92000000, 92451000)
        & ticks["last"].gt(0)
        & ticks.pre_close.gt(0)
        & ticks.bid1.eq(ticks.ask1)
        & ticks.bid1.eq(ticks["last"])
        & ticks.bid_size1.eq(ticks.ask_size1)
        & ticks.bid_size1.gt(0)
    ].copy()
    live.sort_values("md_time", inplace=True)
    live["jump"] = live["last"] / live.pre_close - 1
    live["deep"] = live.jump.lt(DEEP)
    live["pressure"] = (live.bid_size2 - live.ask_size2) / (live.bid_size1 + live.bid_size2 + live.ask_size2)
    live["bid"] = live.pressure.gt(0)
    by_stock = live.groupby("security_id")
    path = by_stock.agg(
        ticks=("jump", "size"),
        first_gap=("jump", "first"),
        worst_gap=("jump", "min"),
        underwater=("deep", "mean"),
        bid_share=("bid", "mean"),
        pressure_mean=("pressure", "mean"),
    )
    last = by_stock.tail(1).set_index("security_id")
    previous = (
        live.loc[live.md_time.le(92430000)]
        .drop_duplicates("security_id", keep="last")
        .set_index("security_id")
    )
    path["pressure_end"] = last.pressure
    path["recovery51"] = last.jump - path.worst_gap
    path["late_flow"] = last.bid_size1 / previous.bid_size1 - 1
    path["late_move"] = last["last"] / previous["last"] - 1
    path["price51"] = last["last"]
    path["amount51"] = last["last"] * last.bid_size1 * 100
    return path.rename_axis("ts_code").reset_index()


def extract(request):
    date, symbols = request
    day = date.strftime("%Y%m%d")
    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    repo = (
        AuctionTickRepository("data/tick_auction_parquet", storage="parquet")
        if day <= "20261030"
        else AuctionTickRepository()
    )
    with closing(repo):
        raw = repo.query(
            "tick", DataRequest(symbols=symbols, start=day, end=day, frequency="tick", adjust="none")
        )
        if raw is None:
            raise ValueError(f"Missing auction {day}")
        frame = snapshot_path(raw.data)
        frame["date"] = date
        return frame


def paths(year, workers):
    keys = pd.concat([read_frame(ROOT / f"panel{year}_{cutoff}.duckdb", columns=KEY) for cutoff in (54, 57)])
    groups = keys.drop_duplicates().groupby("date").ts_code.agg(tuple)
    data = pd.concat(workers.map(extract, groups.items()), ignore_index=True)
    write_frame(DEST / f"paths{year}.duckdb", data)
    print(year, len(groups), len(data), int(data.ticks.sum()), flush=True)


def enrich(pool, year):
    path = read_frame(DEST / f"paths{year}.duckdb")
    return join_path(pool, path)


def join_path(pool, path):
    frame = pool.merge(path, on=KEY, how="left", validate="one_to_one")
    frame["tail_move"] = frame.indicative / frame.price51 - 1
    frame["tail_volume"] = frame.matched / frame.amount51 - 1
    frame["tail_pressure"] = frame.imbalance - frame.pressure_end
    frame["from_low"] = frame.gap - frame.worst_gap
    frame["market_gap"] = frame.groupby("date").gap.transform("median")
    frame["market_deep"] = frame.gap.lt(DEEP).groupby(frame.date).transform("mean")
    return frame


def train_data(year):
    panel, exits, index = load_period(year)
    frame = enrich(trajectory(candidates(panel), load_period(year, 54)[0]), year)
    frame = path_labels(frame, exits, index)
    write_frame(
        DEST / f"train{year}.duckdb", frame[KEY + FEATURES + ["end_date", "payoff", "loss", "jump80"]]
    )
    print(
        year,
        len(frame),
        frame.ticks.isna().sum(),
        frame.filled.sum(),
        (frame.label.isna() & frame.filled).sum(),
        flush=True,
    )


def path_labels(frame, exits, index):
    frame = frame.copy()
    frame["limit"] = np.minimum(frame.limit, np.floor(frame.indicative * 103 + 1e-7) / 100)
    exits.loc[exits.fast, "weight"] = 1.0
    labels(frame, exits, index)
    frame["end_date"] = frame.date.map(dict(pairwise(index.index)))
    future = exits.reindex(pd.MultiIndex.from_arrays([frame.end_date, frame.ts_code])).reset_index(drop=True)
    overnight = future.open / future.pre_close - 1
    frame["loss"] = overnight.lt(-0.02).astype(float).where(overnight.notna())
    frame["jump80"] = (frame.auction / frame.indicative - 1).where(frame.auction.gt(0))
    net = frame.label.fillna(-0.10).where(frame.filled, 0).clip(-0.15, 0.15)
    frame["payoff"] = net - net.groupby(frame.date).transform("mean")
    return frame


def fit(year):
    data = pd.concat(
        [read_frame(DEST / f"train{y}.duckdb") for y in range(max(2020, year - 5), year)], ignore_index=True
    )
    fit_sample(year, data, DEST)


def fit_sample(year, data, dest):
    if not data.end_date.lt(pd.Timestamp(year, 1, 1)).all():
        raise ValueError("Unsettled training label")
    params = {
        "num_threads": 4,
        "num_leaves": 23,
        "min_data_in_leaf": 350,
        "learning_rate": 0.055,
        "feature_fraction": 0.85,
        "seed": 42,
        "deterministic": True,
        "force_col_wise": True,
        "verbosity": -1,
    }
    with atomic_file_batch(dest / "models" / str(year)) as batch:
        for key, objective in [("payoff", "regression"), ("loss", "binary"), ("jump80", "quantile")]:
            available = data[key].notna()
            config = dict(params, objective=objective)
            if key == "jump80":
                available &= data.gap.lt(DEEP)
                config.update(alpha=0.8, min_data_in_leaf=100)
            train = lgb.Dataset(data.loc[available, FEATURES], label=data.loc[available, key])
            model = lgb.train(config, train, num_boost_round=120)
            model.save_model(str(batch.path(key + ".txt")))
            print(year, key, int(available.sum()), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["paths", "train", "fit"])
    parser.add_argument("years", type=int, nargs="+")
    args = parser.parse_args()
    if args.action == "paths":
        with ProcessPoolExecutor(6) as workers:
            for year in args.years:
                paths(year, workers)
    else:
        for year in args.years:
            (train_data if args.action == "train" else fit)(year)
