"""Summarize locked scenarios, daily paired returns, capacity and fixed-budget attribution."""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from scripts.attack_husky.r16_path_review import drawdown
from scripts.attack_husky.r17_exit import block_bootstrap_diff
from scripts.archive.attack_husky.r40_develop import nav_at
from scripts.attack_husky.r42_repair import DEST, PRIOR
from scripts.archive.attack_husky.r43_audit import check_ticks, fixed, seat_stats
from scripts.archive.attack_husky.r43_review import ARMS, STAGES
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256


def compare():
    rows = pd.concat([pd.read_csv(DEST / f"review_{stage}.csv") for stage in STAGES], ignore_index=True)
    if rows.missing_path_days.ne(0).any() or len(rows) != len(STAGES) * len(ARMS):
        raise ValueError("Incomplete scenarios")
    paired = []
    for stage in STAGES:
        start = 5e6 if stage == "capital5m" else 1e6
        rates = {}
        for arm in ARMS:
            mask = rows.stage.eq(stage) & rows["mode"].eq(arm)
            f = nav_at(DEST / stage / arm)
            daily = f.nav.pct_change().fillna(f.nav.iloc[0] / start - 1)
            np.testing.assert_allclose(
                (1 + daily).prod() - 1, rows.loc[mask, "net"].item(), rtol=0, atol=1e-8
            )
            rows.loc[mask, "es5"] = daily.nsmallest(int(np.ceil(len(f) * 0.05))).mean()
            trough = f.drawdown.idxmin()
            rows.loc[mask, "trough"] = trough.date().isoformat()
            rows.loc[mask, "peak"] = f.nav.loc[:trough].idxmax().date().isoformat()
            rates[arm] = daily
        for new, old in [
            ("r42", "r37"),
            ("r43", "r37"),
            ("joint", "r37"),
            ("joint", "r42"),
            ("joint", "r43"),
        ]:
            pd.testing.assert_index_equal(rates[new].index, rates[old].index)
            paired.append(
                {"stage": stage, "arm": new, "control": old, **block_bootstrap_diff(rates[new], rates[old])}
            )
    return rows, pd.DataFrame(paired)


def batches(sizing):
    f = sizing.groupby("date")
    result = f.agg(weak=("weak", "first"), support=("support", "sum"), budget=("budget", "first"))
    result[["old_pnl", "new_pnl", "delta", "delta_bp"]] = f[["old_pnl", "new_pnl", "delta", "delta_bp"]].sum(
        min_count=5
    )
    result.loc[result.delta.isna(), ["old_pnl", "new_pnl"]] = np.nan
    return result.reset_index()


def drawdown_legs():
    rows = []
    for arm in ARMS:
        nav = nav_at(DEST / "full" / arm)
        parts = nav[["entry", "first_night", "other"]]
        rows.append({"arm": arm, "period": "max_drawdown", **drawdown(nav, parts)})
        january = parts.loc["2022-01"]
        start = nav.nav.loc["2021-12"].iloc[-1]
        returns = january.sum() / start
        np.testing.assert_allclose(returns.sum(), nav.nav.loc["2022-01"].iloc[-1] / start - 1)
        rows.append({"arm": arm, "period": "2022-01", **returns.to_dict()})
    return pd.DataFrame(rows)


def plot(path):
    plt.rcParams.update({"font.family": "Sarasa Gothic SC", "axes.unicode_minus": False, "font.size": 10})
    fig, (ax, dd) = plt.subplots(2, 1, sharex=True, figsize=(11, 7), height_ratios=[2.1, 1])
    fig.subplots_adjust(left=0.08, right=0.97, top=0.82, bottom=0.1, hspace=0.08)
    fig.text(0.08, 0.92, "竞价承接与第五席复核", fontsize=19, weight="bold", color="#102f4a")
    fig.text(
        0.08,
        0.855,
        "2021 年 1 月至 2026 年 11 月    /    100 万元起步    /    两市 09:24:57    /    扣费后复投",
        fontsize=11,
        color="#4f667d",
    )
    for arm, label, color in zip(
        ARMS,
        ["R37 原组合", "R42 仓位", "R43 第五席", "R42 + R43"],
        ["#6c728a", "#00857a", "#b97712", "#c33c43"],
        strict=True,
    ):
        f = nav_at(DEST / "full" / arm)
        ax.plot(f.index, f.nav / 1e6, label=f"{label}   {f.nav.iloc[-1] / 1e6:.2f} 倍", color=color, lw=1.6)
        dd.plot(f.index, f.drawdown * 100, lw=1, color=color)
    ax.legend(loc="upper left", frameon=False)
    ax.set_ylabel("净值（倍）")
    dd.set_ylabel("回撤（%）")
    dd.axhline(-20, color="#882435", ls="--", lw=0.95)
    for pane in (ax, dd):
        pane.spines[:].set_visible(False)
        pane.grid(alpha=0.2)
        pane.tick_params(length=0, pad=5)
    fig.savefig(path, dpi=140)
    plt.close(fig)


def manifest():
    files = {
        PRIOR / "sha256.txt",
        PRIOR / "breadth_57.csv",
        PRIOR / "breadth_54.csv",
        PRIOR / "breadth_mix.csv",
        Path("tests/attack_husky_r42_test.py"),
    }
    files.update((PRIOR.parent / "r38").glob("training*.duckdb"))
    files.update(PRIOR.parent.glob("auction202?.duckdb"))
    files.update(Path("scripts/attack_husky").glob("r4[23]_*.py"))
    files.update(Path("docs/strategies/attack_husky").glob("ROUND42*.md"))
    files.update(DEST.rglob("*"))
    with atomic_file_batch(DEST) as batch:
        batch.path("sha256.txt").write_text(
            "".join(
                f"{file_sha256(p)}  {p}\n" for p in sorted(files) if p.is_file() and p != DEST / "sha256.txt"
            )
        )


if __name__ == "__main__":
    rows, paired = compare()
    sizing = fixed("r42")
    results = {
        "comparison": rows,
        "paired": paired,
        "sizing": sizing,
        "batches": batches(sizing),
        "drawdown_legs": drawdown_legs(),
        "switching": fixed("r43"),
        "seats": seat_stats(),
        "ticks": check_ticks(),
    }
    with atomic_file_batch(DEST) as batch:
        for name, frame in results.items():
            frame.to_csv(batch.path(name + ".csv"), index=False)
        plot(batch.path("comparison.png"))
    manifest()
