"""R7. Predict the later exit premium at 10:00 with expanding past years only."""

import argparse
import json

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r04_repair import OUT, tickets
from scripts.attack_husky.r05_sell import MINUTES, MinuteBook, market, pick_set
from scripts.attack_husky.r02_volume_audit import YEARS, comparison, reconcile
from scripts.attack_husky.r02_volume_data import ROOT
from scripts.attack_husky.r02_volume import report
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

DEST = OUT / "ten"


def features(prices, volumes, amounts, daily):
    # Columns 0..29 are 09:31..10:00. No inputs after that boundary.
    opening = daily.open
    last = prices[:, 29]
    volume = volumes[:, :30].sum(axis=1)
    amount = amounts[:, :30].sum(axis=1)
    avg = np.divide(amount, volume, out=np.full_like(amount, np.nan), where=volume > 0)
    high = prices[:, :30].max(axis=1)
    low = prices[:, :30].min(axis=1)
    frame = pd.DataFrame(index=daily.index)
    frame["gap"] = opening / daily.pre_close - 1
    frame["return30"] = last / opening - 1
    frame["board20"] = daily.index.get_level_values("ts_code").str.startswith(("688", "30"))
    frame["price"] = last
    frame["amount"] = amount
    frame["momentum"] = last / daily.pre_close - 1
    frame["relative"] = last / avg - 1
    frame["spread"] = (high - low) / daily.pre_close
    frame["pullback"] = last / high - 1
    frame["rebound"] = last / low - 1
    frame["path_vol"] = np.std(prices[:, :30], axis=1) / daily.pre_close
    frame["rises"] = (np.diff(prices[:, :30], axis=1) > 0).mean(axis=1)
    for n in [1, 5, 10, 15, 25]:
        frame[f"last{n}"] = last / prices[:, 29 - n] - 1
        frame[f"share{n}"] = amounts[:, 30 - n : 30].sum(axis=1) / np.maximum(amount, 1)
    return frame.replace([np.inf, -np.inf], np.nan)


def dataset(year):
    bars = read_frame(OUT / f"bars{year}.duckdb").sort_values(KEY + ["minute"])
    keys = pd.MultiIndex.from_frame(bars.iloc[::MINUTES][KEY])
    daily = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY).reindex(keys)

    def matrix(column):
        return bars[column].to_numpy().reshape(-1, MINUTES)

    frame = features(matrix("close"), matrix("vol"), matrix("amount"), daily[["open", "pre_close"]])
    # Both execution proxies are outcomes, never inputs.
    frame["target"] = (daily.pm / daily.am - 1).clip(-0.10, 0.10)
    return frame


def train():
    history = []
    predictions = []
    with atomic_file_batch(DEST) as batch:
        for year in YEARS:
            current = dataset(year)
            if history:
                sample = pd.concat(history).dropna(subset=["target"])
                assert (
                    sample.index.get_level_values("date").max() < current.index.get_level_values("date").min()
                )
                fields = current.columns.drop("target").tolist()
                model = lgb.train(
                    {
                        "objective": "regression",
                        "num_leaves": 12,
                        "min_data_in_leaf": 250,
                        "learning_rate": 0.04,
                        "feature_fraction": 0.85,
                        "seed": 42,
                        "verbosity": -1,
                        "deterministic": True,
                        "force_col_wise": True,
                        "num_threads": 4,
                    },
                    lgb.Dataset(sample[fields], label=sample.target),
                    num_boost_round=90,
                )
                model.save_model(str(batch.path(f"sell{year}.txt")))
                current = current.copy()
                predictions.append(
                    current[["target"]].assign(
                        forecast=model.predict(current[fields], num_threads=4), training=len(sample)
                    )
                )
            history.append(current)
        scores = pd.concat(predictions)
        scores.to_csv(batch.path("signals.csv"))
        print(
            scores.groupby(scores.index.get_level_values("date").year).agg(
                {"training": "first", "target": "count"}
            )
        )


def replay(name, dec):
    years = [2026] if dec else YEARS
    periods = ["2026dec"] if dec else years
    dest = DEST / ("december" if dec else "continuous") / name
    exits, index = market(years, dec)
    book = MinuteBook(years)
    signals = (
        pd.read_csv(DEST / "signals.csv", parse_dates=["date"], usecols=KEY + ["forecast"])
        .set_index(KEY)
        .forecast.to_dict()
    )
    late = pick_set(periods, name)
    early = pick_set(periods, name, 54)
    rows = []
    cases = {
        "take": {},
        "buffer": {},
        "learned": {},
        "earlier": {},
        "combined": {"slip": 30, "participation": 0.05, "buy_impact": 10},
        "take_stress": {"slip": 30, "participation": 0.05, "buy_impact": 10},
    }
    if not dec:
        cases.update(
            capital5m={"capital": 5_000_000},
            trim={},
            take_trim={},
            cost30={"slip": 30},
            impact10={"buy_impact": 10},
        )
    winners = {}
    with atomic_file_batch(dest) as batch:
        for case, options in cases.items():
            route = "take" if case.startswith("take") else ("buffer" if case == "buffer" else "learned")
            chosen = early if case in ("earlier", "combined", "take_stress") else late
            if case.endswith("trim"):
                keys = pd.MultiIndex.from_frame(chosen[KEY])
                chosen = chosen[~keys.isin(winners[route])]
            plan = book.plan(route, chosen, index, signals)
            stats, ledger, log, trades = report(
                chosen, exits, index, stale_days=20, count=tickets(name), sell_plan=plan, **options
            )
            capital = options.get("capital", 1_000_000)
            reconcile(log, ledger, capital, trades)
            if not dec:
                stats.update(comparison(ledger, index, capital))
            else:
                stats.pop("sharpe")
            rows.append({"variant": name, "case": case, **stats})
            if case in ("take", "learned"):
                closed = trades.dropna(subset=["pnl"])
                best = closed.nlargest(int(np.ceil(0.01 * len(closed))), "pnl")
                winners[case] = pd.MultiIndex.from_frame(best[["entry", "ts_code"]])
                trades.to_csv(batch.path(case + "_trades.csv"), index=False)
                log.to_csv(batch.path(case + "_orders.csv"), index=False)
                chosen.to_csv(batch.path(case + "_picks.csv"), index=False)
            ledger.to_csv(batch.path(case + "_nav.csv"))
            print(
                name,
                case,
                round(float(stats.get("annual", stats["net"])), 4),
                round(float(stats["drawdown"]), 4),
                flush=True,
            )
        pd.DataFrame(rows).to_csv(batch.path("stress.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["train", "main", "deep"])
    args = parser.parse_args()
    if args.stage == "train":
        train()
    else:
        variant = json.loads((OUT / "frozen.json").read_text())[args.stage]
        replay(variant, False)
        replay(variant, True)
