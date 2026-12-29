"""Same-clock rolling tail and early-session waiting forecasts on ten available proposals."""

import sys
from itertools import pairwise

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r26_intraday import window_price
from scripts.attack_husky.r35_review import YEARS
from scripts.attack_husky.r37_capacity import proposals
from scripts.attack_husky.r38_replay import history_book, market
from scripts.attack_husky.r42_repair import CLOCKS, state
from scripts.attack_husky.r42_repair import DEST as PRIOR
from scripts.attack_husky.r43_value import features
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch

DEST = PRIOR.parent / "r44"


def morning(x, pool, opens, refs, close, vwap):
    out = x.copy()
    first = close[:, :5]
    out["entry_day"] = pool.close / pool.auction.where(pool.auction > 0) - 1
    out["overnight"] = opens / refs - 1
    out["from_open"] = first[:, 4] / opens - 1
    out["from_first"] = first[:, 4] / first[:, 0] - 1
    out["from_high"] = first[:, 4] / first.max(axis=1) - 1
    out["from_low"] = first[:, 4] / first.min(axis=1) - 1
    out["range5"] = (first.max(axis=1) - first.min(axis=1)) / opens
    out["rising"] = (np.diff(first, axis=1) > 0).mean(axis=1)
    mean_vwap = vwap[:, :5].mean(axis=1)
    out["vs_mean"] = first[:, 4] / np.where(mean_vwap > 0, mean_vwap, np.nan) - 1
    return out.replace([np.inf, -np.inf], np.nan)


def dataset(year, clock):
    base, new, _ = proposals([year], clock)
    pool = pd.concat([base, new], ignore_index=True)
    if pool.duplicated(KEY).any() or not pool.groupby("date").size().eq(10).all():
        raise ValueError("Incomplete ten-name pool")
    daily, index = market([year])
    end = pool.date.map(dict(pairwise(index.index)))
    if end.isna().any() or not end.dt.year.eq(year).all():
        raise ValueError("Unresolved exit date")
    keys = pd.MultiIndex.from_arrays([end, pool.ts_code], names=KEY)
    q = daily.reindex(keys).reset_index(drop=True)
    opens = q.open.where(q.open > 0)
    refs = q.pre_close.where(q.pre_close > 0)
    gap = opens / refs - 1
    book = history_book([year], clock, DEST / "training_paths" / clock)
    close, vwap, cap = [np.stack([book.paths[k][i] for k in keys]) for i in range(3)]
    early = window_price(vwap, cap, 6, 30)
    later = window_price(vwap, cap, 59, close.shape[1])
    x = features(pool.assign(budget=500000), clock, state(clock))
    after = morning(x, pool, opens, refs, close, vwap)
    meta = pool[KEY].assign(
        end=end,
        tail=gap.lt(-0.02).astype(float).where(gap.notna()),
        wait=pd.Series(later / early - 1).clip(-0.1, 0.1).where(gap.notna()),
    )
    return x, after, meta


def train(clock):
    if clock not in CLOCKS:
        raise ValueError(clock)
    history = []
    audit = []
    output = []
    for year in YEARS:
        current = dataset(year, clock)
        if history:
            previous = pd.concat([v[2] for v in history[-5:]], ignore_index=True)
            if previous.end.max() >= pd.Timestamp(year, 1, 1):
                raise ValueError("Training after cutoff")
            p = current[2][KEY + ["end"]].copy()
            with atomic_file_batch(DEST / "models" / clock / str(year)) as files:
                for i, field in enumerate(("tail", "wait")):
                    x = pd.concat([v[i] for v in history[-5:]], ignore_index=True)
                    valid = previous[field].notna()
                    params = {
                        "objective": "binary" if field == "tail" else "regression",
                        "num_threads": 3,
                        "num_leaves": 15,
                        "learning_rate": 0.04,
                        "seed": 42,
                        "verbosity": -1,
                        "force_col_wise": True,
                    }
                    model = lgb.train(
                        params,
                        lgb.Dataset(x.loc[valid], label=previous.loc[valid, field]),
                        num_boost_round=80,
                    )
                    model.save_model(str(files.path(field + ".txt")))
                    p[field] = model.predict(current[i], validate_features=True, num_threads=3)
                    truth = current[2][field]
                    audit.append(
                        {
                            "year": year,
                            "clock": clock,
                            "field": field,
                            "last_label": previous.end.max(),
                            "train": valid.sum(),
                            "excluded": (~valid).sum(),
                            "valid": truth.notna().sum(),
                            "spearman": p[field].corr(truth, method="spearman"),
                        }
                    )
            if not np.isfinite(p[["tail", "wait"]]).all().all():
                raise ValueError("Invalid forecast")
            output.append(p)
        history.append(current)
        print(clock, year, len(current[2]), flush=True)
    with atomic_file_batch(DEST) as files:
        pd.concat(output, ignore_index=True).to_csv(files.path("forecast_" + clock + ".csv"), index=False)
        pd.DataFrame(audit).to_csv(files.path("quality_" + clock + ".csv"), index=False)


if __name__ == "__main__":
    train(sys.argv[1])
