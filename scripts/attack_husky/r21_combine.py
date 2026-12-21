"""R19–21. Combine standalone deep-low-open models, audited T+1/T+2 exits, and portfolio sizing."""

import argparse

import numpy as np
import pandas as pd

from scripts.attack_husky.r10_budget import DEV, allocate
from scripts.attack_husky.r19_deep import DEEP_DIR
from scripts.attack_husky.r17_exit import (
    AUDIT_DIR,
    EXIT_DIR,
    ExtendedMinuteBook,
    block_bootstrap_diff,
    load_sell_signals,
)
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r12_path import DEST as PATH_DEST
from scripts.attack_husky.r08_retention import limit_orders
from scripts.attack_husky.r05_sell import market
from scripts.attack_husky.r02_volume_audit import YEARS, comparison, reconcile
from scripts.attack_husky.r02_volume import report
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

COMBINE_DIR = PATH_DEST.parent / "r17_combine"

DISCLOSED_DAYS = [
    pd.Timestamp("2026-10-14"),
    pd.Timestamp("2026-10-15"),
    pd.Timestamp("2026-10-20"),
    pd.Timestamp("2026-11-06"),
    pd.Timestamp("2026-11-09"),
    pd.Timestamp("2026-12-15"),
]


class FullMinuteBook(ExtendedMinuteBook):
    """Unified minute book loading T+1 (path), T+2/T+3 (exit), and standalone deep bars."""

    def __init__(self, years):
        self.paths = {}
        from scripts.attack_husky.r05_sell import MINUTES

        for directory, prefix in [
            (PATH_DEST, "bars"),
            (EXIT_DIR, "bars_ext"),
            (DEEP_DIR, "bars_deep"),
            (AUDIT_DIR, "carry"),
            (AUDIT_DIR, "extended"),
            (AUDIT_DIR, "overflow"),
        ]:
            for year in years:
                path = directory / f"{prefix}{year}.duckdb"
                if not path.exists():
                    continue
                bars = read_frame(path).sort_values(KEY + ["minute"])
                if bars.empty:
                    continue
                first = bars.iloc[::MINUTES]
                if not (bars.minute.to_numpy().reshape(-1, MINUTES) == np.arange(MINUTES)).all():
                    raise ValueError(f"Minute grid incomplete in {path}")

                def matrix(field, frame=bars):
                    return frame[field].to_numpy(copy=True).reshape(-1, MINUTES)

                volume = matrix("vol")[:, :30].sum(axis=1)
                amount = matrix("amount")[:, :30].sum(axis=1)
                avg = np.divide(amount, volume, out=np.full(len(volume), np.nan), where=volume > 0)
                # Submit at most 1% of the last completed bar. Actual fills also face current volume/limits.
                prior_cap = np.zeros_like(matrix("cap"))
                prior_cap[:, 1:] = (matrix("vol")[:, :-1] // 10000) * 100
                capacity = np.minimum(prior_cap, matrix("cap"))
                paths = zip(matrix("close"), np.nan_to_num(matrix("vwap")), capacity, avg, strict=True)
                for key, item in zip(first[KEY].itertuples(index=False, name=None), paths, strict=True):
                    self.paths.setdefault(key, item)


def read_deep_pool(periods, cutoff):
    return pd.concat([read_frame(DEEP_DIR / f"pool{p}_{cutoff}.duckdb") for p in periods], ignore_index=True)


def build_portfolio(
    pool,
    *,
    k=5,
    deep_mode="none",
    deep_limit="pred15",
    sizing="inverse_vol",
    core_padding=0.015,
):
    """Construct strictly causal daily buy instructions from main Top-20 + standalone deep Top-5."""
    core = pool[pool.slot.gt(0)].sort_values(["date", "slot"]).copy()
    core["position"] = core.groupby("date").cumcount() + 1
    chosen = core[core.position.le(k)].copy()

    # Deep candidates: slot -11..-13 are confirmed (imbalance>0 & slope>0), -1..-5 are all top deep
    if deep_mode != "none":
        if deep_mode.startswith("all_"):
            dpool = pool[pool.slot.between(-5, -1)].copy()
        else:
            dpool = pool[pool.slot.between(-13, -11)].copy()

        # Ensemble score: combines uncensored standalone deep_ret with broad payoff prior
        dpool["ens_ret"] = 0.50 * dpool["deep_ret"] + 0.50 * dpool["payoff"]
        dpool["ens_sweet"] = 0.50 * dpool["deep_sweet_ret"] + 0.50 * dpool["payoff"]

        if "nojump" in deep_mode:
            dpool = dpool[dpool["deep_jump3"].lt(0.55) & dpool["deep_drift"].le(0.025)]
        elif "lowjump" in deep_mode:
            dpool = dpool[dpool["deep_jump3"].lt(0.40)]

        # Best deep candidate per day
        if "ret_only" in deep_mode:
            sort_col = "deep_ret"
        elif "ens_sweet" in deep_mode:
            sort_col = "ens_sweet"
        elif "sweet" in deep_mode:
            sort_col = "deep_sweet_ret"
        elif "payoff_only" in deep_mode:
            sort_col = "payoff"
        elif "abs" in deep_mode:
            sort_col = "deep_ret_abs"
        else:
            sort_col = "ens_ret"

        dpool = dpool.sort_values(["date", sort_col, "ts_code"], ascending=[True, False, True])
        top_deep = dpool.groupby("date").head(1).copy()

        if "sleeve" in deep_mode:
            # Dedicated sleeve: add top_deep when deep_ret_abs > 0.004, drop k-th core stock
            qual = top_deep[top_deep["deep_ret_abs"].gt(0.004)].copy()
            qual["position"] = k
            keep = ~chosen.position.eq(k) | ~chosen.date.isin(qual.date)
            chosen = pd.concat([chosen[keep], qual], ignore_index=True).sort_values(["date", "position"])
        elif "2slot" in deep_mode:
            # Allow up to 2 deep replacements for slots k-1 and k
            top2 = dpool.groupby("date").head(2).copy()
            top2["drank"] = top2.groupby("date").cumcount() + 1
            for drank, pos in [(1, k), (2, k - 1)]:
                if pos < 2:
                    continue
                cand = top2[top2["drank"].eq(drank)].copy()
                ref = chosen.loc[chosen.position.eq(pos)].set_index("date").payoff
                margin = 0.005 if drank == 1 else 0.010
                better = cand["ens_ret"] > cand.date.map(ref) + margin
                rep = cand[better].assign(position=pos)
                keep = ~chosen.position.eq(pos) | ~chosen.date.isin(rep.date)
                chosen = pd.concat([chosen[keep], rep], ignore_index=True)
            chosen = chosen.sort_values(["date", "position"])
        else:
            # Replace k-th slot when deep beats k-th core payoff by margin
            ref = chosen.loc[chosen.position.eq(k)].set_index("date").payoff
            margin = 0.003 if "loose" in deep_mode else 0.005
            metric = sort_col
            better = top_deep[metric] > top_deep.date.map(ref) + margin
            rep = top_deep[better].assign(position=k)
            keep = ~chosen.position.eq(k) | ~chosen.date.isin(rep.date)
            chosen = pd.concat([chosen[keep], rep], ignore_index=True).sort_values(["date", "position"])

    # Limit pricing: core uses pred_price * (1 + core_padding); deep uses deep_limit rule
    orders = limit_orders(chosen, core_padding)
    is_deep = orders.slot.lt(0)
    if is_deep.any():
        if deep_limit == "ind20":
            q = np.floor(orders.indicative * 1.020 * 100 + 1e-7) / 100
            orders.loc[is_deep, "limit"] = np.minimum(chosen.loc[is_deep, "limit"], q[is_deep])
        elif deep_limit == "ind25":
            q = np.floor(orders.indicative * 1.025 * 100 + 1e-7) / 100
            orders.loc[is_deep, "limit"] = np.minimum(chosen.loc[is_deep, "limit"], q[is_deep])
        elif deep_limit == "ind30":
            q = np.floor(orders.indicative * 1.030 * 100 + 1e-7) / 100
            orders.loc[is_deep, "limit"] = np.minimum(chosen.loc[is_deep, "limit"], q[is_deep])
        elif deep_limit == "q80":
            q = np.floor(orders.indicative * (1 + orders.deep_q80) * 100 + 1e-7) / 100
            orders.loc[is_deep, "limit"] = np.minimum(chosen.loc[is_deep, "limit"], q[is_deep])
        elif deep_limit == "wide":
            orders.loc[is_deep, "limit"] = chosen.loc[is_deep, "limit"]
        elif deep_limit == "pred15":
            pass
        else:
            raise ValueError(f"Unknown deep_limit: {deep_limit}")

    # Budget sizing (each stock capped at 34% of daily batch = 17% of NAV; deep optionally capped at 20%)
    if sizing == "equal":
        sized = allocate(orders, "equal")
    elif sizing == "inverse_vol":
        sized = allocate(orders, "inverse_vol")
    elif sizing == "rank_inv_vol":
        # Mild conviction tilt (top ranks get slightly more weight) * inverse volatility
        sized = orders.copy()
        vol = sized.volatility.clip(0.015, 0.10).fillna(0.05)
        rank_w = (k + 1.5 - sized.position).clip(lower=1.0)
        w = rank_w / vol
        sized["budget_fraction"] = (w / w.groupby(sized.date).transform("sum")).clip(upper=0.34)
        sized["budget_cap"] = np.inf
    elif sizing == "rank_equal":
        sized = orders.copy()
        rank_w = (k + 1.5 - sized.position).clip(lower=1.0)
        sized["budget_fraction"] = (rank_w / rank_w.groupby(sized.date).transform("sum")).clip(upper=0.34)
        sized["budget_cap"] = np.inf
    elif sizing == "deep_cap15":
        sized = allocate(orders, "inverse_vol")
        is_d = sized.slot.lt(0)
        sized.loc[is_d, "budget_fraction"] = sized.loc[is_d, "budget_fraction"].clip(upper=0.18)
    else:
        raise ValueError(f"Unknown sizing: {sizing}")

    return sized.reset_index(drop=True)


def run_variant(picks, exit_method, book, exits, index, forecasts=None, early_forecasts=None, count=5,
                *, adjust_target=None, **options):
    plan = book.plan(exit_method, picks, index, forecasts=forecasts, early_forecasts=early_forecasts,
                     strict=True, adjust_target=adjust_target)
    stats, nav, orders, trades = report(
        picks, exits, index, sell_plan=plan, stale_days=20, count=count, weighted=True, **options
    )
    capital = options.get("capital", 1_000_000)
    if (orders.shares < 0).any():
        raise ArithmeticError("Negative fill shares detected")
    reconcile(orders, nav, capital, trades)
    stats.update(comparison(nav, index, capital))
    buys = orders[orders.side.eq("buy")].copy()
    buys["spent"] = buys.gross + buys.fees
    previous = nav.shift(1).fillna(capital)
    budget = np.minimum(previous.nav / 2, previous.cash)
    if (buys.spent.groupby(buys.date).sum() > budget.reindex(buys.date.unique()) + 1e-6).any():
        raise ArithmeticError("Bought beyond half NAV or available opening cash")
    years = nav.nav.groupby(nav.index.year).last()
    returns = years / years.shift(1).fillna(capital) - 1
    stats.update({f"y{y}": v for y, v in returns.items()})
    stats["score"] = stats["annual"] + stats["drawdown"] + 0.5 * returns.min()
    stats["calmar"] = stats["annual"] / abs(stats["drawdown"]) if stats["drawdown"] < 0 else np.nan
    stats["sell_slices"] = orders.attrs["sell_slices"]
    stats["missing_path_days"] = len(plan.missing_keys)
    stats["deep_orders"] = int(picks.slot.lt(0).sum())
    return stats, nav, orders, trades


def compare_deep_dev(exit_method="take"):
    """R19–20. Compare standalone deep-low-open integration on DEV (2022–2025)."""
    exits, index = market(DEV)
    book = FullMinuteBook(YEARS)
    pool = read_deep_pool(DEV, 57)
    fc, efc = load_sell_signals()

    configs = [
        ("base", dict(k=5, deep_mode="none", deep_limit="pred15", sizing="inverse_vol")),
        ("d_rep_pred15", dict(k=5, deep_mode="conf_ens", deep_limit="pred15", sizing="inverse_vol")),
        ("d_rep_ind25", dict(k=5, deep_mode="conf_ens", deep_limit="ind25", sizing="inverse_vol")),
        ("d_rep_ind30", dict(k=5, deep_mode="conf_ens", deep_limit="ind30", sizing="inverse_vol")),
        ("d_rep_ind20", dict(k=5, deep_mode="conf_ens", deep_limit="ind20", sizing="inverse_vol")),
        ("d_rep_q80", dict(k=5, deep_mode="conf_ens", deep_limit="q80", sizing="inverse_vol")),
        ("d_rep_wide", dict(k=5, deep_mode="conf_ens", deep_limit="wide", sizing="inverse_vol")),
        ("d_nojump_ind25", dict(k=5, deep_mode="conf_nojump", deep_limit="ind25", sizing="inverse_vol")),
        ("d_nojump_pred15", dict(k=5, deep_mode="conf_nojump", deep_limit="pred15", sizing="inverse_vol")),
        ("d_lowjump_ind25", dict(k=5, deep_mode="conf_lowjump", deep_limit="ind25", sizing="inverse_vol")),
        ("d_sweet_ind25", dict(k=5, deep_mode="conf_sweet_nojump", deep_limit="ind25", sizing="inverse_vol")),
        ("d_ret_only_ind25", dict(k=5, deep_mode="conf_ret_only_nojump", deep_limit="ind25", sizing="inverse_vol")),
        ("d_all_nojump_ind25", dict(k=5, deep_mode="all_nojump", deep_limit="ind25", sizing="inverse_vol")),
        ("d_2slot_nojump", dict(k=5, deep_mode="conf_2slot_nojump", deep_limit="ind25", sizing="inverse_vol")),
        ("d_sleeve_ind25", dict(k=5, deep_mode="conf_sleeve_nojump", deep_limit="ind25", sizing="deep_cap15")),
    ]

    rows = []
    base_daily = None
    for name, cfg in configs:
        picks = build_portfolio(pool, **cfg)
        stats, nav, _, _ = run_variant(picks, exit_method, book, exits, index, forecasts=fc, early_forecasts=efc, count=cfg["k"])
        daily = nav.nav.pct_change().fillna(nav.nav.iloc[0] / 1e6 - 1)
        if base_daily is None:
            base_daily = daily
        boot = block_bootstrap_diff(daily, base_daily)
        rows.append({"variant": name, "exit": exit_method, **stats, **boot})
        print(
            f"[{exit_method}] {name:20s} DEV: ann={stats['annual']:.4%} dd={stats['drawdown']:.4%} "
            f"sh={stats['sharpe']:.3f} cal={stats['calmar']:.2f} deep={stats['deep_orders']:3d} "
            f"t={boot['t_stat']:+.2f} CI=[{boot['ci_lo_bp']:+.2f},{boot['ci_hi_bp']:+.2f}]",
            flush=True,
        )
    table = pd.DataFrame(rows).sort_values("score", ascending=False)
    with atomic_file_batch(COMBINE_DIR) as batch:
        table.to_csv(batch.path(f"deep_dev_{exit_method}.csv"), index=False)


def compare_r21_dev(best_exit="ml_sell_t2late", best_deep="conf_ens", best_lim="ind20"):
    """R21. Test K=3/4/5, deep replacement variants, and sizing with winning exit on DEV."""
    exits, index = market(DEV)
    book = FullMinuteBook(YEARS)
    pool = read_deep_pool(DEV, 57)
    fc, efc = load_sell_signals()

    configs = [
        ("E0_base_take", "take", dict(k=5, deep_mode="none", deep_limit="pred15", sizing="inverse_vol")),
        ("K5_exit_only", best_exit, dict(k=5, deep_mode="none", deep_limit="pred15", sizing="inverse_vol")),
        ("K5_deep_ens20", best_exit, dict(k=5, deep_mode="conf_ens", deep_limit="ind20", sizing="inverse_vol")),
        ("K5_deep_sw20", best_exit, dict(k=5, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="inverse_vol")),
        ("K5_deep_pay20", best_exit, dict(k=5, deep_mode="conf_payoff_only", deep_limit="ind20", sizing="inverse_vol")),
        ("K5_rank_inv", best_exit, dict(k=5, deep_mode="none", deep_limit="pred15", sizing="rank_inv_vol")),
        ("K5_rank_d20", best_exit, dict(k=5, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="rank_inv_vol")),
        ("K4_exit_only", best_exit, dict(k=4, deep_mode="none", deep_limit="pred15", sizing="inverse_vol")),
        ("K4_deep_ens20", best_exit, dict(k=4, deep_mode="conf_ens", deep_limit="ind20", sizing="inverse_vol")),
        ("K4_deep_sw20", best_exit, dict(k=4, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="inverse_vol")),
        ("K4_deep_pay20", best_exit, dict(k=4, deep_mode="conf_payoff_only", deep_limit="ind20", sizing="inverse_vol")),
        ("K4_rank_inv", best_exit, dict(k=4, deep_mode="none", deep_limit="pred15", sizing="rank_inv_vol")),
        ("K4_rank_d20", best_exit, dict(k=4, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="rank_inv_vol")),
        ("K3_exit_eq", best_exit, dict(k=3, deep_mode="none", deep_limit="pred15", sizing="equal")),
        ("K3_exit_inv", best_exit, dict(k=3, deep_mode="none", deep_limit="pred15", sizing="inverse_vol")),
        ("K3_deep_sw20", best_exit, dict(k=3, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="inverse_vol")),
    ]

    rows = []
    base_daily = None
    for name, ex_m, cfg in configs:
        picks = build_portfolio(pool, **cfg)
        stats, nav, _, _ = run_variant(picks, ex_m, book, exits, index, forecasts=fc, early_forecasts=efc, count=cfg["k"])
        daily = nav.nav.pct_change().fillna(nav.nav.iloc[0] / 1e6 - 1)
        if base_daily is None:
            base_daily = daily
        boot = block_bootstrap_diff(daily, base_daily)
        rows.append({"variant": name, "exit": ex_m, **cfg, **stats, **boot})
        print(
            f"{name:16s} DEV: ann={stats['annual']:.4%} dd={stats['drawdown']:.4%} "
            f"sh={stats['sharpe']:.3f} cal={stats['calmar']:.2f} score={stats['score']:.4f} "
            f"t={boot['t_stat']:+.2f} CI=[{boot['ci_lo_bp']:+.2f},{boot['ci_hi_bp']:+.2f}]",
            flush=True,
        )
    table = pd.DataFrame(rows).sort_values("score", ascending=False)
    with atomic_file_batch(COMBINE_DIR) as batch:
        table.to_csv(batch.path("r21_dev.csv"), index=False)


def evaluate_r21_full():
    """Evaluate top pre-registered R21 candidates on FULL (2021-2026-11) and 2026-12."""
    exits, index = market(YEARS)
    exits_dec, index_dec = market([2026], dec=True)
    book = FullMinuteBook(YEARS)
    pool = read_deep_pool(YEARS, 57)
    pool_dec = read_deep_pool(["2026dec"], 57)
    fc, efc = load_sell_signals()

    configs = [
        ("E0_base_take", "take", dict(k=5, deep_mode="none", deep_limit="pred15", sizing="inverse_vol")),
        ("K5_exit_only", "ml_sell_t2late", dict(k=5, deep_mode="none", deep_limit="pred15", sizing="inverse_vol")),
        ("K5_deep_ens20", "ml_sell_t2late", dict(k=5, deep_mode="conf_ens", deep_limit="ind20", sizing="inverse_vol")),
        ("K5_deep_sw20", "ml_sell_t2late", dict(k=5, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="inverse_vol")),
        ("K5_deep_pay20", "ml_sell_t2late", dict(k=5, deep_mode="conf_payoff_only", deep_limit="ind20", sizing="inverse_vol")),
        ("K5_rank_inv", "ml_sell_t2late", dict(k=5, deep_mode="none", deep_limit="pred15", sizing="rank_inv_vol")),
        ("K5_rank_d20", "ml_sell_t2late", dict(k=5, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="rank_inv_vol")),
        ("K4_exit_only", "ml_sell_t2late", dict(k=4, deep_mode="none", deep_limit="pred15", sizing="inverse_vol")),
        ("K4_deep_sw20", "ml_sell_t2late", dict(k=4, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="inverse_vol")),
        ("K4_rank_inv", "ml_sell_t2late", dict(k=4, deep_mode="none", deep_limit="pred15", sizing="rank_inv_vol")),
        ("K4_rank_d20", "ml_sell_t2late", dict(k=4, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="rank_inv_vol")),
        ("K3_exit_eq", "ml_sell_t2late", dict(k=3, deep_mode="none", deep_limit="pred15", sizing="equal")),
        ("K3_exit_inv", "ml_sell_t2late", dict(k=3, deep_mode="none", deep_limit="pred15", sizing="inverse_vol")),
        ("K3_deep_sw20", "ml_sell_t2late", dict(k=3, deep_mode="conf_ens_sweet", deep_limit="ind20", sizing="inverse_vol")),
    ]

    rows = []
    base_daily = None
    for name, ex_m, cfg in configs:
        picks = build_portfolio(pool, **cfg)
        stats, nav, _, _ = run_variant(picks, ex_m, book, exits, index, forecasts=fc, early_forecasts=efc, count=cfg["k"])
        daily = nav.nav.pct_change().fillna(nav.nav.iloc[0] / 1e6 - 1)
        if base_daily is None:
            base_daily = daily
        boot = block_bootstrap_diff(daily, base_daily)
        picks_dec = build_portfolio(pool_dec, **cfg)
        dec_plan = book.plan(ex_m, picks_dec, index_dec, forecasts=fc, early_forecasts=efc)
        dec_stats, dec_nav, dec_orders, dec_trades = report(
            picks_dec, exits_dec, index_dec, sell_plan=dec_plan, stale_days=20, count=cfg["k"], weighted=True
        )
        reconcile(dec_orders, dec_nav, 1_000_000, dec_trades)
        rows.append({"variant": name, "exit": ex_m, **cfg, **stats, **boot, "dec_net": dec_stats["net"]})
        print(
            f"{name:16s} FULL: ann={stats['annual']:.4%} dd={stats['drawdown']:.4%} "
            f"sh={stats['sharpe']:.3f} cal={stats['calmar']:.2f} nav={nav.nav.iloc[-1]/1e6:6.2f}x "
            f"t={boot['t_stat']:+.2f} CI=[{boot['ci_lo_bp']:+.2f},{boot['ci_hi_bp']:+.2f}] dec={dec_stats['net']:+.2%}",
            flush=True,
        )
    with atomic_file_batch(COMBINE_DIR) as batch:
        pd.DataFrame(rows).to_csv(batch.path("r21_full.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["deep_dev", "r21_dev", "r21_full"])
    parser.add_argument("--exit", default="ml_sell_t2late")
    parser.add_argument("--deep", default="conf_ens_sweet")
    parser.add_argument("--lim", default="ind20")
    ns = parser.parse_args()
    if ns.stage == "deep_dev":
        compare_deep_dev(ns.exit)
    elif ns.stage == "r21_dev":
        compare_r21_dev(ns.exit, ns.deep, ns.lim)
    elif ns.stage == "r21_full":
        evaluate_r21_full()
