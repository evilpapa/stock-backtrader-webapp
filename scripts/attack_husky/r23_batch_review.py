"""Reproduce R22, fix original buy quantities, and stress the frozen R23–25 choice."""

import json

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import (
    AUDIT_DIR,
    ENTRIES,
    OUT,
    RATE,
    load_book,
    replay,
    size,
    with_risk,
)
from scripts.attack_husky.r17_exit import block_bootstrap_diff, load_sell_signals
from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r16_path_review import drawdown
from scripts.attack_husky.r22_audit import make_picks
from scripts.attack_husky.r11_retention_review import verify
from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r02_volume_audit import YEARS
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

BASES = {"pay20": "K5_deep_pay20", "pos345": "K5_ens20_pos345"}
STRESSES = {
    "base": {},
    "early": {},
    "impact10": {"buy_impact": 10},
    "cost30": {"slip": 30},
    "cap05": {"participation": 0.05},
    "combined": {"buy_impact": 10, "slip": 30, "participation": 0.05},
    "capital5m": {"capital": 5e6},
    "trim": {},
    "residual": {"residual": True},
    "2026": {},
    "2026dec": {},
}


def daily(nav):
    return nav.nav.pct_change().fillna(nav.nav.iloc[0] / 1e6 - 1)


def fixed_buys(book, picks, mkt, signals, entry, batch, base):
    """Exogenous opening orders. A large cash buffer prevents reinvestment from changing any ticket."""
    buy = base.loc[base.side.eq("buy"), KEY + ["wanted", "shares"]]
    fixed = picks.merge(buy[KEY + ["wanted"]], on=KEY, validate="one_to_one")
    fixed["budget_cap"] = (fixed.wanted + 0.5) * fixed.limit * (1 + RATE + 0.00002) + 5
    fixed = fixed.drop(columns="wanted")
    stats, nav, logs, _ = replay(book, fixed, mkt, signals, batch, capital=1e8)
    actual = logs.loc[logs.side.eq("buy"), buy.columns]
    pd.testing.assert_frame_equal(actual.reset_index(drop=True), buy.reset_index(drop=True))
    old = base[base.side.ne("buy")]
    new = logs[logs.side.ne("buy")]
    fee_saving = old.fees.sum() - new.fees.sum()
    proceeds_delta = new.gross.sum() - old.gross.sum()
    remaining = nav.nav.iloc[-1] - nav.cash.iloc[-1]
    change = (nav.nav.iloc[-1] - 1e8) - (base.cash.iloc[-1] - 1e6)
    np.testing.assert_allclose(change, proceeds_delta + fee_saving + remaining, atol=1e-5, rtol=0)
    return {
        "entry": entry,
        "batch": batch,
        "fixed_fills": stats["filled"],
        "slices": stats["sell_slices"],
        "old_fees": old.fees.sum(),
        "new_fees": new.fees.sum(),
        "saving": fee_saving,
        "proceeds_delta": proceeds_delta,
        "inventory_value": remaining,
        "net_delta": change,
    }


def stress_picks(picks, scenario, trades, minutes):
    if scenario == "trim":
        closed = trades.dropna(subset=["pnl"])
        omitted = closed.nlargest(int(np.ceil(len(closed) * 0.01)), "pnl")
        drop = pd.MultiIndex.from_frame(omitted[["entry", "ts_code"]])
        return picks.loc[~pd.MultiIndex.from_frame(picks[KEY]).isin(drop)].reset_index(drop=True)
    if scenario == "residual":
        return picks.merge(minutes, on=KEY, how="left", validate="one_to_one")
    return picks


def audit():
    choices = json.loads((OUT / "choice.json").read_text())
    batch = choices["selected"]["batch"]
    configs = {}
    for entry in BASES:
        base = {"entry": entry, "batch": "minute", "weight": "vol", "risk": "full"}
        configs[entry] = base
        configs[entry + "_batch"] = {**base, "batch": batch}
    configs.update(choices)
    # Show isolated overnight and drawdown trade-offs for the frozen entry and sell schedule.
    configs["night"] = {**choices["selected"], "weight": "night", "risk": "full"}
    for risk in ("night10", "drawdown", "vol25"):
        configs[risk] = {**choices["selected"], "risk": risk}
    book = load_book(YEARS)
    markets = {"full": market(YEARS), "2026": market([2026]), "2026dec": market([2026], True)}
    exits, index = markets["full"]
    runoff_market = exits, pd.concat([index, markets["2026dec"][1]])
    signals = {c: load_sell_signals(AUDIT_DIR, c) for c in [54, 57]}
    minutes = pd.concat(
        [read_frame(CACHE / f"minute{y}.duckdb", columns=KEY + ["early_low", "early_volume"]) for y in YEARS]
    )
    rows, fixed, attribution, paired, runoff = [], [], [], [], []
    picks_cache = {}
    for name, cfg in configs.items():
        folder = OUT / name
        first_trades = None
        for scenario, options in STRESSES.items():
            if scenario != "base" and name not in ("selected", "pos345_batch", "night"):
                continue
            period = scenario if scenario in markets else "full"
            mkt = markets[period]
            years = {"full": YEARS, "2026": [2026], "2026dec": ["2026dec"]}[period]
            cutoff = 54 if scenario in ("early", "combined") else 57
            key = cfg["entry"], period, cutoff
            if key not in picks_cache:
                picks_cache[key] = make_picks(years, cutoff, ENTRIES[cfg["entry"]])
            picks = size(picks_cache[key], cfg["weight"])
            picks = stress_picks(picks, scenario, first_trades, minutes)
            if cfg["risk"] != "full":
                shadow = replay(book, picks, mkt, signals[cutoff], cfg["batch"], **options)[1]
                picks = with_risk(picks, shadow, cfg["risk"], options.get("capital", 1e6))
            stats, nav, orders, trades = replay(book, picks, mkt, signals[cutoff], cfg["batch"], **options)
            if period != "full":
                for field in ("annual", "alpha", "sharpe", "score", "calmar"):
                    stats.pop(field)
            print(
                name,
                scenario,
                round(stats.get("annual", stats["net"]), 5),
                round(stats["drawdown"], 5),
                flush=True,
            )
            rows.append({"name": name, "scenario": scenario, **cfg, **stats})
            if name in BASES:
                previous = pd.read_csv(
                    AUDIT_DIR / BASES[name] / "base_nav.csv", index_col=0, parse_dates=True
                )
                pd.testing.assert_index_equal(nav.index, previous.index)
                np.testing.assert_allclose(nav.nav, previous.nav, atol=1e-6, rtol=0)
                assert not stats["inventory"]
                fixed.append(fixed_buys(book, picks, mkt, signals[cutoff], name, batch, orders))
            if name in ("selected", "pos345_batch", "night") and scenario in (
                "base",
                "combined",
                "early",
                "trim",
            ):
                for ref, path in BASES.items():
                    control = pd.read_csv(
                        AUDIT_DIR / path / f"{scenario}_nav.csv", index_col=0, parse_dates=True
                    )
                    diff = block_bootstrap_diff(daily(nav), daily(control))
                    paired.append({"name": name, "reference": ref, "scenario": scenario, **diff})
            with atomic_file_batch(folder) as files:
                nav.to_csv(files.path(scenario + "_nav.csv"))
                if scenario == "base":
                    first_trades = trades
                    picks.to_csv(files.path("picks.csv"), index=False)
                    orders.to_csv(files.path("orders.csv"), index=False)
                    trades.to_csv(files.path("trades.csv"), index=False)
            if scenario == "base":
                verify(folder, nav, commission_rate=RATE)
                parts = nav[["entry", "first_night", "other"]]
                attribution.append({"name": name, **drawdown(nav, parts)})
                if stats["inventory"] and name in ("selected", "night"):
                    # Continue only the outstanding inventory. December receives no new orders here.
                    _, extended, _, _ = replay(book, picks, runoff_market, signals[cutoff], cfg["batch"])
                    np.testing.assert_allclose(extended.nav.loc[nav.index], nav.nav, atol=1e-6, rtol=0)
                    runoff.append(extended.iloc[len(nav) - 1 :].assign(name=name).reset_index())
    with atomic_file_batch(OUT) as files:
        for name, records in [
            ("comparison", rows),
            ("paired", paired),
            ("fixed", fixed),
            ("drawdowns", attribution),
        ]:
            pd.DataFrame(records).to_csv(files.path(name + ".csv"), index=False)
        if runoff:
            pd.concat(runoff).to_csv(files.path("runoff.csv"), index=False)


if __name__ == "__main__":
    audit()
