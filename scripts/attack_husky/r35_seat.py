"""R35 rolling ticket-level comparison with a fixed fifth allocation."""

import json
from itertools import pairwise

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r34_route import (
    DEV,
    OUT,
    ROOT,
    anchor,
    append_bars,
    book_for_clock,
    cents,
    dates_for,
    market,
    pool_for,
    route,
    signals,
    simulate,
)
from scripts.attack_husky_execution import labels, order_size, quantities
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

MODES = ("raw20", "raw18", "raw15", "edge18_50", "edge18_100", "edge15_50", "edge15_100")


def choice():
    return json.loads((OUT / "route.json").read_text())["chosen"]


def features(frame):
    x = (
        frame[["gap", "slope", "ratio", "imbalance", "volatility", "matched", "payoff", "loss", "star"]]
        .astype(float)
        .copy()
    )
    x["premium"] = frame.limit / frame.indicative - 1
    x["sz"] = frame.ts_code.str.endswith(".SZ")
    x["touch_pool"] = frame.slot.eq(-35)
    x["slot"] = frame.slot
    return x.replace([np.inf, -np.inf], np.nan)


def make_sample(year):
    orig = pool_for([year], "57")
    orig = orig[orig.slot.gt(0) | orig.slot.le(-11)].copy()
    quote = np.where(
        orig.slot.gt(0),
        cents(orig.pred_price * 1.015),
        cents(orig.indicative * 1.02) if choice() == "base" else orig.limit,
    )
    orig["limit"] = np.minimum(orig.limit, quote)
    top = read_frame(OUT / f"top{year}_57.duckdb")
    panel = pd.concat([orig, top[top.required.eq(15)]], ignore_index=True)
    days = dates_for(year)
    exits = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY)
    labels(panel, exits, pd.Series(index=days, dtype=float))
    wanted = order_size(panel.limit, 50000, panel.star)
    qty = quantities(wanted, panel.auction, panel.limit, panel.lots, 0.15, panel.star)
    weight = (qty * panel.auction) / (panel.limit * wanted).where(wanted > 0)
    sample = features(panel)
    sample["target"] = (panel.label.fillna(-0.10) * weight).where(panel.filled, 0).clip(-0.15, 0.15)
    sample["end_date"] = panel.date.map(dict(pairwise(days)))
    if sample[["target", "end_date"]].isna().any().any():
        raise ValueError("Incomplete training data")
    return sample


def fit():
    samples = {}
    history = []
    for year in range(2022, 2027):
        samples[year - 1] = make_sample(year - 1)
        train = pd.concat([f for y, f in samples.items() if y >= year - 5], ignore_index=True)
        end = train.end_date.max()
        if end >= dates_for(year)[0]:
            raise ValueError("Unmatured label")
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
            lgb.Dataset(train.drop(columns=["target", "end_date"]), label=train.target),
            num_boost_round=80,
        )
        with atomic_file_batch(OUT) as batch:
            model.save_model(str(batch.path(f"edge{year}.txt")))
        history.append({"year": year, "rows": len(train), "end": end})
        print(history[-1], flush=True)
    with atomic_file_batch(OUT) as batch:
        pd.DataFrame(history).to_csv(batch.path("training.csv"), index=False)


def extend(book, years):
    for year in years:
        append_bars(book, read_frame(OUT / f"extra_bars{year}.duckdb"))


def inputs(base, years, clock):
    fc, efc = signals(years, clock)
    pieces = []
    for y in years:
        top = read_frame(OUT / f"top{y}_{clock}.duckdb")
        old = base[base.position.eq(5) & base.date.dt.year.eq(y)]
        top["edge"] = np.nan
        if y >= 2022:
            model = lgb.Booster(model_file=str(OUT / f"edge{y}.txt"))
            old_scores = pd.Series(
                model.predict(features(old), validate_features=True, num_threads=4), index=old.date
            )
            top["edge"] = model.predict(features(top), validate_features=True, num_threads=4) - top.date.map(
                old_scores
            )
            if not np.isfinite(top.edge).all():
                raise ValueError("Missing old or new score")
            extra = read_frame(OUT / f"plus{y}_{clock}.duckdb").set_index(KEY, verify_integrity=True)
            for key, value in extra.forecast.items():
                fc.setdefault(key, value)
        pieces.append(top)
    return pd.concat(pieces, ignore_index=True), (fc, efc)


def replace(base, top, mode):
    if mode not in MODES:
        raise ValueError(mode)
    if mode.startswith("raw"):
        score = "expected"
        n = int(mode[3:])
        threshold = 0.01
    else:
        score = "edge"
        history, margin = mode[4:].split("_")
        n = int(history)
        threshold = int(margin) / 10000
    candidates = top[top.required.eq(n) & top[score].gt(threshold)]
    new = candidates.sort_values(["date", score, "ts_code"], ascending=[True, False, True]).drop_duplicates(
        "date"
    )
    old = base[base.position.eq(5)].set_index("date", verify_integrity=True)
    new = new.join(old[["budget_cap", "budget_fraction"]], on="date")
    new["position"] = 5
    keep = ~(base.position.eq(5) & base.date.isin(new.date))
    result = (
        pd.concat([base[keep], new], ignore_index=True)
        .sort_values(["date", "position"])
        .reset_index(drop=True)
    )
    if len(base) != len(result) or result.duplicated(KEY).any():
        raise ValueError("Invalid replacement")
    np.testing.assert_array_equal(
        result.budget_fraction, base.sort_values(["date", "position"]).budget_fraction
    )
    return result


def develop():
    fit()
    directory = OUT / "recovery" / "seat"
    base = route(anchor(DEV, "57"), choice(), "57")
    top, fc = inputs(base, DEV, "57")
    book = book_for_clock(DEV, "57", directory)
    extend(book, DEV)
    mkt = market(DEV)
    rows = []
    for mode in MODES:
        picks = replace(base, top, mode)
        row = simulate(book, picks, mkt, fc, "seat", mode, directory)
        rows.append(dict(**row, replacements=picks.slot.eq(-35).sum()))
    results = pd.DataFrame(rows)
    chosen = results.loc[results.score.idxmax(), "mode"]
    with atomic_file_batch(OUT) as batch:
        results.to_csv(batch.path("seat.csv"), index=False)
        batch.path("seat.json").write_text(json.dumps({"chosen": chosen, "anchor": choice()}))
    print(chosen, flush=True)


if __name__ == "__main__":
    develop()
