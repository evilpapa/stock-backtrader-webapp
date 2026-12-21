"""Summarize portfolio-level differences and actual deep-gap fills."""

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r04_repair import OUT
from src.atomic_file import atomic_file_batch

FIVE = OUT / "main/blend5"
REPLAY = OUT / "ten/continuous"


def ledger(folder, method):
    return pd.read_csv(folder / f"{method}_nav.csv", parse_dates=["date"]).set_index("date")


def paired_days(a, b):
    change = a.nav.pct_change().fillna(a.nav.iloc[0] / 1e6 - 1) - b.nav.pct_change().fillna(
        b.nav.iloc[0] / 1e6 - 1
    )
    n = len(change)
    rng = np.random.default_rng(42)
    starts = rng.integers(0, n, size=(3000, (n + 4) // 5, 1))
    blocks = change.to_numpy()[(starts + np.arange(5)) % n].reshape(3000, -1)[:, :n]
    lower, upper = np.quantile(blocks.mean(axis=1), [0.025, 0.975])
    return {"mean_bp": change.mean() * 10000, "lower_bp": lower * 10000, "upper_bp": upper * 10000}


def gaps():
    path = REPLAY / "deep_model"
    picks = pd.read_csv(path / "take_picks.csv")
    matched = pd.read_csv(path / "take_trades.csv").rename(columns={"entry": "date"})
    rows = picks.merge(matched, on=KEY, validate="one_to_one")
    rows["rebound"] = rows.auction / rows.reference - 1 - rows.gap
    rows["still_deep"] = rows.auction / rows.reference < 0.97
    rows["confirmed"] = (rows.imbalance > 0) & (rows.slope > 0) & (rows.ratio > 1)
    rows["entry_gain"] = rows.close / rows.auction - 1
    return rows.groupby([rows.date.str[:4], "confirmed"]).agg(
        filled=("ts_code", "size"),
        gap=("gap", "mean"),
        rebound=("rebound", "mean"),
        still_deep=("still_deep", "mean"),
        entry_gain=("entry_gain", "mean"),
        net_return=("net_return", "mean"),
        pnl=("pnl", "sum"),
    )


def plot(path, rule, model, deep):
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
    fig, (main, dd) = plt.subplots(2, 1, sharex=True, figsize=(11, 6.7), height_ratios=[2.4, 1])
    fig.subplots_adjust(left=0.09, right=0.97, bottom=0.13, top=0.84, hspace=0.12)
    fig.text(0.09, 0.93, "次日卖出的选择如何影响复利", size=18, weight="bold", color="#152b3f")
    fig.text(
        0.09, 0.88, "2021 年 1 月至 2026 年 11 月     100 万元起步 · 历史模拟 · 含税费与滑点", color="#465a70"
    )
    for series, label, color in [
        (rule, "混合前五 · 规则分流", "#0065a7"),
        (model, "混合前五 · 模型分流", "#d4612c"),
        (deep, "深低开 · 规则分流", "#15806a"),
        (ledger(FIVE, "main"), "混合前五 · 早卖止盈", "#7b689d"),
    ]:
        main.plot(series.index, series.nav / 1e6, label=label, lw=1.4, color=color)
        dd.plot(series.index, series.drawdown, lw=1, color=color)
    main.plot(rule.index, rule.benchmark, color="#777b82", label="中证 500", ls="--", lw=1)
    main.legend(frameon=False, ncol=2, loc="upper left")
    main.set_ylabel("净值（倍）")
    dd.set_ylabel("回撤")
    dd.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    dd.axhline(-0.1981, ls="--", lw=1, color="#515861")
    for ax in [main, dd]:
        ax.set_xlim(pd.Timestamp("2021-01-01"), rule.index[-1])
        ax.grid(axis="y", color="#dde4ea", lw=0.7)
    fig.text(
        0.09,
        0.035,
        "下图虚线为截图回撤目标 −19.81%。每年末保留余股，2026 年 12 月单独回放。",
        size=10,
        color="#465a70",
    )
    fig.savefig(path, dpi=140)
    plt.close(fig)


def review():
    rule = ledger(FIVE, "take")
    model = ledger(REPLAY / "blend5", "learned")
    deep = ledger(REPLAY / "deep_model", "take")
    np.testing.assert_allclose(rule.nav, ledger(REPLAY / "blend5", "take").nav, rtol=1e-10)
    differences = {
        "take_minus_route": paired_days(rule, ledger(FIVE, "route")),
        "learned_minus_buffer": paired_days(model, ledger(REPLAY / "blend5", "buffer")),
        "take_minus_early_take": paired_days(rule, ledger(FIVE, "main")),
        "five_minus_ten": paired_days(rule, ledger(OUT / "controls/blend", "take")),
    }
    with atomic_file_batch(OUT) as batch:
        pd.DataFrame(differences).T.to_csv(batch.path("differences.csv"))
        gaps().to_csv(batch.path("gaps.csv"))
        plot(batch.path("comparison.png"), rule, model, deep)


if __name__ == "__main__":
    review()
