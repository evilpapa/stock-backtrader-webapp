"""Freeze one development winner, replay capacity and test a separate short holdout."""

import argparse
import json

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from scripts.attack_husky.r02_volume_model import candidates
from scripts.attack_husky.r01_research import select
from scripts.attack_husky.r02_volume import load_period, report
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256, read_frame

YEARS = range(2021, 2027)


def selection(summary):
    dev = summary[summary.year.between(2022, 2025)]
    scores = dev.groupby("variant").agg(
        growth=("net", lambda x: (1 + x).prod() ** 0.25 - 1),
        worst=("drawdown", "min"),
        trimmed=("trimmed", "mean"),
    )
    scores["score"] = scores.sum(axis=1)
    return scores.sort_values("score", ascending=False)


def freeze():
    summary = pd.concat(
        [
            pd.read_csv(path)
            for y in YEARS
            for path in [ROOT / "rules" / f"{y}.csv", ROOT / "models" / str(y) / "summary.csv"]
        ],
        ignore_index=True,
    )
    counts = summary.groupby(["variant", "year"]).size().unstack()
    if counts.shape != (16, 6) or not counts.eq(1).all().all():
        raise ValueError("Incomplete experiment grid")
    scores = selection(summary)
    winner = scores.index[0]
    print(scores.round(4))
    with atomic_file_batch(ROOT) as batch:
        summary.to_csv(batch.path("summary.csv"), index=False)
        scores.to_csv(batch.path("selection.csv"))
        choice = {
            "variant": winner,
            "models": {
                str(p.relative_to(ROOT)): file_sha256(p) for p in sorted((ROOT / "models").glob("*/*.txt"))
            },
        }
        batch.path("frozen.json").write_text(json.dumps(choice, indent=2))


def winner_scores(panel, period, choice):
    model_path = f"models/{str(period)[:4]}/q1.txt"
    if choice["variant"] != "volume" or file_sha256(ROOT / model_path) != choice["models"][model_path]:
        raise ValueError("Expected frozen annual volume model")
    pool = candidates(panel)
    model = lgb.Booster(model_file=str(ROOT / model_path))
    pool["score"] = model.predict(pool[model.feature_name()], num_threads=5)
    pool["rank"] = pool.groupby("date").score.rank(ascending=False, method="first")
    return pool


def example_rows(pool):
    keys = [
        ("20261014", "601811.SH"),
        ("20261015", "601118.SH"),
        ("20261020", "600241.SH"),
        ("20261106", "600892.SH"),
        ("20261109", "600892.SH"),
    ]
    rows = pool.set_index(KEY).loc[[(pd.Timestamp(d), code) for d, code in keys]].copy()
    rows["tight"] = np.minimum(rows.ceiling, np.floor(rows.indicative * 100.5 + 1e-7) / 100)
    rows["open_gap"] = rows.auction / rows.reference - 1
    return rows


def read_picks(period, choice):
    panel, exits, index = load_period(period)
    pool = winner_scores(panel, period, choice)
    if period == 2026:
        with atomic_file_batch(ROOT) as batch:
            example_rows(pool).to_csv(batch.path("examples.csv"))
    picks = select(pool, "score")
    minute = read_frame(
        CACHE / f"minute{str(period)[:4]}.duckdb", columns=KEY + ["early_low", "early_volume"]
    )
    picks = picks.merge(minute, how="left", on=KEY, validate="one_to_one")
    earlier, _, _ = load_period(period, 54)
    early = select(winner_scores(earlier, period, choice), "score")
    return picks, early, exits.loc[exits.index.get_level_values("date").isin(index.index)], index


def reconcile(log, equity, capital, trades):
    buy = log.side.eq("buy")
    cash = capital + (log.gross.where(~buy, -log.gross) - log.fees).cumsum()
    np.testing.assert_allclose(cash, log.cash, atol=1e-5, rtol=0)
    assert cash.min() >= 0 and log.shares.le(log.wanted).all()
    sold = ~buy & log.shares.gt(0)
    assert (log.loc[sold, "date"] > log.loc[sold, "entry"]).all()
    open_lots = trades.shares.ne(trades.sold)
    assert open_lots.sum() == equity.lots.iloc[-1]
    if not open_lots.any():
        np.testing.assert_allclose(capital + trades.pnl.sum(), equity.nav.iloc[-1], rtol=1e-10)


def comparison(equity, index, capital):
    change = equity.nav.pct_change().fillna(equity.nav.iloc[0] / capital - 1)
    market = benchmark().pct_change().loc[index.index]
    beta = change.cov(market) / market.var()
    equity["benchmark"] = (1 + market).cumprod()
    equity["drawdown"] = equity.nav / equity.nav.cummax().clip(lower=capital) - 1
    return {
        "days": len(index),
        "annual": (equity.nav.iloc[-1] / capital) ** (242 / len(index)) - 1,
        "benchmark": equity.benchmark.iloc[-1] - 1,
        "excess": (change - market).mean(),
        "beta": beta,
        "alpha": 242 * (change.mean() - beta * market.mean()),
    }


def replay(period, data, destination):
    picks, early, exits, index = data
    rows = []
    for scenario, options in {
        "main": {},
        "carry": {"stale_days": None},
        "cost30": {"slip": 30},
        "cap05": {"participation": 0.05},
        "early": {},
        "residual": {"residual": True},
        "impact10": {"buy_impact": 10},
        "capital5m": {"capital": 5_000_000},
        "combined": {"slip": 30, "participation": 0.05, "buy_impact": 10},
    }.items():
        chosen = early if scenario in ("early", "combined") else picks
        options.setdefault("stale_days", 20)
        capital = options.get("capital", 1_000_000)
        stats, equity, log, trades = report(chosen, exits, index, **options)
        reconcile(log, equity, capital, trades)
        if period == "continuous":
            stats.update(comparison(equity, index, capital))
        if scenario == "carry" and period in YEARS:
            saved = pd.read_csv(ROOT / "models" / str(period) / "volume_ledger.csv")
            np.testing.assert_allclose(equity.nav, saved.nav, rtol=1e-10)
        if scenario == "main" and period in ("continuous", "2026dec"):
            with atomic_file_batch(destination) as batch:
                equity.to_csv(batch.path("ledger.csv"))
                picks.to_csv(batch.path("picks.csv"), index=False)
                log.to_csv(batch.path("orders.csv"), index=False)
                trades.to_csv(batch.path("trades.csv"), index=False)
        rows.append(dict(period=period, scenario=scenario, **stats))
    print(period, {s["scenario"]: round(s["net"], 4) for s in rows}, flush=True)
    return rows


def audit(holdout):
    choice = json.loads((ROOT / "frozen.json").read_text())
    destination = ROOT / "holdout" if holdout else ROOT
    rows = []
    annual = []
    for period in ["2026dec"] if holdout else YEARS:
        data = read_picks(period, choice)
        rows.extend(replay(period, data, destination))
        annual.append(data)
    if not holdout:
        combined = [pd.concat(items) for items in zip(*annual)]
        rows.extend(replay("continuous", combined, destination))
    with atomic_file_batch(destination) as batch:
        pd.DataFrame(rows).to_csv(batch.path("stress.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=["freeze", "audit", "holdout"])
    step = parser.parse_args().step
    if step == "freeze":
        freeze()
    else:
        audit(step == "holdout")
