"""Pre-auction tail sizing and delayed T+1 release after five complete minutes."""

from functools import partial

import numpy as np
import pandas as pd

from scripts.attack_husky.r23_batch import release
from scripts.attack_husky.r44_models import DEST, KEY

MODES = ("r42", "prior", "failed", "fade", "fast15", "fast30", "half15", "tilt", "cash", "tilt15")


def forecasts(clock):
    return pd.read_csv(
        DEST / f"forecast_{clock}.csv", parse_dates=["date", "end"], float_precision="round_trip"
    ).set_index(KEY, verify_integrity=True)


def size(f, signals, mode):
    if mode not in MODES:
        raise ValueError(mode)
    out = f.join(signals, on=KEY, validate="one_to_one")
    active = out.date.dt.year.gt(2021)
    if out.loc[active, ["tail", "wait", "end"]].isna().any().any():
        raise ValueError("Missing prediction")
    if mode in ("tilt", "tilt15"):
        rank = out["tail"].groupby(out.date).rank(pct=True)
        raw = out.budget_fraction * np.exp(0.6 - rank)
        out.loc[active, "budget_fraction"] = (raw / raw.groupby(out.date).transform("sum")).clip(upper=0.34)[
            active
        ]
    if mode == "cash":
        highest = out["tail"].groupby(out.date).rank(method="first", ascending=False).eq(1)
        out.loc[highest & out["tail"].gt(0.30), "budget_fraction"] *= 0.5
    return out


def fast(quote, close, weak, wait, mode):
    if not (quote.pre_close > 0 and quote.open > 0):
        return False
    gap = quote.open / quote.pre_close - 1
    if mode == "prior":
        return weak and gap < -0.015
    if mode == "failed":
        return gap < -0.015 and 0 < close[4] < min(quote.open, close[0])
    if mode == "fade":
        return gap > 0.015 and 0 < close[4] < quote.open
    return wait < (-0.003 if mode == "fast30" else -0.0015)


def advance(key, target, qty, quote, close, hold_day, prior, *, lookup, mode):
    if hold_day != 1 or key not in lookup or not fast(quote, close, *lookup[key], mode):
        return target
    amount = qty // 200 * 100 if mode == "half15" else qty
    ramp = np.zeros_like(target)
    ramp[6:30] = np.arange(1, 25) * (amount // 100) // 24 * 100
    ramp[30:] = amount
    # Apply fee-sized batches and the previous-bar seal before combining with the original target.
    early = release(ramp, qty, quote, close, hold_day, "fee")
    sealed = close[:-1] >= quote.pre_close * (1.195 if quote.board20 else 1.095)
    early[1:] = np.where(sealed, 0, early[1:])
    return np.maximum(target, np.maximum.accumulate(early))


def adjustment(picks, mode):
    if mode in ("r42", "cash", "tilt"):
        return None
    f = picks.loc[picks.end.notna()]
    weak = f.pred_night.lt(-0.01) | f.loss.ge(0.30)
    keys = list(zip(f.end, f.ts_code, strict=True))
    lookup = dict(zip(keys, zip(weak, f["wait"], strict=True), strict=True))
    if len(lookup) != len(f):
        raise ValueError("Ambiguous T+1 signal")
    return partial(advance, lookup=lookup, mode=mode)
