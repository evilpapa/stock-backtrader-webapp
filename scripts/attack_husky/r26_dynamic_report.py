"""Pair replacement decisions with untouched fifth tickets and archive the R26 audit."""

from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky.r23_batch import OUT
from scripts.attack_husky.r26_intraday import DEST
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256


def fifth(name):
    folder = DEST / name
    picks = pd.read_csv(folder / "picks.csv").query("position == 5")
    if name != "no_deep":
        picks = picks[picks.slot < 0]
    buys = pd.read_csv(folder / "orders.csv").query('side == "buy"')
    trades = pd.read_csv(folder / "trades.csv").rename(columns={"entry": "date"})
    rows = picks[KEY + ["limit"]].merge(buys[KEY + ["wanted", "shares"]], on=KEY, validate="1:1")
    rows = rows.merge(trades[KEY + ["net_return", "pnl"]], on=KEY, how="left", validate="1:1")
    if len(rows) != len(picks) or not rows.net_return.notna().equals(rows.shares.gt(0)):
        raise ValueError(f"Unmatched order or open fifth ticket for {name}")
    rows[["net_return", "pnl"]] = rows[["net_return", "pnl"]].fillna(0)
    # Retain idle cash from partial fills, using order notional at the limit price.
    notional = rows.wanted * rows.limit
    rows["per_order"] = rows.pnl / notional.where(notional > 0, 1.0)
    return rows.set_index("date", verify_integrity=True).sort_index()


def replacements():
    control = fifth("no_deep").add_prefix("control_")
    frames = []
    for name in ("selected", "penalty", "repair"):
        pair = fifth(name).join(control, validate="1:1")
        if pair.control_ts_code.isna().any() or pair.ts_code.eq(pair.control_ts_code).any():
            raise ValueError("Missing or identical benchmark stock")
        pair["delta"] = pair.per_order - pair.control_per_order
        pair["name"] = name
        frames.append(pair.reset_index())
    return pd.concat(frames, ignore_index=True)


def plot(stats, pairs, filename):
    plt.rcParams.update(
        {
            "font.family": ["Sarasa Gothic SC", "DejaVu Sans"],
            "font.size": 11,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.spines.left": False,
            "axes.edgecolor": "#c5d1db",
            "text.color": "#15374d",
        }
    )
    fig, (nav, risk, deep) = plt.subplots(3, 1, figsize=(11, 9), height_ratios=[2.6, 1.25, 1.4])
    fig.subplots_adjust(top=0.88, bottom=0.105, left=0.10, right=0.96, hspace=0.48)
    fig.text(0.10, 0.94, "竞价修复与动态卖出   /   2021 年 1 月至 2026 年 11 月", fontsize=18, weight="bold")
    colors = {
        "base": ("R23 基准", "#8495a5"),
        "selected": ("提前卖出", "#1467a6"),
        "repair": ("严格修复", "#d45523"),
        "defensive": ("分层限价", "#00876c"),
    }
    for name, (label, color) in colors.items():
        curve = pd.read_csv(DEST / name / "base_nav.csv", index_col=0, parse_dates=True)
        nav.plot(
            curve.index,
            curve.nav / 1e6,
            color=color,
            lw=1.25,
            label=f"{label}   {stats.at[name, 'annual']:.2%}",
        )
        risk.plot(curve.index, curve.drawdown, color=color, lw=1, alpha=0.85)
    nav.set_ylabel("净值（倍）")
    nav.legend(loc="upper left", frameon=False, ncol=2, fontsize=10, title="扣费年化", alignment="left")
    risk.set_ylabel("收盘回撤")
    risk.axhline(-0.1981, ls="--", color="#495966", lw=1)
    risk.yaxis.set_major_formatter(PercentFormatter(1, 0))
    for axis in (nav, risk, deep):
        axis.grid(axis="y", lw=0.6, color="#dce5ec")
        axis.set_axisbelow(True)
        axis.margins(x=0)
    repair = pairs[pairs.name == "repair"]
    by_year = repair.groupby(repair.date.str[:4]).delta.agg(["mean", "size"])
    deep.set_title("严格修复替代主池第五名   /   每次委托的平均净收益差", loc="left", fontsize=12, pad=10)
    deep.bar(
        [f"{y} 年（{n} 笔）" for y, n in by_year["size"].items()],
        by_year["mean"],
        width=0.52,
        color=np.where(by_year["mean"] > 0, "#d45523", "#8495a5"),
    )
    deep.axhline(0, lw=0.7, color="#495966")
    deep.margins(x=0.05)
    deep.yaxis.set_major_formatter(PercentFormatter(1, 1))
    fig.text(
        0.10,
        0.024,
        "全部历史已用于研究。虚线为回撤目标 −19.81%。下图按各自限价委托金额归一，未成交记零，部分成交保留闲置资金。",
        fontsize=10,
    )
    fig.savefig(filename, dpi=135)
    plt.close(fig)


def manifest():
    prior = OUT / "sha256.txt"
    files = {Path(row.split("  ", 1)[1]) for row in prior.read_text().splitlines()}
    files.update(
        [prior, Path("scripts/attack_husky/r26_intraday.py"), Path("tests/attack_husky_dynamic_test.py")]
    )
    files.update(Path("scripts/attack_husky").glob("r26_dynamic*.py"))
    files.update(Path("docs/strategies/attack_husky").glob("ROUND26*.md"))
    files.update(p for p in DEST.rglob("*") if p.is_file() and p.name != "sha256.txt")
    with atomic_file_batch(DEST) as batch:
        batch.path("sha256.txt").write_text("".join(f"{file_sha256(p)}  {p}\n" for p in sorted(files)))


if __name__ == "__main__":
    stats = pd.read_csv(DEST / "comparison.csv").query('scenario == "base"').set_index("name")
    pairs = replacements()
    with atomic_file_batch(DEST) as batch:
        pairs.to_csv(batch.path("pairs.csv"), index=False)
        plot(stats, pairs, batch.path("comparison.png"))
    manifest()
