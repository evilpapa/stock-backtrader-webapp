"""R22. Corrected full stress audit, disclosed-day removal, drawdown attribution, and plotting for R17–21."""

import argparse
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import PercentFormatter

from scripts.attack_husky.r21_combine import (
    DISCLOSED_DAYS,
    FullMinuteBook,
    build_portfolio,
    read_deep_pool,
    run_variant,
)
from scripts.attack_husky.r19_deep import DEEP_DIR
from scripts.attack_husky.r17_exit import (
    AUDIT_DIR,
    EXIT_DIR,
    block_bootstrap_diff,
    load_sell_signals,
)
from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r12_path import DEST as PATH_DEST
from scripts.attack_husky.r16_path_review import attribution as dd_attribution
from scripts.attack_husky.r16_path_review import drawdown as dd_decompose
from scripts.attack_husky.r04_repair_bars import minute_paths
from scripts.attack_husky.r11_retention_review import verify
from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r02_volume_audit import YEARS
from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import file_sha256, read_frame, write_frame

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


def carry_paths(years):
    """Add T+4 and later paths for the fixed shortlist, including the 54s stress case."""
    periods = [*YEARS, "2026dec"]
    pool = pd.concat([read_deep_pool(periods, cutoff) for cutoff in (54, 57)])
    picks = pool.loc[pool.slot.between(1, 5) | pool.slot.le(-11), KEY].drop_duplicates()
    calendar = benchmark().index.to_series()
    wanted = pd.concat([picks.assign(date=picks.date.map(calendar.shift(-i))) for i in range(4, 16)])
    for year in years:
        subset = wanted.loc[wanted.date.dt.year.eq(year)].drop_duplicates()
        bars = minute_paths(year, subset)
        bars = bars.loc[bars.groupby(KEY).minute.transform("size").eq(229)]
        write_frame(AUDIT_DIR / f"carry{year}.duckdb", bars)
        print(year, len(subset), len(bars) // 229, flush=True)


def extend_carry(years):
    """Preload thinly traded stocks beyond T+15. These data only determine cache coverage."""
    periods = [*YEARS, "2026dec"]
    pool = pd.concat([read_deep_pool(periods, cutoff) for cutoff in (54, 57)])
    picks = pool.loc[pool.slot.between(1, 5) | pool.slot.le(-11), KEY + ["lots"]].drop_duplicates(KEY)
    capacity = []
    for year in YEARS:
        bars = read_frame(AUDIT_DIR / f"carry{year}.duckdb", columns=KEY + ["minute", "cap", "vol"])
        available = np.minimum(bars.cap, (bars.vol.shift() // 10000) * 100)
        bars["usable"] = available.where(bars.minute.ge(31) & available.ge(200), 0)
        capacity.append(bars.groupby(KEY).usable.sum())
    calendar = benchmark().index.to_series()
    total = pd.concat(capacity)
    available = np.zeros(len(picks))
    for i in range(4, 16):
        keys = pd.MultiIndex.from_arrays([picks.date.map(calendar.shift(-i)), picks.ts_code])
        available += total.reindex(keys).fillna(0).to_numpy()
    thin = picks.loc[available < 20 * picks.lots.fillna(0) + 1000, KEY]
    wanted = pd.concat([thin.assign(date=thin.date.map(calendar.shift(-i))) for i in range(16, 91)])
    for year in years:
        subset = wanted.loc[wanted.date.dt.year.eq(year)].drop_duplicates()
        paths = minute_paths(year, subset)
        complete = paths.groupby(KEY).minute.transform("size").eq(229)
        write_frame(AUDIT_DIR / f"extended{year}.duckdb", paths.loc[complete])
        print(year, len(subset), int(complete.sum() // 229), flush=True)


def fill_gaps(years):
    """Materialize later exits encountered by the strict replay; never change a pick or signal."""
    files = sorted(AUDIT_DIR.glob("missing_*.duckdb"))
    if not files:
        return
    wanted = pd.concat([read_frame(path) for path in files]).drop_duplicates()
    for year in years:
        keys = wanted.loc[wanted.date.dt.year.eq(year)]
        if keys.empty:
            continue
        path = AUDIT_DIR / f"overflow{year}.duckdb"
        bars = minute_paths(year, keys)
        complete = bars.groupby(KEY).minute.transform("size").eq(229)
        bars = bars.loc[complete]
        if path.exists():
            bars = pd.concat([read_frame(path), bars]).drop_duplicates(KEY + ["minute"])
        write_frame(path, bars)
        print(year, len(keys), int(complete.sum() // 229), flush=True)


def audit_all(names=None):
    selected = names or list(CANDIDATES.keys())
    book = FullMinuteBook(YEARS)
    exits, index = market(YEARS)
    recent = {2026: market([2026]), "2026dec": market([2026], True)}
    signals = {cutoff: load_sell_signals(AUDIT_DIR, cutoff) for cutoff in (54, 57)}
    if any(fc is None for fc, _ in signals.values()):
        raise FileNotFoundError("Run scripts.attack_husky.r17_exit train first")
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
        folder = AUDIT_DIR / name
        primary = make_picks(YEARS, 57, cfg)
        early = make_picks(YEARS, 54, cfg)
        rows = []

        with atomic_file_batch(folder) as batch:

            def run_one(scenario, picks, mkt, *, cfg=cfg, name=name, rows=rows, batch=batch, **options):
                cutoff = 54 if scenario in ("early", "combined") else 57
                fc, efc = signals[cutoff]
                stats, nav, orders, trades = run_variant(
                    picks,
                    cfg["exit"],
                    book,
                    *mkt,
                    forecasts=fc,
                    early_forecasts=efc,
                    count=cfg["k"],
                    commission_rate=0.0000854,
                    **options,
                )
                if cfg["exit"] != "take":
                    trades_with_slot = trades.merge(picks[KEY + ["slot"]], left_on=["entry", "ts_code"], right_on=KEY)
                    next_day = trades_with_slot.entry.map(dict(zip(mkt[1].index, mkt[1].index[1:])))
                    eligible = next_day.dt.year.ge(2022)
                    absent = [not np.isfinite(fc.get(key, np.nan)) for key in zip(next_day, trades_with_slot.ts_code)]
                    stats["deep_forecasts_expected"] = int((eligible & trades_with_slot.slot.lt(0)).sum())
                    stats["missing_forecasts"] = int((eligible & np.asarray(absent)).sum())
                    if stats["missing_forecasts"]:
                        raise ValueError(f"Missing sell forecasts: {name} {scenario}")
                if stats["missing_path_days"]:
                    gaps = pd.DataFrame(book.missing_keys, columns=KEY).drop_duplicates()
                    write_frame(AUDIT_DIR / f"missing_{name}_{scenario}.duckdb", gaps)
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
            st_base, nav_base, _, tr_base = run_one("base", primary, full)
            nav_series[name] = nav_base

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
        verify(folder, nav_loaded, commission_rate=0.0000854)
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

    if any(row["missing_path_days"] for row in all_rows):
        raise RuntimeError("Incomplete minute paths. Run --fill 2021 2022 2023 2024 2025 2026 then repeat.")

    # Paired bootstrap vs E0_base_take across full period and combined stress
    paired_rows = []
    if "E0_base_take" in nav_series:
        for scen in ("base", "combined", "early", "trim"):
            base_n = pd.read_csv(AUDIT_DIR / "E0_base_take" / f"{scen}_nav.csv", index_col=0, parse_dates=True)
            base_d = base_n.nav.pct_change().fillna(base_n.nav.iloc[0] / 1e6 - 1)
            for name in selected:
                if name == "E0_base_take":
                    continue
                cur_n = pd.read_csv(AUDIT_DIR / name / f"{scen}_nav.csv", index_col=0, parse_dates=True)
                cur_d = cur_n.nav.pct_change().fillna(cur_n.nav.iloc[0] / 1e6 - 1)
                paired_rows.append({"variant": name, "scenario": scen, **block_bootstrap_diff(cur_d, base_d)})

    with atomic_file_batch(AUDIT_DIR) as batch:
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
    fig.text(0.09, 0.93, "Attack Husky 第 22 轮  ·  逐笔计费与次日卖出复核", weight="bold", fontsize=17, color="#163047")
    fig.text(
        0.09,
        0.88,
        "2021 年 1 月至 2026 年 11 月   100 万元连续复投 · 每单最低佣金 5 元 · 分钟容量 1% · 卖出滑点 15 bp",
        color="#46596a",
    )
    palette = [
        ("K5_deep_sw20", "深低开甜区集成 + 卖出模型", "#c24722", 1.7),
        ("K5_deep_pay20", "深低开按预期收益替补 + 卖出模型", "#d9822b", 1.5),
        ("K5_deep_ens20", "深低开集成", "#8753a4", 1.3),
        ("K5_ml_exit", "纯卖出升级（基准买单 + 卖出模型）", "#2e6fba", 1.45),
        ("K5_ens20_pos345", "低回撤均衡（独立深低开 + 分层限价）", "#048675", 1.55),
        ("E0_base_take", "上轮基准（原前五逆波动 + 旧卖法）", "#7c6ea3", 1.25),
    ]
    last_frame = None
    for key, label, color, lw in palette:
        if key not in names:
            continue
        frame = pd.read_csv(AUDIT_DIR / key / "base_nav.csv", index_col=0, parse_dates=True)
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
    files = {Path("src/trading/execution.py"), Path("src/utils/attack_husky_results.py"),
             Path("src/datahub/intraday_windows.py"), Path("src/frames/strategy_pages.py")}
    files.update([Path("src/datahub/normalizer.py"), Path("src/datahub/providers/xtquant.py")])
    files.update(Path("deploy/systemd/attack-husky").glob("attack-husky-*.service"))
    for parent, pattern in [
        (Path("scripts"), "attack_husky_*.py"),
        (Path("scripts/attack_husky"), "*.py"),
        (Path("tests"), "attack_husky*.py"),
        (Path("docs/strategies/attack_husky"), "ROUND22*.md"),
    ]:
        files.update(parent.glob(pattern))
    files.update([Path("src/utils/attack_husky_live.py"),
                  Path("data/micro_cap_timing_plus/reference/index_000905.SH.duckdb"), ROOT / "hot.duckdb"])
    for folder, pattern in [(PATH_DEST, "bars*.duckdb"), (ROOT, "exits*.duckdb"), (CACHE, "minute*.duckdb")]:
        files.update(folder.glob(pattern))
    for d in (EXIT_DIR, DEEP_DIR, AUDIT_DIR):
        if d.exists():
            files.update(p for p in d.rglob("*") if p.is_file() and p.name != "sha256.txt" and not p.name.startswith("missing_"))
    with atomic_file_batch(AUDIT_DIR) as batch:
        batch.path("sha256.txt").write_text("".join(f"{file_sha256(p)}  {p}\n" for p in sorted(files)))
    print(f"Manifest written: {len(files)} files hashed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*")
    parser.add_argument("--carry", type=int, nargs="+")
    parser.add_argument("--extend", type=int, nargs="+")
    parser.add_argument("--fill", type=int, nargs="+")
    args = parser.parse_args()
    if args.carry:
        carry_paths(args.carry)
    elif args.extend:
        extend_carry(args.extend)
    elif args.fill:
        fill_gaps(args.fill)
    else:
        audit_all(args.names or None)
