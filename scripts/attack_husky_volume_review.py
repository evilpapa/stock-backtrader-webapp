"""Reinvest after omitting ex-post winners and plot the two frozen ledgers."""

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky_panel import KEY
from scripts.attack_husky_volume_audit import YEARS, comparison, reconcile
from scripts.research_attack_husky_volume import ROOT, benchmark, hot_flags, report
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame


def tail(directory, exits, index):
    trades = pd.read_csv(directory / "trades.csv", parse_dates=["entry"]).rename(columns={"entry": "date"})
    complete = trades.dropna(subset=["pnl"])
    count = int(np.ceil(0.01 * len(complete)))
    picks = pd.read_csv(directory / "picks.csv", parse_dates=["date"])
    rows = []
    for field in ["pnl", "net_return"]:
        exclude = complete.nlargest(count, field)
        chosen = picks[~pd.MultiIndex.from_frame(picks[KEY]).isin(pd.MultiIndex.from_frame(exclude[KEY]))]
        assert len(picks) - len(chosen) == count
        stats, equity, log, simulated = report(chosen, exits, index, stale_days=20)
        reconcile(log, equity, 1_000_000, simulated)
        stats.update(comparison(equity, index, 1_000_000))
        rows.append(dict(omit=field, removed=count, **stats))
    return rows


def diagnostics(directory, index):
    picks = pd.read_csv(directory / "picks.csv", parse_dates=["date"])
    hot = hot_flags(picks, index, previously_absent=True)
    ledger = pd.read_csv(directory / "ledger.csv", parse_dates=["date"]).set_index("date")
    excess = (ledger.nav.pct_change() - index.pct_change()).loc["2026":].to_numpy()
    # Circular five-day blocks preserve local dependence between overlapping holdings.
    count = len(excess)
    starts = np.random.default_rng(42).integers(0, count, (3000, (count + 4) // 5, 1))
    samples = excess[(starts + np.arange(5)) % count].reshape(3000, -1)[:, :count]
    low, high = np.quantile(samples.mean(axis=1), [0.025, 0.975])
    return {
        "new_hits": hot.sum(),
        "new_valid": hot.count(),
        "excess_2026": excess.mean(),
        "lower": low,
        "upper": high,
    }


def chart(path):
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
    fig, (main, drawdown) = plt.subplots(2, 1, sharex=True, figsize=(11, 6.7), height_ratios=[2.4, 1])
    fig.subplots_adjust(left=0.09, right=0.97, bottom=0.13, top=0.84, hspace=0.12)
    fig.text(0.09, 0.93, "竞价隔日策略   |   连续复投净值与回撤", weight="bold", size=18, color="#152b3f")
    fig.text(
        0.09,
        0.88,
        "2021 年 1 月至 2026 年 11 月     初始资金 100 万元 · 扣费模拟 · 2026 年为已查看样本",
        color="#465a70",
    )
    for directory, label, color in [
        (ROOT, "年更量价", "#cc5531"),
        (ROOT / "consensus", "双快照混合", "#1064a0"),
    ]:
        history = pd.read_csv(directory / "ledger.csv", parse_dates=["date"]).set_index("date")
        main.plot(history.index, history.nav / 1e6, label=label, lw=1.5, color=color)
        drawdown.plot(history.index, history.drawdown, lw=1, color=color)
    main.plot(history.index, history.benchmark, color="#6f8278", lw=1.2, label="中证 500")
    main.legend(ncol=3, loc="upper left", frameon=False)
    main.set_ylabel("净值（倍）")
    drawdown.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    drawdown.set_ylabel("回撤")
    drawdown.set_yticks([0, -0.1, -0.2, -0.3, -0.4])
    for axis in (main, drawdown):
        axis.grid(axis="y", color="#dde4ea", lw=0.7)
        axis.set_xlim(pd.Timestamp("2021-01-01"), history.index.max())
        axis.axvspan(pd.Timestamp("2026-01-01"), history.index.max(), color="#eaedf1", alpha=0.6, zorder=-1)
    fig.text(
        0.09, 0.035, "每年最后一个交易日停止新买，旧仓继续结转。12 月独立检验另列。", color="#465a70", size=10
    )
    fig.savefig(path, dpi=155)
    plt.close(fig)


def review():
    index = benchmark().loc["2021-01-01":"2026-11-30"]
    exits = pd.concat([read_frame(ROOT / f"exits{y}.duckdb") for y in YEARS]).set_index(
        KEY, verify_integrity=True
    )
    rows = []
    details = {}
    for directory, variant in [(ROOT, "volume"), (ROOT / "consensus", "blend")]:
        details[variant] = diagnostics(directory, index)
        for row in tail(directory, exits, index):
            rows.append(dict(variant=variant, **row))
    results = pd.DataFrame(rows)
    print(results[["variant", "omit", "removed", "net", "annual", "drawdown"]])
    with atomic_file_batch(ROOT) as batch:
        results.to_csv(batch.path("tail.csv"), index=False)
        pd.DataFrame(details).T.to_csv(batch.path("diagnostics.csv"))
        chart(batch.path("comparison.png"))


if __name__ == "__main__":
    review()
