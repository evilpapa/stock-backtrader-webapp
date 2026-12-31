"""Reconcile route changes and capital cuts with the daily order and trade ledgers."""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from scripts.attack_husky.r17_exit import block_bootstrap_diff
from scripts.archive.attack_husky.r37_review import STAGES
from scripts.archive.attack_husky.r40_develop import ARCHIVE, CLOCKS, DEST, KEY, nav_at
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256


def tickets(stage, arm):
    folder = DEST / stage / arm
    picks = pd.read_csv(folder / "picks.csv", float_precision="round_trip")
    log = pd.read_csv(folder / "orders.csv")
    trades = pd.read_csv(folder / "trades.csv").rename(columns={"entry": "date"})
    buys = log.loc[log.side.eq("buy"), KEY + ["wanted", "shares", "gross", "fees"]]
    f = picks.merge(buys, on=KEY, how="left", validate="1:1").merge(
        trades[KEY + ["pnl"]], on=KEY, how="left", validate="1:1"
    )
    if f.shares.isna().any():
        raise ValueError("Missing buy log")
    f.loc[f.shares.eq(0), "pnl"] = 0.0
    return f.set_index(["date", "position"], verify_integrity=True).sort_index()


def fixed_pairs(arm):
    ref = "r37" if arm == "r40" else "r40"
    old = tickets("full", ref)
    fixed = tickets("fixed", arm)
    pd.testing.assert_index_equal(old.index, fixed.index)
    pd.testing.assert_series_equal(fixed.ts_code, tickets("full", arm).ts_code)
    nav = nav_at(DEST / "full" / ref)
    budget = np.minimum(nav.cash, nav.nav / 2).shift(1, fill_value=5e5)
    dates = pd.to_datetime(fixed.index.get_level_values("date"))
    amount = budget.reindex(dates).to_numpy()
    np.testing.assert_allclose(fixed.budget_cap, amount * fixed.budget_fraction, rtol=0, atol=1e-6)
    price = old.limit.ne(fixed.limit)
    changed = old.ts_code.ne(fixed.ts_code)
    resized = ~np.isclose(fixed.budget_fraction, old.budget_fraction, rtol=0, atol=1e-12)
    if arm == "r40" and (changed | price).any():
        raise ValueError("Unexpected selection change")
    same = ~(price | changed | resized)
    fields = ["wanted", "shares"]
    np.testing.assert_array_equal(old.loc[same, fields], fixed.loc[same, fields])
    fields += ["ts_code", "gross", "fees", "pnl", "limit", "budget_fraction"]
    out = old[fields].add_prefix("old_").join(fixed[fields].add_prefix("new_"))
    out["batch_budget"] = amount
    out["change"] = np.select([changed, price, resized], ["stock", "price", "size"], default="same")
    out["delta"] = out.new_pnl - out.old_pnl
    out["delta_bp"] = out.delta / out.batch_budget * 10000
    return out.reset_index()


def changed_batches(pairs, arm):
    changed = pairs.loc[pairs.change.ne("same")]
    grouped = changed.groupby("date")
    if grouped.batch_budget.nunique().ne(1).any():
        raise ValueError("Inconsistent reference budget")
    result = grouped[["old_pnl", "new_pnl"]].sum()
    result["tickets"] = grouped.size()
    result["complete"] = grouped.delta.count().eq(result.tickets)
    result.loc[~result.complete, ["old_pnl", "new_pnl"]] = np.nan
    result["batch_budget"] = grouped.batch_budget.first()
    result["delta"] = result.new_pnl - result.old_pnl
    result["delta_bp"] = 10000 * result.delta / result.batch_budget
    return result.assign(arm=arm).reset_index()


def compare():
    rows = pd.concat([pd.read_csv(DEST / f"review_{clock}.csv") for clock in CLOCKS], ignore_index=True)
    if len(rows) != 18 or rows.duplicated(["stage", "mode"]).any() or rows.missing_path_days.ne(0).any():
        raise ValueError("Incomplete verification")
    paired = []
    routes = []
    for stage in STAGES:
        start = 5e6 if stage == "capital5m" else 1e6
        returns = {}
        for arm in ("r37", "r40", "r41"):
            nav = nav_at(DEST / stage / arm)
            rates = nav.nav.pct_change().fillna(nav.nav.iloc[0] / start - 1)
            returns[arm] = rates
            mask = rows.stage.eq(stage) & rows["mode"].eq(arm)
            np.testing.assert_allclose(
                (rates + 1).prod() - 1, rows.loc[mask, "net"].item(), rtol=0, atol=1e-8
            )
            low = nav.drawdown.idxmin()
            rows.loc[mask, "trough"] = low.date().isoformat()
            rows.loc[mask, "es5"] = rates.nsmallest(int(np.ceil(len(rates) * 0.05))).mean()
        for a, b in [("r40", "r37"), ("r41", "r40"), ("r41", "r37")]:
            pd.testing.assert_index_equal(returns[a].index, returns[b].index)
            paired.append(
                {"stage": stage, "arm": a, "control": b, **block_bootstrap_diff(returns[a], returns[b])}
            )
        selected = pd.read_csv(DEST / stage / "r41/picks.csv", usecols=["date", "route", "scale"])
        if selected.groupby("date").route.nunique().ne(1).any():
            raise ValueError("Multiple routes in a session")
        daily = selected.drop_duplicates("date")
        routes.append(daily.assign(stage=stage))
    return rows, pd.DataFrame(paired), pd.concat(routes, ignore_index=True)


def chart(path):
    plt.rcParams.update({"font.family": "Sarasa Gothic SC", "font.size": 10, "axes.unicode_minus": False})
    fig, (ax, dd) = plt.subplots(2, 1, sharex=True, figsize=(11, 6.8), height_ratios=[2.35, 1])
    fig.subplots_adjust(left=0.08, right=0.97, top=0.82, bottom=0.11, hspace=0.08)
    fig.text(0.08, 0.92, "弱市减仓与时点切换的收益和回撤", fontsize=18, weight="bold", color="#163351")
    fig.text(
        0.08,
        0.855,
        "2021 年初至 2026 年 11 月   /   100 万元起步   /   两市 09:24:57   /   扣费后复投",
        fontsize=11,
        color="#50697E",
    )
    for name, label, color in [
        ("r37", "R37 原组合", "#56688A"),
        ("r40", "R40 动态仓位", "#058676"),
        ("r41", "R41 版本切换", "#BC4B26"),
    ]:
        nav = nav_at(DEST / "full" / name)
        ax.plot(
            nav.index, nav.nav / 1e6, label=f"{label}   {nav.nav.iloc[-1] / 1e6:.2f} 倍", color=color, lw=1.65
        )
        dd.plot(nav.index, nav.drawdown * 100, color=color, lw=1.05)
    for item in (ax, dd):
        item.grid(alpha=0.2)
        item.spines[:].set_visible(False)
        item.tick_params(length=0, pad=6)
    ax.legend(loc="upper left", frameon=False)
    dd.axhline(-20, ls="--", lw=0.9, color="#9A263A")
    ax.set_ylabel("净值（倍）")
    dd.set_ylabel("回撤（%）")
    fig.savefig(path, dpi=140)
    plt.close(fig)


def manifest():
    files = {ARCHIVE / "sha256.txt", Path("tests/attack_husky_r40_test.py")}
    files.update(Path("docs/strategies/attack_husky").glob("ROUND40*.md"))
    files.update(Path("scripts/attack_husky").glob("r4[01]_*.py"))
    files.update(DEST.rglob("*"))
    with atomic_file_batch(DEST) as batch:
        batch.path("sha256.txt").write_text(
            "".join(
                f"{file_sha256(p)}  {p}\n" for p in sorted(files) if p.is_file() and p != DEST / "sha256.txt"
            )
        )


if __name__ == "__main__":
    rows, paired, routes = compare()
    sizing = fixed_pairs("r40")
    switching = fixed_pairs("r41")
    batches = pd.concat([changed_batches(sizing, "r40"), changed_batches(switching, "r41")])
    with atomic_file_batch(DEST) as files:
        for label, data in [
            ("comparison", rows),
            ("paired", paired),
            ("routes", routes),
            ("sizing", sizing),
            ("switching", switching),
            ("changed_batches", batches),
        ]:
            data.to_csv(files.path(label + ".csv"), index=False)
        chart(files.path("comparison.png"))
    manifest()
