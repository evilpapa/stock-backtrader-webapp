"""Rebuild same-clock fifth-seat labels and train pooled or clock-specific regressors."""

import sys
from itertools import pairwise

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r36_jump import DEST as PRIOR
from scripts.attack_husky.r37_capacity import (
    BUDGETS,
    RATE,
    exit_value,
    market,
    minute_arrays,
    proposals,
)
from scripts.attack_husky.r37_margin import compare, day_weights
from scripts.attack_husky.r37_margin import score as previous_score
from scripts.attack_husky_execution import fees, order_size, quantities
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

DEST = PRIOR.parent / "r38"
CLOCKS = ("57", "54", "mix")


def targets(frame, budget, contexts):
    wanted = order_size(frame.limit, budget, frame.star, RATE)
    qty = quantities(wanted, frame.auction, frame.limit, frame.lots, 0.15, frame.star).astype(int)
    cost = np.where(qty > 0, frame.auction * qty, 0.0)
    debit = cost + fees(cost, frame.date, False, RATE)
    proceeds = np.zeros(len(qty))
    for i, (row, context) in enumerate(zip(frame.itertuples(), contexts, strict=True)):
        if qty[i]:
            proceeds[i] = exit_value(row, int(qty[i]), *context)[0]
    reward = ((proceeds - debit) / budget).clip(-0.15, 0.15)
    if not np.isfinite(reward).all() or (debit > budget).any():
        raise ValueError("Invalid ticket target")
    return frame.assign(budget=budget, reward=reward, qty=qty)


def historical_labels(clock, year):
    base, new, (fc, _) = proposals([year], clock)
    frame = pd.concat([base[base.position.eq(5)], new], ignore_index=True)
    daily, index = market([year])
    frame["end_date"] = frame.date.map(dict(pairwise(index.index)))
    keys = pd.MultiIndex.from_arrays([frame.end_date, frame.ts_code], names=KEY)
    if keys.has_duplicates or frame.end_date.isna().any():
        raise ValueError("Ambiguous exit key")
    paths = minute_arrays(year, keys)
    if year >= 2022 and not all(np.isfinite(fc.get(k, np.nan)) for k in keys):
        raise ValueError("Missing clock-specific forecast")
    contexts = [
        (row, paths[k], fc.get(k)) for row, k in zip(daily.reindex(keys).itertuples(), keys, strict=True)
    ]
    data = pd.concat([targets(frame, b, contexts) for b in BUDGETS], ignore_index=True)
    return data


def prepare(clock, year):
    data = historical_labels(clock, year)
    if clock == "57":
        frozen = read_frame(PRIOR / f"labels{year}.duckdb")
        fields = KEY + ["budget", "end_date", "limit", "qty", "reward"]
        pd.testing.assert_frame_equal(frozen[fields], data[fields], check_dtype=False, atol=1e-12, rtol=0)
    write_frame(DEST / f"training{year}_{clock}.duckdb", data)
    print(year, clock, len(data), int(data.qty.gt(0).sum()), flush=True)


def design(frame, clock):
    new, ref, x = compare(frame)
    x["sh_clock"] = 54 if clock == "54" else 57
    x["sz_clock"] = 57 if clock == "57" else 54
    return new, ref, x


def train():
    history = {c: [] for c in CLOCKS}
    audit = []
    for year in range(2022, 2027):
        parts = []
        for clock in CLOCKS:
            history[clock].append(read_frame(DEST / f"training{year - 1}_{clock}.duckdb"))
            frame = pd.concat(history[clock][-5:], ignore_index=True)
            if frame.end_date.isna().any() or frame.end_date.max() >= pd.Timestamp(year, 1, 1):
                raise ValueError("Unresolved labels")
            new, ref, x = design(frame, clock)
            parts.append(x.assign(date=new.date, ts_code=new.ts_code, target=new.reward - ref.reward))
        counts = pd.concat(parts).groupby("date").size()
        if not counts.eq(len(CLOCKS) * len(BUDGETS) * 5).all():
            raise ValueError("Unbalanced clocks")
        with atomic_file_batch(DEST / "models" / str(year)) as batch:
            for name, sample in zip(
                (*CLOCKS, "pooled"), [*parts, pd.concat(parts, ignore_index=True)], strict=True
            ):
                x = sample.drop(columns=KEY + ["target"])
                params = {
                    "objective": "regression",
                    "num_leaves": 15,
                    "num_threads": 4,
                    "learning_rate": 0.04,
                    "seed": 42,
                    "verbosity": -1,
                    "force_col_wise": True,
                }
                model = lgb.train(
                    params,
                    lgb.Dataset(x, label=sample.target, weight=day_weights(sample)),
                    num_boost_round=80,
                )
                model.save_model(str(batch.path(name + ".txt")))
                audit.append(
                    {
                        "year": year,
                        "model": name,
                        "rows": len(x),
                        "days": len(counts),
                        "last_label": frame.end_date.max(),
                    }
                )
        print(year, len(counts), flush=True)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(audit).to_csv(batch.path("training.csv"), index=False)


def score(base, new, clock):
    joint = pd.concat([base[base.position.eq(5)], new], ignore_index=True)
    pieces = []
    for year, group in joint.groupby(joint.date.dt.year):
        if year == 2021:
            continue
        tickets = pd.concat([group.assign(budget=b) for b in BUDGETS], ignore_index=True)
        alt, _, x = design(tickets, clock)
        p = alt[KEY].copy()
        for name, field in [(clock, "local"), ("pooled", "pooled")]:
            model = lgb.Booster(model_file=str(DEST / "models" / str(year) / f"{name}.txt"))
            p[field] = model.predict(x, validate_features=True, num_threads=4)
        if (
            not p.groupby(KEY).size().eq(len(BUDGETS)).all()
            or not np.isfinite(p[["local", "pooled"]]).all().all()
        ):
            raise ValueError("Incomplete clock scores")
        pieces.append(p.groupby(KEY).mean())
    result = previous_score(base, new).join(pd.concat(pieces), on=KEY, validate="one_to_one")
    if result.loc[result.date.dt.year.gt(2021), ["mean", "local", "pooled"]].isna().any().any():
        raise ValueError("Missing model output")
    result["consensus"] = (result.pooled + result.local) / 2
    result["minimum"] = np.minimum(result.pooled, result.local)
    result["blend"] = (result.pooled + result["mean"]) / 2
    return result


if __name__ == "__main__":
    if sys.argv[1] == "train":
        train()
    else:
        for y in range(2021, 2026):
            prepare(sys.argv[1], y)
