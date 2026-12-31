"""Fixed tickets and independent cash, inventory and overnight audits for R26–28."""

import json

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import OUT, RATE
from scripts.attack_husky.r23_batch_report import nights
from scripts.attack_husky.r23_batch_review import STRESSES, daily, stress_picks
from scripts.archive.attack_husky.r26_dynamic import (
    BASE,
    DEST,
    allocate_gap,
    inputs,
    liquidity_book,
    orders,
    run,
)
from scripts.attack_husky.r17_exit import block_bootstrap_diff
from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r16_path_review import drawdown
from scripts.attack_husky.r11_retention_review import verify
from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r02_volume_audit import YEARS
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame


def fixed(book, mkt, signals, wait, picks, original, config):
    # Hold even the originally unfilled requests constant. Extra cash is for attribution only.
    _, nav, logs, _ = original
    buys = logs.loc[logs.side.eq("buy"), KEY + ["wanted", "shares"]]
    frozen = picks.merge(buys[KEY + ["wanted"]], on=KEY, validate="one_to_one")
    frozen["budget_cap"] = (frozen.wanted + 0.5) * frozen.limit * (1 + RATE + 0.00002) + 5
    stats, curve, events, _ = run(
        book, frozen.drop(columns="wanted"), mkt, signals, wait, config, capital=1e8
    )
    pd.testing.assert_frame_equal(
        buys.reset_index(drop=True), events.loc[events.side.eq("buy"), buys.columns].reset_index(drop=True)
    )
    old = logs[logs.side.ne("buy")]
    new = events[events.side.ne("buy")]
    savings = old.fees.sum() - new.fees.sum()
    gross = new.gross.sum() - old.gross.sum()
    residual = (curve.nav - curve.cash).iloc[-1] - (nav.nav - nav.cash).iloc[-1]
    change = (curve.nav.iloc[-1] - 1e8) - (nav.nav.iloc[-1] - 1e6)
    np.testing.assert_allclose(savings + gross + residual, change, atol=1e-5, rtol=0)
    return {
        "filled": stats["filled"],
        "slices": stats["sell_slices"],
        "fee_saving": savings,
        "gross_delta": gross,
        "residual_delta": residual,
        "net_delta": change,
    }


def audit():
    choices = json.loads((DEST / "choice.json").read_text())
    chosen = choices["selected"]
    timed = {**chosen, "weight": "vol", "deep": "pay20"}
    configs = {
        "base": BASE,
        "inverse": {**BASE, "flow": "inverse"},
        "timed": timed,
        "weight": {**chosen, "deep": "pay20"},
        "night": {**timed, "weight": "night"},
        "joint_gap": {**timed, "weight": "joint"},
        "no_deep": {**chosen, "deep": "none"},
        "penalty": {**chosen, "deep": "penalty05"},
        "repair": {**chosen, "deep": "repair"},
        **choices,
    }
    book = liquidity_book(YEARS)
    markets = {"full": market(YEARS), "2026": market([2026]), "2026dec": market([2026], True)}
    exits, index = markets["full"]
    extra = exits, pd.concat([index, markets["2026dec"][1]])
    minutes = pd.concat(
        [
            read_frame(CACHE / f"minute{year}.duckdb", columns=KEY + ["early_low", "early_volume"])
            for year in YEARS
        ]
    )
    cached = {}
    rows, paired, fixed_rows, runoff, tails = [], [], [], [], []
    for name, config in configs.items():
        initial = None
        folder = DEST / name
        for scenario, options in STRESSES.items():
            diagnostic = name in ("return", "defensive", "night", "inverse") and scenario in (
                "combined",
                "2026",
                "2026dec",
            )
            if name not in ("selected", "repair") and scenario != "base" and not diagnostic:
                continue
            period = scenario if scenario in markets else "full"
            mkt = markets[period]
            cutoff = 54 if scenario in ("combined", "early") else 57
            key = period, cutoff
            if key not in cached:
                periods = {"full": YEARS, "2026": [2026], "2026dec": ["2026dec"]}[period]
                cached[key] = inputs(periods, cutoff)
            pool, signals, wait = cached[key]
            picks = allocate_gap(orders(pool, config["deep"]), config["weight"])
            picks = stress_picks(picks, scenario, initial, minutes)
            result = run(book, picks, mkt, signals, wait, config, **options)
            stats, nav, logs, trades = result
            if name == "base":
                original = result
                control_picks = picks
                previous = pd.read_csv(OUT / "selected/base_nav.csv", index_col=0, parse_dates=True)
                pd.testing.assert_index_equal(previous.index, nav.index)
                np.testing.assert_allclose(nav.nav, previous.nav, atol=1e-6, rtol=0)
            if period != "full":
                for field in ("annual", "sharpe", "alpha", "score", "calmar"):
                    stats.pop(field)
            print(
                name,
                scenario,
                round(stats.get("annual", stats["net"]), 5),
                round(stats["drawdown"], 5),
                flush=True,
            )
            if name != "base" and scenario in ("base", "combined", "early", "trim"):
                control = pd.read_csv(OUT / "selected" / f"{scenario}_nav.csv", index_col=0, parse_dates=True)
                pd.testing.assert_index_equal(control.index, nav.index)
                paired.append(
                    {"name": name, "scenario": scenario, **block_bootstrap_diff(daily(nav), daily(control))}
                )
            if scenario == "base":
                initial = trades
                if name in ("inverse", "timed", "return"):
                    diff = fixed(book, mkt, signals, wait, control_picks, original, config)
                    fixed_rows.append({"name": name, **diff})
                observed = nights(nav, trades, logs, picks, mkt[0])
                stats["all_nights_bp"] = observed.all_bp.mean()
                stats["missing_nights"] = int(observed.missing.sum())
                stats["carry_weight"] = observed.carry_weight.mean()
                stats["all_es5_bp"] = observed.all_bp.nsmallest(int(np.ceil(len(nav) * 0.05))).mean()
                tails.append({"name": name, **drawdown(nav, nav[["entry", "first_night", "other"]])})
                if stats["inventory"] and name in ("selected", "return", "defensive", "repair", "inverse"):
                    extended = run(book, picks, extra, signals, wait, config)[1]
                    np.testing.assert_allclose(extended.nav.loc[nav.index], nav.nav, atol=1e-6, rtol=0)
                    runoff.append(extended.iloc[len(nav) - 1 :].assign(name=name).reset_index())
            rows.append({"name": name, "scenario": scenario, **config, **stats})
            with atomic_file_batch(folder) as files:
                nav.to_csv(files.path(scenario + "_nav.csv"))
                if scenario == "base":
                    for label, data in [("picks", picks), ("orders", logs), ("trades", trades)]:
                        data.to_csv(files.path(label + ".csv"), index=False)
                    observed.to_csv(files.path("nights.csv"))
            if scenario == "base":
                verify(folder, nav, commission_rate=RATE)
    with atomic_file_batch(DEST) as files:
        for label, results in [
            ("comparison", rows),
            ("paired", paired),
            ("fixed", fixed_rows),
            ("drawdowns", tails),
        ]:
            pd.DataFrame(results).to_csv(files.path(label + ".csv"), index=False)
        if runoff:
            pd.concat(runoff).to_csv(files.path("runoff.csv"), index=False)


if __name__ == "__main__":
    audit()
