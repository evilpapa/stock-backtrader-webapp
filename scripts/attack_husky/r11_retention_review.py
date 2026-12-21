"""Verify the submitted auction budgets independently and compare same-day returns."""

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r07_repair_review import ledger, paired_days
from scripts.attack_husky.r08_retention import OUT, limit_orders, predictions, strategies
from scripts.attack_husky.r02_volume_audit import YEARS, example_rows
from src.atomic_file import atomic_file_batch


def verify(folder, nav, commission_rate=None):
    orders = pd.read_csv(folder / "orders.csv", parse_dates=["date", "entry"])
    picks = pd.read_csv(folder / "picks.csv", parse_dates=["date"])
    buys = orders[orders.side.eq("buy")].merge(picks, on=KEY, validate="one_to_one")
    assert len(buys) == len(picks)
    assert (orders.loc[orders.side.ne("buy"), "date"] > orders.loc[orders.side.ne("buy"), "entry"]).all()
    expected = (buys.lots * 0.15).floordiv(1) * 100
    executable = (buys.auction < buys.limit) & (buys.auction > 0)
    quantity = np.minimum(expected, buys.wanted).where(executable, 0)
    quantity = quantity.where(quantity >= np.where(buys.star, 200, 100), 0)
    np.testing.assert_array_equal(buys.shares, quantity)
    previous = nav.shift().fillna(1e6)
    batch = np.minimum(previous.nav * 0.5, previous.cash)
    reserved = buys.wanted * buys.limit
    if commission_rate is None:
        reserved += (reserved * 0.00027 + 5).where(buys.wanted > 0, 0)
    else:
        transfer = np.where(buys.date < "2022-04-29", 0.00002, 0.00001)
        reserved += np.where(buys.wanted > 0, np.maximum(reserved * commission_rate, 5) + reserved * transfer, 0)
    assert (reserved <= buys.date.map(batch) * buys.budget_fraction + 1e-6).all()
    assert (reserved.groupby(buys.date).sum() - batch).dropna().max() < 1e-6
    cashflow = orders.gross.where(orders.side.ne("buy"), -orders.gross) - orders.fees
    daily = cashflow.groupby(orders.date).sum().reindex(nav.index, fill_value=0)
    np.testing.assert_allclose(1e6 + daily.cumsum(), nav.cash, atol=1e-4, rtol=0)
    print(folder.name, len(buys), int(buys.shares.gt(0).sum()), nav.drawdown.idxmin().date())


def plot(series, path):
    plt.rcParams.update(
        {
            "font.family": ["Sarasa Gothic SC", "DejaVu Sans"],
            "font.size": 11,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.spines.left": False,
            "axes.edgecolor": "#c8d0d8",
            "axes.labelcolor": "#435364",
            "xtick.color": "#435364",
            "ytick.color": "#435364",
        }
    )
    fig, (main, dd) = plt.subplots(2, 1, sharex=True, figsize=(11, 6.8), height_ratios=[2.25, 1])
    fig.subplots_adjust(left=0.09, right=0.97, bottom=0.13, top=0.84, hspace=0.12)
    fig.text(0.09, 0.93, "预测开盘价与仓位分配对组合收益的影响", size=18, weight="bold", color="#152b3f")
    fig.text(
        0.09,
        0.88,
        "2021 年 1 月至 2026 年 11 月     100 万元起步 · 逐分钟模拟卖出 · 扣费连续复投",
        color="#465a70",
    )
    for key, label, color in [
        ("adjusted_three", "修正排序 · 前三等权", "#d45a2d"),
        ("adjusted_fixed_vol", "修正排序 · 前五逆波动", "#0062a1"),
        ("anchor", "上轮前五 · 宽限价", "#756999"),
        ("price05", "上轮前五 · 预测价加 0.5%", "#168070"),
    ]:
        data = series[key]
        main.plot(data.index, data.nav / 1e6, label=label, lw=1.5, color=color)
        dd.plot(data.index, data.drawdown, lw=1, color=color)
    main.plot(data.index, data.benchmark, color="#777b82", label="中证 500", ls="--", lw=1)
    main.legend(frameon=False, ncol=2, loc="upper left")
    main.set_ylabel("净值（倍）")
    dd.set_ylabel("回撤")
    dd.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    dd.axhline(-0.1981, ls="--", lw=1, color="#515861")
    for ax in [main, dd]:
        ax.set_xlim(pd.Timestamp("2021-01-01"), data.index[-1])
        ax.grid(axis="y", color="#dde4ea", lw=0.7)
    fig.text(
        0.09,
        0.035,
        "下图虚线为回撤目标 −19.81%。全部区间已用于历史研究，2026 年 12 月另列。",
        size=10,
        color="#465a70",
    )
    fig.savefig(path, dpi=140)
    plt.close(fig)


def limit_attribution():
    """Keep the anchor's sizes and exits fixed to measure which trades a cap rejects."""
    path = OUT.parent / "repair/ten/continuous/blend5/take_trades.csv"
    trades = pd.read_csv(path).rename(columns={"entry": "date"}).dropna(subset=["pnl"])
    groups = []
    for name in ("price05", "price15"):
        limits = pd.read_csv(OUT / "pricing" / name / "picks.csv", usecols=KEY + ["limit", "auction"])
        joined = trades.merge(limits, on=KEY, how="left", validate="one_to_one")
        assert joined.limit.notna().all()
        joined["accepted"] = joined.auction < joined.limit
        joined["tie"] = joined.auction.eq(joined.limit)
        for period, frame in [("continuous", joined), ("2026", joined[joined.date >= "2026-01-01"])]:
            results = frame.groupby("accepted").agg(
                closed=("pnl", "size"),
                equal_price=("tie", "sum"),
                mean_return=("net_return", "mean"),
                win_rate=("pnl", lambda x: (x > 0).mean()),
                pnl=("pnl", "sum"),
            )
            groups.append(results.reset_index().assign(variant=name, period=period))
    return pd.concat(groups, ignore_index=True)


def audit_examples():
    """Compare the five disclosed entries with the frozen predictions and rankings."""
    pool, _, _ = predictions(2026, 57)
    picks = strategies(pool)
    examples = example_rows(pool)
    for padding in (0.005, 0.015):
        examples[f"limit_{int(padding * 10000)}bp"] = limit_orders(examples, padding).limit
    for variant in ("adjusted", "deep_slot"):
        selected = picks.loc[picks.variant.eq(variant), KEY]
        examples[variant + "_selected"] = examples.index.isin(pd.MultiIndex.from_frame(selected))
    return examples[
        [
            "gap",
            "indicative",
            "pred_price",
            "auction",
            "limit_50bp",
            "limit_150bp",
            "adjusted_selected",
            "deep_slot_selected",
        ]
    ]


def review():
    series = {"anchor": ledger(OUT / "continuous", "anchor")}
    for name in ["price05", "price15", "adjusted_fixed_vol", "adjusted_three"]:
        folder = OUT / "pricing" / name
        series[name] = ledger(folder, "base")
        verify(folder, series[name])
        if name.startswith("price"):
            np.testing.assert_allclose(series[name].nav, ledger(OUT / "continuous", name).nav, rtol=1e-10)
    differences = {k: paired_days(frame, series["anchor"]) for k, frame in series.items() if k != "anchor"}
    quality = pd.concat([pd.read_csv(OUT / f"quality{year}.csv") for year in YEARS])
    with atomic_file_batch(OUT) as batch:
        quality.to_csv(batch.path("quality.csv"), index=False)
        audit_examples().to_csv(batch.path("examples.csv"))
        limit_attribution().to_csv(batch.path("limit_attribution.csv"), index=False)
        pd.DataFrame(differences).T.to_csv(batch.path("paired.csv"))
        plot(series, batch.path("comparison.png"))


if __name__ == "__main__":
    review()
