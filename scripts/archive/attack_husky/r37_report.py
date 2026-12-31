"""Audit fixed-budget counterfactuals, capacity diagnostics and cross-clock robustness."""

from itertools import pairwise
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from scripts.attack_husky.r17_exit import block_bootstrap_diff
from scripts.attack_husky.r30_review import verify_base
from scripts.attack_husky.r32_price import DEST as R32
from scripts.attack_husky.r34_route import OUT, signals
from scripts.attack_husky.r35_review import YEARS
from scripts.attack_husky.r36_jump import DEST
from scripts.archive.attack_husky.r37_review import STAGES
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256, read_frame


def folder(stage, mode):
    if mode in ("base", "deep_wide"):
        return (R32 if stage == "capital5m" else OUT) / stage / mode
    return DEST / stage / mode


def table():
    pieces = [pd.read_csv(OUT / "control.csv")]
    for ref in ("base", "price"):
        control = pd.read_csv(R32 / f"review_{ref}.csv").rename(columns={"name": "mode", "scenario": "stage"})
        pieces.append(control.loc[control.stage.eq("capital5m")])
    pieces.extend(pd.read_csv(DEST / f"{name}.csv") for name in ("r36", "r37"))
    result = pd.concat(pieces, ignore_index=True)
    if (
        result.missing_path_days.ne(0).any()
        or len(result) != 24
        or result.duplicated(["stage", "mode"]).any()
    ):
        raise ValueError("Incomplete review")
    paired = []
    for stage in STAGES:
        daily = {}
        initial = 5e6 if stage == "capital5m" else 1e6
        for mode in ("base", "deep_wide", "r36", "r37"):
            nav = pd.read_csv(folder(stage, mode) / "nav.csv", index_col="date", parse_dates=True)
            if stage == "full" and mode == "base":
                verify_base(nav)
            daily[mode] = nav.nav.pct_change().fillna(nav.nav.iloc[0] / initial - 1)
            stats = result[result.stage.eq(stage) & result["mode"].eq(mode)].iloc[0]
            np.testing.assert_allclose((1 + daily[mode]).prod() - 1, stats.net, rtol=0, atol=1e-8)
        for a, b in [("r36", "base"), ("r37", "r36"), ("r37", "base"), ("r37", "deep_wide")]:
            pd.testing.assert_index_equal(daily[a].index, daily[b].index)
            paired.append(
                {"stage": stage, "arm": a, "control": b, **block_bootstrap_diff(daily[a], daily[b])}
            )
    return result, pd.DataFrame(paired)


def ledger(stage, mode):
    loc = folder(stage, mode)
    picks = pd.read_csv(loc / "picks.csv")
    orders = pd.read_csv(loc / "orders.csv")
    trades = pd.read_csv(loc / "trades.csv").rename(columns={"entry": "date"})
    buys = orders.loc[orders.side.eq("buy"), KEY + ["wanted", "shares"]]
    full = picks.merge(buys, on=KEY, how="left", validate="1:1").merge(
        trades[KEY + ["pnl"]], on=KEY, how="left", validate="1:1"
    )
    if full.shares.isna().any():
        raise ValueError("Missing order")
    full.loc[full.shares.eq(0), "pnl"] = 0.0
    return full.set_index(["date", "position"]).sort_index()


def attribution(arm):
    ref = "base" if arm == "r36" else "r36"
    original = ledger("full", ref)
    fixed = ledger("fixed", arm)
    pd.testing.assert_index_equal(original.index, fixed.index)
    pd.testing.assert_series_equal(fixed.ts_code, ledger("full", arm).ts_code)
    np.testing.assert_allclose(original.budget_fraction, fixed.budget_fraction, atol=1e-12, rtol=0)
    diff = original.ts_code.ne(fixed.ts_code) | original.limit.ne(fixed.limit)
    if arm == "r36":
        pd.testing.assert_series_equal(original.ts_code, fixed.ts_code)
        if not fixed.loc[diff, "slot"].lt(0).all():
            raise ValueError("Changed core bid")
    elif not fixed.slot.eq(-35).equals(diff):
        raise ValueError("Unexpected fifth-seat change")
    cols = ["wanted", "shares"]
    np.testing.assert_array_equal(fixed.loc[~diff, cols], original.loc[~diff, cols])
    cols += ["ts_code", "limit", "pnl", "auction"]
    out = original.loc[diff, cols].add_prefix("old_").join(fixed.loc[diff, cols].add_prefix("new_"))
    out = out.join(fixed[["budget_cap", "prob_jump", "gap", "matched"]])
    out["delta"] = out.new_pnl - out.old_pnl
    out["delta_bp"] = out.delta / out.budget_cap * 10000
    return out.reset_index()


def capacity():
    training = pd.concat(
        [read_frame(DEST / f"labels{y}.duckdb") for y in range(2021, 2026)], ignore_index=True
    )
    return (
        training.assign(filled=training.qty.gt(0), carry=training.qty.gt(training.sold))
        .groupby("budget")
        .agg(
            tickets=("date", "size"),
            filled=("filled", "sum"),
            carry=("carry", "sum"),
            utilization=("utilization", "mean"),
            mean_reward=("reward", "mean"),
            mean_sell_cost=("sell_costs", "mean"),
        )
        .reset_index()
    )


def coverage():
    rows = []
    for clock in ("57", "54", "mix"):
        original, _ = signals(YEARS, clock)
        extended = original.copy()
        for y in YEARS[1:]:
            extra = read_frame(OUT / f"plus{y}_{clock}.duckdb").set_index(KEY, verify_integrity=True)
            for key, value in extra.forecast.items():
                extended.setdefault(key, value)
        for stage, stamp in STAGES.items():
            if stamp != clock:
                continue
            for arm in ("r36", "r37"):
                root = folder(stage, arm)
                dates = pd.read_csv(root / "nav.csv", usecols=["date"], parse_dates=["date"]).date
                picks = pd.read_csv(root / "picks.csv", parse_dates=["date"])
                picks = picks[picks.date.dt.year.gt(2021)]
                fc = original if arm == "r36" else extended
                keys = zip(picks.date.map(dict(pairwise(dates))), picks.ts_code, strict=True)
                if not all(np.isfinite(fc.get(k, np.nan)) for k in keys):
                    raise ValueError("Missing sell forecast")
                rows.append({"arm": arm, "stage": stage, "checked": len(picks)})
    return pd.DataFrame(rows)


def plot(data, path):
    plt.rcParams.update({"font.family": "Sarasa Gothic SC", "font.size": 10, "axes.unicode_minus": False})
    fig, (left, right) = plt.subplots(1, 2, figsize=(12, 5.3), width_ratios=[1, 1.12])
    fig.subplots_adjust(left=0.061, right=0.98, bottom=0.18, top=0.74, wspace=0.19)
    fig.text(0.056, 0.90, "深低开报价与第五席换票", weight="bold", fontsize=20, color="#132D48")
    fig.text(
        0.056,
        0.82,
        "2021 年初至 2026 年 11 月   /   1,431 个交易日   /   历史复投回放",
        fontsize=12,
        color="#536A84",
    )
    for i, (name, label, color) in enumerate(
        [
            ("base", "原版", "#738091"),
            ("deep_wide", "R32 全放宽", "#AD7834"),
            ("r36", "R36 跳价", "#146F79"),
            ("r37", "R37 换票", "#BF4630"),
        ]
    ):
        nav = pd.read_csv(folder("full", name) / "nav.csv", parse_dates=["date"])
        left.plot(nav.date, nav.nav / 1e6, lw=1.4, color=color, label=label)
        rates = (
            data[data["mode"].eq(name)]
            .set_index("stage")
            .loc[["full", "early", "mixed", "pressure", "capital5m"], "annual"]
        )
        right.bar(np.arange(5) + 0.19 * (i - 1.5), rates * 100, width=0.18, color=color)
    left.legend(loc="upper left", frameon=False)
    left.set_title("同步 57 秒净值（倍）", loc="left")
    right.set_title("不同执行条件下的年化收益（%）", loc="left")
    right.set_xticks(np.arange(5), ["57 秒", "54 秒", "沪 57 深 54", "混合加压", "500 万"])
    right.axhline(100, ls="--", color="#80909D", lw=0.8)
    right.set_ylim(0, 110)
    for ax in (left, right):
        ax.set_axisbelow(True)
        ax.spines[:].set_visible(False)
        ax.tick_params(length=0)
        ax.grid(axis="y", alpha=0.25)
    fig.text(
        0.056,
        0.055,
        "除 500 万元组外均以 100 万元起步。混合加压同时限制竞价参与率至 5%，买入冲击 10 bp，卖出滑点 30 bp。",
        color="#536A84",
    )
    fig.savefig(path, dpi=130)
    plt.close(fig)


def report():
    data, pairs = table()
    checked = coverage()
    with atomic_file_batch(DEST) as batch:
        for name, frame in [
            ("comparison", data),
            ("paired", pairs),
            ("capacity", capacity()),
            ("sell_coverage", checked),
            ("repricing", attribution("r36")),
            ("swaps", attribution("r37")),
        ]:
            frame.to_csv(batch.path(name + ".csv"), index=False)
        plot(data, batch.path("comparison.png"))


def manifest():
    files = {OUT / "sha256.txt", Path("tests/attack_husky_r36_test.py")}
    files.update(Path("docs/strategies/attack_husky").glob("ROUND36*.md"))
    files.update(Path("scripts/attack_husky").glob("r3[67]_*.py"))
    files.update(DEST.rglob("*"))
    with atomic_file_batch(DEST) as batch:
        batch.path("sha256.txt").write_text(
            "".join(
                f"{file_sha256(p)}  {p}\n" for p in sorted(files) if p.is_file() and p != DEST / "sha256.txt"
            )
        )


if __name__ == "__main__":
    report()
    manifest()
