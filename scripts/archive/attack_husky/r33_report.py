"""R32–33 cash bridge, paired replacements, uncertainty and release evidence."""

from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky.r17_exit import block_bootstrap_diff
from scripts.attack_husky.r23_batch_review import daily
from scripts.attack_husky.r32_price import DEST
from scripts.attack_husky.r33_expand import choice
from scripts.attack_husky_panel import CACHE, KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256


def nav(scenario, name):
    return pd.read_csv(DEST / scenario / name / "nav.csv", index_col="date", parse_dates=True)


def tickets(scenario, name):
    folder = DEST / scenario / name
    picks = pd.read_csv(folder / "picks.csv", parse_dates=["date"])
    trades = pd.read_csv(folder / "trades.csv", parse_dates=["entry"]).rename(columns={"entry": "date"})
    orders = pd.read_csv(folder / "orders.csv", parse_dates=["date"])
    orders = orders[orders.side.eq("buy")]
    t = picks.merge(orders[KEY + ["wanted", "shares", "gross", "fees"]], on=KEY, validate="one_to_one")
    t = t.merge(trades[KEY + ["pnl", "net_return"]], on=KEY, how="left", validate="one_to_one")
    t["cost"] = t.gross + t.fees
    t["status"] = np.select(
        [t.shares.gt(0), t.wanted.eq(0), ~t.auction.gt(0), t.auction.ge(t.limit)],
        ["filled", "budget", "no_print", "limit"],
        default="volume",
    )
    t.loc[t.shares.eq(0), "pnl"] = 0
    t["per_order"] = t.pnl / (t.wanted * t.limit).replace(0, np.nan)
    t.loc[t.shares.eq(0), "per_order"] = 0
    return t


def bridge(name):
    cols = KEY + ["limit", "cost", "status", "shares", "pnl", "wanted", "net_return", "per_order"]
    a = tickets("base", "base")[cols]
    b = tickets("fixed", name)[cols]
    pair = a.merge(b, on=KEY, validate="one_to_one", suffixes=("_base", "_new"))
    if len(pair) != len(a) or len(pair) != len(b):
        raise ValueError("Unpaired original tickets")
    pair["reason"] = np.select(
        [
            pair.shares_new.gt(0) & pair.shares_base.eq(0),
            pair.shares_base.gt(0) & pair.shares_new.eq(0),
            pair.shares_new.lt(pair.shares_base),
            pair.shares_new.gt(pair.shares_base),
        ],
        ["extra", "lost", "smaller", "larger"],
        default="same",
    )
    pair["change"] = pair.pnl_new - pair.pnl_base
    open_rows = pair[pair.change.isna()]
    if (
        not open_rows.reason.eq("same").all()
        or not open_rows.pnl_new.isna().all()
        or not open_rows.pnl_base.isna().all()
    ):
        raise ValueError("Different unfinished tickets require mark accounting")
    delta = nav("fixed", name).nav.iloc[-1] - 1e8 - (nav("base", "base").nav.iloc[-1] - 1e6)
    np.testing.assert_allclose(pair.change.sum(), delta, atol=1e-5, rtol=0)
    return pair


def replacements(name, reference):
    cols = [
        "date",
        "ts_code",
        "limit",
        "auction",
        "wanted",
        "shares",
        "cost",
        "per_order",
        "net_return",
        "pnl",
    ]
    a = tickets("base", reference)
    b = tickets("base", name)
    new = b[b.slot.eq(-21)]
    pairs = new[cols].merge(
        a.loc[a.position.eq(5), cols], on="date", validate="one_to_one", suffixes=("_new", "_old")
    )
    if len(new) != len(pairs) or pairs.ts_code_new.eq(pairs.ts_code_old).any():
        raise ValueError("Invalid replacement pair")
    pairs["diff"] = pairs.per_order_new - pairs.per_order_old
    return pairs


def figure(stats, path):
    names = ["base", choice(field="best"), choice("expand", "best")]
    plt.rcParams.update(
        {
            "font.family": "Sarasa Gothic SC",
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.labelcolor": "#304052",
            "axes.titleweight": "bold",
        }
    )
    fig, (a, b) = plt.subplots(
        2, 1, figsize=(11, 6.6), gridspec_kw={"height_ratios": [1.4, 1]}, layout="constrained"
    )
    colors = ["#586d82", "#087e77", "#ce5731"]
    labels = ["milestone-1", "R32  深低开放宽报价", "R33  触板回落扩池"]
    for i, key in enumerate(names):
        series = nav("base", key).nav / 1e6
        a.plot(
            series.index, series, color=colors[i], label=f"{labels[i]}    {series.iloc[-1]:.2f} 倍", lw=1.6
        )
        vals = (
            stats[stats.name.eq(key)]
            .set_index("scenario")
            .loc[["base", "early", "combined", "capital5m", "trim"], "annual"]
        )
        bars = b.bar(np.arange(5) + (i - 1) * 0.26, vals, width=0.235, color=colors[i])
        b.bar_label(bars, labels=[f"{v:.1%}" for v in vals], fontsize=9, padding=2)
    a.set_title("2021 年至 2026 年 11 月   /   100 万元连续复投", loc="left")
    a.set_ylabel("净值（倍）")
    a.legend(loc="upper left", frameon=False)
    b.set_title("同一历史区间的年化收益", loc="left")
    b.set_xticks(range(5), ["57 秒", "54 秒", "54 秒 + 成本压力", "500 万元起步", "去掉最盈利的 1%"])
    b.set_ylim(0, 1.12)
    b.yaxis.set_major_formatter(PercentFormatter(1, 0))
    for ax in (a, b):
        ax.grid(axis="y", alpha=0.18)
        ax.set_axisbelow(True)
    fig.savefig(path, dpi=140)
    plt.close(fig)


def report():
    stats = pd.concat(
        [pd.read_csv(DEST / f"review_{key}.csv") for key in ("base", "price", "expand")], ignore_index=True
    )
    paired = []
    for scenario, part in stats.groupby("scenario"):
        original, priced, expanded = part.name.tolist()
        for new, ref in ((priced, original), (expanded, original), (expanded, priced)):
            ret = daily(nav(scenario, new))
            control = daily(nav(scenario, ref))
            pd.testing.assert_index_equal(ret.index, control.index)
            paired.append(
                {"scenario": scenario, "new": new, "reference": ref, **block_bootstrap_diff(ret, control)}
            )
    fixed = bridge(choice(field="best"))
    pairs = replacements(choice("expand", "best"), choice())
    with atomic_file_batch(DEST) as batch:
        stats.to_csv(batch.path("comparison.csv"), index=False)
        fixed.to_csv(batch.path("fixed_pairs.csv"), index=False)
        pairs.to_csv(batch.path("replacements.csv"), index=False)
        pd.DataFrame(paired).to_csv(batch.path("paired.csv"), index=False)
        figure(stats, batch.path("comparison.png"))


def manifest():
    files = set(DEST.rglob("*"))
    docs = Path("docs/strategies/attack_husky")
    files.update(docs.glob("ROUND32*.md"))
    files.update(Path("scripts/attack_husky").glob("r*.py"))
    files.update(Path("scripts").glob("*attack_husky*.py"))
    files.update(
        [
            Path("tests/attack_husky_r32_test.py"),
            docs / "readme-3.md",
            CACHE / "index.duckdb",
            CACHE / "milestone-1/pay20/base_nav.csv",
        ]
    )
    for pat in (
        "daily*.duckdb",
        "auction*.duckdb",
        "volume/exits*.duckdb",
        "r29/pool*.duckdb",
        "r22/sell*",
        "*/bars*.duckdb",
        "r22/carry*.duckdb",
        "r22/extended*.duckdb",
        "r22/overflow*.duckdb",
        "r23/extra*.duckdb",
        "r29/extra*.duckdb",
    ):
        files.update(CACHE.glob(pat))
    with atomic_file_batch(DEST) as batch:
        batch.path("sha256.txt").write_text(
            "".join(
                f"{file_sha256(p)}  {p}\n" for p in sorted(files) if p.is_file() and p.name != "sha256.txt"
            )
        )


if __name__ == "__main__":
    report()
    manifest()
