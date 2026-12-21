"""R19–20. Standalone uncensored deep-low-open LightGBM models with in-pool ranks and drift protection."""

import argparse
from itertools import pairwise
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky_execution import labels
from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r12_path import DEEP, enrich
from scripts.attack_husky.r12_path import DEST as PATH_DEST
from scripts.attack_husky.r12_path import FEATURES as BASE_FEATURES
from scripts.attack_husky.r08_retention import predictions
from scripts.attack_husky.r05_sell import MINUTES
from scripts.attack_husky.r02_volume_audit import YEARS
from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from scripts.attack_husky.r02_volume_model import candidates
from scripts.attack_husky.r01_research import select
from scripts.attack_husky.r02_volume import load_period, volume_scores
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame
from src.datahub.intraday_windows import execution_bars

DEEP_DIR = ROOT.parent / "deep"

IN_POOL_RANK_COLS = [
    "free_intensity",
    "typical_intensity",
    "ratio",
    "slope",
    "imbalance",
    "limit_count",
    "r10",
    "r1",
    "gap",
    "worst_gap",
    "recovery51",
    "late_flow",
    "tail_volume",
    "pressure_end",
    "ticks",
    "turn_f",
]

DEEP_EXTRA_FEATURES = [f"dp_{c}_r" for c in IN_POOL_RANK_COLS] + [
    "dp_was_floor",
    "dp_lift_floor",
    "dp_slope_imb",
    "dp_ratio_imb",
    "dp_flow_pres",
    "dp_hype_drop",
    "dp_free_imb",
    "dp_rec_uw",
    "dp_count",
]

DEEP_FEATURES = BASE_FEATURES + DEEP_EXTRA_FEATURES


def add_deep_features(deep_df):
    """Compute strictly causal deep-pool-only cross-sectional ranks and microstructure interactions."""
    df = deep_df.copy()
    by_day = df.groupby("date")
    for col in IN_POOL_RANK_COLS:
        if col in df.columns:
            df[f"dp_{col}_r"] = by_day[col].rank(pct=True)
        else:
            df[f"dp_{col}_r"] = np.nan
    board20 = df["board20"].astype(bool) if "board20" in df.columns else df.ts_code.str.startswith(("30", "688"))
    floor_gap = np.where(board20, -0.195, -0.095)
    df["dp_was_floor"] = (df["worst_gap"] <= floor_gap).astype(float)
    df["dp_lift_floor"] = df["gap"] - np.where(board20, -0.20, -0.10)
    df["dp_slope_imb"] = df["slope"] * df["imbalance"]
    df["dp_ratio_imb"] = np.log1p(df["ratio"].clip(lower=0)) * df["imbalance"]
    df["dp_flow_pres"] = df["late_flow"] * df["pressure_end"]
    df["dp_hype_drop"] = df["limit_count"] * (-df["r1"].clip(upper=0))
    df["dp_free_imb"] = np.log1p(df["free_intensity"].clip(lower=0)) * df["imbalance"]
    df["dp_rec_uw"] = df["recovery51"] * df["underwater"]
    df["dp_count"] = by_day["gap"].transform("size").astype(float)
    return df.replace([np.inf, -np.inf], np.nan)


def build_train(year, dest=DEEP_DIR):
    """Build uncensored deep-low-open training partition (wide_limit, gap < -3% only)."""
    panel, exits, index = load_period(year)
    full = enrich(trajectory_safe(candidates(panel), load_period(year, 54)[0]), year)
    deep = deep_labels(full, exits, index)
    write_frame(dest / f"train{year}.duckdb", deep)
    print(
        f"deep train {year}: n={len(deep)}, filled={int(deep.filled.sum())} ({deep.filled.mean():.1%}), "
        f"mean_raw={deep.deep_ret_raw.mean():+.4%}, jump3={deep.deep_jump3.mean():.1%}",
        flush=True,
    )


def deep_labels(full, exits, index):
    deep = full.loc[full.gap.lt(DEEP)].copy().reset_index(drop=True)
    deep = add_deep_features(deep)

    # IMPORTANT: Fix Defect A! Keep original wide_limit = min(ceiling, floor(pre_close*1.03))
    # Do NOT cap limit at indicative * 1.03, which censored 9,191 (12.8%) deep samples!
    exits_copy = exits.copy()
    exits_copy.loc[exits_copy.fast, "weight"] = 1.0
    labels(deep, exits_copy, index)

    deep["end_date"] = deep.date.map(dict(pairwise(index.index)))
    future = exits_copy.reindex(pd.MultiIndex.from_arrays([deep.end_date, deep.ts_code])).reset_index(drop=True)
    overnight = future.open / future.pre_close - 1

    # Uncensored targets (keep NaN where genuinely unfilled/no auction, never force to 0!)
    deep["deep_drift"] = (deep.auction / deep.indicative - 1).where(deep.auction.gt(0) & deep.indicative.gt(0))
    deep["deep_jump2"] = deep.deep_drift.gt(0.02).astype(float).where(deep.deep_drift.notna())
    deep["deep_jump3"] = deep.deep_drift.gt(0.03).astype(float).where(deep.deep_drift.notna())
    deep["deep_loss"] = overnight.lt(-0.02).astype(float).where(overnight.notna())

    raw_net = deep.label.fillna(-0.10).where(deep.filled)
    deep["deep_ret_raw"] = raw_net
    deep["deep_ret_abs"] = raw_net.clip(-0.15, 0.15)
    deep["deep_ret"] = deep.deep_ret_abs - deep.deep_ret_abs.groupby(deep.date).transform("mean")

    # Also compute sweet-spot net return (if drift > 2.5% rejected => 0, else realized return)
    sweet_filled = deep.filled & deep.deep_drift.le(0.025)
    sweet_net = raw_net.where(sweet_filled, 0.0).clip(-0.15, 0.15)
    deep["deep_sweet_ret"] = sweet_net - sweet_net.groupby(deep.date).transform("mean")

    keep = KEY + DEEP_FEATURES + [
        "end_date",
        "filled",
        "deep_ret_raw",
        "deep_ret_abs",
        "deep_ret",
        "deep_sweet_ret",
        "deep_drift",
        "deep_jump2",
        "deep_jump3",
        "deep_loss",
    ]
    return deep[keep]


def trajectory_safe(pool, earlier):
    from scripts.attack_husky.r04_repair import trajectory

    return trajectory(pool, earlier)


def fit_models(year, dest=DEEP_DIR):
    """Train standalone deep-low-open LightGBM models on strictly prior years (< year-01-01)."""
    data = pd.concat(
        [read_frame(dest / f"train{y}.duckdb") for y in range(max(2020, year - 5), year)],
        ignore_index=True,
    )
    fit_sample(year, data, dest)


def fit_sample(year, data, dest):
    if not data.end_date.lt(pd.Timestamp(year, 1, 1)).all():
        raise ValueError("Unsettled training label in deep model")

    base_params = {
        "num_threads": 4,
        "num_leaves": 15,
        "min_data_in_leaf": 80,
        "learning_rate": 0.045,
        "feature_fraction": 0.75,
        "bagging_fraction": 0.85,
        "bagging_freq": 1,
        "lambda_l2": 5.0,
        "seed": 42,
        "deterministic": True,
        "force_col_wise": True,
        "verbosity": -1,
    }
    specs = [
        ("deep_ret", "regression", 110, {}),
        ("deep_ret_abs", "regression", 110, {}),
        ("deep_sweet_ret", "regression", 110, {}),
        ("deep_jump2", "binary", 100, {}),
        ("deep_jump3", "binary", 100, {}),
        ("deep_drift", "regression", 100, {}),
        ("deep_q80", "quantile", 100, {"alpha": 0.80}),
    ]
    with atomic_file_batch(dest / "models" / str(year)) as batch:
        for name, objective, rounds, extra in specs:
            target_col = "deep_drift" if name == "deep_q80" else name
            avail = data[target_col].notna()
            cfg = dict(base_params, objective=objective, **extra)
            ds = lgb.Dataset(data.loc[avail, DEEP_FEATURES], label=data.loc[avail, target_col])
            model = lgb.train(cfg, ds, num_boost_round=rounds)
            model.save_model(str(batch.path(f"{name}.txt")))
            print(f"fit deep {year} {name}: n={int(avail.sum())}", flush=True)


def score_period(period, dest=DEEP_DIR):
    """Score main Top-20 + standalone deep-low-open Top-5 for both cutoff 57 and 54."""
    year = int(str(period)[:4])
    model_names = ["deep_ret", "deep_ret_abs", "deep_sweet_ret", "deep_jump2", "deep_jump3", "deep_drift", "deep_q80"]
    models = {m: lgb.Booster(model_file=str(dest / "models" / str(year) / f"{m}.txt")) for m in model_names}
    path_models = {
        k: lgb.Booster(model_file=str(PATH_DEST / "models" / str(year) / f"{k}.txt"))
        for k in ("payoff", "loss", "jump80")
    }

    quality_rows = []
    for cutoff in (57, 54):
        pool, exits, index = predictions(period, cutoff)
        frame = enrich(pool, year)
        for k, m in path_models.items():
            frame[k] = m.predict(frame[BASE_FEATURES], num_threads=4)

        eligible = frame.loc[frame.shared & (frame.price >= 2)].copy()
        core = volume_scores(eligible[eligible.gap.ge(DEEP) & eligible.old_pool])
        ranks = core.groupby("date")[["score", "mix", "adjusted"]].rank(pct=True)
        core["priority"] = 0.75 * ranks[["score", "mix"]].mean(axis=1) + 0.25 * ranks.adjusted
        top_core = select(core, "priority", 20).copy()
        top_core["slot"] = top_core.groupby("date").cumcount() + 1

        # Standalone deep-low-open scoring
        deep = eligible.loc[eligible.gap.lt(DEEP)].copy().reset_index(drop=True)
        deep = add_deep_features(deep)
        for m_name, booster in models.items():
            deep[m_name] = booster.predict(deep[DEEP_FEATURES], num_threads=4)
        # Composite score combining expected return and jump-trap avoidance
        dranks = deep.groupby("date")[["deep_ret", "deep_sweet_ret", "deep_jump3", "deep_drift"]].rank(pct=True)
        deep["deep_score"] = 0.65 * dranks["deep_ret"] + 0.20 * dranks["deep_sweet_ret"] + 0.15 * (1.0 - dranks["deep_jump3"])

        # Evaluate standalone deep diagnostics on this period
        exits_copy = exits.copy()
        exits_copy.loc[exits_copy.fast, "weight"] = 1.0
        diag_df = deep.copy()
        labels(diag_df, exits_copy, index)
        real_drift = (diag_df.auction / diag_df.indicative - 1).where(diag_df.auction.gt(0))
        real_ret = diag_df.label.fillna(-0.10).where(diag_df.filled).clip(-0.15, 0.15)
        valid_r = real_ret.notna()
        ic_ret = diag_df.loc[valid_r, "deep_ret"].corr(real_ret[valid_r], method="spearman")
        ic_old = diag_df.loc[valid_r, "payoff"].corr(real_ret[valid_r], method="spearman")
        valid_d = real_drift.notna()
        ic_drift = diag_df.loc[valid_d, "deep_drift"].corr(real_drift[valid_d], method="spearman")
        ev3 = real_drift[valid_d].gt(0.03)
        j3_ranks = diag_df.loc[valid_d, "deep_jump3"].rank()
        pos3 = int(ev3.sum())
        auc3 = (j3_ranks[ev3].mean() - (pos3 + 1) / 2) / max(len(ev3) - pos3, 1) if pos3 > 0 else np.nan
        quality_rows.append(
            dict(
                period=str(period),
                cutoff=cutoff,
                n_deep=len(deep),
                ic_deep_ret=ic_ret,
                ic_old_payoff=ic_old,
                ic_deep_drift=ic_drift,
                auc_jump3=auc3,
                cov_q80=real_drift[valid_d].le(diag_df.loc[valid_d, "deep_q80"]).mean(),
            )
        )

        # Save top-5 deep (all) with slot = -1..-5, and top-3 confirmed (imb>0 & slope>0) with slot = -11..-13
        top_deep = select(deep, "deep_score", 5).copy()
        top_deep["slot"] = -(top_deep.groupby("date").cumcount() + 1)
        confirmed = deep.loc[deep.imbalance.gt(0) & deep.slope.gt(0)]
        top_conf = select(confirmed, "deep_score", 3).copy()
        top_conf["slot"] = -(top_conf.groupby("date").cumcount() + 11)

        keep_cols = KEY + [
            "slot", "priority", "payoff", "loss", "jump80",
            "deep_ret", "deep_ret_abs", "deep_sweet_ret", "deep_jump2", "deep_jump3", "deep_drift", "deep_q80", "deep_score",
            "market_deep", "market_gap", "gap", "volatility", "star", "pred_price",
            "limit", "auction", "lots", "close", "indicative", "reference", "matched",
            "pred_amount", "pred_night", "pred_downside", "imbalance", "slope", "ratio", "free_intensity",
        ]
        combined = pd.concat(
            [top_core.reindex(columns=keep_cols), top_deep.reindex(columns=keep_cols), top_conf.reindex(columns=keep_cols)],
            ignore_index=True,
        )
        write_frame(dest / f"pool{period}_{cutoff}.duckdb", combined)

        # Also log disclosed cases for 2026 & 2026dec at cutoff 57
        if cutoff == 57 and str(period).startswith("2026"):
            deep["rank_standalone"] = deep.groupby("date").deep_score.rank(ascending=False)
            deep["rank_ret"] = deep.groupby("date").deep_ret.rank(ascending=False)
            deep["rank_old"] = deep.groupby("date").payoff.rank(ascending=False)
            cases = [
                ("2026-10-14", "601811.SH", "新华文轩"),
                ("2026-10-15", "601118.SH", "海南橡胶"),
                ("2026-10-20", "600241.SH", "时代万恒"),
                ("2026-11-06", "600892.SH", "大晟文化1"),
                ("2026-11-09", "600892.SH", "大晟文化2"),
                ("2026-12-15", "002045.SZ", "国光电器"),
            ]
            didx = deep.set_index(KEY)
            ex_rows = []
            for dt, code, name in cases:
                k = (pd.Timestamp(dt), code)
                if k in didx.index:
                    r = didx.loc[k]
                    ex_rows.append(
                        dict(
                            name=name, date=dt, ts_code=code, gap=r.gap,
                            drift=(r.auction / r.indicative - 1) if r.indicative > 0 else np.nan,
                            deep_ret=r.deep_ret, deep_ret_abs=r.deep_ret_abs,
                            deep_jump3=r.deep_jump3, deep_drift=r.deep_drift,
                            rank_standalone=r.rank_standalone, rank_ret=r.rank_ret, rank_old=r.rank_old,
                            n_deep_day=r.dp_count,
                        )
                    )
            if ex_rows:
                with atomic_file_batch(dest) as batch:
                    pd.DataFrame(ex_rows).to_csv(batch.path(f"examples_{period}.csv"), index=False)

        print(
            f"score deep {period}_{cutoff}: n_deep={len(deep)}, IC_new={ic_ret:+.4f} vs IC_old={ic_old:+.4f}, "
            f"IC_drift={ic_drift:+.4f}, AUC_j3={auc3:.4f}",
            flush=True,
        )

    with atomic_file_batch(dest) as batch:
        pd.DataFrame(quality_rows).to_csv(batch.path(f"quality{period}.csv"), index=False)


def prepare_deep_bars(years=YEARS, dest=DEEP_DIR):
    """Extract T+1, T+2, T+3 minute bars for any standalone deep candidates not already in path/exit bars."""
    days = list(benchmark().index)
    t1 = dict(pairwise(days))
    t2 = {d: t1.get(t1.get(d)) for d in days}
    t3 = {d: t1.get(t2.get(d)) for d in days}
    periods = list(years) + (["2026dec"] if 2026 in years else [])
    picks = pd.concat(
        [
            read_frame(dest / f"pool{p}_{c}.duckdb", columns=KEY)
            for p in periods
            for c in (54, 57)
            if (dest / f"pool{p}_{c}.duckdb").exists()
        ],
        ignore_index=True,
    ).drop_duplicates()

    wanted_frames = []
    for shift_map in (t1, t2, t3):
        m = picks.copy()
        m["date"] = m.date.map(shift_map)
        wanted_frames.append(m.dropna(subset=["date"]))
    wanted = pd.concat(wanted_frames, ignore_index=True).drop_duplicates()

    times = pd.date_range("09:31", "11:29", freq="min").append(pd.date_range("13:01", "14:50", freq="min"))
    clock_map = dict(zip(times.strftime("%H:%M"), range(len(times)), strict=True))
    exit_dir = ROOT.parent / "exit"

    for year in years:
        sub = wanted[wanted.date.dt.year == year].copy()
        already = []
        for p in (PATH_DEST / f"bars{year}.duckdb", exit_dir / f"bars_ext{year}.duckdb"):
            if p.exists():
                already.append(read_frame(p, columns=KEY).drop_duplicates())
        if already:
            ex_idx = pd.MultiIndex.from_frame(pd.concat(already, ignore_index=True).drop_duplicates())
            sub = sub[~pd.MultiIndex.from_frame(sub[KEY]).isin(ex_idx)].copy()
        if sub.empty:
            print(f"deep bars {year}: 0 missing", flush=True)
            continue
        data = execution_bars(Path("data/tick_1m_parquet"), year, sub)
        ticks = [CACHE / f"auction{year}.duckdb"]
        if year == 2026:
            ticks.append(ROOT / "auction_dec.duckdb")
        floor = (
            pd.concat([read_frame(path, columns=KEY + ["min57"]) for path in ticks])
            .set_index(KEY, verify_integrity=True)
            .min57
        )
        daily = read_frame(ROOT / f"exits{year}.duckdb", columns=KEY + ["pre_close"]).set_index(KEY)
        code = daily.index.get_level_values("ts_code")
        fallback = (
            np.floor(daily.pre_close * np.where(code.str.startswith(("688", "30")), 80, 90) + 0.500001) / 100
        )
        daily["floor"] = floor.reindex(daily.index).fillna(fallback)
        data = data.join(daily, on=KEY)
        data["vwap"] = data.amount / data.vol.where(data.vol > 0)
        valid = data.vwap.gt(data.floor + 0.0001) & np.isfinite(data.vwap)
        data["cap"] = (data.vol.where(valid, 0) // 10000).astype("int32") * 100
        data["minute"] = data.clock.map(clock_map).astype("int16")
        counts = data.groupby(KEY).size()
        complete_keys = counts[counts == MINUTES].index
        data = data[pd.MultiIndex.from_frame(data[KEY]).isin(complete_keys)]
        write_frame(
            dest / f"bars_deep{year}.duckdb",
            data[KEY + ["minute", "close", "vwap", "cap", "vol", "amount"]],
        )
        print(f"deep bars {year}: req={len(sub)}, complete={len(complete_keys)}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["train", "fit", "score", "bars"])
    parser.add_argument("args", nargs="*")
    ns = parser.parse_args()
    if ns.stage == "train":
        for y in [int(x) for x in ns.args] if ns.args else range(2020, 2027):
            build_train(y)
    elif ns.stage == "fit":
        for y in [int(x) for x in ns.args] if ns.args else YEARS:
            fit_models(y)
    elif ns.stage == "score":
        periods = [x if x == "2026dec" else int(x) for x in ns.args] if ns.args else list(YEARS) + ["2026dec"]
        for p in periods:
            score_period(p)
    elif ns.stage == "bars":
        prepare_deep_bars([int(x) for x in ns.args] if ns.args else YEARS)
