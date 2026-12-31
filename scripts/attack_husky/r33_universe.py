"""Rolling, point-in-time limit-touch universe independent of the original daily screen."""

import argparse
from itertools import pairwise

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r02_volume_data import ROOT
from scripts.attack_husky.r32_price import DEST
from scripts.attack_husky_execution import labels
from scripts.attack_husky_panel import KEY, history, index_prices, rank
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

DAILY = [
    "price",
    "amount",
    "cap",
    "turnover",
    "volatility",
    "r1",
    "r5",
    "r20",
    "surge_turn",
    "touches",
    "breaks",
    "sealed",
    "fade",
    "recency",
    "after_touch",
    "high_drawdown",
    "board20",
]
QUOTES = [
    "matched",
    "increase",
    "ratio",
    "gap",
    "age",
    "gap_vol",
    "slope",
    "intensity",
    "imbalance",
    "pressure",
    "growth",
    "gap_relative",
    "gap_floor",
    "buy_depth",
    "sell_depth",
]
FIELDS = DAILY + QUOTES + ["direction", "sell_pressure", "hot_gap", "board_sz"]
TARGETS = {"expected": "regression", "jump": "quantile", "risk": "binary"}


def prior(daily, limits, days, year):
    def wide(column):
        return daily[column].unstack().reindex(days)

    close = wide("close")
    high = wide("high")
    amount = wide("amount")
    pre = wide("pre_close")
    st = wide("st")
    ret = close / pre - 1
    adj = (1 + ret).cumprod()
    cap = rank(wide("circ_mv"))
    growth = np.broadcast_to(close.columns.str.startswith("688"), close.shape) | (
        (days.to_numpy()[:, None] >= np.datetime64("2020-08-24")) & close.columns.str.startswith("30")
    )
    fallback = np.floor(pre * np.where(growth, 120, np.where(st.eq(True), 105, 110)) + 0.500001) / 100
    bound = limits.unstack().reindex_like(close).fillna(fallback)
    touch = high.ge(bound - 0.0001) & bound.gt(0)
    sealed = close.ge(bound - 0.0001) & bound.gt(0)
    count = touch.rolling(20).sum()
    fade = (high / close - 1).rolling(10).max()
    active = (
        count.gt(0)
        & fade.ge(0.02)
        & close.rolling(90).count().ge(80)
        & close.rolling(20).count().eq(20)
        & close.ge(2)
        & st.eq(False)
        & cap.gt(0.10)
        & amount.gt(0)
    )
    row, col = np.where(active.to_numpy()[:-1])
    keep = days.year[row + 1] == year
    row, col = row[keep], col[keep]
    out = pd.DataFrame({"date": days[row + 1], "ts_code": close.columns[col]})

    def take(frame):
        return frame.to_numpy()[row, col]

    last = pd.DataFrame(
        np.broadcast_to(np.arange(len(days))[:, None], close.shape), index=days, columns=close.columns
    )
    recent = last - last.where(touch).ffill(limit=19)
    for name, frame in {
        "price": close,
        "amount": amount,
        "cap": cap,
        "turnover": wide("turnover_rate"),
        "volatility": ret.rolling(20).std(),
        "r1": ret,
        "r5": adj / adj.shift(5) - 1,
        "r20": adj / adj.shift(20) - 1,
        "surge_turn": amount / amount.rolling(20).median(),
        "touches": count,
        "sealed": sealed.rolling(20).sum(),
        "breaks": (touch & ~sealed).rolling(20).sum(),
        "fade": fade,
        "recency": recent,
        "after_touch": adj / (adj * high / close).where(touch).ffill(limit=19) - 1,
        "high_drawdown": adj / (adj * high / close).rolling(20).max() - 1,
    }.items():
        out[name] = take(frame)
    out["board20"] = growth[row, col]
    return out.set_index(KEY)


def quotes(signals, ticks, cutoff):
    from scripts.attack_husky_panel import add_quote

    f = add_quote(signals, ticks, cutoff)
    q = ticks.reindex(f.index)
    suffix = str(cutoff)
    f["reference"] = q["pre_close" + suffix]
    f["matched"] = f.indicative * q["bid_size1" + suffix] * 100
    f["increase"] = f.matched - q.lastbase * q.bid_size1base * 100
    f["gap_floor"] = f.indicative / f.floor - 1
    f["ceiling_bid"] = np.minimum(q["max" + suffix], np.floor(f.reference * 103 + 1e-7) / 100)
    f["direction"] = (-f.gap).clip(lower=0) * f.slope * np.log1p(f.ratio)
    f["hot_gap"] = f.touches * f.gap
    f["sell_pressure"] = f.sell_depth * f.fade
    f["board_sz"] = f.index.get_level_values("ts_code").str.endswith(".SZ")
    f["star"] = f.index.get_level_values("ts_code").str.startswith("688")
    f["limit"] = f.ceiling_bid
    f = f.replace([np.inf, -np.inf], np.nan)
    return f.loc[f.ratio.notna() & f.slope.notna() & f.gap.le(0.03000001) & f.limit.gt(0)].copy()


def training_rows(f, sales, calendar):
    labels(f, sales, calendar)
    next_day = sales.reindex(pd.MultiIndex.from_arrays([f.end_date, f.ts_code])).reset_index(
        drop=True
    )
    night = next_day.open / next_day.pre_close - 1
    f["risk"] = night.lt(-0.02).astype(float).where(night.notna())
    f["jump"] = (f.auction / f.indicative - 1).where(f.auction.gt(0))
    f["expected"] = f.label.fillna(-0.10).where(f.filled, 0).clip(-0.15, 0.15)
    return f[KEY + FIELDS + ["end_date", *TARGETS]]


def prepare(year):
    days = index_prices().index
    days = days[(days.year == year) | (days.isin(days[days.year < year][-100:]))]
    daily = history("daily", year, days)
    ticks = history("auction", year, days)
    signals = prior(daily, ticks.max57, days, year)
    sales = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY)
    calendar = pd.Series(index=days[days.year == year], dtype=float)
    for cutoff in (57, 54):
        f = quotes(signals, ticks, cutoff)
        f = f.join(ticks[["auction", "lots"]]).join(sales[["close"]]).reset_index()
        f["end_date"] = f.date.map(dict(pairwise(calendar.index)))
        f = f[f.end_date.notna()].reset_index(drop=True)
        if cutoff == 57:
            write_frame(DEST / f"train{year}.duckdb", training_rows(f, sales, calendar))
        if year >= 2021:
            write_frame(
                DEST / f"universe{year}_{cutoff}.duckdb",
                f[
                    KEY
                    + FIELDS
                    + ["star", "ceiling_bid", "indicative", "reference", "auction", "lots", "close"]
                ],
            )
        print(year, cutoff, len(f), f.date.nunique(), flush=True)


def fit(year):
    train = pd.concat(
        [read_frame(DEST / f"train{y}.duckdb") for y in range(max(2020, year - 5), year)], ignore_index=True
    )
    if not (train.end_date.lt(pd.Timestamp(year, 1, 1)) & train.date.lt(train.end_date)).all():
        raise ValueError("Incomplete training boundary")
    models = fit_sample(train, DEST / "models" / str(year))
    for cutoff in (57, 54):
        pool = read_frame(DEST / f"universe{year}_{cutoff}.duckdb")
        for name, model in models.items():
            pool[name] = model.predict(pool[FIELDS], num_threads=4)
        if not np.isfinite(pool[list(TARGETS)]).all().all():
            raise ValueError("Nonfinite forecast")
        write_frame(DEST / f"scored{year}_{cutoff}.duckdb", pool)
        print(year, cutoff, len(train), train.end_date.max(), len(pool), flush=True)


def fit_sample(train, directory):
    models = {}
    with atomic_file_batch(directory) as batch:
        for name, objective in TARGETS.items():
            sample = train.loc[train[name].notna()]
            params = {
                "seed": 42,
                "objective": objective,
                "deterministic": True,
                "force_col_wise": True,
                "num_leaves": 15,
                "learning_rate": 0.05,
                "num_threads": 4,
                "verbosity": -1,
                "min_data_in_leaf": 160,
            }
            if name == "jump":
                params["alpha"] = 0.80
            model = lgb.train(params, lgb.Dataset(sample[FIELDS], label=sample[name]), num_boost_round=100)
            model.save_model(str(batch.path(name + ".txt")))
            models[name] = model
    return models


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["prepare", "fit"])
    parser.add_argument("years", nargs="+", type=int)
    args = parser.parse_args()
    for yr in args.years:
        (prepare if args.stage == "prepare" else fit)(yr)
