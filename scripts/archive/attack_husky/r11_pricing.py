"""R11. Use overnight downside to set the auction premium while keeping rankings fixed."""

import argparse

import numpy as np
import pandas as pd

from scripts.attack_husky.r10_budget import DEV, allocate, attribution, evaluate, read_picks
from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r08_retention import OUT, limit_orders
from scripts.attack_husky.r05_sell import MinuteBook, market
from scripts.attack_husky.r02_volume_audit import YEARS
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

DEST = OUT / "pricing"


def alternatives(picks):
    choices = {}
    for name in ("anchor", "adjusted"):
        core = picks[picks.variant.eq(name)]
        premium = (0.015 - core.pred_downside.clip(lower=0)).clip(lower=0.005)
        adaptive = limit_orders(core, premium)
        fixed = limit_orders(core, 0.015)
        choices[name + "_fixed_vol"] = allocate(fixed, "inverse_vol")
        choices[name + "_risk"] = allocate(adaptive, "equal")
        choices[name + "_risk_vol"] = allocate(adaptive, "inverse_vol")
        choices[name + "_three"] = allocate(fixed.groupby("date").head(3), "equal")
    return choices


def compare():
    book = MinuteBook(DEV, OUT)
    exits, index = market(DEV)
    rows = []
    for name, picks in alternatives(read_picks(DEV, 57)).items():
        stats, _, _, _ = evaluate(picks, book, exits, index)
        rows.append({"variant": name, **stats})
    ranking = pd.DataFrame(rows).sort_values(["score", "variant"], ascending=[False, True])
    print(ranking[["variant", "score", "annual", "drawdown", "sharpe"]].round(4).to_string(index=False))
    with atomic_file_batch(DEST) as batch:
        ranking.to_csv(batch.path("selection.csv"), index=False)


def validate(name):
    if name == "selected":
        name = pd.read_csv(DEST / "selection.csv").variant.iloc[0]

    def chosen(periods, cutoff):
        data = read_picks(periods, cutoff)
        if name.startswith("price"):
            return allocate(data[data.variant.eq(name)], "equal")
        return alternatives(data)[name]

    book = MinuteBook(YEARS, OUT)
    exits, index = market(YEARS)
    late = chosen(YEARS, 57)
    early = chosen(YEARS, 54)
    minutes = pd.concat(
        [
            read_frame(CACHE / f"minute{year}.duckdb", columns=KEY + ["early_low", "early_volume"])
            for year in YEARS
        ]
    )
    residual = late.merge(minutes, on=KEY, how="left", validate="one_to_one")
    rows = []
    with atomic_file_batch(DEST / name) as batch:
        omitted = None
        cases = [
            ("base", late, {}),
            ("early", early, {}),
            ("residual", residual, {"residual": True}),
            ("combined", early, {"participation": 0.05, "slip": 30, "buy_impact": 10}),
            ("impact10", late, {"buy_impact": 10}),
            ("cost30", late, {"slip": 30}),
            ("cap05", late, {"participation": 0.05}),
            ("capital5m", late, {"capital": 5_000_000}),
            ("trim", late, {}),
        ]
        if name.endswith('_fixed_vol'):
            # Attribution only. Hold securities and limits fixed, vary only the budget.
            cases.append(('equal_control', allocate(late, 'equal'), {}))
        for scenario, group, options in cases:
            if scenario == "trim":
                if omitted is None:
                    raise ValueError("Missing reference ledger")
                group = group[~pd.MultiIndex.from_frame(group[KEY]).isin(omitted)]
                assert len(group) + len(omitted) == len(late)
            stats, nav, orders, trades = evaluate(group, book, exits, index, **options)
            stats.pop("score")
            rows.append({"scenario": scenario, **stats})
            nav.to_csv(batch.path(scenario + "_nav.csv"))
            if scenario == "base":
                details = attribution(group, trades, index, exits)
                omitted = pd.MultiIndex.from_frame(
                    details.nlargest(int(np.ceil(len(details) * 0.01)), "pnl")[KEY]
                )
                for filename, frame in [
                    ("picks", group),
                    ("orders", orders),
                    ("trades", trades),
                    ("attribution", details),
                ]:
                    frame.to_csv(batch.path(filename + ".csv"), index=False)
            print(
                name,
                scenario,
                round(float(stats["annual"]), 4),
                round(float(stats["drawdown"]), 4),
                flush=True,
            )
        for period in [2026, "2026dec"]:
            quotes, dates = market([2026], period == "2026dec")
            stats, nav, _, _ = evaluate(chosen([period], 57), book, quotes, dates)
            nav.to_csv(batch.path(f"{period}_nav.csv"))
            for key in ["score", "annual", "alpha", "sharpe"]:
                stats.pop(key)
            rows.append({"scenario": str(period), **stats})
        pd.DataFrame(rows).to_csv(batch.path("results.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["compare", "price05", "price15", "selected", "adjusted_three"])
    stage = parser.parse_args().stage
    if stage == "compare":
        compare()
    else:
        validate(stage)
