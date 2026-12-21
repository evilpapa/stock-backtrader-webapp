"""R4. Learn the auction trajectory, compare deep-gap subsets and freeze entry rules."""

import argparse
import json

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r03_consensus import dual_rank, variants
from scripts.attack_husky_execution import labels
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r02_volume_audit import YEARS, selection, winner_scores
from scripts.attack_husky.r02_volume_model import VOLUME, candidates
from scripts.attack_husky.r01_research import select
from scripts.attack_husky.r02_volume import ROOT, load_period, report
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

OUT = ROOT.parent / "repair"
FLOW = ["gap", "slope", "matched", "pressure", "imbalance", "intensity", "growth", "ratio"]
FIELDS = (
    VOLUME
    + ["change", "inflow", "delta_bid", "delta_imbalance", "recovered", "impulse"]
    + [f"{k}_board" for k in FLOW]
)
DEEP = ["deep_random", "deep_rule", "deep_volume", "deep_model", "deep_confirm"]


def trajectory(pool, earlier):
    early = earlier.set_index(KEY).reindex(pd.MultiIndex.from_frame(pool[KEY])).reset_index(drop=True)
    pool["change"] = pool.indicative / early.indicative - 1
    pool["inflow"] = pool.matched / early.matched - 1
    pool["delta_bid"] = pool.demand - early.demand
    pool["delta_imbalance"] = pool.imbalance - early.imbalance
    pool["recovered"] = pool.slope / pool.base_gap.abs().clip(lower=0.005)
    pool["impulse"] = pool.inflow * pool.change
    for field in FLOW:
        pool[field + "_board"] = pool.groupby(["date", "board20"])[field].rank(pct=True)
    return pool.replace([np.inf, -np.inf], np.nan)


def training(year):
    panel, exits, index = load_period(year)
    pool = trajectory(candidates(panel), load_period(year, 54)[0])
    exits.loc[exits.fast, "weight"] = 1.0
    labels(pool, exits, index)
    train = pool.loc[pool.filled, KEY + FIELDS + ["label"]].copy()
    train["end_date"] = train.date.map(index.index.to_series().shift(-1))
    train["target"] = train.label.fillna(-0.10).clip(-0.15, 0.15)
    train["target"] -= train.groupby("date").target.transform("mean")
    write_frame(OUT / f"train{year}.duckdb", train)
    print(year, len(train), train.label.isna().sum(), flush=True)


def fit(year):
    data = pd.concat(
        [read_frame(OUT / f"train{y}.duckdb") for y in range(max(2020, year - 5), year)], ignore_index=True
    )
    if not data.end_date.lt(pd.Timestamp(year, 1, 1)).all():
        raise ValueError("Unsettled training label")
    params = {
        "objective": "regression",
        "learning_rate": 0.05,
        "num_leaves": 23,
        "min_data_in_leaf": 400,
        "feature_fraction": 0.85,
        "seed": 42,
        "deterministic": True,
        "force_col_wise": True,
        "num_threads": 5,
        "verbosity": -1,
    }
    model = lgb.train(params, lgb.Dataset(data[FIELDS], label=data.target), num_boost_round=160)
    with atomic_file_batch(OUT) as batch:
        model.save_model(str(batch.path(f"model{year}.txt")))
    print(year, len(data), flush=True)


def mix(core, deep, n):
    preferred = select(deep, "model", n)
    return pd.concat([preferred, core]).sort_values("date", kind="stable").groupby("date").head(10)


def entries(period, early_only=False):
    year = str(period)[:4]
    frozen = json.loads((ROOT / "frozen.json").read_text())
    prior = load_period(period, 54)[0]
    early = winner_scores(prior, period, frozen)
    if early_only:
        pool = early.copy()
        blend = variants(early)["blend"]
        # Missing last three seconds cannot be imputed with later observations.
        prior = prior.iloc[:0]
    else:
        pool = winner_scores(load_period(period)[0], period, frozen)
        blend = variants(dual_rank(pool, early))["blend"]
    pool = trajectory(pool, prior)
    model = lgb.Booster(model_file=str(OUT / f"model{year}.txt"))
    pool["model"] = model.predict(pool[FIELDS], num_threads=5)
    result = {"blend": blend, "volume": select(pool, "score")}
    liquid = pool[pool.price.ge(2)]
    deep = liquid[liquid.gap.lt(-0.03000001)]
    mild = liquid[liquid.gap.ge(-0.03000001)]
    confirmed = deep[(deep.slope > 0) & (deep.imbalance > 0) & (deep.ratio > 1)]
    result.update(
        deep_random=select(deep, "random"),
        deep_rule=select(confirmed, "random"),
        deep_volume=select(deep, "score"),
        deep_model=select(deep, "model"),
        deep_confirm=select(confirmed, "model"),
        all_model=select(liquid, "model"),
        mild=select(mild, "model"),
        priority=mix(blend, confirmed, 10),
        three=mix(blend, deep, 3),
        five=mix(blend, confirmed, 5),
        top5=select(liquid, "model", 5),
        blend5=blend.groupby("date").head(5),
    )
    keep = KEY + [
        "star",
        "limit",
        "auction",
        "lots",
        "close",
        "reference",
        "gap",
        "ratio",
        "slope",
        "imbalance",
        "score",
        "model",
        "blend",
        "age",
    ]
    return pd.concat(
        [p.reindex(columns=keep).assign(variant=name) for name, p in result.items()], ignore_index=True
    )


def prepare(period):
    for cutoff in [57, 54]:
        picks = entries(period, cutoff == 54)
        write_frame(OUT / f"picks{period}_{cutoff}.duckdb", picks)
        print(period, cutoff, len(picks), flush=True)


def tickets(name):
    return 5 if name in ("top5", "blend5") else 10


def evaluate(year):
    picks = read_frame(OUT / f"picks{year}_57.duckdb")
    _, exits, index = load_period(year)
    rows = []
    for name, group in picks.groupby("variant"):
        stats, _, _, _ = report(group, exits, index, stale_days=20, count=tickets(name))
        rows.append({"year": year, "variant": name, **stats})
    with atomic_file_batch(OUT) as batch:
        pd.DataFrame(rows).to_csv(batch.path(f"entry{year}.csv"), index=False)
    print(year, {r["variant"]: round(float(r["net"]), 3) for r in rows}, flush=True)


def freeze():
    summary = pd.concat([pd.read_csv(OUT / f"entry{y}.csv") for y in YEARS])
    scores = selection(summary)
    print(scores.round(4))
    choice = {"main": scores.index[0], "deep": scores.loc[scores.index.isin(DEEP)].index[0]}
    with atomic_file_batch(OUT) as batch:
        summary.to_csv(batch.path("entries.csv"), index=False)
        scores.to_csv(batch.path("scores.csv"))
        batch.path("choice.json").write_text(json.dumps(choice))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["training", "fit", "prepare", "evaluate", "freeze"])
    parser.add_argument("years", nargs="*")
    args = parser.parse_args()
    if args.stage == "freeze":
        freeze()
    else:
        for period in args.years or (range(2020, 2027) if args.stage == "training" else YEARS):
            action = {"training": training, "fit": fit, "prepare": prepare, "evaluate": evaluate}[args.stage]
            action(period if period == "2026dec" else int(period))
