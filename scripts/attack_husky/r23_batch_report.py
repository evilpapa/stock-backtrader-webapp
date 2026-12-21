"""Rebuild end-of-day inventory and isolate price gaps on every observed holding night."""

from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky.r23_batch import AUDIT_DIR, OUT
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r02_volume_audit import YEARS
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256

NAMES = {
    "pay20": ("R22 原分片", "#8492a6"),
    "selected": ("按佣金门槛分批", "#d25820"),
    "night": ("分批 + 隔夜倾斜", "#155fa0"),
    "pos345_batch": ("分批 + 分层限价", "#00836c"),
}


def nights(nav, trades, orders, picks, exits):
    """Use only remaining shares for each overnight, including partial exits and overlapping lots."""
    starts = nav.index.get_indexer(trades.entry)
    ends = nav.index.get_indexer(trades.end.where(trades.shares.eq(trades.sold), nav.index[-1]))
    if np.any(starts < 0) or np.any(ends < starts):
        raise ValueError("Trade outside replay calendar")
    lengths = ends - starts + 1
    offsets = np.arange(lengths.sum()) - np.repeat(lengths.cumsum() - lengths, lengths)
    lots = trades.loc[trades.index.repeat(lengths), ["entry", "ts_code", "shares"]].reset_index(drop=True)
    lots["date"] = nav.index.take(np.repeat(starts, lengths) + offsets)
    ids = ["entry", "ts_code"]
    sales = orders[orders.side.ne("buy")].groupby([*ids, "date"]).shares.sum()
    lots["sold_today"] = sales.reindex(
        pd.MultiIndex.from_frame(lots[[*ids, "date"]]), fill_value=0
    ).to_numpy()
    lots["remaining"] = lots.shares - lots.groupby(ids).sold_today.cumsum()
    assert lots.remaining.ge(0).all()
    quotes = exits.reindex(pd.MultiIndex.from_frame(lots[KEY])).reset_index(drop=True)
    bought = lots.date.eq(lots.entry)
    initial = picks.set_index(KEY).close.reindex(pd.MultiIndex.from_frame(lots[KEY])).to_numpy()
    available = (quotes.close > 0) & (quotes.pre_close > 0)
    lots["factor"] = (quotes.close / quotes.pre_close).where(available, 1.0).mask(bought, initial)
    lots["holding"] = lots.groupby(ids).factor.cumprod() * lots.remaining
    previous = lots.groupby(ids).holding.shift()
    gap = (quotes.open / quotes.pre_close - 1).where(available & quotes.open.gt(0))
    lots["gap_pnl"] = previous * gap
    lots["first"] = lots.gap_pnl.where(offsets == 1, 0)
    lots["later"] = lots.gap_pnl.where(offsets > 1, 0)
    lots["later_exposure"] = previous.where(offsets > 1, 0)
    lots["missing"] = (~bought & gap.isna()).astype(int)
    result = (
        lots.groupby("date")[["holding", "first", "later", "later_exposure", "missing"]]
        .sum()
        .reindex(nav.index, fill_value=0)
    )
    np.testing.assert_allclose(result.holding, nav.nav - nav.cash, atol=1e-5, rtol=0)
    np.testing.assert_allclose(result["first"], nav.first_night, atol=1e-5, rtol=0)
    equity = nav.nav.shift().fillna(1e6)
    result["first_bp"] = result["first"] / equity * 10000
    result["later_bp"] = result.later / equity * 10000
    result["all_bp"] = result.first_bp + result.later_bp
    result["carry_weight"] = result.later_exposure / equity
    return result


def plot(curves, stats, filename):
    plt.rcParams.update(
        {
            "font.family": ["Sarasa Gothic SC", "DejaVu Sans"],
            "font.size": 11,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.spines.left": False,
            "axes.edgecolor": "#b1c0cc",
            "xtick.color": "#3a5367",
            "ytick.color": "#3a5367",
        }
    )
    fig, (top, bottom) = plt.subplots(2, 1, sharex=True, figsize=(11.6, 7.2), height_ratios=[2, 1])
    fig.subplots_adjust(left=0.09, right=0.97, top=0.84, bottom=0.13, hspace=0.10)
    fig.text(
        0.09, 0.93, "集合竞价反抽   /   合并卖单后的净值与回撤", fontsize=18, weight="bold", color="#122f45"
    )
    fig.text(
        0.09,
        0.88,
        "2021 年 1 月至 2026 年 11 月     100 万元连续复投  ·  按成交分片计费  ·  卖出滑点 15 bp",
        color="#41566b",
    )
    for name, (label, color) in NAMES.items():
        frame = curves[name]
        desc = f"{label}    年化 {stats.at[name, 'annual']:.2%}    回撤 {stats.at[name, 'drawdown']:.2%}"
        top.plot(frame.index, frame.nav / 1e6, color=color, label=desc, lw=1.6)
        bottom.plot(frame.index, frame.drawdown, color=color, lw=1.05)
    reference = curves["selected"]
    top.plot(reference.index, reference.benchmark, color="#646974", linestyle="--", lw=1, label="中证 500")
    top.legend(loc="upper left", frameon=False, fontsize=10)
    top.set_ylabel("净值（倍）")
    bottom.set_ylabel("收盘回撤")
    bottom.axhline(-0.1981, color="#334155", linestyle="--", lw=1)
    bottom.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    for axis in [top, bottom]:
        axis.grid(axis="y", color="#dbe4eb", linewidth=0.6)
        axis.set_xlim(pd.Timestamp("2021-01-01"), reference.index[-1])
    fig.text(
        0.09,
        0.033,
        "下图虚线为 −19.81% 回撤目标。开发期为 2022–2025 年，全部历史已用于研究。期末余仓按收盘估值。",
        color="#41566b",
        size=10,
    )
    fig.savefig(filename, dpi=145)
    plt.close(fig)


def manifest():
    prior = AUDIT_DIR / "sha256.txt"
    files = {Path(row.split("  ", 1)[1]) for row in prior.read_text().splitlines()}
    files.add(prior)
    for folder, pattern in [
        ("scripts/attack_husky", "r23_batch*.py"),
        ("tests", "attack_husky_batch_test.py"),
        ("docs/strategies/attack_husky", "ROUND23*.md"),
    ]:
        files.update(Path(folder).glob(pattern))
    files.update(p for p in OUT.rglob("*") if p.is_file() and p.name != "sha256.txt")
    with atomic_file_batch(OUT) as batch:
        batch.path("sha256.txt").write_text("".join(f"{file_sha256(p)}  {p}\n" for p in sorted(files)))


def report():
    stats = pd.read_csv(OUT / "comparison.csv").query('scenario == "base"').set_index("name")
    exits, _ = market(YEARS)
    curves, rows = {}, []
    with atomic_file_batch(OUT) as batch:
        for name in [*NAMES, "pos345"]:
            folder = OUT / name
            nav = pd.read_csv(folder / "base_nav.csv", index_col=0, parse_dates=True)
            curves[name] = nav
            trades = pd.read_csv(folder / "trades.csv", parse_dates=["entry", "end"])
            orders = pd.read_csv(folder / "orders.csv", parse_dates=["date", "entry"])
            picks = pd.read_csv(folder / "picks.csv", parse_dates=["date"])
            observed = nights(nav, trades, orders, picks, exits)
            observed.to_csv(batch.path(name + "_nights.csv"))
            rows.append(
                {
                    "name": name,
                    **observed[["first_bp", "later_bp", "all_bp", "carry_weight"]].mean().to_dict(),
                    "missing": observed.missing.sum(),
                    "worst_bp": observed.all_bp.min(),
                }
            )
        pd.DataFrame(rows).to_csv(batch.path("nights.csv"), index=False)
        plot(curves, stats, batch.path("comparison.png"))
    manifest()


if __name__ == "__main__":
    report()
