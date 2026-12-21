"""R10. Select the entry rule and then the allocation on a continuous 2022–25 ledger."""

import argparse
import json
from itertools import pairwise

import numpy as np
import pandas as pd

from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r08_retention import OUT
from scripts.attack_husky.r05_sell import MinuteBook, market
from scripts.attack_husky.r02_volume_audit import YEARS, comparison, reconcile
from scripts.attack_husky.r02_volume import report
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

BUDGETS = ["equal", "front", "inverse_vol", "downside", "night", "cash_cap", "combined", "defensive"]
DEV = range(2022, 2026)


def allocate(picks, mode):
    frame = picks.copy()
    days = frame.date
    vol = frame.volatility.clip(0.015, 0.10).fillna(0.05)
    loss = np.exp((-frame.pred_downside / 0.01).clip(-1, 1))
    night = np.exp((frame.pred_night / 0.015).clip(-1, 1))
    weights = pd.Series(1.0, index=frame.index)
    if mode == "front":
        weights = frame.groupby("date").cumcount().map({0: 34, 1: 30, 2: 22, 3: 10, 4: 4})
    elif mode == "inverse_vol":
        weights = 1 / vol
    elif mode == "downside":
        weights = loss
    elif mode == "night":
        weights = night
    elif mode in ("combined", "defensive"):
        weights = np.sqrt(night * loss / vol)
    elif mode not in ("equal", "cash_cap"):
        raise ValueError(mode)
    frame["budget_fraction"] = (weights / weights.groupby(days).transform("sum")).clip(upper=0.34)
    if mode == "defensive":
        frame["budget_fraction"] *= np.where(
            frame.pred_downside.groupby(days).transform("mean") > 0.003, 0.5, 1.0
        )
    frame["budget_cap"] = (
        frame.pred_amount * 0.15 if mode in ("cash_cap", "combined", "defensive") else np.inf
    )
    return frame


def read_picks(periods, cutoff):
    return pd.concat([read_frame(OUT / f"picks{p}_{cutoff}.duckdb") for p in periods], ignore_index=True)


def evaluate(picks, book, exits, index, **options):
    plan = book.plan("take", picks, index)
    stats, nav, orders, trades = report(
        picks, exits, index, sell_plan=plan, stale_days=20, count=5, weighted=True, **options
    )
    capital = options.get("capital", 1_000_000)
    reconcile(orders, nav, capital, trades)
    stats.update(comparison(nav, index, capital))
    buys = orders[orders.side.eq("buy")].copy()
    buys["spent"] = buys.gross + buys.fees
    previous = nav.shift(1).fillna(capital)
    budget = np.minimum(previous.nav / 2, previous.cash)
    if (buys.spent.groupby(buys.date).sum() > budget.reindex(buys.date.unique()) + 1e-6).any():
        raise ArithmeticError("Bought beyond half NAV or available opening cash")
    stats["largest_ticket"] = (buys.spent / buys.date.map(previous.nav)).max()
    if stats["largest_ticket"] > 0.17000001:
        raise ArithmeticError("Exceeded individual ticket cap")
    years = nav.nav.groupby(nav.index.year).last()
    returns = years / years.shift(1).fillna(capital) - 1
    stats.update({f"y{year}": value for year, value in returns.items()})
    stats["score"] = stats["annual"] + stats["drawdown"] + 0.5 * returns.min()
    return stats, nav, orders, trades


def compare():
    picks = read_picks(DEV, 57)
    book = MinuteBook(DEV, OUT)
    exits, index = market(DEV)

    def compare_group(name, choices):
        rows = []
        for variant, group in choices:
            stats, _, _, _ = evaluate(group, book, exits, index)
            rows.append({"variant": variant, **stats})
        table = pd.DataFrame(rows).sort_values(["score", "variant"], ascending=[False, True])
        print(
            table[["variant", "annual", "drawdown", "sharpe", "score", "filled"]]
            .round(4)
            .to_string(index=False),
            flush=True,
        )
        with atomic_file_batch(OUT) as batch:
            table.to_csv(batch.path(name + ".csv"), index=False)
        return table.variant.iloc[0]

    entry = compare_group("entry", ((k, allocate(g, "equal")) for k, g in picks.groupby("variant")))
    winner = picks[picks.variant.eq(entry)]
    budget = compare_group("allocation", ((mode, allocate(winner, mode)) for mode in BUDGETS))
    with atomic_file_batch(OUT) as batch:
        batch.path("frozen.json").write_text(json.dumps({"entry": entry, "budget": budget}))


def attribution(picks, trades, index, exits):
    done = trades.dropna(subset=["pnl"]).rename(columns={"entry": "date"})
    data = done.merge(picks, on=KEY, validate="one_to_one")
    tomorrow = data.date.map(dict(pairwise(index.index)))
    quotes = exits.reindex(pd.MultiIndex.from_arrays([tomorrow, data.ts_code])).reset_index(drop=True)
    data["day"] = data.close / data.auction - 1
    data["night"] = quotes.open / quotes.pre_close - 1
    data["opening_value"] = data.shares * data.close * (1 + data.night)
    data["exit"] = data.proceeds / data.opening_value - 1
    eligible = data.day.gt(0) & data.night.notna()
    data["retained"] = (data.opening_value > data.gross + data.fees).where(eligible)
    return data


def audit(mode):
    choice = json.loads((OUT / "frozen.json").read_text())
    years = YEARS if mode == "continuous" else [2026]
    periods = ["2026dec"] if mode == "december" else years
    folder = OUT / mode
    book = MinuteBook(years, OUT)
    exits, index = market(years, mode == "december")
    variants = read_picks(periods, 57)

    def chosen(candidates):
        return allocate(candidates[candidates.variant.eq(choice["entry"])], choice["budget"])

    primary = chosen(variants)
    early = chosen(read_picks(periods, 54))
    rows = []
    scenarios = {
        "frozen": (primary, {}),
        "early": (early, {}),
        "combined": (early, {"participation": 0.05, "slip": 30, "buy_impact": 10}),
    }
    if mode != "december":
        scenarios.update(
            cap05=(primary, {"participation": 0.05}),
            cost30=(primary, {"slip": 30}),
            impact10=(primary, {"buy_impact": 10}),
            capital5m=(primary, {"capital": 5_000_000}),
        )
    for name, group in variants.groupby("variant"):
        scenarios[name] = (allocate(group, "equal"), {})
    if mode == "continuous":
        scenarios["trim"] = (primary, {})
    excluded = None
    with atomic_file_batch(folder) as batch:
        for scenario, (picks, options) in scenarios.items():
            if scenario == "trim":
                if excluded is None:
                    raise ValueError("Missing original trade ledger")
                picks = picks[~pd.MultiIndex.from_frame(picks[KEY]).isin(excluded)]
                assert len(picks) + len(excluded) == len(primary)
            stats, nav, orders, trades = evaluate(picks, book, exits, index, **options)
            details = attribution(picks, trades, index, exits)
            stats.update(
                retained=details.retained.mean(),
                exit_mean=details.exit.mean(),
                closed_return=details.net_return.mean(),
            )
            stats.pop("score")
            if mode == "december":
                for field in ("annual", "sharpe", "alpha"):
                    stats.pop(field)
            rows.append({"scenario": scenario, **stats})
            nav.to_csv(batch.path(scenario + "_nav.csv"))
            if scenario == "frozen":
                winners = details.nlargest(int(np.ceil(len(details) * 0.01)), "pnl")
                excluded = pd.MultiIndex.from_frame(winners[KEY])
                picks.to_csv(batch.path("picks.csv"), index=False)
                orders.to_csv(batch.path("orders.csv"), index=False)
                trades.to_csv(batch.path("trades.csv"), index=False)
                details.to_csv(batch.path("attribution.csv"), index=False)
            if scenario == "anchor" and mode == "continuous":
                old = pd.read_csv(OUT.parent / "repair/ten/continuous/blend5/take_nav.csv")
                np.testing.assert_allclose(nav.nav, old.nav, rtol=1e-10)
            print(
                mode,
                scenario,
                round(float(stats.get("annual", stats["net"])), 4),
                round(float(stats["drawdown"]), 4),
                flush=True,
            )
        pd.DataFrame(rows).to_csv(batch.path("results.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["compare", "continuous", "recent", "december"])
    stage = parser.parse_args().stage
    if stage == "compare":
        compare()
    else:
        audit(stage)
