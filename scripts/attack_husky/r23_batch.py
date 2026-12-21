"""R23–25. Causal sell batching, overnight allocations and lagged exposure control."""

import json
from functools import partial

import numpy as np
import pandas as pd

from scripts.attack_husky.r10_budget import DEV
from scripts.attack_husky.r21_combine import FullMinuteBook, run_variant
from scripts.attack_husky.r17_exit import AUDIT_DIR, causal_schedule, load_sell_signals
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r16_path_review import attribution
from scripts.attack_husky.r22_audit import CANDIDATES, make_picks
from scripts.attack_husky.r04_repair_bars import minute_paths
from scripts.attack_husky.r05_sell import AM_END, MINUTES, market
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame

OUT = AUDIT_DIR.parent / "r23"
RATE = 0.0000854
METHOD = "ml_sell_t2late"
ENTRIES = {
    "pay20": CANDIDATES["K5_deep_pay20"],
    "pos345": CANDIDATES["K5_ens20_pos345"],
    "pay345": {**CANDIDATES["K5_deep_pay20"], "pos_tight": 3},
    "ml": CANDIDATES["K5_ml_exit"],
}
AMOUNTS = {"10k": 10000, "30k": 30000, "fee": 5 / RATE, "120k": 120000}
BATCHES = ["minute", "5min", "15min", *AMOUNTS]
WEIGHTS = ["vol", "night", "tail", "rank", "rank_night"]
RISKS = ["full", "vol20", "vol25", "drawdown", "night10"]
CLOCK = np.arange(MINUTES)
FLUSH = ((CLOCK >= 109) & (CLOCK < AM_END)) | (CLOCK >= 203)


def release(target, qty, quote, close, hold_day, batch):
    """Delay cumulative orders only. Minute t volume and price remain unknown at release."""
    if batch == "minute":
        return target
    if batch in AMOUNTS:
        reference = quote.open if quote.open > 0 else quote.pre_close
        step = int(np.ceil(AMOUNTS[batch] / (100 * reference))) * 100
        due = target // step * step
    else:
        interval = {"5min": 5, "15min": 15}[batch]
        elapsed = np.where(CLOCK < AM_END, CLOCK + 1, CLOCK - AM_END + 1)
        due = np.where(elapsed % interval == 0, target, 0)
    due[FLUSH] = target[FLUSH]
    if hold_day <= 2:
        sealed = close[:-1] >= quote.pre_close * (1.195 if quote.board20 else 1.095)
        due[1:] = np.where(sealed, 0, due[1:])
    due[target == qty] = qty
    return np.maximum.accumulate(due)


def schedule(qty, quote, close, vwap30, star, *, batch, hold_day, forecast, early_forecast):
    target = causal_schedule(METHOD, qty, quote, close, vwap30, star, hold_day=hold_day, forecast=forecast)
    return release(target, qty, quote, close, hold_day, batch)


def size(picks, weight):
    if weight not in WEIGHTS:
        raise ValueError(weight)
    result = picks.copy()
    if weight == "tail":
        result.loc[result.pred_night < -0.01, "budget_fraction"] *= 0.5
    elif weight != "vol":
        raw = 1 / picks.volatility.clip(0.015, 0.10).fillna(0.05)
        if weight.startswith("rank"):
            raw *= 6 - picks.position
        if weight.endswith("night"):
            raw *= np.exp((picks.pred_night.fillna(0) / 0.015).clip(-1, 1))
        result["budget_fraction"] = (raw / raw.groupby(picks.date).transform("sum")).clip(upper=0.34)
    return result


def risk_scale(shadow, risk, capital=1e6):
    if risk == "full":
        return pd.Series(1.0, index=shadow.index)
    if risk in ("vol20", "vol25"):
        vol = shadow.nav.pct_change().rolling(20).std() * np.sqrt(242)
        target = 0.20 if risk == "vol20" else 0.25
        factor = (target / vol).clip(0.5, 1)
    elif risk == "drawdown":
        factor = 1 - 0.3 * shadow.drawdown.lt(-0.10)
    elif risk == "night10":
        ratio = shadow.first_night / shadow.nav.shift().fillna(capital)
        factor = 1 - 0.3 * ratio.rolling(10).mean().lt(-0.0035)
    else:
        raise ValueError(risk)
    return factor.shift(1).fillna(1)


def with_risk(picks, shadow, risk, capital=1e6):
    scaled = picks.copy()
    scaled["budget_fraction"] *= picks.date.map(risk_scale(shadow, risk, capital))
    return scaled


def add_paths(book, bars):
    for key, block in bars.sort_values(KEY + ["minute"]).groupby(KEY, sort=False):
        if not np.array_equal(block.minute, CLOCK):
            raise ValueError(f"Invalid minute grid {key}")
        prev = block.vol.shift(fill_value=0) // 10000 * 100
        cap = np.minimum(block.cap, prev).to_numpy(dtype=np.int64)
        vol = block.vol.iloc[:30].sum()
        avg = block.amount.iloc[:30].sum() / vol if vol else np.nan
        book.paths[key] = (block.close.to_numpy(), block.vwap.fillna(0).to_numpy(), cap, avg)


def load_book(years):
    book = FullMinuteBook(years)
    for year in years:
        path = OUT / f"extra{year}.duckdb"
        if path.exists():
            add_paths(book, read_frame(path))
    return book


def recover(book, keys, directory=OUT):
    missing = pd.DataFrame(keys, columns=KEY).drop_duplicates()
    for year, group in missing.groupby(missing.date.dt.year):
        path = directory / f"extra{year}.duckdb"
        bars = minute_paths(year, group)
        add_paths(book, bars)
        if path.exists():
            bars = pd.concat([read_frame(path), bars]).drop_duplicates(KEY + ["minute"])
        write_frame(path, bars)
    if set(keys) - book.paths.keys():
        raise ValueError("Unresolved minute paths")
    print("Additional stock-days", len(missing), flush=True)


def replay(book, picks, mkt, signals, batch, *, extra_dir=OUT, **options):
    exits, index = mkt
    fc, efc = signals
    method = METHOD if batch == "minute" else partial(schedule, batch=batch)
    for attempt in range(4):
        stats, nav, orders, trades = run_variant(
            picks,
            method,
            book,
            exits,
            index,
            forecasts=fc,
            early_forecasts=efc,
            commission_rate=RATE,
            **options,
        )
        if not book.missing_keys:
            break
        if attempt == 3:
            raise ValueError("Minute coverage did not converge")
        recover(book, book.missing_keys, extra_dir)
    tomorrow = trades.entry.map(dict(zip(index.index[:-1], index.index[1:], strict=True)))
    if any(
        day.year >= 2022 and not np.isfinite(fc.get((day, code), np.nan))
        for day, code in zip(tomorrow, trades.ts_code, strict=True)
    ):
        raise ValueError("Missing next day forecast")
    capital = options.get("capital", 1e6)
    merged = picks.merge(trades.rename(columns={"entry": "date"}), on=KEY, how="left", validate="one_to_one")
    parts = attribution(nav, merged, exits)
    # Attribution uses a 1M opening balance by convention.
    parts.iloc[0, parts.columns.get_loc("other")] += 1e6 - capital
    nav = nav.join(parts)
    previous = nav.nav.shift().fillna(capital)
    sold = orders.loc[orders.side.ne("buy")]
    stats["sell_fee_bp"] = 10000 * sold.fees.sum() / sold.gross.sum()
    stats["slices_per_fill"] = stats["sell_slices"] / stats["filled"]
    stats["missing_opens"] = int(
        exits.open.reindex(pd.MultiIndex.from_arrays([tomorrow, trades.ts_code])).isna().sum()
    )
    for col in parts:
        stats[col + "_bp"] = 10000 * (parts[col] / previous).mean()
    return stats, nav, orders, trades


def describe(phase, config, stats):
    print(
        phase,
        *config.values(),
        f"annual={stats['annual']:.2%} dd={stats['drawdown']:.2%} "
        f"night={stats['first_night_bp']:.2f}bp slices={stats['sell_slices']}",
        flush=True,
    )
    return {"phase": phase, **config, **stats}


def develop():
    book = load_book(DEV)
    mkt = market(DEV)
    signals = load_sell_signals(AUDIT_DIR, 57)
    groups = {name: make_picks(DEV, 57, cfg) for name, cfg in ENTRIES.items()}
    rows, baseline = [], {}
    for entry in ("pay20", "pos345"):
        for batch in BATCHES:
            config = {"entry": entry, "batch": batch, "weight": "vol", "risk": "full"}
            stats, nav, _, _ = replay(book, groups[entry], mkt, signals, batch)
            rows.append(describe(23, config, stats))
            baseline[entry, batch] = (stats, nav)
    scores = pd.DataFrame(rows).groupby("batch").score.mean()
    allowed = [
        b
        for b in BATCHES
        if b == "minute"
        or all(
            baseline[e, b][0]["sell_slices"] < baseline[e, "minute"][0]["sell_slices"]
            for e in groups
            if e in ("pay20", "pos345")
        )
    ]
    batch = scores.loc[allowed].idxmax()
    best_score = -np.inf
    for entry, picks in groups.items():
        for weight in WEIGHTS:
            config = {"entry": entry, "batch": batch, "weight": weight, "risk": "full"}
            if weight == "vol" and (entry, batch) in baseline:
                stats, nav = baseline[entry, batch]
            else:
                stats, nav, _, _ = replay(book, size(picks, weight), mkt, signals, batch)
            rows.append(describe(24, config, stats))
            if stats["score"] > best_score:
                best_score, selected, shadow, control = stats["score"], config, nav, stats
    picks = size(groups[selected["entry"]], selected["weight"])
    best = selected
    for risk in RISKS:
        config = {**selected, "risk": risk}
        stats = control
        if risk != "full":
            stats = replay(book, with_risk(picks, shadow, risk), mkt, signals, batch)[0]
        rows.append(describe(25, config, stats))
        if stats["score"] > best_score:
            best_score, best = stats["score"], config
    fields = list(best)
    table = pd.DataFrame(rows)
    choices = {
        "selected": best,
        "return": table.loc[table.annual.idxmax(), fields].to_dict(),
        "defensive": table.loc[table.drawdown.idxmax(), fields].to_dict(),
    }
    print(choices, flush=True)
    with atomic_file_batch(OUT) as files:
        table.to_csv(files.path("development.csv"), index=False)
        files.path("choice.json").write_text(json.dumps(choices, indent=2))


if __name__ == "__main__":
    develop()
