"""Budget-normalized matched opportunity cost and two-stage fill/return forecasts."""

import json

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r35_seat import features, replace
from scripts.attack_husky.r36_quote import DEST, DEV, TARGETS, load_book, market, run
from scripts.attack_husky.r37_capacity import BUDGETS, proposals
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

MODES = ("mean50", "small50", "large50", "worst50", "two50", "mean100", "two100")
INDEX = ["date", "budget"]


def explanatory(data):
    f = features(data)
    f["budget"] = data.budget
    f["cover"] = data.matched / data.budget
    f["shares"] = data.budget / data.limit
    f["gap_to_bid"] = data.limit / data.reference - 1
    f["available"] = data.available.fillna(20)
    f["bid_pad"] = data.limit / data.indicative - 1
    for name in TARGETS:
        f[name] = data[name]
    return f.replace([np.inf, -np.inf], np.nan)


def compare(data):
    challenger = data.slot.eq(-35)
    old = data.loc[~challenger].set_index(INDEX, verify_integrity=True, drop=False)
    new = data.loc[challenger]
    if not new.groupby(INDEX).size().eq(5).all() or len(new) != 5 * len(old):
        raise ValueError("Expected five alternatives per day and budget")
    ref = old.loc[pd.MultiIndex.from_frame(new[INDEX])].set_axis(new.index)
    x = explanatory(new)
    prior = explanatory(ref)
    return new, ref, pd.concat([x, prior.add_prefix("old_")], axis=1)


def day_weights(rows):
    return 1 / rows.groupby("date").ts_code.transform("size")


def train():
    history = []
    audit = []
    for y in range(2022, 2027):
        history.append(read_frame(DEST / f"labels{y - 1}.duckdb"))
        data = pd.concat(history[-5:], ignore_index=True)
        if data.end_date.isna().any() or data.end_date.max() >= pd.Timestamp(y, 1, 1):
            raise ValueError("Immature outcomes")
        new, ref, x = compare(data)
        filled = data.loc[data.qty.gt(0)]
        audit.append(
            {
                "year": y,
                "matured": data.end_date.max(),
                "rows": len(data),
                "days": data.date.nunique(),
                "filled": len(filled),
            }
        )
        with atomic_file_batch(DEST / "margin" / str(y)) as batch:
            for name, frame, target, weights in [
                ("delta", x, new.reward - ref.reward, day_weights(new)),
                ("fill", explanatory(data), data.utilization, day_weights(data)),
                ("unit", explanatory(filled), filled.unit, day_weights(filled)),
            ]:
                params = {
                    "num_leaves": 15,
                    "objective": "regression",
                    "learning_rate": 0.04,
                    "seed": 42,
                    "num_threads": 4,
                    "verbosity": -1,
                    "force_col_wise": True,
                }
                model = lgb.train(
                    params, lgb.Dataset(frame, label=target, weight=weights), num_boost_round=80
                )
                model.save_model(str(batch.path(name + ".txt")))
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(audit).to_csv(batch.path("training.csv"), index=False)


def predict(data, y):
    def apply(name, x):
        model = lgb.Booster(model_file=str(DEST / "margin" / str(y) / f"{name}.txt"))
        return model.predict(x, num_threads=4, validate_features=True)

    new, _old, x = compare(data)
    a = explanatory(data)
    dual = pd.Series(apply("fill", a).clip(0, 1) * apply("unit", a), index=data.index)
    ref = dual[~data.slot.eq(-35)].set_axis(pd.MultiIndex.from_frame(data.loc[~data.slot.eq(-35), INDEX]))
    delta = dual.loc[new.index].to_numpy() - ref.reindex(pd.MultiIndex.from_frame(new[INDEX])).to_numpy()
    out = new[KEY + ["budget"]].copy()
    out["direct"] = apply("delta", x)
    out["dual"] = delta
    if not np.isfinite(out[["direct", "dual"]]).all().all():
        raise ValueError("Nonfinite margins")
    return out


def score(base, new):
    joint = pd.concat([base.loc[base.position.eq(5)], new], ignore_index=True)
    frames = []
    for y, group in joint.groupby(joint.date.dt.year):
        if y == 2021:
            continue
        tickets = pd.concat([group.assign(budget=b) for b in BUDGETS], ignore_index=True)
        frames.append(predict(tickets, y))
    margin = pd.concat(frames, ignore_index=True).set_index(KEY + ["budget"], verify_integrity=True)
    direct = margin.direct.unstack()[list(BUDGETS)]
    result = pd.DataFrame(
        {
            "mean": direct.mean(axis=1),
            "small": direct[BUDGETS[0]],
            "large": direct[BUDGETS[-1]],
            "worst": direct.min(axis=1),
            "two": margin.dual.unstack().mean(axis=1),
        }
    )
    if not np.isfinite(direct).all().all() or len(result) != new.date.dt.year.gt(2021).sum():
        raise ValueError("Missing budget prediction")
    return new.join(result, on=KEY, validate="one_to_one")


def select(base, scored, mode):
    if mode == "raw18":
        return replace(base, scored, "raw18")
    if mode not in MODES:
        raise ValueError(mode)
    prefix = mode.rstrip("0123456789")
    margin = mode[len(prefix) :]
    return replace(base, scored.assign(edge=scored[prefix]), "edge18_" + margin)


def develop():
    train()
    base, new, fc = proposals(DEV, "57")
    scored = score(base, new)
    directory = DEST / "recovery" / "margin"
    book = load_book(DEV, "57", directory, expanded=True)
    mkt = market(DEV)
    rows = []
    for mode in ("raw18", *MODES):
        picks = select(base, scored, mode)
        row = run(book, picks, mkt, fc, "margin_dev", mode, directory)
        row["replaced"] = picks.slot.eq(-35).sum()
        rows.append(row)
    frame = pd.DataFrame(rows)
    winner = frame.set_index("mode").loc[list(MODES), "score"].idxmax()
    with atomic_file_batch(DEST) as batch:
        frame.to_csv(batch.path("margin.csv"), index=False)
        batch.path("margin.json").write_text(json.dumps({"chosen": winner}))
    print(winner, flush=True)


if __name__ == "__main__":
    develop()
