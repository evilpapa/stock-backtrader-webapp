"""Causal auction breadth, previous-close risk controls and five-ticket allocation."""

import numpy as np
import pandas as pd

from scripts.attack_husky.r02_volume_data import benchmark
from scripts.attack_husky.r38_clock import CLOCKS
from scripts.attack_husky_panel import CACHE, KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

DEST = CACHE / "r40"
POLICIES = (
    "r37",
    "drawdown",
    "breadth",
    "trend",
    "brake",
    "night",
    "payoff",
    "rank",
    "defense",
    "joint",
    "rank_brake",
    "joint_brake",
)


def breadth(ticks, clock):
    if clock not in CLOCKS:
        raise ValueError(clock)
    q = ticks.loc[ticks.ts_code.str.startswith(("00", "30", "60", "688"))]
    if q.duplicated(KEY).any():
        raise ValueError("Duplicate quote")

    def snapshot(stamp, rows):
        price = rows["last" + stamp]
        reference = rows["pre_close" + stamp]
        time = rows["md_time" + stamp]
        if time.gt(92400000 + 1000 * int(stamp)).any():
            raise ValueError("Late quote")
        return (price / reference - 1).where(price.gt(0) & reference.gt(0) & time.notna())

    if clock == "mix":
        sz = q.ts_code.str.endswith(".SZ")
        gap = pd.concat([snapshot("54", q[sz]), snapshot("57", q[~sz])]).reindex(q.index)
    else:
        gap = snapshot(clock, q)
    valid = gap.dropna()
    frame = pd.DataFrame(
        {"advance": valid.gt(0), "deep": valid.lt(-0.03000001), "date": q.loc[valid.index, "date"]}
    )
    return frame.groupby("date").agg(
        advance=("advance", "mean"), deep=("deep", "mean"), quotes=("deep", "size")
    )


def market_state(panel, index):
    if not np.array_equal(panel.index, index.index) or not panel.quotes.gt(0).all():
        raise ValueError("Missing auction session")
    result = panel.copy()
    past = panel[["advance", "deep"]].shift().rolling(60, min_periods=20)
    result["cold"] = past.quantile(0.15).advance
    result["panic"] = past.quantile(0.85).deep
    result["stress"] = result.advance.lt(result.cold) & result.deep.gt(result.panic)
    close = index.shift()
    result["weak"] = close.lt(close.rolling(20).mean()) & close.lt(close.shift(5))
    return result


def prepare():
    index = benchmark().loc["2020-01-01":"2026-11-30"]
    fields = KEY + [name + s for s in ("54", "57") for name in ("last", "pre_close", "md_time")]
    groups = {clock: [] for clock in CLOCKS}
    for y in range(2020, 2027):
        ticks = read_frame(CACHE / f"auction{y}.duckdb", columns=fields)
        ticks = ticks[ticks.date.isin(index.index)]
        for c in CLOCKS:
            groups[c].append(breadth(ticks, c))
    with atomic_file_batch(DEST) as batch:
        for c, parts in groups.items():
            frame = market_state(pd.concat(parts).sort_index(), index)
            frame.to_csv(batch.path(f"breadth_{c}.csv"))
            print(c, len(frame), frame.stress.sum(), frame.quotes.min(), flush=True)


def risk_inputs(clock, nav):
    risk = (
        pd.read_csv(DEST / f"breadth_{clock}.csv", index_col="date", parse_dates=True).loc[nav.index].copy()
    )
    if not nav.index.is_monotonic_increasing or nav.index.has_duplicates or nav.drawdown.isna().any():
        raise ValueError("Invalid shadow returns")
    risk["prior_drawdown"] = nav.drawdown.shift(1, fill_value=0.0)
    risk["brake"] = risk.prior_drawdown.le(-0.08) & (risk.stress | risk.weak)
    return risk


def allocate(picks, risk, policy):
    if policy not in POLICIES:
        raise ValueError(policy)
    f = picks.copy()
    if f.duplicated(KEY).any() or not f.groupby("date").size().eq(5).all():
        raise ValueError("Invalid daily portfolio")
    state = risk.loc[f.date].set_axis(f.index)
    scale = pd.Series(1.0, index=f.index)
    if policy == "drawdown":
        scale.loc[state.prior_drawdown.le(-0.08)] = 0.7
        scale.loc[state.prior_drawdown.le(-0.14)] = 0.4
    elif policy == "breadth":
        scale.loc[state.stress] = 0.5
    elif policy == "trend":
        scale.loc[state.weak] = 0.7
    elif policy.endswith("brake"):
        scale.loc[state.brake] = 0.5
    if policy in POLICIES[5:]:
        night = np.exp((f.pred_night.fillna(0) / 0.015).clip(-1, 1))
        rank = 1.9 - 0.3 * f.position
        payoff = np.exp(f.payoff.groupby(f.date).rank(pct=True) - 0.6)
        defense = np.exp(0.6 - f.loss.groupby(f.date).rank(pct=True))
        multiplier = {
            "night": night,
            "rank": rank,
            "payoff": payoff,
            "defense": defense,
            "joint": np.sqrt(payoff * night),
            "rank_brake": np.sqrt(rank * night),
            "joint_brake": np.sqrt(payoff * night),
        }[policy]
        raw = f.budget_fraction * multiplier
        f["budget_fraction"] = (raw / raw.groupby(f.date).transform("sum")).clip(upper=0.34)
    f["scale"] = scale
    f["budget_fraction"] *= scale
    if (
        not f.budget_fraction.between(0, 0.340000001).all()
        or f.groupby("date").budget_fraction.sum().gt(1 + 1e-9).any()
    ):
        raise ValueError("Invalid exposure")
    return f


if __name__ == "__main__":
    prepare()
