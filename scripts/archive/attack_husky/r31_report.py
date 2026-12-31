"""R29–31 descriptive checks, failed fills, and reproducible comparison figure."""

import json
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky.r02_volume import load_period
from scripts.attack_husky.r02_volume_data import ROOT
from scripts.attack_husky.r29_repair import DEST, board
from scripts.attack_husky_milestone_1 import YEARS
from scripts.attack_husky_panel import CACHE, KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256, read_frame


def fill_risk():
    """Price feasibility only. Do not feed realized jumps into ordering decisions."""
    records = []
    for year in YEARS:
        panel, _, _ = load_period(year)
        f = panel[
            panel.pool & panel.valid & panel.price.ge(2) & panel.gap.lt(-0.03000001) & panel.auction.gt(0)
        ].copy()
        f["at_floor"] = f.indicative.le(f.floor + 0.0001)
        f["confirmed"] = f.slope.gt(0) & f.imbalance.gt(0)
        f["jump"] = f.auction / f.indicative - 1
        f["price_pass"] = f.auction.lt(np.minimum(f.wide_limit, np.floor(f.indicative * 102 + 1e-7) / 100))
        f["entity"] = f.close / f.auction - 1
        f["surge"] = f.entity.ge(0.08)
        f["missed_surge"] = f.surge & ~f.price_pass
        f["drop"] = f.entity.lt(-0.05)
        records.append(
            f[
                ["at_floor", "confirmed", "jump", "price_pass", "entity", "surge", "missed_surge", "drop"]
            ].assign(year=year)
        )
    data = pd.concat(records, ignore_index=True)
    return (
        pd.concat([data, data.assign(year="all")])
        .groupby(["year", "at_floor", "confirmed"], sort=False)
        .agg(
            events=("jump", "size"),
            jump_median=("jump", "median"),
            price_pass=("price_pass", "mean"),
            body_mean=("entity", "mean"),
            drop_rate=("drop", "mean"),
            surge=("surge", "sum"),
            missed=("missed_surge", "sum"),
        )
        .reset_index()
    )


def venue_clock():
    raw = read_frame(DEST / "clock48.duckdb", columns=KEY + ["md_time48", "last48", "bid_size148"])
    ref = read_frame(
        CACHE / "auction2026.duckdb",
        columns=KEY + ["md_time54", "last54", "bid_size154", "md_time57"],
    )
    paired = raw.merge(ref, on=KEY, validate="one_to_one").dropna()
    paired["board"] = board(paired.ts_code)
    paired["same"] = (
        paired.md_time48.eq(paired.md_time54)
        & paired.last48.eq(paired.last54)
        & paired.bid_size148.eq(paired.bid_size154)
    )
    return (
        paired.loc[paired.board.ne("unknown")]
        .groupby("board")
        .agg(
            rows=("same", "size"),
            repeated=("same", "sum"),
            share=("same", "mean"),
            at48=("md_time48", "median"),
            at54=("md_time54", "median"),
            at57=("md_time57", "median"),
        )
    )


def delays():
    rows = []
    for cutoff in (57, 54, 48):
        col = f"md_time{cutoff}"
        archive = DEST / "clock48.duckdb" if cutoff == 48 else CACHE / "auction2026.duckdb"
        stamps = read_frame(archive, columns=KEY + [col]).set_index(KEY)[col]
        stamps = (
            stamps.loc["2026-01-01":"2026-11-30"]
            if stamps.index.is_monotonic_increasing
            else stamps[stamps.index.get_level_values("date").year == 2026]
        )
        age = ((92400000 + cutoff * 1000 - stamps) / 1000).rename("age").reset_index()
        age["board"] = board(age.ts_code)
        for variant in ("base", json.loads((DEST / "choice.json").read_text())["variant"]):
            folder = DEST / f"recent_{cutoff}" / variant
            orders = pd.read_csv(folder / "orders.csv", parse_dates=["date"])
            buys = orders[orders.side.eq("buy")].merge(age, on=KEY, how="left", validate="one_to_one")
            if not buys.age.between(0, 15).all():
                raise ValueError("Invalid quote age")
            summary = (
                buys.assign(stale=buys.age.gt(3), filled=buys.shares.gt(0))
                .groupby("board")
                .agg(
                    n=("age", "size"),
                    fill=("filled", "mean"),
                    older_3s=("stale", "mean"),
                    p90_age=("age", lambda x: x.quantile(0.90)),
                )
            )
            rows.append(summary.reset_index().assign(variant=variant, cutoff=cutoff))
    return pd.concat(rows, ignore_index=True)


def plot(frame, filename):
    plt.rcParams.update(
        {
            "font.family": "Sarasa Gothic SC",
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.spines.left": False,
            "axes.spines.bottom": False,
            "text.color": "#172f47",
            "axes.labelcolor": "#172f47",
            "axes.titleweight": "bold",
            "axes.titlesize": 13,
        }
    )
    fig, axes = plt.subplots(1, 2, figsize=(12.4, 4.9))
    fig.subplots_adjust(left=0.064, right=0.99, top=0.75, bottom=0.22, wspace=0.17)
    fig.suptitle("竞价冻结时点如何影响收益", x=0.04, y=0.97, ha="left", fontsize=18, weight="bold")
    labels = ["milestone-1", "触板与回落重排"]
    for ax, metric, title, keys, tags in [
        (
            axes[0],
            "annual",
            "2021 年至 2026 年 11 月   ·   年化收益",
            ["full_57", "full_54", "combined_54"],
            ["57 秒", "54 秒", "54 秒 + 成本压力"],
        ),
        (
            axes[1],
            "net",
            "2026 年 1–11 月   ·   区间收益",
            ["recent_57", "recent_54", "recent_48"],
            ["57 秒", "54 秒", "48 秒"],
        ),
    ]:
        ax.set_title(title, loc="left", pad=10)
        for i, (name, color) in enumerate(zip(frame.variant.unique(), ["#275b85", "#c65a2f"], strict=True)):
            values = frame[frame.variant.eq(name)].set_index("scenario").loc[keys, metric]
            bars = ax.bar(np.arange(3) + (i - 0.5) * 0.36, values, 0.33, color=color, label=labels[i])
            ax.bar_label(bars, labels=[f"{v:.1%}" for v in values], padding=4, fontsize=10)
        ax.set_xticks(range(3), tags)
        ax.yaxis.set_major_formatter(PercentFormatter(1, 0))
        ax.set_axisbelow(True)
        ax.grid(axis="y", color="#d9e1e7")
        ax.tick_params(length=0, pad=7)
        ax.set_ylim(0, 1 if metric == "annual" else 0.7)
    fig.legend(
        *axes[0].get_legend_handles_labels(),
        loc="upper right",
        bbox_to_anchor=(0.98, 0.977),
        ncol=2,
        frameon=False,
    )
    fig.text(
        0.04,
        0.05,
        "100 万元独立起算。组合压力采用竞价量 5%、买入冲击 10bp、卖出滑点 30bp。冻结使用行情事件时间，未测实收到达。",
        fontsize=10,
    )
    fig.savefig(filename, dpi=135)
    plt.close(fig)


def manifest():
    files = set(DEST.rglob("*"))
    files.update(Path("scripts/attack_husky").glob("r*.py"))
    files.update(Path("scripts").glob("*attack_husky*.py"))
    docs = Path("docs/strategies/attack_husky")
    files.update(docs.glob("ROUND29*.md"))
    files.update(
        [
            docs / "readme-3.md",
            Path("tests/attack_husky_r29_test.py"),
            CACHE / "milestone-1/pay20/base_nav.csv",
            ROOT / "frozen.json",
        ]
    )
    files.update((docs / "exports/qmt_husky/2026-12-17_28").glob("*.csv"))
    for glob in (
        "auction*.duckdb",
        "daily*.duckdb",
        "volume/panel*.duckdb",
        "volume/exits*.duckdb",
        "deep/pool*.duckdb",
        "path/paths*.duckdb",
        "r22/sell_signals*.csv",
        "r22/sell10_2026.txt",
        "*/models/2026/*.txt",
        "*/bars*.duckdb",
        "r22/carry*.duckdb",
        "r22/extended*.duckdb",
        "r22/overflow*.duckdb",
        "r23/extra*.duckdb",
    ):
        files.update(CACHE.glob(glob))
    with atomic_file_batch(DEST) as batch:
        batch.path("sha256.txt").write_text(
            "".join(
                f"{file_sha256(p)}  {p}\n" for p in sorted(files) if p.is_file() and p.name != "sha256.txt"
            )
        )


if __name__ == "__main__":
    with atomic_file_batch(DEST) as batch:
        fill_risk().to_csv(batch.path("fill_risk.csv"), index=False)
        venue_clock().to_csv(batch.path("venue.csv"))
        delays().to_csv(batch.path("delays.csv"), index=False)
        plot(pd.read_csv(DEST / "comparison.csv"), batch.path("comparison.png"))
    manifest()
