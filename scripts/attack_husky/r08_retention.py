"""R8–9. Estimate auction drift, liquidity and close-to-open retention from frozen data."""

import argparse
import json
from itertools import pairwise

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r03_consensus import dual_rank
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r04_repair import FIELDS, trajectory
from scripts.attack_husky.r04_repair_bars import prepare
from scripts.attack_husky.r02_volume_audit import YEARS, winner_scores
from scripts.attack_husky.r02_volume_model import candidates
from scripts.attack_husky.r01_research import select
from scripts.attack_husky.r02_volume import ROOT, load_period, volume_scores
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

OUT = ROOT.parent / "retention"
TARGETS = ["drift", "liquidity", "day", "night", "downside"]


def outcomes(pool, exits, index):
    dates = pool.date.map(dict(pairwise(index.index)))
    quotes = exits.reindex(pd.MultiIndex.from_arrays([dates, pool.ts_code])).reset_index(drop=True)
    # These columns are targets only. Preserve no-fill observations for auction diagnostics.
    price = pool.auction.where(pool.auction.gt(0))
    target = pd.DataFrame(index=pool.index)
    target["end_date"] = dates
    target["drift"] = price / pool.indicative - 1
    target["liquidity"] = np.log((price * pool.lots.where(pool.lots.gt(0)) * 100) / pool.matched)
    target["day"] = pool.close / pool.indicative - 1
    target["night"] = quotes.open / quotes.pre_close - 1
    target["downside"] = (-target.night).clip(lower=0)
    return target.replace([np.inf, -np.inf], np.nan)


def training(year):
    data, exits, index = load_period(year)
    pool = trajectory(candidates(data), load_period(year, 54)[0])
    labels = outcomes(pool, exits, index)
    frame = pool[KEY + FIELDS].join(labels)
    write_frame(OUT / f"train{year}.duckdb", frame)
    print(year, len(pool), labels.isna().sum().to_dict(), flush=True)


def fit(year):
    sample = pd.concat(
        [read_frame(OUT / f"train{y}.duckdb") for y in range(max(2020, year - 5), year)], ignore_index=True
    )
    fit_sample(year, sample, OUT)


def fit_sample(year, sample, dest):
    if not sample.end_date.lt(pd.Timestamp(year, 1, 1)).all():
        raise ValueError("Unresolved labels in training period")
    params = {
        "objective": "regression",
        "num_threads": 4,
        "num_leaves": 23,
        "learning_rate": 0.06,
        "min_data_in_leaf": 400,
        "feature_fraction": 0.85,
        "deterministic": True,
        "force_col_wise": True,
        "seed": 42,
        "verbosity": -1,
    }
    with atomic_file_batch(dest / "models" / str(year)) as batch:
        for name in TARGETS:
            target = sample[name]
            if name == "liquidity":
                target = target.clip(-1, 3)
            else:
                target = target.clip(-0.2, 0.2)
            if name in ("day", "night", "downside"):
                target = target - target.groupby(sample.date).transform("mean")
            available = target.notna()
            train = lgb.Dataset(sample.loc[available, FIELDS], label=target[available])
            model = lgb.train(params, train, num_boost_round=120)
            model.save_model(str(batch.path(name + ".txt")))
            print(year, name, int(available.sum()), flush=True)


def predictions(period, cutoff):
    frozen = json.loads((ROOT / "frozen.json").read_text())
    prior, exits, index = load_period(period, 54)
    early = winner_scores(prior, period, frozen)
    if cutoff == 54:
        pool = trajectory(early, prior.iloc[:0])
        pool["shared"] = True
    else:
        current = winner_scores(load_period(period)[0], period, frozen)
        shared = dual_rank(current, early)
        pool = trajectory(current, prior)
        joint = (
            shared.set_index(KEY).score.reindex(pd.MultiIndex.from_frame(pool[KEY])).reset_index(drop=True)
        )
        pool["shared"] = joint.notna()
        pool["score"] = joint
    year = str(period)[:4]
    for name in TARGETS:
        model = lgb.Booster(model_file=str(OUT / "models" / year / (name + ".txt")))
        pool["pred_" + name] = model.predict(pool[FIELDS], num_threads=4)
    pool["pred_price"] = (
        (pool.indicative * (1 + pool.pred_drift)).clip(lower=pool.floor, upper=pool.ceiling).round(2)
    )
    pool["pred_amount"] = pool.matched * np.exp(pool.pred_liquidity)
    pool["adjusted"] = pool.pred_day - pool.pred_drift
    pool["total"] = pool.adjusted + pool.pred_night
    return pool, exits, index


def diagnose(pool, exits, index):
    truth = outcomes(pool, exits, index)
    data = pool[
        ["date", "gap", "indicative", "auction", "pred_price", "pred_night", "pred_drift", "pred_liquidity"]
    ].join(truth)
    rows = []
    for name, part in [
        ("all", data),
        ("deep", data[data.gap < -0.03000001]),
        ("mild", data[data.gap >= -0.03000001]),
    ]:
        error = (part.pred_price - part.auction) / part.indicative
        big = part.drift.ge(0.02)
        row = {
            "subset": name,
            "count": len(part),
            "priced": int(error.count()),
            "naive_mae": part.drift.abs().mean(),
            "mae": error.abs().mean(),
            "bias": error.mean(),
            "jumps": int(big.sum()),
            "jump_recall": part.loc[big, "pred_drift"].ge(0.02).mean(),
            "liquidity_mae": (part.liquidity - part.pred_liquidity).abs().mean(),
            "naive_liquidity": part.liquidity.abs().mean(),
        }
        for field in ("drift", "night"):
            paired = part.dropna(subset=[field])
            ranks = paired.groupby("date")[[field, "pred_" + field]].rank()
            corr = ranks.groupby(paired.date).corr().xs(field, level=1)["pred_" + field]
            row[field + "_ic"] = corr.mean()
            row[field + "_days"] = corr.count()
        rows.append(row)
    return rows


def limit_orders(picks, padding):
    price = np.floor(picks.pred_price * (1 + padding) * 100 + 1e-7) / 100
    return picks.assign(limit=np.minimum(picks.limit, price))


def strategies(pool):
    eligible = pool[pool.shared & (pool.price >= 2)]
    mild = eligible.gap.ge(-0.03000001)
    core = volume_scores(eligible[mild & eligible.old_pool])
    core["blend"] = core.groupby("date")[["score", "mix"]].rank(pct=True).mean(axis=1)
    anchor = select(core, "blend", 5)
    trials = {
        "anchor": anchor,
        "price05": limit_orders(anchor, 0.005),
        "price15": limit_orders(anchor, 0.015),
    }
    for field in ["pred_day", "adjusted", "pred_night", "total"]:
        core["ranked"] = 0.75 * core.blend + 0.25 * core.groupby("date")[field].rank(pct=True)
        trials[field] = select(core, "ranked", 5)
    trials["only_total"] = select(core, "total", 5)
    trials["total_limit"] = limit_orders(trials["total"], 0.015)
    deep = select(eligible[~mild], "total", 1)
    trials["deep_slot"] = pd.concat([deep, trials["total"]]).groupby("date").head(5)
    keep = (
        KEY
        + [
            "star",
            "limit",
            "auction",
            "lots",
            "close",
            "reference",
            "indicative",
            "matched",
            "volatility",
            "gap",
            "score",
            "blend",
            "pred_price",
            "pred_amount",
            "total",
            "adjusted",
        ]
        + ["pred_" + n for n in TARGETS]
    )
    return pd.concat(
        [p.reindex(columns=keep).assign(variant=n) for n, p in trials.items()], ignore_index=True
    )


def score(period):
    diagnostics = []
    for cutoff in (57, 54):
        pool, exits, index = predictions(period, cutoff)
        picks = strategies(pool)
        write_frame(OUT / f"picks{period}_{cutoff}.duckdb", picks)
        for row in diagnose(pool, exits, index):
            diagnostics.append({"year": period, "cutoff": cutoff, **row})
        print(period, cutoff, len(picks), flush=True)
    with atomic_file_batch(OUT) as batch:
        pd.DataFrame(diagnostics).to_csv(batch.path(f"quality{period}.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["training", "fit", "score", "bars"])
    parser.add_argument("years", nargs="*")
    args = parser.parse_args()
    for value in args.years or (range(2020, 2027) if args.stage == "training" else YEARS):
        period = value if value == "2026dec" else int(value)
        if args.stage == "bars":
            prepare(period, OUT)
        else:
            {"training": training, "fit": fit, "score": score}[args.stage](period)
