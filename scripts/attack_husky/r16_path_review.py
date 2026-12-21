"""Attribute close-to-close drawdowns and compare displaced orders on common dates."""

from itertools import pairwise

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r12_path import DEST
from scripts.attack_husky.r07_repair_review import ledger, paired_days
from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r02_volume_audit import YEARS
from src.atomic_file import atomic_file_batch

NAMES = ["base", "replace", "strict", "strict_q80", "filter", "weak", "loss_weak"]


def fills(name):
    path = DEST / name
    picks = pd.read_csv(path / "picks.csv", parse_dates=["date"])
    trades = pd.read_csv(path / "trades.csv", parse_dates=["entry"]).rename(columns={"entry": "date"})
    return picks.merge(trades, on=KEY, how="left", validate="one_to_one")


def paired_orders(variant, base):
    changed = variant[variant.slot.lt(0)]
    fields = ["date", "ts_code", "gap", "limit", "auction", "shares", "net_return", "payoff"]
    displaced = base[base.position.eq(5)]
    pairs = changed[fields].merge(
        displaced[fields], on="date", suffixes=("_new", "_old"), validate="one_to_one"
    )
    assert len(pairs) == len(changed)
    for side in ("new", "old"):
        filled = pairs["shares_" + side].notna()
        pairs["per_order_" + side] = pairs["net_return_" + side].where(filled, 0)
    pairs["increment"] = pairs.per_order_new - pairs.per_order_old
    return pairs


def attribution(nav, orders, exits):
    bought = orders[orders.shares.notna()].copy()
    tomorrow = bought.date.map(dict(pairwise(nav.index)))
    quotes = exits.reindex(pd.MultiIndex.from_arrays([tomorrow, bought.ts_code]))
    gap = (quotes.open / quotes.pre_close - 1).to_numpy()
    mark = bought.shares * bought.close
    by_day = pd.DataFrame(index=nav.index)
    by_day["entry"] = (mark - bought.gross - bought.fees).groupby(bought.date).sum()
    by_day["first_night"] = (mark * gap).groupby(tomorrow).sum()
    by_day = by_day.fillna(0)
    change = nav.nav - nav.nav.shift().fillna(1e6)
    # Includes selling costs, later nights, deferred marks and unavailable first openings.
    by_day["other"] = change - by_day.entry - by_day.first_night
    np.testing.assert_allclose(by_day.sum(axis=1), change, atol=1e-6)
    return by_day


def drawdown(nav, parts):
    trough = nav.drawdown.idxmin()
    peak = nav.nav.loc[:trough].idxmax()
    start = nav.nav.at[peak]
    if start < 1e6:
        start = 1e6
        peak = nav.index[0] - pd.Timedelta(days=1)
    legs = parts[(parts.index > peak) & (parts.index <= trough)].sum() / start
    np.testing.assert_allclose(legs.sum(), nav.drawdown.min(), atol=1e-9)
    return {"peak": peak, "trough": trough, "drawdown": legs.sum(), **legs.to_dict()}


def plot(series, path):
    plt.rcParams.update(
        {
            "font.family": ["Sarasa Gothic SC", "DejaVu Sans"],
            "font.size": 11,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.spines.left": False,
            "axes.edgecolor": "#bbc7d0",
            "xtick.color": "#455565",
            "ytick.color": "#455565",
        }
    )
    fig, (main, dd) = plt.subplots(2, 1, sharex=True, figsize=(11, 6.6), height_ratios=[2, 1])
    fig.subplots_adjust(left=0.09, right=0.97, top=0.84, bottom=0.13, hspace=0.13)
    fig.text(0.09, 0.93, "深低开替补与隔夜风险过滤的实际影响", weight="bold", fontsize=18, color="#163047")
    fig.text(
        0.09,
        0.88,
        "2021 年 1 月至 2026 年 11 月    100 万元连续复投 · 竞价模拟成交 · 次日逐分钟卖出",
        color="#46596a",
    )
    for key, label, color in [
        ("strict", "严格替补", "#c24722"),
        ("strict_q80", "严格替补 · 分位报价", "#048675"),
        ("base", "原前五", "#3053ac"),
        ("filter", "隔夜风险过滤", "#9478a8"),
    ]:
        frame = series[key]
        main.plot(
            frame.index,
            frame.nav / 1e6,
            label=f"{label}  {frame.nav.iloc[-1] / 1e6:.2f} 倍",
            color=color,
            lw=1.45,
        )
        dd.plot(frame.index, frame.drawdown, color=color, lw=1)
    main.plot(frame.index, frame.benchmark, label="中证 500", color="#69727c", ls="--", lw=1)
    main.legend(frameon=False, ncol=2, loc="upper left")
    main.set_ylabel("净值（倍）")
    dd.set_ylabel("收盘回撤")
    dd.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    dd.axhline(-0.1981, ls="--", color="#384655", lw=1)
    for ax in (main, dd):
        ax.grid(axis="y", lw=0.7, color="#dee5eb")
        ax.set_xlim(pd.Timestamp("2021-01-01"), frame.index[-1])
    fig.text(
        0.09,
        0.035,
        "下图虚线为回撤目标 −19.81%。各段均已用于历史研究，12 月 1–16 日单独核算。",
        color="#46596a",
        size=10,
    )
    fig.savefig(path, dpi=140)
    plt.close(fig)


def review():
    quotes, _ = market(YEARS)
    series = {name: ledger(DEST / name, "base") for name in NAMES}
    series["base"]
    orders = fills("base")
    results, drawdowns, deltas = [], [], []
    with atomic_file_batch(DEST) as batch:
        for name, nav in series.items():
            data = fills(name)
            table = pd.read_csv(DEST / name / "results.csv").assign(variant=name)
            results.append(table)
            parts = attribution(nav, data, quotes)
            drawdowns.append({"variant": name, **drawdown(nav, parts)})
            parts.to_csv(batch.path(name + "_daily_pnl.csv"))
            if data.slot.lt(0).any():
                paired_orders(data, orders).to_csv(batch.path(name + "_swaps.csv"), index=False)
            if name != "base":
                for period in ("base", "2026", "combined"):
                    diff = paired_days(ledger(DEST / name, period), ledger(DEST / "base", period))
                    deltas.append({"variant": name, "period": period, **diff})
        for name in ("selected", "guard"):
            for scenario in pd.read_csv(DEST / name / "results.csv").scenario:
                # Both frozen choices resolved to the prior reference in this experiment.
                np.testing.assert_allclose(
                    ledger(DEST / name, scenario).nav, ledger(DEST / "base", scenario).nav, rtol=1e-10
                )
        pd.concat(results, ignore_index=True).to_csv(batch.path("comparison.csv"), index=False)
        pd.DataFrame(drawdowns).to_csv(batch.path("drawdowns.csv"), index=False)
        pd.DataFrame(deltas).to_csv(batch.path("paired.csv"), index=False)
        pd.concat([pd.read_csv(DEST / f"quality{y}.csv") for y in YEARS]).to_csv(
            batch.path("quality.csv"), index=False
        )
        plot(series, batch.path("comparison.png"))


if __name__ == "__main__":
    review()
