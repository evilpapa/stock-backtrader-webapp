"""Paired attribution, venue degradation, and frozen R34/R35 ledgers."""

import json
from itertools import pairwise
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from scripts.attack_husky.r17_exit import block_bootstrap_diff
from scripts.attack_husky.r23_batch_review import daily
from scripts.attack_husky.r34_clock import OUT
from scripts.attack_husky.r34_route import signals
from scripts.attack_husky.r35_review import STAGES, YEARS
from scripts.attack_husky_panel import CACHE, KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256, read_frame


def nav(stage, mode):
    return pd.read_csv(OUT / stage / mode / "nav.csv", parse_dates=True, index_col="date")


def tickets(stage, mode):
    folder = OUT / stage / mode
    p = pd.read_csv(folder / "picks.csv", parse_dates=["date"])
    orders = pd.read_csv(folder / "orders.csv", parse_dates=["date"])
    trades = pd.read_csv(folder / "trades.csv", parse_dates=["entry"]).rename(columns={"entry": "date"})
    buy = orders.loc[orders.side.eq("buy"), KEY + ["shares", "wanted"]]
    result = p.merge(buy, on=KEY, how="left", validate="1:1").merge(
        trades[KEY + ["pnl"]], on=KEY, how="left", validate="1:1"
    )
    if result.shares.isna().any():
        raise ValueError("Missing order")
    result.loc[result.shares.eq(0), "pnl"] = 0
    return result.set_index(["date", "position"]).sort_index()


def pairs(winner, anchor):
    original = tickets("full", anchor)
    fixed = tickets("fixed", winner)
    pd.testing.assert_index_equal(original.index, fixed.index)
    current = tickets("full", winner)
    pd.testing.assert_series_equal(current.ts_code, fixed.ts_code)
    same = original.ts_code.eq(fixed.ts_code)
    np.testing.assert_array_equal(
        original.loc[same, ["wanted", "shares"]], fixed.loc[same, ["wanted", "shares"]]
    )
    if not fixed.slot.eq(-35).equals(~same):
        raise ValueError("Unexpected seat change")
    cols = ["ts_code", "limit", "wanted", "shares", "pnl", "budget_fraction"]
    df = original.loc[~same, cols].add_prefix("old_").join(fixed.loc[~same, cols].add_prefix("new_"))
    np.testing.assert_allclose(df.old_budget_fraction, df.new_budget_fraction, rtol=0, atol=1e-12)
    df = df.join(fixed[["available", "expected", "budget_cap"]])
    df["delta"] = df.new_pnl - df.old_pnl
    df["delta_bp"] = df.delta / df.budget_cap * 10000
    return df.reset_index()


def check_signals(table, winner):
    checks = []
    for clock in ("57", "54", "mix"):
        prior, _ = signals(YEARS, clock)
        expanded = prior.copy()
        for year in YEARS[1:]:
            extra = read_frame(OUT / f"plus{year}_{clock}.duckdb").set_index(KEY, verify_integrity=True)
            for key, value in extra.forecast.items():
                expanded.setdefault(key, value)
        for row in table.itertuples():
            if STAGES[row.stage] != clock:
                continue
            scores = expanded if row.mode == winner else prior
            calendar = nav(row.stage, row.mode).index
            picks = pd.read_csv(OUT / row.stage / row.mode / "picks.csv", parse_dates=["date"])
            picks = picks[picks.date.dt.year.ge(2022)]
            next_day = picks.date.map(dict(pairwise(calendar)))
            keys = list(zip(next_day, picks.ts_code, strict=True))
            if not all(np.isfinite(scores.get(key, np.nan)) for key in keys):
                raise ValueError(f"Missing T+1 sell score for {row.stage}/{row.mode}")
            checks.append({"stage": row.stage, "mode": row.mode, "checked": len(keys)})
    return pd.DataFrame(checks)


def compare():
    seat = json.loads((OUT / "seat.json").read_text())
    winner = seat["chosen"]
    table = pd.concat([pd.read_csv(OUT / (key + ".csv")) for key in ("control", "expand")], ignore_index=True)
    if table.missing_path_days.sum() or table.duplicated(["stage", "mode"]).any():
        raise ValueError("Validation coverage")
    pairing = []
    for stage in STAGES:
        ref = daily(nav(stage, "base"))
        for mode in ("deep_wide", winner):
            r = daily(nav(stage, mode))
            pd.testing.assert_index_equal(ref.index, r.index)
            pairing.append({"stage": stage, "mode": mode, **block_bootstrap_diff(r, ref)})
    coverage = pd.concat([pd.read_csv(OUT / f"coverage{year}.csv") for year in YEARS], ignore_index=True)
    data = pairs(winner, seat["anchor"])
    checks = check_signals(table, winner)
    timing = []
    for mode in ("base", "deep_wide", winner):
        full = tickets("full", mode)
        for stage in ["mixed", "early"]:
            other = tickets(stage, mode)
            joint = full.reset_index().merge(other.reset_index(), on=KEY, validate="1:1")
            timing.append(
                {
                    "mode": mode,
                    "stage": stage,
                    "overlap": len(joint),
                    "lost": len(full) - len(joint),
                    "lost_sz": full.ts_code.str.endswith(".SZ").sum()
                    - joint.ts_code.str.endswith(".SZ").sum(),
                    "changed_bid": joint.limit_x.ne(joint.limit_y).sum(),
                }
            )
    with atomic_file_batch(OUT) as batch:
        for name, f in [
            ("comparison", table),
            ("sell_coverage", checks),
            ("pairs", data),
            ("paired", pd.DataFrame(pairing)),
            ("coverage", coverage),
            ("timing", pd.DataFrame(timing)),
        ]:
            f.to_csv(batch.path(name + ".csv"), index=False)
        plot(table, winner, batch.path("comparison.png"))


def plot(table, winner, path):
    plt.rcParams.update({"font.family": "Sarasa Gothic SC", "axes.unicode_minus": False, "font.size": 11})
    fig, (a, b) = plt.subplots(1, 2, figsize=(12, 5), width_ratios=[1.04, 1])
    fig.subplots_adjust(left=0.06, right=0.99, bottom=0.17, top=0.73, wspace=0.18)
    fig.text(0.055, 0.91, "竞价最后三秒对收益的影响", fontsize=19, weight="bold", color="#132D48")
    fig.text(
        0.055,
        0.836,
        "2021 年初至 2026 年 11 月   /   100 万元连续复投   /   五票半仓   /   历史回放",
        color="#536A84",
    )
    x = np.arange(4)
    for i, (mode, title, color) in enumerate(
        [
            ("base", "原版", "#53677D"),
            ("deep_wide", "R32 放宽报价", "#147969"),
            (winner, "R35 第五席", "#C04C2F"),
        ]
    ):
        y = nav("full", mode).nav / 1e6
        a.plot(y, label=title, color=color, lw=1.55)
        returns = (
            table[table["mode"].eq(mode)]
            .set_index("stage")
            .loc[["full", "mixed", "early", "pressure"], "annual"]
            * 100
        )
        bars = b.bar(x + (i - 1) * 0.27, returns, width=0.245, color=color)
        b.bar_label(bars, fmt="%.1f", fontsize=9, padding=2)
    a.set_title("双市 57 秒净值（倍）", loc="left", fontsize=12)
    a.legend(loc="upper left", frameon=False)
    b.set_title("各情景年化收益（%）", loc="left", fontsize=12)
    b.set_xticks(x, ["双市 57 秒", "沪 57 深 54", "双市 54 秒", "混合加压"])
    b.set_ylim(0, 110)
    b.axhline(100, color="#8997A3", linestyle="--", lw=0.9)
    for ax in (a, b):
        ax.set_axisbelow(True)
        ax.grid(axis="y", alpha=0.25)
        ax.spines[:].set_visible(False)
        ax.tick_params(length=0)
    fig.text(
        0.055,
        0.04,
        "混合加压采用沪 57 深 54、竞价参与率 5%、买入冲击 10 bp、卖出滑点 30 bp。历史数据已反复用于筛选。",
        fontsize=10,
        color="#536A84",
    )
    fig.savefig(path, dpi=135)
    plt.close(fig)


def manifest():
    prior = CACHE / "r32/sha256.txt"
    files = {Path(line.split("  ", 1)[1]) for line in prior.read_text().splitlines()}
    files.update([prior, Path("tests/attack_husky_r34_test.py")])
    files.update(Path("docs/strategies/attack_husky").glob("ROUND34*.md"))
    files.update(Path("scripts/attack_husky").glob("r3[45]_*.py"))
    files.update(OUT.rglob("*"))
    for pattern in (
        "volume/panel*.duckdb",
        "volume/models/*/q1.txt",
        "volume/frozen.json",
        "path/paths*.duckdb",
        "*/models/*/*.txt",
    ):
        files.update(CACHE.glob(pattern))
    with atomic_file_batch(OUT) as batch:
        batch.path("sha256.txt").write_text(
            "".join(
                f"{file_sha256(p)}  {p}\n" for p in sorted(files) if p.is_file() and p != OUT / "sha256.txt"
            )
        )


if __name__ == "__main__":
    compare()
    manifest()
