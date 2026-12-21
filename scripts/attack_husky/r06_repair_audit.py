"""R6. Reinvest frozen entry and minute exit choices under execution stresses."""

import argparse
import json

import numpy as np
import pandas as pd

from scripts.attack_husky.r04_repair import OUT, tickets
from scripts.attack_husky.r05_sell import METHODS, MinuteBook, market, pick_set
from scripts.attack_husky.r02_volume_audit import YEARS, comparison, reconcile
from scripts.attack_husky.r02_volume import report
from src.atomic_file import atomic_file_batch


def run(name, periods, book, exits, index, method, folder, full):
    picks = pick_set(periods, name)
    early = pick_set(periods, name, 54)
    scenarios = {"old": {}, "main": {}, "combined": {"participation": 0.05, "slip": 30, "buy_impact": 10}}
    if full:
        scenarios.update(
            earlier={},
            cap05={"participation": 0.05},
            cost30={"slip": 30},
            impact10={"buy_impact": 10},
            capital5m={"capital": 5_000_000},
            trim={},
        )
    if folder.name != "december":
        scenarios.update({path: {} for path in METHODS if path != method})
        scenarios["old_stress"] = {"participation": 0.05, "slip": 30, "buy_impact": 10}
    rows = []
    exclude = None
    for scenario, options in scenarios.items():
        selected = early if scenario in ("combined", "earlier", "old_stress") else picks
        if scenario == "trim":
            if exclude is None:
                raise ValueError("Main ledger required before removing winners")
            selected = picks[~pd.MultiIndex.from_frame(picks[["date", "ts_code"]]).isin(exclude)]
            assert len(selected) + len(exclude) == len(picks)
        route = scenario if scenario in METHODS else method
        plan = None if scenario in ("old", "old_stress") else book.plan(route, selected, index)
        stats, ledger, orders, trades = report(
            selected, exits, index, count=tickets(name), sell_plan=plan, stale_days=20, **options
        )
        capital = options.get("capital", 1_000_000)
        reconcile(orders, ledger, capital, trades)
        if not np.isfinite(ledger.nav).all():
            raise ArithmeticError("Nonfinite net value")
        stats.update(comparison(ledger, index, capital))
        if folder.name != "december":
            with atomic_file_batch(folder / name) as batch:
                ledger.to_csv(batch.path(scenario + "_nav.csv"))
        if len(index) < 100:
            for field in ("annual", "alpha", "sharpe"):
                stats.pop(field)
        if scenario == "main":
            closed = trades.dropna(subset=["pnl"])
            winners = closed.nlargest(int(np.ceil(len(closed) * 0.01)), "pnl")
            exclude = pd.MultiIndex.from_frame(winners[["entry", "ts_code"]])
            with atomic_file_batch(folder / name) as batch:
                selected.to_csv(batch.path("picks.csv"), index=False)
                orders.to_csv(batch.path("orders.csv"), index=False)
                ledger.to_csv(batch.path("ledger.csv"))
                trades.to_csv(batch.path("trades.csv"), index=False)
        rows.append({"variant": name, "scenario": scenario, **stats})
        print(
            name,
            scenario,
            round(float(stats.get("annual", stats["net"])), 4),
            round(float(stats["drawdown"]), 4),
            flush=True,
        )
    return rows


def audit(mode):
    frozen = json.loads((OUT / "frozen.json").read_text())
    dec = mode == "december"
    years = [2026] if dec else YEARS
    periods = ["2026dec"] if dec else years
    folder = OUT / mode
    book = MinuteBook(years)
    exits, index = market(years, dec)
    names = [frozen["main"]] if mode == "main" else [frozen["deep"], "blend"]
    if dec:
        names.append(frozen["main"])
    rows = []
    for name in names:
        rows.extend(run(name, periods, book, exits, index, frozen["sell"], folder, mode == "main"))
    with atomic_file_batch(folder) as batch:
        pd.DataFrame(rows).to_csv(batch.path("stress.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["main", "controls", "december"])
    audit(parser.parse_args().mode)
