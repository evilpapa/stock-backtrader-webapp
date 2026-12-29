"""Re-score the single-snapshot branches and recompute T+1 breadth at each cutoff."""

import json
from itertools import pairwise

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky import r08_retention as retention
from scripts.attack_husky import r12_path as path
from scripts.attack_husky import r19_deep as deep
from scripts.attack_husky.r01_research import select
from scripts.attack_husky.r02_volume import eligible_panel, volume_scores
from scripts.attack_husky.r02_volume_audit import winner_scores
from scripts.attack_husky.r02_volume_data import ROOT, benchmark, quote_panel
from scripts.attack_husky.r04_repair_bars import minute_paths
from scripts.attack_husky.r17_exit import AUDIT_DIR, load_sell_signals, sell_features
from scripts.attack_husky.r29_repair import DEST, features, history
from scripts.attack_husky_panel import CACHE, KEY
from src.datahub.duckdb_frames import read_frame, write_frame


def shortlist(data, paths):
    def apply(frame, directory, names):
        for key in names:
            booster = lgb.Booster(model_file=str(directory / "models" / "2026" / f"{key}.txt"))
            frame[key] = booster.predict(frame[booster.feature_name()], num_threads=4)

    panel = eligible_panel(data.sort_values(KEY).reset_index(drop=True))
    current = winner_scores(panel, 2026, json.loads((ROOT / "frozen.json").read_text()))
    frame = retention.trajectory(current, panel.iloc[:0])
    apply(frame, retention.OUT, retention.TARGETS)
    for key in retention.TARGETS:
        frame["pred_" + key] = frame.pop(key)
    frame["pred_price"] = (
        (frame.indicative * (1 + frame.pred_drift)).clip(lower=frame.floor, upper=frame.ceiling).round(2)
    )
    frame["pred_amount"] = frame.matched * np.exp(frame.pred_liquidity)
    frame["adjusted"] = frame.pred_day - frame.pred_drift
    frame = path.join_path(frame, paths)
    apply(frame, path.DEST, ["payoff", "loss", "jump80"])
    frame = frame[frame.price.ge(2)]
    core = volume_scores(frame[frame.gap.ge(path.DEEP) & frame.old_pool])
    ranks = core.groupby("date")[["score", "mix", "adjusted"]].rank(pct=True)
    core["priority"] = 0.75 * ranks[["score", "mix"]].mean(axis=1) + 0.25 * ranks.adjusted
    main = select(core, "priority", 20).copy()
    main["slot"] = main.groupby("date").cumcount() + 1
    low = deep.add_deep_features(frame[frame.gap.lt(path.DEEP)].reset_index(drop=True))
    apply(
        low,
        deep.DEEP_DIR,
        ["deep_ret", "deep_ret_abs", "deep_sweet_ret", "deep_jump2", "deep_jump3", "deep_drift", "deep_q80"],
    )
    rank = low.groupby("date")[["deep_ret", "deep_sweet_ret", "deep_jump3"]].rank(pct=True)
    low["deep_score"] = 0.65 * rank.deep_ret + 0.20 * rank.deep_sweet_ret + 0.15 * (1 - rank.deep_jump3)
    top = select(low, "deep_score", 5).copy()
    top["slot"] = -(top.groupby("date").cumcount() + 1)
    confirm = select(low[low.slope.gt(0) & low.imbalance.gt(0)], "deep_score", 3).copy()
    confirm["slot"] = -(confirm.groupby("date").cumcount() + 11)
    fields = KEY + [
        "slot",
        "priority",
        "payoff",
        "loss",
        "jump80",
        "deep_ret",
        "deep_ret_abs",
        "deep_sweet_ret",
        "deep_jump2",
        "deep_jump3",
        "deep_drift",
        "deep_q80",
        "deep_score",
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
        "imbalance",
        "slope",
        "ratio",
        "free_intensity",
    ]
    return pd.concat([main, top, confirm], ignore_index=True)[fields]


def forecast(pool, dates, sales):
    unique = pool.drop_duplicates(KEY).copy()
    unique["t1_date"] = unique.date.map(dict(pairwise(dates)))
    keys = unique[["t1_date", "ts_code"]].rename(columns={"t1_date": "date"})
    bars = minute_paths(2026, keys).sort_values(KEY + ["minute"])
    idx = pd.MultiIndex.from_frame(bars.iloc[::229][KEY])
    if not idx.sort_values().equals(pd.MultiIndex.from_frame(keys).sort_values()) or not np.array_equal(
        bars.minute, np.tile(np.arange(229), len(keys))
    ):
        raise ValueError("Missing minute grid")
    inputs = sell_features(bars[bars.minute.lt(30)], sales.reindex(idx), unique)
    model = lgb.Booster(model_file=str(AUDIT_DIR / "sell10_2026.txt"))
    scores = model.predict(inputs[model.feature_name()], num_threads=4)
    if not np.isfinite(scores).all():
        raise ValueError("Invalid sell10 forecast")
    return bars, pd.DataFrame({"forecast": scores}, index=idx).reset_index()


def build():
    dates = benchmark().loc["2026-01-01":"2026-11-30"].index
    sales = read_frame(ROOT / "exits2026.duckdb").set_index(KEY)
    panel = read_frame(ROOT / "panel2026_54.duckdb")
    panel = panel.loc[panel.date.isin(dates[:-1])]
    check = shortlist(panel, read_frame(path.DEST / "paths2026.duckdb"))
    ref = read_frame(deep.DEEP_DIR / "pool2026_54.duckdb")
    pd.testing.assert_frame_equal(check, ref[check.columns], check_dtype=False, atol=1e-10, rtol=0)
    _, check_fc = forecast(check, dates, sales)
    expected = pd.Series(load_sell_signals(cutoff=54)[0])
    actual = check_fc.set_index(KEY).forecast
    np.testing.assert_allclose(actual, expected.reindex(actual.index), atol=1e-12, rtol=0)
    print("54s matched", len(check), flush=True)
    # Only the T-1 columns of the unfiltered universe are reused. Rebuild every quote rank.
    prior = panel.set_index(KEY).loc[:, :"limit_count"]
    auction = read_frame(
        CACHE / "auction2026.duckdb", columns=KEY + ["lastbase", "bid_size1base", "auction", "lots"]
    ).set_index(KEY)
    raw = read_frame(DEST / "clock48.duckdb")
    if raw.md_time48.max() > 92448000 or raw.date.nunique() != len(dates) + 20:
        raise ValueError("Early freeze coverage")
    quotes = raw.set_index(KEY).loc[:, :"md_time48"].join(auction, how="outer")
    paths = raw[KEY + list(raw.loc[:, "ticks":"amount51"].columns)]
    early = quote_panel(prior, quotes, sales, 48).reset_index().replace([np.inf, -np.inf], np.nan)
    pool = shortlist(early, paths)
    daily, upper, ticks = history(2026)
    result = features(pool, daily, upper, paths, ticks)
    if set(pool.date) != set(dates[:-1]):
        raise ValueError("Shortlist lost dates")
    write_frame(DEST / "pool2026_48.duckdb", result)
    print("48s pool", len(result), flush=True)
    bars, scores = forecast(pool, dates, sales)
    write_frame(DEST / "bars48.duckdb", bars)
    write_frame(DEST / "forecast48.duckdb", scores)
    print("48s T+1", len(scores), flush=True)


if __name__ == "__main__":
    build()
