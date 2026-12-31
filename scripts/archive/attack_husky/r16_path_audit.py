"""Replay frozen auction comparisons with a common calendar, stress and cash audit."""

import argparse
import json

import numpy as np
import pandas as pd

from scripts.attack_husky.r13_defense import instructions, read_pool, run_ledger
from scripts.archive.attack_husky.r16_guard import protect, risk_pool
from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r12_path import DEST, OUT
from scripts.attack_husky.r07_repair_review import ledger
from scripts.attack_husky.r11_retention_review import verify
from scripts.attack_husky.r05_sell import MinuteBook, market
from scripts.attack_husky.r02_volume_audit import YEARS
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame


def portfolio(periods, cutoff, name):
    if name == "guard":
        config = json.loads((DEST / "guard.json").read_text())
        return protect(risk_pool(periods, cutoff), **config)
    if name == "selected":
        return instructions(read_pool(periods, cutoff), **json.loads((DEST / "choice.json").read_text()))
    settings = {
        "base": ("none", "original", "inverse_vol"),
        "replace": ("replace", "original", "inverse_vol"),
        "strict": ("strict", "original", "inverse_vol"),
        "strict_q80": ("strict_q80", "original", "inverse_vol"),
        "filter": ("none", "filter", "inverse_vol"),
        "weak": ("none", "original", "weak"),
        "loss_weak": ("none", "original", "loss_weak"),
    }
    return instructions(read_pool(periods, cutoff), *settings[name])


def audit(names):
    book = MinuteBook(YEARS, DEST)
    quotes, index = market(YEARS)
    recent = {2026: market([2026]), "2026dec": market([2026], True)}
    minutes = pd.concat(
        [
            read_frame(CACHE / f"minute{year}.duckdb", columns=KEY + ["early_low", "early_volume"])
            for year in YEARS
        ],
        ignore_index=True,
    )
    for name in names:
        replay_portfolio(name, book, quotes, index, recent, minutes)


def replay_portfolio(name, book, quotes, index, recent, minutes):
    folder = DEST / name
    primary = portfolio(YEARS, 57, name)
    early = portfolio(YEARS, 54, name)
    rows = []
    with atomic_file_batch(folder) as batch:

        def replay(scenario, picks, market_data, **options):
            stats, nav, orders, trades, details = run_ledger(picks, book, *market_data, **options)
            stats.pop("score")
            if scenario in ("2026", "2026dec", "undisclosed_2026"):
                for key in ["annual", "sharpe", "alpha"]:
                    stats.pop(key)
            rows.append({"scenario": scenario, **stats})
            nav.to_csv(batch.path(scenario + "_nav.csv"))
            if scenario == "base":
                for filename, frame in [
                    ("picks", picks),
                    ("orders", orders),
                    ("trades", trades),
                    ("attribution", details),
                ]:
                    frame.to_csv(batch.path(filename + ".csv"), index=False)
                if name == "base":
                    old = ledger(OUT / "pricing/adjusted_fixed_vol", "base")
                    pd.testing.assert_index_equal(old.index, nav.index, exact=False)
                    np.testing.assert_allclose(nav.nav, old.nav, rtol=1e-10)
            return details

        full = (quotes, index)
        done = replay("base", primary, full)
        replay("combined", early, full, participation=0.05, slip=30, buy_impact=10)
        for period, market_data in recent.items():
            replay(str(period), portfolio([period], 57, name), market_data)
        if name == "strict":
            # Influence audit only. Revert the whole day's budget for disclosed replacements.
            examples = pd.read_csv(DEST / "examples.csv", parse_dates=["date"])
            hits = primary.loc[primary.slot.lt(0), KEY].merge(examples[KEY], on=KEY, validate="one_to_one")
            base = portfolio(YEARS, 57, "base")
            reverted = pd.concat([primary[~primary.date.isin(hits.date)], base[base.date.isin(hits.date)]])
            reverted = reverted.sort_values(["date", "position"]).reset_index(drop=True)
            replay("undisclosed", reverted, full)
            replay("undisclosed_2026", reverted[reverted.date.dt.year.eq(2026)], recent[2026])
        if name in ("base", "strict", "selected", "guard"):
            replay("early", early, full)
            replay("impact10", primary, full, buy_impact=10)
            replay("cost30", primary, full, slip=30)
            replay("cap05", primary, full, participation=0.05)
            replay("capital5m", primary, full, capital=5e6)
            residual = primary.merge(minutes, on=KEY, how="left", validate="one_to_one")
            replay("residual", residual, full, residual=True)
            top = done.nlargest(int(np.ceil(len(done) * 0.01)), "pnl")
            omitted = pd.MultiIndex.from_frame(primary[KEY]).isin(pd.MultiIndex.from_frame(top[KEY]))
            assert omitted.sum() == len(top)
            replay("trim", primary[~omitted], full)
        pd.DataFrame(rows).to_csv(batch.path("results.csv"), index=False)
    verify(folder, ledger(folder, "base"))
    print(name, round(rows[0]["annual"], 4), round(rows[0]["drawdown"], 4), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="+")
    audit(parser.parse_args().names)
