"""Summarize frozen cross-clock replays, matched budgets and calibration uncertainty."""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from scripts.attack_husky.r17_exit import block_bootstrap_diff
from scripts.archive.attack_husky.r37_review import STAGES
from scripts.attack_husky.r38_clock import CLOCKS, DEST, PRIOR
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256


def summary():
    rows = pd.concat([pd.read_csv(DEST / f"review_{c}.csv") for c in CLOCKS], ignore_index=True)
    if rows.duplicated(["stage", "mode"]).any() or len(rows) != 18 or rows.missing_path_days.ne(0).any():
        raise ValueError("Incomplete review")
    paired = []
    for stage in STAGES:
        start = 5e6 if stage == "capital5m" else 1e6
        rates = {}
        for arm in ("r37", "r38", "r39"):
            nav = pd.read_csv(DEST / stage / arm / "nav.csv", index_col="date", parse_dates=True).nav
            rates[arm] = nav.pct_change().fillna(nav.iloc[0] / start - 1)
            row = rows[rows.stage.eq(stage) & rows["mode"].eq(arm)].iloc[0]
            np.testing.assert_allclose((rates[arm] + 1).prod() - 1, row.net, rtol=0, atol=1e-8)
        for arm, base in [("r38", "r37"), ("r39", "r38"), ("r39", "r37")]:
            pd.testing.assert_index_equal(rates[arm].index, rates[base].index)
            paired.append(
                {"stage": stage, "arm": arm, "base": base, **block_bootstrap_diff(rates[arm], rates[base])}
            )
    return rows, pd.DataFrame(paired)


def ledger(stage, mode):
    loc = DEST / stage / mode
    picks = pd.read_csv(loc / "picks.csv")
    orders = pd.read_csv(loc / "orders.csv")
    trades = pd.read_csv(loc / "trades.csv").rename(columns={"entry": "date"})
    buys = orders.loc[orders.side.eq("buy"), KEY + ["wanted", "shares"]]
    records = picks.merge(buys, on=KEY, how="left", validate="1:1").merge(
        trades[KEY + ["pnl"]], on=KEY, how="left", validate="1:1"
    )
    if records.shares.isna().any():
        raise ValueError("Missing ticket")
    records.loc[records.shares.eq(0), "pnl"] = 0.0
    return records.set_index(["date", "position"], verify_integrity=True).sort_index()


def changes(arm):
    base = "r37" if arm == "r38" else "r38"
    old = ledger("full", base)
    fixed = ledger("fixed", arm)
    pd.testing.assert_index_equal(old.index, fixed.index)
    pd.testing.assert_series_equal(fixed.ts_code, ledger("full", arm).ts_code)
    np.testing.assert_allclose(old.budget_fraction, fixed.budget_fraction, atol=1e-12, rtol=0)
    same = old.ts_code.eq(fixed.ts_code) & old.limit.eq(fixed.limit)
    if arm == "r39":
        pd.testing.assert_series_equal(old.ts_code, fixed.ts_code)
        if not fixed.loc[~same, "gap"].lt(-0.03000001).all():
            raise ValueError("Unexpected price adjustment")
    elif not fixed.loc[~same].index.get_level_values("position").isin([5]).all():
        raise ValueError("Changed a core ticket")
    cols = ["wanted", "shares"]
    np.testing.assert_array_equal(old.loc[same, cols], fixed.loc[same, cols])
    cols += ["slot", "ts_code", "limit", "pnl", "auction"]
    data = old.loc[~same, cols].add_prefix("old_").join(fixed.loc[~same, cols].add_prefix("new_"))
    data = data.join(fixed[["budget_cap", "prob_jump", "gap", "matched"]])
    if arm == "r39":
        data = data.join(fixed[["prob_cal", "upper_cal"]])
    data["delta"] = data.new_pnl - data.old_pnl
    data["delta_bp"] = data.delta / data.budget_cap * 10000
    return data.reset_index()


def plot(rows, path):
    plt.rcParams.update({"font.family": "Sarasa Gothic SC", "font.size": 10, "axes.unicode_minus": False})
    fig, (a, b) = plt.subplots(1, 2, figsize=(12, 5.3), width_ratios=[1, 1.14])
    fig.subplots_adjust(left=0.06, right=0.99, bottom=0.18, top=0.74, wspace=0.17)
    fig.text(0.056, 0.9, "竞价时点、跳价校准与组合收益", weight="bold", fontsize=19, color="#102D47")
    fig.text(
        0.056,
        0.82,
        "2021 年初至 2026 年 11 月   /   1,431 个交易日   /   扣费后历史复投",
        fontsize=11,
        color="#526B83",
    )
    for i, (mode, label, color) in enumerate(
        [
            ("r37", "R37 单时点", "#626D86"),
            ("r38", "R38 联合训练", "#137D73"),
            ("r39", "R39 报价校准", "#C6512C"),
        ]
    ):
        nav = pd.read_csv(DEST / "full" / mode / "nav.csv", parse_dates=["date"])
        a.plot(nav.date, nav.nav / 1e6, lw=1.55, color=color, label=label)
        y = (
            rows[rows["mode"].eq(mode)]
            .set_index("stage")
            .loc[["full", "early", "mixed", "pressure", "capital5m"], "annual"]
            * 100
        )
        bars = b.bar(np.arange(5) + (i - 1) * 0.28, y, width=0.264, color=color)
        b.bar_label(bars, fmt="%.1f", fontsize=8, padding=2)
    a.legend(loc="upper left", frameon=False)
    a.set_title("同步 57 秒净值（倍）", loc="left")
    b.set_title("执行条件下的年化收益（%）", loc="left")
    b.set_xticks(np.arange(5), ["57 秒", "54 秒", "沪 57 深 54", "混合加压", "500 万"])
    b.axhline(100, ls="--", color="#8798A2", lw=0.8)
    b.set_ylim(0, 115)
    for ax in (a, b):
        ax.set_axisbelow(True)
        ax.spines[:].set_visible(False)
        ax.tick_params(length=0)
        ax.grid(axis="y", alpha=0.25)
    fig.text(
        0.056,
        0.055,
        "常规起始资金 100 万元。混合加压采用沪 57 深 54、竞价参与率 5%、买入冲击 10 bp、卖出滑点 30 bp。",
        color="#526B83",
    )
    fig.savefig(path, dpi=135)
    plt.close(fig)


def manifest():
    files = {PRIOR / "sha256.txt", Path("tests/attack_husky_r38_test.py")}
    files.update(Path("docs/strategies/attack_husky").glob("ROUND38*.md"))
    files.update(Path("scripts/attack_husky").glob("r3[89]_*.py"))
    files.update(DEST.rglob("*"))
    with atomic_file_batch(DEST) as batch:
        batch.path("sha256.txt").write_text(
            "".join(
                f"{file_sha256(p)}  {p}\n" for p in sorted(files) if p.is_file() and p != DEST / "sha256.txt"
            )
        )


if __name__ == "__main__":
    rows, paired = summary()
    with atomic_file_batch(DEST) as files:
        for name, data in [
            ("comparison", rows),
            ("paired", paired),
            ("seats", changes("r38")),
            ("bids", changes("r39")),
        ]:
            data.to_csv(files.path(name + ".csv"), index=False)
        plot(rows, files.path("comparison.png"))
    manifest()
