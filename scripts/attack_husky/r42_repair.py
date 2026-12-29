"""Condition individual exposure on market weakness and visible auction recovery."""

import numpy as np
import pandas as pd

from scripts.attack_husky.r40_risk import CLOCKS
from scripts.attack_husky.r40_risk import DEST as PRIOR

DEST = PRIOR.parent / "r42"
MODES = (
    "r37",
    "crisis",
    "weak",
    "risk",
    "transfer_weak",
    "transfer",
    "support",
    "deep",
    "joint_transfer",
    "liquid",
    "joint_support",
)


def state(clock):
    if clock not in CLOCKS:
        raise ValueError(clock)
    return pd.read_csv(PRIOR / f"breadth_{clock}.csv", index_col="date", parse_dates=True)


def tilt(f, market, mode):
    if mode not in MODES:
        raise ValueError(mode)
    if f.duplicated(["date", "position"]).any() or not f.groupby("date").size().eq(5).all():
        raise ValueError("Incomplete portfolio")
    if (
        not np.isfinite(f[["slope", "gap", "imbalance", "loss", "payoff", "matched", "budget_fraction"]])
        .all()
        .all()
    ):
        raise ValueError("Missing risk feature")
    out = f.copy()
    dates = f.date
    prior = f.budget_fraction
    active = prior.gt(0)
    positive = f.slope.gt(0) & f.imbalance.gt(0) & active
    deep = f.gap.lt(-0.03000001)
    supported = positive | (deep & (f.slope.gt(0) | f.imbalance.gt(0)))
    at_risk = (f.loss.ge(0.30) | f.pred_night.le(-0.01)) & ~supported & active
    stress = dates.map(market.stress)
    weak = dates.map(market.weak)
    if stress.isna().any() or weak.isna().any():
        raise ValueError("Missing preopen state")
    out["supported"] = positive
    out["at_risk"] = at_risk
    out["weak"] = weak
    out["stress"] = stress
    weights = prior.copy()
    if mode in ("joint_transfer", "joint_support", "support", "deep", "liquid"):
        multiplier = pd.Series(1.0, index=f.index)
        if mode.startswith("joint"):
            rank = f.payoff.where(active).groupby(dates).rank(pct=True).fillna(0.6)
            multiplier *= np.exp((rank - 0.6 + (f.pred_night.fillna(0) / 0.015).clip(-1, 1)) / 2)
        if mode == "liquid":
            rank = f.matched.where(active).groupby(dates).rank(pct=True).fillna(0.6)
            multiplier *= np.exp(rank - 0.6)
        if mode != "joint_transfer":
            multiplier.loc[positive & (deep if mode == "deep" else True)] *= 1.5
        raw = prior * multiplier
        # Keep the fifth seat's explicit cash reserve out of the normalization.
        cash = f.get("reserved", pd.Series(0.0, index=f.index)).groupby(dates).transform("sum")
        weights = (raw / raw.groupby(dates).transform("sum") * (1 - cash)).clip(upper=0.34)
    if mode in ("crisis", "weak", "risk", "transfer_weak", "transfer", "joint_transfer"):
        cut = at_risk.copy()
        if mode == "crisis":
            cut &= weak & stress
        elif mode in ("weak", "transfer_weak"):
            cut &= weak | stress
        freed = weights.where(cut, 0.0) * 0.5
        weights = weights - freed
        if "transfer" in mode:
            eligible = prior.where(positive, 0.0)
            share = eligible / eligible.groupby(dates).transform("sum").replace(0, np.nan)
            weights = (weights + freed.groupby(dates).transform("sum") * share.fillna(0)).clip(upper=0.34)
    out["budget_fraction"] = weights
    if not weights.between(0, 0.340000001).all() or weights.groupby(dates).sum().gt(1 + 1e-9).any():
        raise ValueError("Invalid allocation")
    return out
