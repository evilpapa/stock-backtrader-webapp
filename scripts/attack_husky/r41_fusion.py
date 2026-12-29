"""Route complete five-ticket proposals before the auction match, then allocate cash once."""

import numpy as np
import pandas as pd

from scripts.attack_husky.r39_calibrate import adjusted, calibration
from scripts.attack_husky.r40_risk import CLOCKS, allocate

ROUTES = (
    "r40",
    "fixed32",
    "fixed38",
    "fixed39",
    "clock",
    "clock_cal",
    "clock_wide",
    "stress32",
    "edge",
    "fallback32",
)


def route_dates(fifth, risk, clock, mode):
    if clock not in CLOCKS or mode not in ROUTES:
        raise ValueError("Unknown auction clock or route")
    complete = clock == "57"
    standard = "r37" if complete else "r39"
    fixed = {"r40": "r37", "fixed32": "r32", "fixed38": "r38", "fixed39": "r39"}
    route = pd.Series(fixed.get(mode, standard), index=fifth.index, name="route")
    alternative = fifth.slot.eq(-35)
    if mode == "stress32":
        route.loc[risk.loc[fifth.index, "stress"]] = "r32"
    elif mode == "edge":
        route[:] = np.where(alternative & fifth.edge.gt(0.01), "r37", "r39")
    elif mode == "fallback32" and complete:
        route[:] = np.where(alternative, "cal37", "r32")
    elif mode == "clock_cal" and complete:
        route[:] = "cal37"
    elif mode == "clock_wide" and complete:
        route[:] = "wide37"
    return route


def alternatives(frames, clock):
    forecast = calibration(clock)
    wide = frames["r37"].copy()
    low = wide.gap.lt(-0.03000001)
    wide.loc[low, "limit"] = wide.loc[low, "ceiling_bid"]
    return {
        **frames,
        "r39": adjusted(frames["r38"], forecast, "hybrid"),
        "cal37": adjusted(frames["r37"], forecast, "hybrid"),
        "wide37": wide,
    }


def combine(frames, risk, clock, mode, policy):
    ref = frames["r37"]
    fifth = ref.loc[ref.position.eq(5)].set_index("date", verify_integrity=True)
    route = route_dates(fifth, risk, clock, mode)
    pieces = []
    for key, days in route.groupby(route):
        f = frames[key]
        pieces.append(f.loc[f.date.isin(days.index)].assign(route=key))
    selected = pd.concat(pieces, ignore_index=True).sort_values(["date", "position"]).reset_index(drop=True)
    if len(selected) != len(ref) or selected.duplicated(["date", "position"]).any():
        raise ValueError("Invalid routed portfolio")
    if not selected.limit.gt(0).all() or selected.limit.gt(selected.ceiling_bid + 1e-8).any():
        raise ValueError("Price constraint violation")
    return allocate(selected, risk, policy)
