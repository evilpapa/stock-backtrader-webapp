"""Yearly walk-forward opening-gap and intraday waiting-premium forecasts for R26–28."""

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r21_combine import read_deep_pool
from scripts.attack_husky.r19_deep import DEEP_DIR
from scripts.attack_husky.r17_exit import EXIT_DIR, PATH_DEST, ROOT, _calendar_shifts
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r05_sell import MINUTES
from scripts.attack_husky.r02_volume_audit import YEARS
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

DEST = ROOT.parent / "r26"
# Number of completed bars, beginning at 09:31 and skipping 11:30.
OBS = (15, 30, 60, 90, 119, 149, 179)
OPEN_FIELDS = [
    "priority",
    "payoff",
    "loss",
    "jump80",
    "deep_jump2",
    "deep_drift",
    "market_deep",
    "market_gap",
    "gap",
    "volatility",
    "pred_night",
    "pred_downside",
    "imbalance",
    "slope",
    "ratio",
    "free_intensity",
    "reference",
    "matched",
    "pred_amount",
    "star",
]


def opening_features(pool):
    x = pool[OPEN_FIELDS].copy()
    x["relative_gap"] = x.gap - x.market_gap
    x["expected_move"] = pool.pred_price / pool.indicative - 1
    x["expected_growth"] = pool.pred_amount / pool.matched
    x["weekday"] = pool.date.dt.weekday
    for field in ["gap", "volatility", "loss", "payoff", "pred_night"]:
        x[field + "_relative"] = x[field] - x[field].groupby(pool.date).transform("mean")
    return x.replace([np.inf, -np.inf], np.nan)


def clock_features(close, volume, amount, opening, reference, n):
    """Use only the n completed bars, never the bar on which a slice will trade."""
    price = close[:, n - 1]
    prices = close[:, :n]
    total = amount[:, :n].sum(axis=1)
    vwap = total / np.maximum(volume[:, :n].sum(axis=1), 1)
    vwap[vwap <= 0] = np.nan
    recent = prices[:, -15:]
    features = pd.DataFrame(
        {
            "minute": n,
            "price": price,
            "open_gap": opening / reference - 1,
            "from_open": price / opening - 1,
            "from_reference": price / reference - 1,
            "vs_vwap": price / vwap - 1,
            "amount": total,
            "from_high": price / prices.max(axis=1) - 1,
            "from_low": price / prices.min(axis=1) - 1,
            "recent_pullback": price / recent.max(axis=1) - 1,
            "recent_rebound": price / recent.min(axis=1) - 1,
            "recent_vol": recent.std(axis=1) / reference,
            "rising": (np.diff(recent, axis=1) > 0).mean(axis=1),
        }
    )
    for step in (1, 3, 5, 10, 15, 30):
        features[f"r{step}"] = price / close[:, max(n - step - 1, 0)] - 1
        features[f"amount{step}"] = amount[:, max(n - step, 0) : n].sum(axis=1) / np.maximum(total, 1)
    return features.replace([np.inf, -np.inf], np.nan)


def window_price(vwap, cap, start, end):
    weights = cap[:, start:end]
    total = weights.sum(axis=1)
    amount = (np.nan_to_num(vwap[:, start:end]) * weights).sum(axis=1)
    return np.divide(amount, total, out=np.full(len(total), np.nan), where=total > 0)


def paths(year):
    parts = []
    for parent, prefix in [(PATH_DEST, "bars"), (EXIT_DIR, "bars_ext"), (DEEP_DIR, "bars_deep")]:
        parts.append(read_frame(parent / f"{prefix}{year}.duckdb"))
    return pd.concat(parts, ignore_index=True).drop_duplicates(KEY + ["minute"])


def dataset(year, cutoff, bars, quotes):
    periods = [year, "2026dec"] if year == 2026 else [year]
    pool = read_deep_pool(periods, cutoff).drop_duplicates(KEY).sort_values(KEY).reset_index(drop=True)
    keys = pool[KEY].copy()
    keys["date"] = pool.date.map(_calendar_shifts()[0])
    if not keys.date.dt.year.eq(year).all():
        raise ValueError("Opening label crosses the annual boundary")
    future = quotes.reindex(pd.MultiIndex.from_frame(keys)).reset_index(drop=True)
    gap = (future.open / future.pre_close - 1).where((future.open > 0) & (future.pre_close > 0))
    x = opening_features(pool)
    x["gap_target"] = gap.clip(-0.15, 0.15)
    x["tail_target"] = gap.lt(-0.02).astype(float).where(gap.notna())
    x.index = pd.MultiIndex.from_frame(pool[KEY])
    ordered = keys.merge(bars, on=KEY, how="left", validate="one_to_many").sort_values(KEY + ["minute"])
    grid = ordered.minute.to_numpy().reshape(len(pool), MINUTES)
    if not (grid == np.arange(MINUTES)).all():
        raise ValueError("Incomplete scheduled minute grid")
    pd.testing.assert_frame_equal(keys, ordered.iloc[::MINUTES][KEY].reset_index(drop=True))
    close, volume, amount, vwap, cap = [
        ordered[c].to_numpy().reshape(grid.shape) for c in ("close", "vol", "amount", "vwap", "cap")
    ]
    capacity = np.minimum(cap[:, 1:], volume[:, :-1] // 10000 * 100)
    cap = np.pad(capacity, ((0, 0), (1, 0)))
    chunks = []
    for n in OBS:
        features = clock_features(
            close, volume, amount, future.open.to_numpy(), future.pre_close.to_numpy(), n
        )
        for field in ["star", "volatility", "payoff", "loss", "pred_night", "gap"]:
            features[field] = pool[field]
        features["entry_day"] = pool.close / pool.auction.where(pool.auction.gt(0)) - 1
        for field in ["from_open", "r5", "open_gap"]:
            features[field + "_avg"] = features[field].groupby(keys.date).transform("mean")
        now = window_price(vwap, cap, n + 1, n + 6)
        later = window_price(vwap, cap, n + 16, MINUTES)
        features["wait_target"] = np.clip(later / now - 1, -0.10, 0.10)
        features.index = pd.MultiIndex.from_frame(keys)
        chunks.append(features)
    return x, pd.concat(chunks)


def fit(sample, field, filename):
    train = sample.dropna(subset=[field + "_target"])
    features = [c for c in train if not c.endswith("_target")]
    params = {
        "objective": "binary" if field == "tail" else "regression",
        "num_leaves": 15,
        "learning_rate": 0.045,
        "min_data_in_leaf": 250,
        "feature_fraction": 0.85,
        "seed": 42,
        "num_threads": 5,
        "deterministic": True,
        "force_col_wise": True,
        "verbosity": -1,
    }
    model = lgb.train(
        params, lgb.Dataset(train[features], label=train[field + "_target"]), num_boost_round=100
    )
    model.save_model(str(filename))
    return model


def train_models():
    history = {"open": [], "wait": []}
    summaries = []
    for year in YEARS:
        bars = paths(year)
        quotes = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY)
        opening, wait = dataset(year, 57, bars, quotes)
        if history["open"]:
            past = {key: pd.concat(values) for key, values in history.items()}
            assert (
                past["wait"].index.get_level_values("date").max()
                < opening.index.get_level_values("date").min()
            )
            with atomic_file_batch(DEST / "models" / str(year)) as files:
                models = {
                    key: fit(past["wait" if key == "wait" else "open"], key, files.path(key + ".txt"))
                    for key in ("tail", "gap", "wait")
                }
            for cutoff in (57, 54):
                pre, intraday = (opening, wait) if cutoff == 57 else dataset(year, 54, bars, quotes)
                result = pre.index.to_frame(index=False)
                sell = intraday[["minute"]].copy()
                for key, model in models.items():
                    data = intraday if key == "wait" else pre
                    pred = model.predict(data[model.feature_name()], num_threads=5)
                    target = data[key + "_target"].reset_index(drop=True)
                    ic = pd.Series(pred).corr(target, method="spearman")
                    summaries.append(
                        {
                            "year": year,
                            "cutoff": cutoff,
                            "model": key,
                            "rows": len(pred),
                            "labels": target.count(),
                            "ic": ic,
                            "last_train_exit": past["wait"].index.get_level_values("date").max(),
                        }
                    )
                    if key == "wait":
                        sell["pred"] = pred
                    else:
                        result["pred_" + key] = pred
                write_frame(DEST / f"opening{year}_{cutoff}.duckdb", result)
                wide = sell.pivot(columns="minute", values="pred").add_prefix("wait_").reset_index()
                write_frame(DEST / f"wait{year}_{cutoff}.duckdb", wide)
        history["open"].append(opening)
        history["wait"].append(wait)
        print(year, len(opening), len(wait), flush=True)
    with atomic_file_batch(DEST) as files:
        pd.DataFrame(summaries).to_csv(files.path("quality.csv"), index=False)


if __name__ == "__main__":
    train_models()
