"""R17–18. Causal T+1/T+2 minute-level exit models with limit-up lock and expanding ML routing."""

import argparse
import json
from functools import partial
from itertools import pairwise
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r10_budget import DEV
from scripts.attack_husky.r13_defense import instructions, read_pool
from scripts.attack_husky_execution import split
from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r12_path import DEST as PATH_DEST
from scripts.attack_husky.r05_sell import AM_END, MINUTES, allocate, market
from scripts.attack_husky.r05_sell import schedule as legacy_schedule
from scripts.attack_husky.r07_ten import features as base_ten_features
from scripts.attack_husky.r02_volume_audit import YEARS, comparison, reconcile
from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from scripts.attack_husky.r02_volume import report
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame
from src.datahub.intraday_windows import execution_bars

EXIT_DIR = ROOT.parent / "exit"
AUDIT_DIR = ROOT.parent / "r22"

SELL_METHODS = (
    "take",
    "flip10",
    "lock_lu",
    "lock_flip",
    "lock_midday",
    "lock_t2_am",
    "lock_t2_chain",
    "lock_midday_chain",
    "lock_midday_t2late",
    "lock_trail",
    "ml_sell",
    "ml_sell_midday",
    "ml_sell_t2late",
    "ml_sell_early",
)


def _calendar_shifts():
    days = list(benchmark().index)
    t1 = dict(pairwise(days))
    t2 = {d: t1.get(t1.get(d)) for d in days}
    t3 = {d: t1.get(t2.get(d)) for d in days}
    return t1, t2, t3


def prepare_extended_bars(years=YEARS, pick_dir=PATH_DEST, dest=EXIT_DIR):
    """Extract T+2 and T+3 minute bars for all candidate stocks so carried lots obey 1% minute caps."""
    _, t2_map, t3_map = _calendar_shifts()
    periods = list(years) + (["2026dec"] if 2026 in years else [])
    picks = pd.concat(
        [
            read_frame(pick_dir / f"picks{p}_{c}.duckdb", columns=KEY)
            for p in periods
            for c in (54, 57)
            if (pick_dir / f"picks{p}_{c}.duckdb").exists()
        ],
        ignore_index=True,
    ).drop_duplicates()

    # Collect T+2 for all candidates, and T+3 for candidates whose T+2 hits limit-up (or all top-20)
    # Extracting both T+2 and T+3 for top-20 + deep is fast (~80k stock-days total across 6 years)
    wanted_frames = []
    for shift_map in (t2_map, t3_map):
        mapped = picks.copy()
        mapped["date"] = mapped.date.map(shift_map)
        wanted_frames.append(mapped.dropna(subset=["date"]))
    wanted = pd.concat(wanted_frames, ignore_index=True).drop_duplicates()

    # Exclude (date, ts_code) already present in path/bars{year}.duckdb to avoid duplicate storage
    times = pd.date_range("09:31", "11:29", freq="min").append(pd.date_range("13:01", "14:50", freq="min"))
    clock_map = dict(zip(times.strftime("%H:%M"), range(len(times)), strict=True))

    for year in years:
        sub = wanted[wanted.date.dt.year == year].copy()
        existing_path = pick_dir / f"bars{year}.duckdb"
        if existing_path.exists():
            existing = read_frame(existing_path, columns=KEY).drop_duplicates()
            existing_idx = pd.MultiIndex.from_frame(existing)
            sub = sub[~pd.MultiIndex.from_frame(sub[KEY]).isin(existing_idx)].copy()
        if sub.empty:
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
        # Keep only complete 229-minute grids
        counts = data.groupby(KEY).size()
        complete_keys = counts[counts == MINUTES].index
        data = data[pd.MultiIndex.from_frame(data[KEY]).isin(complete_keys)]
        write_frame(
            dest / f"bars_ext{year}.duckdb",
            data[KEY + ["minute", "close", "vwap", "cap", "vol", "amount"]],
        )
        print(f"ext bars {year}: req={len(sub)}, complete={len(complete_keys)}, rows={len(data)}", flush=True)


def causal_schedule(method, qty, quote, close, vwap30, star, *, hold_day=1, forecast=None, early_forecast=None):
    """Strictly causal minute-by-minute exit target array (len=229, board lots)."""
    if method == "take" and hold_day == 1:
        return legacy_schedule("take", qty, quote, close, vwap30, star)

    lim_up = quote.pre_close * (1.195 if quote.board20 else 1.095)
    take_thr = quote.pre_close * (1.18 if quote.board20 else 1.09)
    gap = quote.open / quote.pre_close - 1 if quote.pre_close > 0 else 0.0
    r30 = close[29] / quote.open - 1 if quote.open > 0 else 0.0

    # --- T+2 / T+3 carried-over lots ---
    if hold_day >= 2:
        allow_chain = method.endswith(("chain", "t2late")) or method.startswith("ml_sell")
        if method.endswith("t2late"):
            # T+2 10:02–11:29 morning window (captures +59bp open->AM drift)
            start, finish = 31, AM_END
        else:
            # 09:35 to 10:30 fast morning exit on carried lots
            start, finish = 4, 59
        base_target = np.zeros(MINUTES, dtype=np.int64)
        base_target[start:finish] = (
            np.arange(1, finish - start + 1) * (qty // 100) // (finish - start) * 100
        )
        base_target[finish:] = qty
        if hold_day == 2 and allow_chain:
            return _apply_causal_lock(base_target, qty, quote, close, lim_up, take_thr, trail=False)
        return base_target

    # --- T+1 base schedule (decided at <= 10:00, or <= 09:45 for ml_sell_early) ---
    start, finish, duration = 31, AM_END, 100
    if method in ("lock_midday", "lock_midday_chain", "lock_midday_t2late", "ml_sell_midday", "ml_sell_t2late"):
        # Shift start to 10:30 (idx 59), finish PM by 14:35 (duration=95)
        start, finish, duration = 59, AM_END, 95

    if method == "lock_lu":
        # Legacy 10:00 split + causal limit-up lock
        acc = (quote.open >= quote.pre_close * 1.02 and close[29] < quote.open) or (
            close[29] < vwap30 and close[29] < quote.open
        )
        weight = 0.35 if close[29] > vwap30 else 0.60
    elif method in (
        "flip10",
        "lock_flip",
        "lock_midday",
        "lock_t2_am",
        "lock_t2_chain",
        "lock_midday_chain",
        "lock_midday_t2late",
        "lock_trail",
    ):
        # Reversed 10:00 sign: high-open / strong above-vwap sells AM; weak/pullback holds PM
        acc = (gap >= 0.015 and close[29] >= quote.open) or (
            close[29] >= vwap30 and close[29] >= quote.open and r30 >= 0.005
        )
        weight = 0.65 if close[29] >= vwap30 else 0.25
    elif method in ("ml_sell", "ml_sell_midday", "ml_sell_t2late", "ml_sell_early"):
        if forecast is not None and np.isfinite(forecast):
            # forecast = predicted pm_vs_am (in return units).
            # Negative forecast => PM worse than AM => higher AM weight; positive => lower AM weight.
            # Smooth sigmoid mapping around 0 with scale 0.005 (50 bps)
            z = float(np.clip(-forecast / 0.005, -4.0, 4.0))
            weight = 0.15 + 0.75 / (1.0 + np.exp(-z))
            acc = forecast < -0.004
        else:
            acc = (gap >= 0.015 and close[29] >= quote.open) or (close[29] >= vwap30 and close[29] >= quote.open)
            weight = 0.65 if close[29] >= vwap30 else 0.25
        # Optional 09:45 early fast branch if high-gap & early model predicts sharp fade
        if (
            method == "ml_sell_early"
            and early_forecast is not None
            and np.isfinite(early_forecast)
            and early_forecast < -0.005
            and gap >= 0.015
            and close[14] < lim_up
        ):
            start, finish = 15, 45  # 09:46 to 10:15 fast exit
            acc = True
    else:
        raise ValueError(f"Unknown exit method: {method}")

    morning = qty if acc else int(split(qty, weight, star))
    target = np.zeros(MINUTES, dtype=np.int64)
    if finish > start:
        target[start:finish] = (
            np.arange(1, finish - start + 1) * (morning // 100) // (finish - start) * 100
        )
    target[finish:AM_END] = morning
    target[AM_END:] = (
        morning + np.minimum(np.arange(1, 111), duration) * ((qty - morning) // 100) // duration * 100
    )

    if method == "flip10":
        trigger = np.flatnonzero(close > take_thr)
        if len(trigger):
            target[trigger[0] + 2 :] = qty
        return target

    return _apply_causal_lock(
        target,
        qty,
        quote,
        close,
        lim_up,
        take_thr,
        trail=(method == "lock_trail"),
    )


def _apply_causal_lock(base_target, qty, quote, close, lim_up, take_thr, *, trail=False):
    """Online minute-by-minute state machine: freeze while sealed at LU, clear at t+2 on break.

    Causal fix (R22): minute t's lock decision uses the previous minute's close
    (minute 0 uses the open), never minute t's own close. Break timing stays t+2.
    """
    out = np.zeros(MINUTES, dtype=np.int64)
    touched_lu = False
    broken = False
    break_min = MINUTES
    peak = quote.open
    surge_thr = quote.pre_close * (1.10 if quote.board20 else 1.055)
    for t in range(MINUTES):
        c = close[t]
        previous_price = close[t - 1] if t else quote.open
        peak = max(peak, c)
        if c >= lim_up:
            touched_lu = True
        if touched_lu and c < take_thr and not broken:
            broken = True
            break_min = t + 2
        if trail and not touched_lu and not broken and peak >= surge_thr and c <= peak * 0.97:
            broken = True
            break_min = t + 2
        prev = out[t - 1] if t > 0 else 0
        if t >= break_min:
            out[t] = qty
        elif previous_price >= lim_up:
            # Sealed at limit-up: do not add new sell target
            out[t] = prev
        else:
            out[t] = max(prev, base_target[t])
    return out


class ExtendedMinuteBook:
    """Minute capacity book covering T+1 plus extended T+2/T+3 bars."""

    def __init__(self, years, primary_dir=PATH_DEST, ext_dir=EXIT_DIR):
        self.paths = {}
        for directory, prefix in [(primary_dir, "bars"), (ext_dir, "bars_ext")]:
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
                if (
                    not bars.iloc[MINUTES - 1 :: MINUTES][KEY]
                    .reset_index(drop=True)
                    .equals(first[KEY].reset_index(drop=True))
                ):
                    raise ValueError(f"Minute grid crossed instrument boundary in {path}")

                def matrix(field, frame=bars):
                    return frame[field].to_numpy(copy=True).reshape(-1, MINUTES)

                volume = matrix("vol")[:, :30].sum(axis=1)
                amount = matrix("amount")[:, :30].sum(axis=1)
                avg = np.divide(amount, volume, out=np.full(len(volume), np.nan), where=volume > 0)
                paths = zip(matrix("close"), np.nan_to_num(matrix("vwap")), matrix("cap"), avg, strict=True)
                for key, item in zip(first[KEY].itertuples(index=False, name=None), paths, strict=True):
                    self.paths.setdefault(key, item)

    def plan(self, method, picks, index, forecasts=None, early_forecasts=None, strict=False, *, adjust_target=None):
        days = list(index.index)
        day_pos = {d: i for i, d in enumerate(days)}
        t1_map = dict(pairwise(days))
        scheduled_t1 = set(zip(picks.date.map(t1_map), picks.ts_code, strict=True))
        missing = scheduled_t1 - self.paths.keys()
        if missing:
            raise ValueError(f"Missing {len(missing)} scheduled T+1 paths")
        legacy_mode = method == "take"
        # Research schedules can change target release without changing fill or shared capacity rules.
        schedule = method if callable(method) else partial(causal_schedule, method)
        balances = {}
        missing_keys = []

        def execute(date, lot, quote):
            key = (date, lot.code)
            if legacy_mode and not strict:
                if key not in scheduled_t1:
                    return None
                hold_day = 1
            else:
                if key not in self.paths:
                    # Strict口径: no silent fallback to the two-stage exit when minute
                    # bars are missing; hold the lot and record the gap for audit.
                    if strict:
                        missing_keys.append(key)
                        return []
                    return None
                if lot.bought in day_pos and date in day_pos:
                    hold_day = max(1, day_pos[date] - day_pos[lot.bought])
                else:
                    hold_day = 1 if key in scheduled_t1 else 2
            close, price, cap, avg = self.paths[key]
            remaining, sold = balances.setdefault(key, (cap.copy(), [0, 0]))
            star = lot.code.startswith("688")
            fc = forecasts.get(key) if forecasts is not None else None
            efc = early_forecasts.get(key) if early_forecasts is not None else None
            target = schedule(
                lot.qty,
                quote,
                close,
                avg,
                star,
                hold_day=hold_day,
                forecast=fc,
                early_forecast=efc,
            )
            if adjust_target is not None:
                prior_capacity = np.empty_like(cap)
                prior_capacity[0] = 0
                prior_capacity[1:] = cap[:-1]
                target = adjust_target(key, target, lot.qty, quote, close, hold_day, prior_capacity)
            fills = allocate(target, remaining, star, holding=lot.qty)
            remaining -= fills
            windows = []
            for side, section in enumerate((slice(0, AM_END), slice(AM_END, None))):
                section_fills = fills[section]
                qty = int(section_fills.sum())
                sold[side] += qty
                vwap = float(section_fills @ price[section] / qty) if qty else 0.0
                wanted = int(target[AM_END - 1]) if side == 0 else None
                windows.append(
                    (("am", "pm")[side], wanted, sold[side], vwap, (section_fills, price[section]))
                )
            return windows

        execute.missing_keys = missing_keys
        self.missing_keys = missing_keys
        return execute


def build_sell_dataset(year, cutoff=57):
    """Use the same T0 shortlist for breadth and entry features as the live collector."""
    from scripts.attack_husky.r19_deep import DEEP_DIR

    periods = [year - 1, year] + (["2026dec"] if year == 2026 else [])
    pools = [DEEP_DIR / f"pool{period}_{cutoff}.duckdb" for period in periods]
    t0 = pd.concat([read_frame(path) for path in pools if path.exists()], ignore_index=True)
    t0 = t0.drop_duplicates(KEY).copy()
    t0["t1_date"] = t0.date.map(_calendar_shifts()[0])
    t0 = t0[t0.t1_date.dt.year.eq(year)].copy()
    wanted = t0[["t1_date", "ts_code"]].rename(columns={"t1_date": "date"})
    parts = []
    for folder, prefix in [(PATH_DEST, "bars"), (EXIT_DIR, "bars_ext"), (DEEP_DIR, "bars_deep")]:
        path = folder / f"{prefix}{year}.duckdb"
        if path.exists():
            parts.append(read_frame(path).merge(wanted, on=KEY, how="inner", validate="many_to_one"))
    bars = pd.concat(parts, ignore_index=True).drop_duplicates(KEY + ["minute"]).sort_values(KEY + ["minute"])
    keys = pd.MultiIndex.from_frame(bars.iloc[::MINUTES][KEY])
    if len(keys) != len(wanted) or not (bars.minute.to_numpy().reshape(-1, MINUTES) == np.arange(MINUTES)).all():
        raise ValueError(f"Incomplete T+1 grid: {year}, {cutoff}, {len(keys)} of {len(wanted)}")
    daily = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY).reindex(keys)

    frame = sell_features(bars, daily, t0)
    # 5. Targets (outcomes strictly after decision boundary, NEVER inputs!)
    frame["target_pm_vs_am"] = (daily.pm / daily.am - 1).clip(-0.10, 0.10)
    # Early target: post-09:45 AM/PM avg vs 09:46-10:00 price
    p_early = np.divide(
        (bars["cap"].to_numpy().reshape(-1, MINUTES)[:, 15:30] * np.nan_to_num(bars["vwap"].to_numpy().reshape(-1, MINUTES)[:, 15:30])).sum(axis=1),
        bars["cap"].to_numpy().reshape(-1, MINUTES)[:, 15:30].sum(axis=1),
        out=np.full(len(keys), np.nan),
        where=bars["cap"].to_numpy().reshape(-1, MINUTES)[:, 15:30].sum(axis=1) > 0,
    )
    frame["target_after15"] = (daily.am / p_early - 1).clip(-0.10, 0.10)
    return frame.replace([np.inf, -np.inf], np.nan)


def sell_features(bars, daily, t0):
    """Same sorted 30-minute prefixes and T0 universe for training and daily paper scoring."""
    keys = daily.index
    def matrix(col):
        return bars[col].to_numpy().reshape(len(keys), -1)

    prices = matrix("close")
    volumes = matrix("vol")
    amounts = matrix("amount")

    # 1. Base 09:31..10:00 features (22 features, strictly <= minute 29)
    frame = base_ten_features(prices, volumes, amounts, daily[["open", "pre_close"]])

    # 2. Extra 09:31..09:45 features (strictly <= minute 14) for early branch & 10:00 trajectory
    o = daily.open.to_numpy()
    pc = daily.pre_close.to_numpy()
    p15 = prices[:, 14]
    h15 = prices[:, :15].max(axis=1)
    l15 = prices[:, :15].min(axis=1)
    v15 = volumes[:, :15].sum(axis=1)
    a15 = amounts[:, :15].sum(axis=1)
    avg15 = np.divide(a15, v15, out=np.full_like(a15, np.nan), where=v15 > 0)
    frame["ret15"] = p15 / o - 1
    frame["rel15"] = p15 / avg15 - 1
    frame["pb15"] = p15 / h15 - 1
    frame["rb15"] = p15 / l15 - 1
    frame["spread15"] = (h15 - l15) / pc
    frame["mom15_30"] = prices[:, 29] / p15 - 1
    frame["amt_ratio_15_30"] = a15 / np.maximum(amounts[:, :30].sum(axis=1), 1)
    lim_up = pc * np.where(frame.board20, 1.195, 1.095)
    frame["near_lu30"] = (prices[:, 29] / lim_up - 1)
    frame["hit_lu30"] = (prices[:, :30].max(axis=1) >= lim_up).astype(float)
    frame["sealed30"] = (prices[:, 29] >= lim_up).astype(float)

    # 3. T+1 10:00 cross-sectional breadth across held/shortlist universe on that day (strictly <= 10:00)
    day_idx = frame.index.get_level_values("date")
    frame["mkt_gap_mean"] = frame.gap.groupby(day_idx).transform("mean")
    frame["mkt_r30_mean"] = frame.return30.groupby(day_idx).transform("mean")
    frame["mkt_pos30_share"] = frame.return30.gt(0).groupby(day_idx).transform("mean")
    frame["gap_vs_mkt"] = frame.gap - frame.mkt_gap_mean
    frame["r30_vs_mkt"] = frame.return30 - frame.mkt_r30_mean

    # 4. T0 entry features (known on T0 close / T0 09:24:57, strictly before T+1!)
    t0 = t0.copy()
    t0["t0_day_ret"] = t0.close / t0.auction.where(t0.auction > 0) - 1
    t0["t0_drift"] = t0.auction / t0.indicative.where(t0.indicative > 0) - 1
    t0["t0_gap"] = t0.gap
    t0["t0_vol"] = t0.volatility
    t0["t0_payoff"] = t0.payoff
    t0["t0_loss"] = t0.loss
    t0["t0_log_matched"] = np.log1p(t0.matched.clip(lower=0))
    t0_cols = ["t0_day_ret", "t0_drift", "t0_gap", "t0_vol", "t0_payoff", "t0_loss", "t0_log_matched"]
    t0_idx = t0.set_index(["t1_date", "ts_code"])[t0_cols].reindex(keys)
    frame = frame.join(t0_idx)

    return frame.replace([np.inf, -np.inf], np.nan)


EARLY_FEATURES = [
    "gap", "board20", "ret15", "rel15", "pb15", "rb15", "spread15",
    "mkt_gap_mean", "gap_vs_mkt",
    "t0_day_ret", "t0_drift", "t0_gap", "t0_vol", "t0_payoff", "t0_loss", "t0_log_matched",
]


def sell_params():
    return {
        "objective": "regression",
        "num_leaves": 15,
        "min_data_in_leaf": 250,
        "learning_rate": 0.035,
        "feature_fraction": 0.80,
        "bagging_fraction": 0.85,
        "bagging_freq": 1,
        "seed": 42,
        "verbosity": -1,
        "deterministic": True,
        "force_col_wise": True,
        "num_threads": 4,
    }


def fit_sell10(sample):
    fields = [c for c in sample.columns if not c.startswith("target_")]
    valid = sample.dropna(subset=["target_pm_vs_am"])
    train = lgb.Dataset(valid[fields], label=valid.target_pm_vs_am)
    return lgb.train(sell_params(), train, num_boost_round=100)


def train_sell_models(dest=AUDIT_DIR):
    """Strictly expanding yearly LightGBM sell models (2022–2026 predicted from prior years)."""
    history = []
    predictions = []
    early_cutoff = []
    with atomic_file_batch(dest) as batch:
        for year in YEARS:
            current = build_sell_dataset(year)
            if history:
                sample = pd.concat(history)
                assert (
                    sample.index.get_level_values("date").max()
                    < current.index.get_level_values("date").min()
                )
                fields_10 = [c for c in current.columns if not c.startswith("target_")]
                params = sell_params()
                n_train = int(sample.target_pm_vs_am.notna().sum())
                m10 = fit_sell10(sample)
                m10.save_model(str(batch.path(f"sell10_{year}.txt")))

                s15 = sample.dropna(subset=["target_after15"])
                m15 = lgb.train(params, lgb.Dataset(s15[EARLY_FEATURES], label=s15.target_after15), num_boost_round=80)
                m15.save_model(str(batch.path(f"sell15_{year}.txt")))

                pred_10 = m10.predict(current[fields_10], num_threads=4)
                pred_15 = m15.predict(current[EARLY_FEATURES], num_threads=4)
                ic10 = pd.Series(pred_10, index=current.index).corr(current.target_pm_vs_am, method="spearman")
                ic15 = pd.Series(pred_15, index=current.index).corr(current.target_after15, method="spearman")
                print(f"train sell {year}: n_train={n_train}, n_pred={len(current)}, IC10={ic10:+.4f}, IC15={ic15:+.4f}", flush=True)
                predictions.append(
                    current[["target_pm_vs_am", "target_after15"]].assign(
                        forecast=pred_10, early_forecast=pred_15, training=n_train
                    )
                )
                earlier = build_sell_dataset(year, cutoff=54)
                early_cutoff.append(pd.DataFrame({
                    "forecast": m10.predict(earlier[fields_10], num_threads=4),
                    "early_forecast": m15.predict(earlier[EARLY_FEATURES], num_threads=4),
                }, index=earlier.index))
            history.append(current)
        scores = pd.concat(predictions)
        scores.to_csv(batch.path("sell_signals.csv"))
        pd.concat(early_cutoff).to_csv(batch.path("sell_signals54.csv"))


def evaluate_exit(method, picks, book, exits, index, forecasts=None, early_forecasts=None, **options):
    plan = book.plan(method, picks, index, forecasts=forecasts, early_forecasts=early_forecasts)
    stats, nav, orders, trades = report(
        picks, exits, index, sell_plan=plan, stale_days=20, count=5, weighted=True, **options
    )
    capital = options.get("capital", 1_000_000)
    if (orders.shares < 0).any():
        raise ArithmeticError("Negative fill shares detected (mixed exit capacity accounting)")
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
    stats["overdue_days"] = int((nav.overdue > 0).sum())
    return stats, nav, orders, trades


def load_sell_signals(dest=AUDIT_DIR, cutoff=57):
    path = dest / ("sell_signals54.csv" if cutoff == 54 else "sell_signals.csv")
    if not path.exists():
        return None, None
    sig = pd.read_csv(path, parse_dates=["date"]).set_index(KEY)
    return sig.forecast.to_dict(), sig.early_forecast.to_dict()


def block_bootstrap_diff(daily_a, daily_b, block=5, reps=3000, seed=42):
    diff = (daily_a - daily_b).dropna().to_numpy()
    n = len(diff)
    mean = float(diff.mean())
    t_stat = float(mean * np.sqrt(n) / diff.std(ddof=1)) if diff.std(ddof=1) > 0 else 0.0
    rng = np.random.default_rng(seed)
    n_blocks = int(np.ceil(n / block))
    starts = rng.integers(0, n, size=(reps, n_blocks))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]) % n
    samples = diff[idx.reshape(reps, -1)[:, :n]].mean(axis=1)
    lo, hi = np.quantile(samples, [0.025, 0.975])
    return dict(daily_diff_bp=mean * 10000, t_stat=t_stat, ci_lo_bp=float(lo * 10000), ci_hi_bp=float(hi * 10000))


def compare_dev(dest=EXIT_DIR):
    """Compare all pre-registered exit methods on DEV (2022–2025) with fixed E0 buys."""
    exits, index = market(DEV)
    book = ExtendedMinuteBook(YEARS, PATH_DEST, dest)
    pool = read_pool(DEV, 57)
    base_picks = instructions(pool, "none", "original", "inverse_vol")
    fc, efc = load_sell_signals()

    rows = []
    base_daily = None
    for method in SELL_METHODS:
        stats, nav, _, _ = evaluate_exit(method, base_picks, book, exits, index, forecasts=fc, early_forecasts=efc)
        daily = nav.nav.pct_change().fillna(nav.nav.iloc[0] / 1e6 - 1)
        if base_daily is None:
            base_daily = daily
        boot = block_bootstrap_diff(daily, base_daily)
        rows.append({"method": method, **stats, **boot})
        print(
            f"{method:18s} DEV: ann={stats['annual']:.4%} dd={stats['drawdown']:.4%} "
            f"sh={stats['sharpe']:.3f} cal={stats['calmar']:.2f} score={stats['score']:.4f} "
            f"diff={boot['daily_diff_bp']:+.2f}bp t={boot['t_stat']:+.2f} CI=[{boot['ci_lo_bp']:+.2f},{boot['ci_hi_bp']:+.2f}]",
            flush=True,
        )
    table = pd.DataFrame(rows).sort_values("score", ascending=False)
    best = table.method.iloc[0]
    print("DEV winner:", best, flush=True)
    with atomic_file_batch(dest) as batch:
        table.to_csv(batch.path("dev_exits.csv"), index=False)
        batch.path("best_exit.json").write_text(json.dumps({"best_exit": best}, indent=2))


def evaluate_full(methods=None, dest=EXIT_DIR):
    """Evaluate selected exit methods on FULL (2021-2026-11) and 2026-12."""
    exits, index = market(YEARS)
    book = ExtendedMinuteBook(YEARS, PATH_DEST, dest)
    pool = read_pool(YEARS, 57)
    base_picks = instructions(pool, "none", "original", "inverse_vol")
    fc, efc = load_sell_signals()

    exits_dec, index_dec = market([2026], dec=True)
    pool_dec = read_pool(["2026dec"], 57)
    base_dec = instructions(pool_dec, "none", "original", "inverse_vol")

    if not methods:
        best = json.loads((dest / "best_exit.json").read_text())["best_exit"]
        methods = list(
            dict.fromkeys(
                [
                    "take",
                    "flip10",
                    "lock_flip",
                    "lock_t2_chain",
                    "lock_midday_chain",
                    "lock_midday_t2late",
                    "ml_sell",
                    "ml_sell_midday",
                    "ml_sell_t2late",
                    best,
                ]
            )
        )

    rows = []
    base_daily = None
    for method in methods:
        stats, nav, _, _ = evaluate_exit(method, base_picks, book, exits, index, forecasts=fc, early_forecasts=efc)
        daily = nav.nav.pct_change().fillna(nav.nav.iloc[0] / 1e6 - 1)
        if base_daily is None:
            base_daily = daily
        boot = block_bootstrap_diff(daily, base_daily)
        dec_plan = book.plan(method, base_dec, index_dec, forecasts=fc, early_forecasts=efc)
        dec_stats, dec_nav, dec_orders, dec_trades = report(
            base_dec, exits_dec, index_dec, sell_plan=dec_plan, stale_days=20, count=5, weighted=True
        )
        reconcile(dec_orders, dec_nav, 1_000_000, dec_trades)
        rows.append({"method": method, **stats, **boot, "dec_net": dec_stats["net"]})
        print(
            f"{method:18s} FULL: ann={stats['annual']:.4%} dd={stats['drawdown']:.4%} "
            f"sh={stats['sharpe']:.3f} wins={stats['wins']:.4%} nav={nav.nav.iloc[-1]/1e6:.2f}x "
            f"t={boot['t_stat']:+.2f} CI=[{boot['ci_lo_bp']:+.2f},{boot['ci_hi_bp']:+.2f}] dec={dec_stats['net']:+.2%}",
            flush=True,
        )
    with atomic_file_batch(dest) as batch:
        pd.DataFrame(rows).to_csv(batch.path("full_exits.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["bars", "train", "dev", "full"])
    parser.add_argument("args", nargs="*")
    ns = parser.parse_args()
    if ns.stage == "bars":
        prepare_extended_bars([int(y) for y in ns.args] if ns.args else YEARS)
    elif ns.stage == "train":
        train_sell_models()
    elif ns.stage == "dev":
        compare_dev()
    elif ns.stage == "full":
        evaluate_full(ns.args or None)
