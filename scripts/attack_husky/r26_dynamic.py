"""R26–28. Causal liquidity scheduling, gap protection and deep-open replacements."""

import json
from functools import partial

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import (
    AMOUNTS,
    AUDIT_DIR,
    CLOCK,
    FLUSH,
    add_paths,
    load_book,
    release,
    replay,
    size,
)
from scripts.attack_husky.r10_budget import DEV
from scripts.attack_husky.r21_combine import build_portfolio, read_deep_pool
from scripts.attack_husky.r17_exit import load_sell_signals
from scripts.attack_husky.r26_intraday import DEST, OBS
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r05_sell import market
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

BASE = {"flow": "fee", "timing": "off", "weight": "vol", "deep": "pay20"}
PHASES = {
    "flow": ["fee", "proportional", "inverse", "thin", "liquid"],
    "timing": ["off", *[f"{action}_{bp}" for action in ("exit", "half", "both") for bp in (15, 30, 60)]],
    "weight": ["vol", "night", "gap", "tail", "excess", "joint", "night_tail"],
    "deep": [
        "pay20",
        "none",
        "penalty05",
        "penalty10",
        "risk",
        "loose",
        "tight",
        "screen",
        "repair",
        "drift",
        "pos345",
        "joint",
    ],
}
STAGES = np.searchsorted(np.array(OBS) + 1, CLOCK, side="right")


def mean_capacity(prior):
    total = np.cumsum(prior, dtype=float)
    total[5:] -= total[:-5].copy()
    return total / np.minimum(CLOCK + 1, 5)


def target_for_flow(target, qty, quote, close, hold_day, prior, flow):
    if flow == "fee":
        return release(target, qty, quote, close, hold_day, "fee")
    opening = quote.open if quote.open > 0 else quote.pre_close
    lots = AMOUNTS["fee"] / opening / 100
    ratio = mean_capacity(prior) / (lots * 100)
    if flow == "proportional":
        step = np.ceil(lots * ratio.clip(0.25, 4)).astype(int) * 100
    elif flow == "inverse":
        step = np.ceil(lots * (1 / np.maximum(ratio, 0.01)).clip(0.5, 3)).astype(int) * 100
    elif flow == "thin":
        step = np.where(ratio < 0.25, 100, int(np.ceil(lots)) * 100)
    elif flow == "liquid":
        step = np.where(ratio >= 1, 100, int(np.ceil(lots)) * 100)
    else:
        raise ValueError(flow)
    due = target // step * step
    due[FLUSH] = target[FLUSH]
    if hold_day <= 2:
        due[1:] = np.where(close[:-1] >= quote.pre_close * (1.195 if quote.board20 else 1.095), 0, due[1:])
    due[target == qty] = qty
    return np.maximum.accumulate(due)


def adjust(key, target, qty, quote, close, hold_day, prior, *, flow, timing, wait):
    due = target_for_flow(target, qty, quote, close, hold_day, prior, flow)
    if timing == "off" or hold_day != 1 or key[0].year == 2021:
        return due
    action, bp = timing.split("_")
    threshold = int(bp) / 10000
    forecast = np.concatenate(([0.0], wait[key]))[STAGES]
    if action == "both":
        due = np.where(forecast > threshold, 0, due)
    acceleration = qty if action != "half" else qty // 200 * 100
    due = np.where(forecast < -threshold, np.maximum(due, acceleration), due)
    sealed = close[:-1] >= quote.pre_close * (1.195 if quote.board20 else 1.095)
    due[1:] = np.where(sealed, 0, due[1:])
    due[target == qty] = qty
    return np.maximum.accumulate(due)


def orders(pool, deep):
    frame = pool.copy()
    confirmed = frame.slot.le(-11)
    mode = "conf_payoff_only"
    frame["original_payoff"] = frame.payoff
    correction = pd.Series(0.0, index=frame.index)
    if deep == "none":
        mode = "none"
    elif deep == "pos345":
        mode = "conf_ens"
    elif deep in ("penalty05", "penalty10", "risk", "joint", "loose", "tight"):
        correction -= (0.01 if deep == "penalty10" else 0.005) * frame.deep_jump2
        if deep in ("risk", "joint"):
            correction -= 0.02 * (frame.pred_tail - 0.30).clip(lower=0)
        if deep in ("loose", "tight"):
            correction += 0.0025 if deep == "loose" else -0.0025
    elif deep == "screen":
        correction = correction.mask(frame.deep_jump2 > 0.5, -np.inf)
    elif deep == "repair":
        correction = correction.mask((frame.ratio < 2) | (frame.imbalance < 0.03), -np.inf)
    elif deep not in ("pay20", "drift"):
        raise ValueError(deep)
    frame.loc[confirmed, "payoff"] += correction.loc[confirmed]
    picked = build_portfolio(frame, deep_mode=mode, deep_limit="ind20").copy()
    picked["payoff"] = picked.pop("original_payoff")
    if deep in ("pos345", "joint"):
        tight = picked.slot.gt(0) & picked.position.ge(3)
        picked.loc[tight, "limit"] = np.minimum(picked.limit, np.floor(picked.pred_price * 101 + 1e-7) / 100)[
            tight
        ]
    if deep in ("drift", "joint"):
        # Deep candidates only. Keep the original exchange and reference price caps.
        limit = (picked.deep_drift + 0.005).clip(0.01, 0.025)
        cap = pool.loc[confirmed].set_index(KEY).limit
        new = np.floor(picked.indicative * (1 + limit) * 100 + 1e-7) / 100
        is_deep = picked.slot.lt(0)
        picked.loc[is_deep, "limit"] = np.minimum(
            new[is_deep].to_numpy(),
            cap.reindex(pd.MultiIndex.from_frame(picked.loc[is_deep, KEY])).to_numpy(),
        )
    return picked


def allocate_gap(picks, weight):
    if weight in ("vol", "night"):
        return size(picks, weight)
    if weight not in PHASES["weight"]:
        raise ValueError(weight)
    log_weight = pd.Series(0.0, index=picks.index)
    if weight in ("gap", "joint", "night_tail"):
        prediction = picks.pred_night if weight == "night_tail" else picks.pred_gap
        log_weight += (prediction / 0.015).clip(-1, 1)
    if weight in ("tail", "joint", "excess", "night_tail"):
        risk = picks.pred_tail
        if weight == "excess":
            risk = (risk - 0.30).clip(lower=0)
        log_weight -= 2 * risk
    raw = np.exp(log_weight) / picks.volatility.clip(0.015, 0.10).fillna(0.05)
    return picks.assign(budget_fraction=(raw / raw.groupby(picks.date).transform("sum")).clip(upper=0.34))


def inputs(periods, cutoff):
    pool = read_deep_pool(periods, cutoff)
    years = sorted({int(str(year)[:4]) for year in periods} - {2021})
    gap = pd.concat([read_frame(DEST / f"opening{y}_{cutoff}.duckdb") for y in years])
    pool = pool.merge(gap, on=KEY, how="left", validate="many_to_one")
    warmup = pool.date.dt.year.eq(2021)
    pool.loc[warmup, "pred_gap"] = pool.pred_night[warmup]
    pool.loc[warmup, "pred_tail"] = pool.loss[warmup]
    if pool[["pred_gap", "pred_tail"]].isna().any().any():
        raise ValueError("Unscored entry")
    table = pd.concat([read_frame(DEST / f"wait{y}_{cutoff}.duckdb") for y in years]).set_index(
        KEY, verify_integrity=True
    )
    scores = table[[f"wait_{n}" for n in OBS]].to_numpy()
    if not np.isfinite(scores).all():
        raise ValueError("Unscored observation")
    wait = dict(zip(table.index, scores, strict=True))
    return pool, load_sell_signals(AUDIT_DIR, cutoff), wait


def liquidity_book(years):
    book = load_book(years)
    for year in years:
        file = DEST / f"extra{year}.duckdb"
        if file.exists():
            add_paths(book, read_frame(file))
    return book


def run(book, picks, mkt, signals, wait, config, **opts):
    callback = partial(adjust, flow=config["flow"], timing=config["timing"], wait=wait)
    stats, nav, logs, trades = replay(
        book, picks, mkt, signals, "minute", adjust_target=callback, extra_dir=DEST, **opts
    )
    equity = nav.nav.shift().fillna(opts.get("capital", 1e6))
    gap = nav.first_night / equity
    stats["es5_bp"] = gap.nsmallest(int(np.ceil(0.05 * len(nav)))).mean() * 10000
    deep = trades.merge(
        picks[KEY + ["slot"]], left_on=["entry", "ts_code"], right_on=KEY, validate="one_to_one"
    )
    deep = deep[deep.slot.lt(0)]
    stats.update(deep_fills=len(deep), deep_net=deep.net_return.mean(), deep_pnl=deep.pnl.sum())
    return stats, nav, logs, trades


def develop():
    book = liquidity_book(DEV)
    mkt = market(DEV)
    pool, signals, wait = inputs(DEV, 57)
    choice = BASE.copy()
    rows = []
    for field, options in PHASES.items():
        eligible = []
        for value in options:
            config = {**choice, field: value}
            picks = allocate_gap(orders(pool, config["deep"]), config["weight"])
            stats = run(book, picks, mkt, signals, wait, config)[0]
            if not eligible:
                reference = stats["first_night_bp"]
            qualifies = field != "weight" or stats["first_night_bp"] >= reference
            if qualifies:
                eligible.append((stats["score"], config))
            rows.append({"phase": field, **config, **stats, "qualifies": qualifies})
            print(
                field,
                value,
                f"annual={stats['annual']:.2%} dd={stats['drawdown']:.2%} score={stats['score']:.4f} first={stats['first_night_bp']:.2f}",
                flush=True,
            )
        choice = max(eligible, key=lambda item: item[0])[1]
        print("locked", choice, flush=True)
    table = pd.DataFrame(rows)
    choices = {
        "selected": choice,
        "return": table.loc[table.annual.idxmax(), list(BASE)].to_dict(),
        "defensive": table.loc[table.drawdown.idxmax(), list(BASE)].to_dict(),
    }
    with atomic_file_batch(DEST) as files:
        table.to_csv(files.path("development.csv"), index=False)
        files.path("choice.json").write_text(json.dumps(choices, indent=2))


if __name__ == "__main__":
    develop()
