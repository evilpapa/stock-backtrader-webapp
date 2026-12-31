"""Fixed-capital attribution, paired tests and plots for R44 and R45."""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from scripts.attack_husky.r16_path_review import drawdown
from scripts.attack_husky.r17_exit import block_bootstrap_diff
from scripts.archive.attack_husky.r40_develop import nav_at
from scripts.attack_husky.r44_models import DEST, KEY, PRIOR
from scripts.archive.attack_husky.r45_audit import checks, opening_budget
from scripts.archive.attack_husky.r45_review import ARMS, STAGES
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256


def summary():
    rows = pd.concat([pd.read_csv(DEST / f"review_{s}.csv") for s in STAGES], ignore_index=True)
    if len(rows) != 24 or rows.missing_path_days.ne(0).any():
        raise ValueError("Incomplete scenarios")
    pairs = []
    legs = []
    for stage in STAGES:
        rates = {}
        start = 5e6 if stage == "capital5m" else 1e6
        for arm in ARMS:
            nav = nav_at(DEST / stage / arm)
            daily = nav.nav.pct_change().fillna(nav.nav.iloc[0] / start - 1)
            rates[arm] = daily
            mask = rows.stage.eq(stage) & rows.arm.eq(arm)
            np.testing.assert_allclose(
                (daily + 1).prod() - 1, rows.loc[mask, "net"].item(), rtol=0, atol=1e-8
            )
            rows.loc[mask, "es5"] = daily.nsmallest(int(np.ceil(len(nav) * 0.05))).mean()
            if stage == "full":
                parts = nav[["entry", "first_night", "other"]]
                stress = parts.loc["2022-01"].sum() / nav.nav.loc["2021-12"].iloc[-1]
                legs.append({"arm": arm, **drawdown(nav, parts), **stress.add_prefix("jan22_").to_dict()})
        for arm, ref in [
            ("r44", "r42"),
            ("r45", "r42"),
            ("joint", "r42"),
            ("joint", "r44"),
            ("joint", "r45"),
        ]:
            pd.testing.assert_index_equal(rates[arm].index, rates[ref].index)
            pairs.append(
                {"stage": stage, "arm": arm, "ref": ref, **block_bootstrap_diff(rates[arm], rates[ref])}
            )
    return rows, pd.DataFrame(pairs), pd.DataFrame(legs)


def tickets(path):
    p = pd.read_csv(path / "picks.csv", parse_dates=["date"])
    orders = pd.read_csv(path / "orders.csv", parse_dates=["date", "entry"])
    buy = orders.loc[orders.side.eq("buy"), KEY + ["wanted", "shares", "gross", "fees"]]
    sold = orders.loc[~orders.side.eq("buy")].groupby(["entry", "ts_code"])[["gross", "fees"]].sum()
    sold.index.names = KEY
    sold = sold.rename(columns={"gross": "sell_gross", "fees": "sell_fees"})
    closed = pd.read_csv(path / "trades.csv", parse_dates=["entry"]).rename(columns={"entry": "date"})
    t = p.merge(buy, on=KEY, validate="one_to_one", how="left").join(sold, on=KEY, validate="one_to_one")
    t = t.merge(closed[KEY + ["pnl"]], on=KEY, validate="one_to_one", how="left")
    if t.wanted.isna().any():
        raise ValueError("Missing order")
    t.loc[t.shares.eq(0), "pnl"] = 0
    return t.set_index(["date", "position"], verify_integrity=True).sort_index()


def controlled(arm):
    ref = tickets(DEST / "full/r42")
    new = tickets(DEST / "fixed" / arm)
    pd.testing.assert_index_equal(ref.index, new.index)
    budget = opening_budget("full", "r42").reindex(new.index.get_level_values("date")).to_numpy()
    np.testing.assert_allclose(budget * new.budget_fraction, new.budget_cap, atol=1e-6, rtol=0)
    fields = [
        "ts_code",
        "budget_fraction",
        "wanted",
        "shares",
        "gross",
        "fees",
        "sell_gross",
        "sell_fees",
        "pnl",
    ]
    out = ref[fields].add_prefix("old_").join(new[fields].add_prefix("new_"))
    out["budget"] = budget
    out["delta"] = new.pnl - ref.pnl
    out["delta_bp"] = out.delta / budget * 10000
    out["changed"] = new.ts_code.ne(ref.ts_code)
    if arm != "r45":
        pd.testing.assert_frame_equal(new[fields[:6]], ref[fields[:6]])
        signals = pd.read_csv(DEST / "first_minutes.csv", parse_dates=["date"]).set_index(KEY)
        out = out.reset_index().join(signals, on=["date", "old_ts_code"], validate="one_to_one")
        if out.trigger.notna().sum() != ref.shares.gt(0).sum():
            raise ValueError("Unclassified buy")
        return out
    return out.reset_index()


def chart(path):
    plt.rcParams.update({"font.family": "Sarasa Gothic SC", "axes.unicode_minus": False, "font.size": 10})
    fig, (ax, dd) = plt.subplots(2, 1, sharex=True, figsize=(11, 7), height_ratios=[2.2, 1])
    fig.subplots_adjust(left=0.08, right=0.97, top=0.82, bottom=0.10, hspace=0.09)
    fig.text(0.08, 0.92, "次日快卖与第五席预算复核", fontsize=19, weight="bold", color="#102f4a")
    fig.text(
        0.08,
        0.855,
        "2021 年 1 月至 2026 年 11 月    /    100 万元起步    /    两市 09:24:57    /    扣费后复投",
        fontsize=11,
        color="#4f667d",
    )
    for arm, label, color in zip(
        ARMS,
        ["R42 基准", "R44 修复失败快卖", "R45 预算否决", "R44 + R45"],
        ["#75788d", "#038578", "#ba7407", "#bc3651"],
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
    files = {PRIOR / "sha256.txt", Path("tests/attack_husky_r44_test.py")}
    files.update(PRIOR.glob("models/*/value.txt"))
    files.update(Path("scripts/attack_husky").glob("r4[45]_*.py"))
    files.update(Path("docs/strategies/attack_husky").glob("ROUND44*.md"))
    files.update(DEST.rglob("*"))
    with atomic_file_batch(DEST) as batch:
        batch.path("sha256.txt").write_text(
            "".join(
                f"{file_sha256(p)}  {p}\n" for p in sorted(files) if p.is_file() and p != DEST / "sha256.txt"
            )
        )


if __name__ == "__main__":
    rows, paired, legs = summary()
    sales = controlled("sell_only")
    pd.testing.assert_frame_equal(sales, controlled("r44"))
    results = {
        "comparison": rows,
        "paired": paired,
        "drawdowns": legs,
        "sales": sales,
        "switching": controlled("r45"),
        "decisions": checks(),
    }
    with atomic_file_batch(DEST) as batch:
        for name, frame in results.items():
            frame.to_csv(batch.path(name + ".csv"), index=False)
        chart(batch.path("comparison.png"))
    manifest()
