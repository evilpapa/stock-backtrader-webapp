"""Select comparable candidates for auction repair and overnight risk experiments."""

import argparse

import lightgbm as lgb
import pandas as pd

from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r12_path import DEEP, DEST, FEATURES, enrich
from scripts.attack_husky.r04_repair_bars import prepare
from scripts.attack_husky.r08_retention import outcomes, predictions
from scripts.attack_husky.r02_volume_audit import example_rows
from scripts.attack_husky.r01_research import select
from scripts.attack_husky.r02_volume import volume_scores
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import write_frame


def shortlist(pool):
    eligible = pool.loc[pool.shared & (pool.price >= 2)]
    core = volume_scores(eligible[eligible.gap.ge(DEEP) & eligible.old_pool])
    ranks = core.groupby("date")[["score", "mix", "adjusted"]].rank(pct=True)
    core["priority"] = 0.75 * ranks[["score", "mix"]].mean(axis=1) + 0.25 * ranks.adjusted
    top = select(core, "priority", 20).copy()
    top["slot"] = top.groupby("date").cumcount() + 1
    deep = eligible[eligible.gap.lt(DEEP)]
    confirmed = deep[deep.imbalance.gt(0) & deep.slope.gt(0)]
    return pd.concat(
        [top, select(deep, "payoff", 1).assign(slot=-1), select(confirmed, "payoff", 1).assign(slot=-2)],
        ignore_index=True,
    )


def diagnostics(frame, exits, index):
    labels = outcomes(frame, exits, index)
    gap = frame.gap.lt(DEEP) & labels.drift.notna()
    eligible = labels.night.notna()
    event = labels.night[eligible].lt(-0.02)
    loss = frame.loss[eligible]
    ranks = loss.rank()
    positives = int(event.sum())
    auc = (ranks[event].mean() - (positives + 1) / 2) / (len(event) - positives)
    return {
        "total": len(frame),
        "missing_paths": frame.ticks.isna().sum(),
        "deep": gap.sum(),
        "coverage": labels.drift[gap].le(frame.jump80[gap]).mean(),
        "loss_rate": event.mean(),
        "auc": auc,
        "brier": ((loss - event.astype(float)) ** 2).mean(),
        "constant_brier": event.mean() * (1 - event.mean()),
    }


def score(period):
    year = int(str(period)[:4])
    quality = []
    for cutoff in (57, 54):
        pool, exits, index = predictions(period, cutoff)
        frame = enrich(pool, year)
        for key in ("payoff", "loss", "jump80"):
            model = lgb.Booster(model_file=str(DEST / "models" / str(year) / (key + ".txt")))
            frame[key] = model.predict(frame[FEATURES], num_threads=4)
        quality.append(dict(year=period, cutoff=cutoff, **diagnostics(frame, exits, index)))
        chosen = shortlist(frame)
        fields = KEY + [
            "slot",
            "priority",
            "payoff",
            "loss",
            "jump80",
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
        ]
        write_frame(DEST / f"picks{period}_{cutoff}.duckdb", chosen[fields])
        if period == 2026 and cutoff == 57:
            frame["rank_deep"] = (
                frame.payoff.where(frame.gap.lt(DEEP) & frame.shared & frame.price.ge(2))
                .groupby(frame.date)
                .rank(ascending=False)
            )
            examples = example_rows(frame)[
                [
                    "gap",
                    "payoff",
                    "loss",
                    "jump80",
                    "rank_deep",
                    "worst_gap",
                    "underwater",
                    "imbalance",
                    "slope",
                    "indicative",
                    "auction",
                    "pred_price",
                ]
            ]
            with atomic_file_batch(DEST) as batch:
                examples.to_csv(batch.path("examples.csv"))
        print(period, cutoff, len(chosen), flush=True)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(quality).to_csv(batch.path(f"quality{period}.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["score", "bars"])
    parser.add_argument("years", nargs="+")
    args = parser.parse_args()
    for year in args.years:
        if args.stage == "score":
            score(year if year == "2026dec" else int(year))
        else:
            prepare(int(year), DEST)
