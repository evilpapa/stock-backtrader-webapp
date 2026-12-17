"""R21. Full stress audit, disclosed-day removal, drawdown attribution, and plotting for R17–21."""

import argparse
import json
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky_combine import (
    COMBINE_DIR,
    DISCLOSED_DAYS,
    FullMinuteBook,
    build_portfolio,
    read_deep_pool,
    run_variant,
)
from scripts.attack_husky_deep import DEEP_DIR
from scripts.attack_husky_exit import EXIT_DIR, block_bootstrap_diff, load_sell_signals
from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky_path import DEST as PATH_DEST
from scripts.attack_husky_path_review import attribution as dd_attribution, drawdown as dd_decompose
from scripts.attack_husky_retention_review import verify
from scripts.attack_husky_sell import market
from scripts.attack_husky_volume_audit import YEARS
from scripts.attack_husky_volume_data import ROOT
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256, read_frame

CANDIDATES = {
    "E0_base_take": dict(exit="take", k=5, deep_mode="none", deep_limit="pred15", sizing="inverse_vol", pos_tight=None),
    "K5_ml_exit": dict(exit="ml_sell_t2late", k=5, deep_mode="none", deep_limit="pred15", sizing="inverse_vol", pos_tight=None),
    "K5_deep_pay20": dict(exit="ml_sell_t2late", k=5, deep_mode="conf_payoff_only", deep_limit="ind20", sizing="inverse_vol", pos_tight=None),
    "K5_deep_sw20": dict(exit="ml_sell_t2late", k=5, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="inverse_vol", pos_tight=None),
    "K5_deep_ens20": dict(exit="ml_sell_t2late", k=5, deep_mode="conf_ens", deep_limit="ind20", sizing="inverse_vol", pos_tight=None),
    "K5_ens20_pos345": dict(exit="ml_sell_t2late", k=5, deep_mode="conf_ens", deep_limit="ind20", sizing="inverse_vol", pos_tight=3),
}


def make_picks(periods, cutoff, cfg):
    pool = read_deep_pool(periods, cutoff)
    picks = build_portfolio(
        pool,
        k=cfg["k"],
        deep_mode=cfg["deep_mode"],
        deep_limit=cfg["deep_limit"],
        sizing=cfg["sizing"],
        core_padding=0.015,
    )
    if cfg["pos_tight"] is not None:
        tight = picks.slot.gt(0) & picks.position.ge(cfg["pos_tight"])
        lim10 = np.floor(picks.pred_price * 1.010 * 100 + 1e-7) / 100
        picks.loc[tight, "limit"] = np.minimum(picks.loc[tight, "limit"], lim10[tight])
    return picks


def audit_all(names=None):
    selected = names or list(CANDIDATES.keys())
    book = FullMinuteBook(YEARS)
    exits, index = market(YEARS)
    recent = {2026: market([2026]), "2026dec": market([2026], True)}
    fc, efc = load_sell_signals(EXIT_DIR)
    minutes = pd.concat(
        [
            read_frame(CACHE / f"minute{y}.duckdb", columns=KEY + ["early_low", "early_volume"])
            for y in YEARS
        ],
        ignore_index=True,
    )
    base_core_full = make_picks(YEARS, 57, CANDIDATES["K5_ml_exit"])
    base_core_2026 = make_picks([2026], 57, CANDIDATES["K5_ml_exit"])

    all_rows = []
    dd_rows = []
    nav_series = {}

    for name in selected:
        cfg = CANDIDATES[name]
        folder = COMBINE_DIR / name
        primary = make_picks(YEARS, 57, cfg)
        early = make_picks(YEARS, 54, cfg)
        rows = []

        with atomic_file_batch(folder) as batch:

            def run_one(scenario, picks, mkt, **options):
                stats, nav, orders, trades = run_variant(
                    picks,
                    cfg["exit"],
                    book,
                    *mkt,
                    forecasts=fc,
                    early_forecasts=efc,
                    count=cfg["k"],
                    **options,
                )
                stats.pop("score", None)
                if scenario in ("2026", "2026dec", "undisclosed_2026"):
                    for k_rm in ("annual", "sharpe", "alpha"):
                        stats.pop(k_rm, None)
                rows.append({"variant": name, "scenario": scenario, **stats})
                nav.to_csv(batch.path(scenario + "_nav.csv"))
                if scenario == "base":
                    picks.to_csv(batch.path("picks.csv"), index=False)
                    orders.to_csv(batch.path("orders.csv"), index=False)
                    trades.to_csv(batch.path("trades.csv"), index=False)
                return stats, nav, orders, trades

            full = (exits, index)
            st_base, nav_base, ord_base, tr_base = run_one("base", primary, full)
            nav_series[name] = nav_base

            # Verify E0_base_take matches R12 base to 1e-10
            if name == "E0_base_take":
                old_nav = pd.read_csv(PATH_DEST / "base/base_nav.csv", index_col=0, parse_dates=True)
                np.testing.assert_allclose(nav_base.nav, old_nav.nav, rtol=1e-10)

            # Stress suite
            run_one("early", early, full)
            run_one("impact10", primary, full, buy_impact=10)
            run_one("cost30", primary, full, slip=30)
            run_one("cap05", primary, full, participation=0.05)
            run_one("combined", early, full, participation=0.05, slip=30, buy_impact=10)
            run_one("capital5m", primary, full, capital=5_000_000)
            residual = primary.merge(minutes, on=KEY, how="left", validate="one_to_one")
            run_one("residual", residual, full, residual=True)

            # Trim top 1% highest-profit closed trades
            closed = tr_base.dropna(subset=["pnl"])
            top1 = closed.nlargest(int(np.ceil(len(closed) * 0.01)), "pnl")
            omitted = pd.MultiIndex.from_frame(primary[KEY]).isin(
                pd.MultiIndex.from_frame(top1[["entry", "ts_code"]].rename(columns={"entry": "date"}))
            )
            run_one("trim", primary[~omitted].reset_index(drop=True), full)

            # Independent 2026 & 2026-12
            p26 = make_picks([2026], 57, cfg)
            pdec = make_picks(["2026dec"], 57, cfg)
            run_one("2026", p26, recent[2026])
            run_one("2026dec", pdec, recent["2026dec"])

            # Disclosed-day removal audit: revert all 6 disclosed dates to K5_ml_exit core picks
            if cfg["deep_mode"] != "none":
                rev_full = pd.concat(
                    [primary[~primary.date.isin(DISCLOSED_DAYS)], base_core_full[base_core_full.date.isin(DISCLOSED_DAYS)]],
                    ignore_index=True,
                ).sort_values(["date", "position"]).reset_index(drop=True)
                run_one("undisclosed", rev_full, full)
                rev_26 = pd.concat(
                    [p26[~p26.date.isin(DISCLOSED_DAYS)], base_core_2026[base_core_2026.date.isin(DISCLOSED_DAYS)]],
                    ignore_index=True,
                ).sort_values(["date", "position"]).reset_index(drop=True)
                run_one("undisclosed_2026", rev_26, recent[2026])

            pd.DataFrame(rows).to_csv(batch.path("results.csv"), index=False)

        # Independent budget/cash/fill audit on saved files
        nav_loaded = pd.read_csv(folder / "base_nav.csv", index_col=0, parse_dates=True)
        verify(folder, nav_loaded)
        # Drawdown attribution
        merged = pd.read_csv(folder / "picks.csv", parse_dates=["date"]).merge(
            pd.read_csv(folder / "trades.csv", parse_dates=["entry"]).rename(columns={"entry": "date"}),
            on=KEY,
            how="left",
            validate="one_to_one",
        )
        parts = dd_attribution(nav_loaded, merged, exits)
        dd_rows.append({"variant": name, **dd_decompose(nav_loaded, parts)})
        all_rows.extend(rows)
        print(
            f"AUDITED {name:16s}: ann={st_base['annual']:.4%} dd={st_base['drawdown']:.4%} "
            f"sh={st_base['sharpe']:.3f} nav={nav_base.nav.iloc[-1]/1e6:.2f}x",
            flush=True,
        )

    # Paired bootstrap vs E0_base_take across full period and combined stress
    paired_rows = []
    if "E0_base_take" in nav_series:
        for scen in ("base", "combined", "early", "trim"):
            base_n = pd.read_csv(COMBINE_DIR / "E0_base_take" / f"{scen}_nav.csv", index_col=0, parse_dates=True)
            base_d = base_n.nav.pct_change().fillna(base_n.nav.iloc[0] / 1e6 - 1)
            for name in selected:
                if name == "E0_base_take":
                    continue
                cur_n = pd.read_csv(COMBINE_DIR / name / f"{scen}_nav.csv", index_col=0, parse_dates=True)
                cur_d = cur_n.nav.pct_change().fillna(cur_n.nav.iloc[0] / 1e6 - 1)
                paired_rows.append({"variant": name, "scenario": scen, **block_bootstrap_diff(cur_d, base_d)})

    with atomic_file_batch(COMBINE_DIR) as batch:
        pd.DataFrame(all_rows).to_csv(batch.path("comparison.csv"), index=False)
        pd.DataFrame(dd_rows).to_csv(batch.path("drawdowns.csv"), index=False)
        if paired_rows:
            pd.DataFrame(paired_rows).to_csv(batch.path("paired.csv"), index=False)
        plot_curves(selected, batch.path("comparison.png"))

    write_manifest()


def plot_curves(names, path):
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
    fig, (main, dd) = plt.subplots(2, 1, sharex=True, figsize=(11.5, 6.8), height_ratios=[2.1, 1])
    fig.subplots_adjust(left=0.09, right=0.97, top=0.84, bottom=0.12, hspace=0.13)
    fig.text(0.09, 0.93, "Attack Husky 第 17–21 轮：次日卖出模型与深低开甜区融合", weight="bold", fontsize=17, color="#163047")
    fig.text(
        0.09,
        0.88,
        "2021 年 1 月至 2026 年 11 月   100 万元连续复投 · 严格逐分钟 1% 容量（含 T+1/T+2/T+3）· 扣费滑点",
        color="#46596a",
    )
    palette = [
        ("K5_deep_sw20", "深低开甜区集成 + 卖出模型", "#c24722", 1.7),
        ("K5_deep_pay20", "DEV 胜出 · 深低开甜区 + 卖出模型", "#d9822b", 1.5),
        ("K5_ml_exit", "纯卖出升级（基准买单 + 卖出模型）", "#2e6fba", 1.45),
        ("K5_ens20_pos345", "低回撤均衡（独立深低开 + 分层限价）", "#048675", 1.55),
        ("E0_base_take", "上轮基准（原前五逆波动 + 旧卖法）", "#7c6ea3", 1.25),
    ]
    last_frame = None
    for key, label, color, lw in palette:
        if key not in names:
            continue
        frame = pd.read_csv(COMBINE_DIR / key / "base_nav.csv", index_col=0, parse_dates=True)
        last_frame = frame
        ann = (frame.nav.iloc[-1] / 1e6) ** (242 / len(frame)) - 1
        mdd = frame.drawdown.min()
        main.plot(
            frame.index,
            frame.nav / 1e6,
            label=f"{label}  ({frame.nav.iloc[-1]/1e6:.1f}x, 年化 {ann:.1%}, 回撤 {mdd:.1%})",
            color=color,
            lw=lw,
        )
        dd.plot(frame.index, frame.drawdown, color=color, lw=1.15)
    if last_frame is not None:
        main.plot(last_frame.index, last_frame.benchmark, label="中证 500", color="#69727c", ls="--", lw=1)
        main.legend(frameon=False, ncol=1, loc="upper left", fontsize=9.5)
        main.set_ylabel("净值（倍）")
        dd.set_ylabel("收盘回撤")
        dd.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
        dd.axhline(-0.1981, ls="--", color="#384655", lw=1, label="目标回撤 −19.81%")
        for ax in (main, dd):
            ax.grid(axis="y", lw=0.7, color="#dee5eb")
            ax.set_xlim(pd.Timestamp("2021-01-01"), last_frame.index[-1])
    fig.text(
        0.09,
        0.03,
        "下图虚线为 −19.81% 回撤目标。全部历史区间均已用于多轮探索，12 月 1–16 日单独核算。",
        color="#46596a",
        size=10,
    )
    fig.savefig(path, dpi=140)
    plt.close(fig)


def write_manifest():
    files = set()
    for parent, pattern in [
        (Path("scripts"), "attack_husky_*.py"),
        (Path("tests"), "attack_husky*.py"),
        (Path("docs/strategies/attack_husky"), "ROUND17*.md"),
    ]:
        files.update(parent.glob(pattern))
    for d in (EXIT_DIR, DEEP_DIR, COMBINE_DIR):
        if d.exists():
            files.update(p for p in d.rglob("*") if p.is_file() and p.name != "sha256.txt")
    with atomic_file_batch(COMBINE_DIR) as batch:
        batch.path("sha256.txt").write_text("".join(f"{file_sha256(p)}  {p}\n" for p in sorted(files)))
    print(f"Manifest written: {len(files)} files hashed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*")
    audit_all(parser.parse_args().names or None)
