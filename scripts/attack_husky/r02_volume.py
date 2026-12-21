"""Round two: identical-pool ablation, marketable limits, and rolling cross-sectional models."""

import argparse
import itertools

import numpy as np
import pandas as pd

from scripts.attack_husky_execution import simulate
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from scripts.attack_husky.r01_research import metrics, select
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame


def load_period(period, cutoff=57):
    year = int(str(period)[:4])
    index = benchmark()
    index = index[index.index.year == year]
    if year == 2026:
        index = index.loc["2026-12-01":] if period == "2026dec" else index.loc[:"2026-11-30"]
    df = read_frame(ROOT / f"panel{year}_{cutoff}.duckdb")
    df = df[df.date.isin(index.index[:-1])].sort_values(KEY).reset_index(drop=True)
    df = eligible_panel(df)
    exits = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY, verify_integrity=True)
    return df, exits, index


def eligible_panel(df):
    df["star"] = df.ts_code.str.startswith("688")
    df["random"] = np.random.default_rng(42).random(len(df))
    df["valid"] = df.ratio.notna() & df.slope.notna() & df.gap.le(0.03000001)
    df["wide_limit"] = np.minimum(df.ceiling, np.floor(df.reference * 103 + 1e-7) / 100)
    df["old_pool"] = df.hits.gt(0) & df.observations.eq(90)
    df["pool"] = df.hits.gt(0) | df.rotation
    return df


def volume_scores(pool):
    data = pool.copy()
    fields = ["surge", "shrink", "turn20", "ratio", "intensity", "increase", "slope", "gap", "imbalance"]
    r = data.groupby("date")[fields].rank(pct=True).fillna(0.5)
    data["history"] = (r.surge + (1 - r.shrink) + r.turn20) / 3
    data["auction_score"] = (r.ratio + r.intensity + r.increase) / 3
    data["mix"] = 0.3 * data.history + 0.5 * data.auction_score + 0.1 * r.slope + 0.1 * (1 - r.gap)
    data["repair"] = 0.4 * data.auction_score + 0.3 * (1 - r.gap) + 0.2 * r.slope + 0.1 * r.imbalance
    return data


def transactions(log):
    buys = log[log.side.eq("buy") & log.shares.gt(0)].set_index(["entry", "ts_code"])
    sales = log[log.side.isin(["am", "pm"])].copy()
    sales["proceeds"] = sales.gross - sales.fees
    sold = sales.groupby(["entry", "ts_code"]).agg(
        proceeds=("proceeds", "sum"), sold=("shares", "sum"), end=("date", "max")
    )
    trades = buys[["gross", "fees", "shares"]].join(sold).reset_index()
    trades["pnl"] = (trades.proceeds - trades.gross - trades.fees).where(trades.shares.eq(trades.sold))
    trades["net_return"] = trades.pnl / (trades.gross + trades.fees)
    return trades


def hot_flags(picks, index, *, previously_absent=False):
    # Require two complete final lists. Ambiguous daily archives can contain several Top 100s.
    hot = read_frame(ROOT / "hot.duckdb")
    days = hot.groupby("date")["rank"].agg(["size", "nunique"])
    available = days.index[(days["size"] == 100) & (days["nunique"] == 100)]
    keys = pd.MultiIndex.from_frame(hot[KEY])
    flags = []
    for step in (1, 2):
        future = picks.date.map(dict(zip(index.index, index.index[step:])))
        hit = pd.MultiIndex.from_arrays([future, picks.ts_code]).isin(keys)
        flags.append(pd.Series(hit, index=picks.index, dtype="boolean").where(future.isin(available)))
    valid = flags[0].notna() & flags[1].notna()
    if previously_absent:
        previous = picks.date.map(dict(zip(index.index[1:], index.index)))
        listed = pd.MultiIndex.from_arrays([previous, picks.ts_code]).isin(keys)
        valid &= previous.isin(available) & ~listed
    return (flags[0] | flags[1]).where(valid)


def report(picks, exits, index, **options):
    capital = options.get("capital", 1_000_000)
    equity, log = simulate(picks, exits, index, dynamic=True, **options)
    stats = metrics(equity, log, capital)
    trades = transactions(log)
    complete = trades.dropna(subset=["pnl"])
    tail = int(np.ceil(len(complete) * 0.01))
    stats["trimmed"] = stats["net"] - complete.pnl.nlargest(tail).sum() / capital
    stats["wins"] = complete.pnl.gt(0).mean()
    stats["crash"] = complete.net_return.lt(-0.05).mean()
    stats["settled"] = len(complete)
    hot = hot_flags(picks, index)
    stats["hot_valid"] = hot.count()
    stats["hot_hits"] = hot.sum()
    stats["hot_rate"] = hot.mean()
    next_date = trades.entry.map(dict(itertools.pairwise(index.index)))
    tomorrow = exits.reindex(pd.MultiIndex.from_arrays([next_date, trades.ts_code]))
    stats["overnight"] = (tomorrow.open / tomorrow.pre_close - 1).mean()
    stats["entry_day"] = (
        (picks.close / picks.auction - 1)
        .where(
            pd.MultiIndex.from_frame(picks[KEY]).isin(pd.MultiIndex.from_frame(trades[["entry", "ts_code"]]))
        )
        .mean()
    )
    return stats, equity, log, trades


def rule_picks(panel):
    eligible = panel[panel.valid].copy()
    eligible["old_limit"] = eligible.limit
    eligible["limit"] = eligible.wide_limit
    pullback = volume_scores(eligible[eligible.u1])
    variants = {
        k: select(pullback, score)
        for k, score in [("A", "random"), ("B", "history"), ("C", "auction_score"), ("D", "mix")]
    }
    variants["active_random"] = select(eligible[eligible.active], "random")
    old = eligible[eligible.old_pool]
    narrow = old[old.gap >= -0.03000001]
    variants["narrow"] = select(volume_scores(narrow), "mix")
    variants["old_low"] = select(volume_scores(old), "mix")
    for key in ("narrow", "old_low"):
        variants[key + "_tight"] = variants[key].assign(limit=variants[key].old_limit)
    expanded = volume_scores(eligible[eligible.pool])
    variants["expanded"] = select(expanded, "mix")
    variants["repair"] = select(expanded, "repair")
    dip = expanded[(expanded.gap < -0.02) & (expanded.slope >= 0) & (expanded.imbalance > 0)]
    variants["dip"] = select(dip, "repair")
    return variants


def rules(year):
    panel, exits, index = load_period(year)
    rows = []
    for name, picks in rule_picks(panel).items():
        stats, _, _, _ = report(picks, exits, index)
        rows.append({"year": year, "variant": name, **stats})
    summary = pd.DataFrame(rows)
    print(year, summary.set_index("variant").net.round(4).to_dict())
    with atomic_file_batch(ROOT / "rules") as batch:
        summary.to_csv(batch.path(f"{year}.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("years", nargs="*", type=int)
    for y in parser.parse_args().years or range(2021, 2027):
        rules(y)
