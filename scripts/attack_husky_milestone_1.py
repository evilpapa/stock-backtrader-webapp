"""Offline release replay of the frozen R23 selected policy. No training or account access."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import AUDIT_DIR, METHOD, RATE, load_book, replay
from scripts.attack_husky.r23_batch_report import nights
from scripts.attack_husky.r23_batch_review import STRESSES, stress_picks
from scripts.attack_husky.r21_combine import build_portfolio, read_deep_pool
from scripts.attack_husky.r17_exit import load_sell_signals
from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r16_path_review import drawdown
from scripts.attack_husky.r11_retention_review import verify
from scripts.attack_husky.r05_sell import market
from src.datahub.duckdb_frames import file_sha256, read_frame

VERSION = "milestone-1"
DEST = CACHE / VERSION
YEARS = range(2021, 2027)
# SHA-256 of the sorted sha256sum lines for the 14 original R23 selected files.
REFERENCE = "ac441416bda7bed271674a0f6c06be812021cdd8106b0bd1d06d5ac1c28c336c"


def select_orders(pool):
    """Consume the dated R19 shortlist after scoring, before the opening match."""
    return build_portfolio(
        pool, k=5, deep_mode="conf_payoff_only", deep_limit="ind20", sizing="inverse_vol", core_padding=0.015
    )


def checksums(folder: Path) -> str:
    return "".join(
        f"{file_sha256(path)}  {path.relative_to(folder)}\n"
        for path in sorted(folder.rglob("*"))
        if path.is_file() and path.name != "sha256.txt"
    )


def check_reference(folder: Path) -> None:
    digest = hashlib.sha256(checksums(folder).encode()).hexdigest()
    if digest != REFERENCE:
        raise ValueError(f"{VERSION} replay differs from the frozen R23 ledgers: {digest}")


def audit_base(folder, picks, nav, orders, trades, quotes):
    for name, frame in [("picks", picks), ("orders", orders), ("trades", trades)]:
        frame.to_csv(folder / f"{name}.csv", index=False)
    verify(folder, nav, commission_rate=RATE)
    observed = nights(nav, trades, orders, picks, quotes)
    observed.to_csv(folder.parent / "nights.csv")
    parts = drawdown(nav, nav[["entry", "first_night", "other"]])
    pd.DataFrame([parts]).to_csv(folder.parent / "drawdowns.csv", index=False)


def build(directory: Path):
    if RATE != 0.0000854 or METHOD != "ml_sell_t2late":
        raise ValueError("R23 commission or sell policy changed")
    folder = directory / "pay20"
    folder.mkdir()
    book = load_book(YEARS)
    markets = {"full": market(YEARS), "2026": market([2026]), "2026dec": market([2026], True)}
    signals = {cutoff: load_sell_signals(AUDIT_DIR, cutoff) for cutoff in (54, 57)}
    minutes = pd.concat(
        [
            read_frame(CACHE / f"minute{year}.duckdb", columns=KEY + ["early_low", "early_volume"])
            for year in YEARS
        ]
    )
    picks_by_period = {}
    rows = []
    baseline_trades = None
    for scenario, stress in STRESSES.items():
        period = scenario if scenario in markets else "full"
        cutoff = 54 if scenario in ("early", "combined") else 57
        key = period, cutoff
        if key not in picks_by_period:
            years = {"full": YEARS, "2026": [2026], "2026dec": ["2026dec"]}[period]
            picks_by_period[key] = select_orders(read_deep_pool(years, cutoff))
        picks = stress_picks(picks_by_period[key], scenario, baseline_trades, minutes)
        options = {"capital": 1e6, "participation": 0.15, "slip": 15, "buy_impact": 0, **stress}
        stats, nav, orders, trades = replay(
            book, picks, markets[period], signals[cutoff], "fee", extra_dir=directory, **options
        )
        nav.to_csv(folder / f"{scenario}_nav.csv")
        if scenario == "base":
            baseline_trades = trades
            quotes, index = markets[period]
            audit_base(folder, picks, nav, orders, trades, quotes)
            runoff = (quotes, pd.concat([index, markets["2026dec"][1]]))
            extended = replay(book, picks, runoff, signals[cutoff], "fee", extra_dir=directory, **options)[1]
            np.testing.assert_allclose(extended.nav.loc[nav.index], nav.nav, atol=1e-6, rtol=0)
            extended.iloc[len(nav) - 1 :].to_csv(directory / "runoff.csv")
        if period != "full":
            for field in ("annual", "alpha", "sharpe", "score", "calmar"):
                stats.pop(field)
        rows.append({"name": "pay20", "scenario": scenario, "cutoff": cutoff, **options, **stats})
        print(scenario, f"{stats.get('annual', stats['net']):.2%}", f"DD {stats['drawdown']:.2%}")
    check_reference(folder)
    pd.DataFrame(rows).to_csv(directory / "comparison.csv", index=False)
    release = {
        "version": VERSION,
        "source": "7a5d0df1a579b223bd8a203896af76cb42bee986",
        "policy": "r23/selected",
        "entry": "pay20",
        "sizing": "inverse_vol",
        "sell": METHOD,
        "batch": "fee",
        "commission": RATE,
        "reference_sha256": REFERENCE,
    }
    (directory / "release.json").write_text(json.dumps(release, indent=2) + "\n")
    (directory / "sha256.txt").write_text(checksums(directory))


def main():
    # Stage the whole archive on one filesystem. An existing release is read-only.
    with TemporaryDirectory(dir=CACHE, prefix=f".{VERSION}-") as tmp:
        staging = Path(tmp) / VERSION
        staging.mkdir()
        build(staging)
        try:
            staging.rename(DEST)
        except OSError:
            if not DEST.is_dir():
                raise
            expected = (staging / "sha256.txt").read_text()
            if checksums(DEST) != expected or (DEST / "sha256.txt").read_text() != expected:
                raise ValueError(f"Existing release differs from replay: {DEST}") from None
    print(f"Verified {DEST}")


if __name__ == "__main__":
    main()
