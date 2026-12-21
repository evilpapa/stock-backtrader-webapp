"""Chronological Attack Husky experiments. Freeze the winner before opening the test period."""

import argparse
import json

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky_execution import labels, simulate, year_data
from scripts.attack_husky_panel import CACHE, DAILY, DEPTH, KEY, QUOTE, index_prices
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256, read_frame

FEATURES = {"daily": DAILY, "quotes": DAILY + QUOTE, "depth": DAILY + QUOTE + DEPTH}
# pool, rank key, filtered, dynamic exit
TRIALS = {
    **{pool: (pool, "random", False, False) for pool in ["active", "u1", "u2", "u3", "union"]},
    **{"u1_" + key: ("u1", key, True, False) for key in ["random", "ratio", "slope", "blend", "weak"]},
    **{
        "union_" + key: ("union", key, True, False)
        for key in ["random", "blend", "daily", "quotes", "depth", "depth40", "positive", "trim"]
    },
    "u1_depth": ("u1", "depth", True, False),
    "active_random": ("active", "random", True, False),
    "active_depth": ("active", "depth", True, False),
    "union_fast": ("union", "depth", True, True),
    "active_fast": ("active", "depth", True, True),
    "u1_fast": ("u1", "depth", True, True),
}


def fit(year, feature_sets=FEATURES):
    training = []
    for y in range(2020, year):
        panel, exits, prices = year_data(y)
        subset = panel.loc[panel.eligible & panel.union].reset_index(drop=True)
        labels(subset, exits, prices)
        print("train", y, len(subset), int(subset.filled.sum()), subset.label.count(), flush=True)
        training.append(subset.loc[subset.label.notna(), FEATURES["depth"] + ["label"]])
    train = pd.concat(training, ignore_index=True)
    models = {}
    for name, features in feature_sets.items():
        data = lgb.Dataset(train[features], label=train.label)
        models[name] = lgb.train(
            {
                "objective": "regression",
                "learning_rate": 0.055,
                "num_leaves": 23,
                "min_data_in_leaf": 500,
                "feature_fraction": 0.85,
                "seed": 42,
                "deterministic": True,
                "force_col_wise": True,
                "num_threads": 6,
                "verbosity": -1,
            },
            data,
            num_boost_round=120,
        )
        gain = pd.Series(models[name].feature_importance("gain"), index=features)
        print(name, gain.nlargest(6).round(2).to_dict(), flush=True)
    return models


def score(panel, models):
    for key, model in models.items():
        panel[key] = model.predict(panel[FEATURES[key]], num_threads=6)
    panel["depth40"] = models["depth"].predict(panel[FEATURES["depth"]], num_iteration=40, num_threads=6)
    return panel


def candidates(panel, pool, filtered):
    mask = panel[pool]
    if filtered:
        mask = mask & panel.eligible
    group = panel.loc[mask].copy()
    ranks = group.groupby("date")[["ratio", "slope"]].rank(pct=True)
    group["blend"] = 0.5 * (ranks.ratio + ranks.slope)
    group["weak"] = -group.blend
    return group


def select(group, key, n=10):
    if key == "positive":
        group = group[group.depth > 0]
        key = "depth"
    if key == "trim":
        group = group[group.groupby("date").depth.rank(pct=True) > 0.2]
        key = "random"
    return group.sort_values(["date", key, "ts_code"], ascending=[True, False, True]).groupby("date").head(n)


def contrast(group):
    # Determine buckets before looking at execution or labels.
    percentile = group.groupby("date").blend.rank(pct=True, method="first")
    buckets = np.ceil(percentile * 5).astype(int)
    daily = group.label.groupby([group.date, buckets]).mean().unstack()
    diff = (daily[5] - daily[1]).dropna().to_numpy()
    rng = np.random.default_rng(42)
    starts = rng.integers(0, len(diff), (3000, (len(diff) + 4) // 5, 1))
    samples = diff[(starts + np.arange(5)) % len(diff)].reshape(3000, -1)[:, : len(diff)]
    lower, upper = np.quantile(samples.mean(1), [0.025, 0.975])
    result = {"days": len(diff), "spread": diff.mean(), "lower": lower, "upper": upper}
    for k in range(1, 6):
        g = group[buckets == k]
        y = g.label.dropna()
        result[f"q{k}"] = {
            "n": len(g),
            "filled": int(g.filled.sum()),
            "labels": len(y),
            "mean": y.mean(),
            "crash": (y < -0.05).mean(),
            "tail": y.nsmallest(int(np.ceil(0.05 * len(y)))).mean(),
        }
    return result


def metrics(equity, log, capital):
    nav = equity.nav
    change = nav.pct_change().fillna(nav.iloc[0] / capital - 1)
    buys = log[log.side.isin(["buy", "skip"])]
    return {
        "net": nav.iloc[-1] / capital - 1,
        "drawdown": (nav / nav.cummax().clip(lower=capital) - 1).min(),
        "sharpe": change.mean() / change.std() * np.sqrt(242),
        "positive_days": int((change > 0).sum()),
        "exposure": (1 - equity.cash / nav).mean(),
        "fees": log.fees.sum(),
        "orders": len(buys),
        "filled": int(buys.shares.gt(0).sum()),
        "partial": int(((buys.shares > 0) & (buys.shares < buys.wanted)).sum()),
        "overdue": int(equity.overdue.sum()),
        "inventory": int(equity.lots.iloc[-1]),
    }


def evaluate(year, models, frozen=None):
    panel, exits, prices = year_data(year)
    score(labels(panel, exits, prices), models)
    groups = {}
    results, logs, curves = {}, {}, {}

    def run(name, trial, data=panel, **options):
        pool, key, filtered, dynamic = TRIALS[trial]
        cache_key = (pool, filtered, id(data))
        if cache_key not in groups:
            groups[cache_key] = candidates(data, pool, filtered)
        picks = select(groups[cache_key], key, options.get("count", 10))
        if options.get("residual"):
            minute = read_frame(CACHE / f"minute{year}.duckdb", columns=KEY + ["early_low", "early_volume"])
            picks = picks.merge(minute, how="left", on=KEY, validate="one_to_one")
        equity, log = simulate(picks, exits, prices, dynamic=dynamic, **options)
        results[name] = metrics(equity, log, options.get("capital", 1_000_000))
        logs[name] = log
        curves[name] = equity
        print(name, round(results[name]["net"] * 100, 2), round(results[name]["drawdown"] * 100, 2))

    for name in TRIALS:
        run(name, name)
    summary = pd.DataFrame(results).T
    winner = frozen or (summary.net + summary.drawdown).idxmax()
    print(year, "frozen", winner)
    for name, options in {
        "cost30": {"slip": 30},
        "cap05": {"participation": 0.05},
        "cap01": {"participation": 0.01},
        "capital5m": {"capital": 5_000_000},
        "eight": {"count": 8},
        "twelve": {"count": 12},
        "combined": {"slip": 30, "participation": 0.05},
        "residual": {"residual": True},
    }.items():
        run(name, winner, **options)
    earlier, _, _ = year_data(year, 54)
    run("early", winner, score(earlier, models))
    run("blend_early", "union_blend", earlier)
    run("blend_cost30", "union_blend", slip=30)
    run("blend_residual", "union_blend", residual=True)
    controls = groups[("union", True, id(panel))].copy()
    for seed in range(43, 52):
        controls["random"] = np.random.default_rng(seed).random(len(controls))
        equity, log = simulate(select(controls, "random"), exits, prices)
        results[f"seed{seed}"] = metrics(equity, log, 1_000_000)
    # Hold the original share quantities fixed for the paired execution diagnostic.
    pool, key, filtered, _ = TRIALS[winner]
    picks = select(groups[(pool, filtered, id(panel))], key)
    pair = paired_exit(picks, exits, prices)
    event = contrast(groups[("u1", True, id(panel))])
    previous = index_prices().loc[lambda s: s.index < prices.index[0]].iloc[-1]
    bench = prices / previous - 1
    stats = {
        "year": year,
        "frozen": winner,
        "index": bench.iloc[-1],
        "half": bench.iloc[-1] / 2,
        "event": event,
        "pair": pair,
        "days": len(prices),
        "candidates": len(panel),
        "filtered": int(panel.eligible.sum()),
        "union": int((panel.eligible & panel.union).sum()),
    }
    print(stats)
    with atomic_file_batch(CACHE / str(year)) as batch:
        pd.DataFrame(results).T.to_csv(batch.path("summary.csv"))
        pd.DataFrame(
            {**{k: v.nav for k, v in curves.items()}, "benchmark": 1_000_000 * (1 + bench / 2)}
        ).to_csv(batch.path("nav.csv"))
        logs[winner].to_csv(batch.path("orders.csv"), index=False)
        curves[winner].to_csv(batch.path("ledger.csv"))
        picks[KEY + ["indicative", "limit", "auction", "lots", "close", "daily", "depth", "blend"]].to_csv(
            batch.path("picks.csv"), index=False
        )
        stats["models"] = {}
        for name, model in models.items():
            path = batch.path(name + ".txt")
            model.save_model(str(path))
            stats["models"][name] = file_sha256(path)
        batch.path("results.json").write_text(json.dumps(stats, indent=2, default=float))


def paired_exit(picks, exits, prices):
    fixed = picks.copy().reset_index(drop=True)
    adjusted = exits.copy()
    adjusted.loc[adjusted.fast, "weight"] = 1.0
    labels(fixed, adjusted, prices)
    difference = fixed.label - picks.label.reset_index(drop=True)
    return {
        "n": int(difference.count()),
        "changed": int((difference.fillna(0) != 0).sum()),
        "delta": difference.mean(),
    }


def development():
    rows = []
    for year in range(2020, 2025):
        panel, exits, prices = year_data(year)
        labels(panel, exits, prices)
        if year > 2020:
            score(panel, fit(year))
        event = contrast(candidates(panel, "u1", True))
        group = candidates(panel, "union", True)
        row = {
            "year": year,
            "candidates": len(group),
            "filled": int(group.filled.sum()),
            "labels": group.label.count(),
            **{k: event[k] for k in ("days", "spread", "lower", "upper")},
        }
        keys = ["blend", "random"]
        if year > 2020:
            keys.extend(FEATURES)
        for key in keys:
            equity, log = simulate(select(group, key), exits, prices)
            stats = metrics(equity, log, 1_000_000)
            row[key] = stats["net"]
            row[key + "_dd"] = stats["drawdown"]
        rows.append(row)
    with atomic_file_batch(CACHE) as batch:
        pd.DataFrame(rows).to_csv(batch.path("development.csv"), index=False)


def audit_candidate():
    """Retrospective stress tests of the existing union_fast control, without reselection."""
    reports, orders, signals, curves = [], [], [], []
    for year in range(2021, 2027):
        model = fit(year, {"depth": FEATURES["depth"]})["depth"]
        panel, exits, prices = year_data(year)
        earlier, _, _ = year_data(year, 54)
        for data in (panel, earlier):
            data["depth"] = model.predict(data[FEATURES["depth"]], num_threads=6)
        group = candidates(panel, "union", True)
        picks = select(group, "depth")
        signals.append(
            picks[KEY + ["u1", "u2", "u3", "depth", "indicative", "limit", "auction", "lots", "close"]]
        )
        minute = read_frame(CACHE / f"minute{year}.duckdb", columns=KEY + ["early_low", "early_volume"])
        picks = picks.merge(minute, how="left", on=KEY, validate="one_to_one")
        early = select(candidates(earlier, "union", True), "depth")
        for scenario, chosen, options in [
            ("base", picks, {}),
            ("cost30", picks, {"slip": 30}),
            ("early", early, {}),
            ("cap05", picks, {"participation": 0.05}),
            ("combined", early, {"slip": 30, "participation": 0.05}),
            ("residual", picks, {"residual": True}),
            ("eight", select(group, "depth", 8), {"count": 8}),
            ("twelve", select(group, "depth", 12), {"count": 12}),
            ("capital5m", picks, {"capital": 5_000_000}),
        ]:
            equity, log = simulate(chosen, exits, prices, dynamic=True, **options)
            stats = metrics(equity, log, options.get("capital", 1_000_000))
            reports.append({"year": year, "scenario": scenario, **stats})
            if scenario == "base":
                orders.append(log)
                curves.append(equity)
                if year >= 2025:
                    original = pd.read_csv(CACHE / str(year) / "nav.csv")
                    np.testing.assert_allclose(equity.nav, original.union_fast, atol=1e-6, rtol=0)
    summary = pd.DataFrame(reports)
    print(summary.pivot(index="year", columns="scenario", values="net").round(4).to_string())
    with atomic_file_batch(CACHE / "candidate") as batch:
        summary.to_csv(batch.path("stress.csv"), index=False)
        pd.concat(orders).to_csv(batch.path("orders.csv"), index=False)
        pd.concat(signals).to_csv(batch.path("picks.csv"), index=False)
        pd.concat(curves).to_csv(batch.path("ledger.csv"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["development", "2025", "2026", "audit"])
    stage = parser.parse_args().stage
    if stage == "development":
        development()
        raise SystemExit
    if stage == "audit":
        audit_candidate()
        raise SystemExit
    year = int(stage)
    frozen = None
    if year == 2026:
        frozen = json.loads((CACHE / "2025/results.json").read_text())["frozen"]
    evaluate(year, fit(year), frozen)
