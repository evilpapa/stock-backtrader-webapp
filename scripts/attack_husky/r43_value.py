"""Value the original fifth seat, each challenger, and unused cash at the same auction clock."""

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r35_seat import replace
from scripts.attack_husky.r37_capacity import BUDGETS
from scripts.attack_husky.r37_margin import day_weights, explanatory
from scripts.attack_husky.r38_clock import DEST as HISTORY
from scripts.attack_husky.r42_repair import CLOCKS, DEST, state
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

FIELDS = ("value", "downside", "used")
MODES = ("r37", "cash", "veto", "value25", "value50", "risk", "liquid", "blend", "minimum", "blend_cash")


def features(panel, clock, market):
    x = explanatory(panel)
    x["sh57"] = int(clock != "54")
    x["sz57"] = int(clock == "57")
    for name in ("advance", "deep", "stress", "weak"):
        x[name] = panel.date.map(market[name])
        if x[name].isna().any():
            raise ValueError("Missing market data")
    return x


def sample(rows, clock, year):
    if (
        rows.end_date.isna().any()
        or (rows.end_date <= rows.date).any()
        or rows.end_date.max() >= pd.Timestamp(year, 1, 1)
    ):
        raise ValueError("Invalid label cutoff")
    if rows.duplicated(KEY + ["budget"]).any() or not rows.groupby(["date", "budget"]).size().eq(6).all():
        raise ValueError("Missing candidate")
    x = features(rows, clock, state(clock))
    x["value"] = rows.reward
    x["downside"] = (-rows.reward).clip(lower=0)
    x["used"] = (rows.qty * rows.auction / rows.budget).where(rows.qty.gt(0), 0.0)
    if not np.isfinite(x[list(FIELDS)]).all().all() or not x.used.between(0, 1).all():
        raise ValueError("Invalid utilization")
    return x.join(rows[KEY + ["end_date"]])


def train():
    history = []
    audit = []
    for year in range(2022, 2027):
        for c in CLOCKS:
            rows = read_frame(HISTORY / f"training{year - 1}_{c}.duckdb")
            history.append(sample(rows, c, year))
        data = pd.concat(history[-5 * len(CLOCKS) :], ignore_index=True)
        if not data.groupby("date").size().eq(6 * len(BUDGETS) * len(CLOCKS)).all():
            raise ValueError("Unbalanced dates")
        x = data.drop(columns=[*KEY, "end_date", *FIELDS])
        params = {
            "objective": "regression",
            "num_threads": 4,
            "num_leaves": 15,
            "learning_rate": 0.04,
            "seed": 42,
            "verbosity": -1,
            "force_col_wise": True,
        }
        with atomic_file_batch(DEST / "models" / str(year)) as batch:
            for label in FIELDS:
                model = lgb.train(
                    params, lgb.Dataset(x, label=data[label], weight=day_weights(data)), num_boost_round=80
                )
                model.save_model(str(batch.path(label + ".txt")))
        audit.append(
            {
                "year": year,
                "rows": len(x),
                "days": data.date.nunique(),
                "last_label": data.end_date.max(),
                "used": data.used.mean(),
                "unfilled": data.used.eq(0).sum(),
            }
        )
        print(audit[-1], flush=True)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(audit).to_csv(batch.path("training.csv"), index=False)


def predict(base, scored, clock):
    tickets = pd.concat([base.loc[base.position.eq(5)], scored], ignore_index=True)
    if tickets.duplicated(KEY).any() or not tickets.groupby("date").size().eq(6).all():
        raise ValueError("Incomplete fifth seat")
    market = state(clock)
    outputs = []
    for year, group in tickets.groupby(tickets.date.dt.year):
        if year == 2021:
            continue
        panel = pd.concat([group.assign(budget=b) for b in BUDGETS], ignore_index=True)
        x = features(panel, clock, market)
        result = panel[KEY].copy()
        for name in FIELDS:
            model = lgb.Booster(model_file=str(DEST / "models" / str(year) / (name + ".txt")))
            result[name] = model.predict(x, validate_features=True, num_threads=4)
        if not np.isfinite(result[list(FIELDS)]).all().all():
            raise ValueError("Invalid prediction")
        result["used"] = result.used.clip(0, 1)
        result["downside"] = result.downside.clip(lower=0)
        outputs.append(result.groupby(KEY).mean())
    values = pd.concat(outputs)
    if len(values) != tickets.date.dt.year.gt(2021).sum():
        raise ValueError("Prediction coverage")
    return values


def select(base, scored, ref, values, mode):
    if mode not in MODES:
        raise ValueError(mode)
    if mode == "r37":
        return ref.copy()
    utility = values.value.copy()
    if mode == "risk":
        utility -= 0.25 * values.downside
    if mode == "liquid":
        utility -= 0.0025 * (1 - values.used)
    original = base.loc[base.position.eq(5), KEY].join(utility.rename("score"), on=KEY).set_index("date")
    candidate = scored.join(utility.rename("score"), on=KEY)
    edge = candidate.score - candidate.date.map(original.score)
    if mode in ("blend", "blend_cash"):
        edge = (edge + candidate["mean"]) / 2
    elif mode == "minimum":
        edge = np.minimum(edge, candidate["mean"])
    elif mode == "veto":
        chosen = ref.loc[ref.slot.eq(-35)].set_index("date").ts_code
        edge = candidate["mean"].where(edge.gt(0) & candidate.ts_code.eq(candidate.date.map(chosen)))
    if mode == "cash":
        selected = ref.copy()
    else:
        # R35's replacement helper has a strict 50bp threshold.
        selected = replace(base, scored.assign(edge=edge * 2 if mode == "value25" else edge), "edge18_50")
        if mode == "value25":
            selected["edge"] /= 2
    selected = selected.join(
        values.rename(columns=lambda name: "seat_" + name), on=KEY, validate="one_to_one"
    )
    selected["reserved"] = 0.0
    if mode in ("cash", "blend_cash"):
        skip = selected.position.eq(5) & selected.seat_value.lt(0)
        selected.loc[skip, "reserved"] = selected.loc[skip, "budget_fraction"]
        selected.loc[skip, "budget_fraction"] = 0.0
    return selected


def variants(base, scored, ref, clock):
    values = predict(base, scored, clock)
    return {mode: select(base, scored, ref, values, mode) for mode in MODES}


if __name__ == "__main__":
    train()
