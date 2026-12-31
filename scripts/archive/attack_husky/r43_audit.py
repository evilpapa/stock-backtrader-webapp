"""Reconstruct snapshot inputs, equal-budget tickets and realized fifth-seat outcomes."""

import numpy as np
import pandas as pd

from scripts.archive.attack_husky.r40_develop import KEY, nav_at
from scripts.attack_husky.r42_repair import DEST
from scripts.archive.attack_husky.r43_review import ARMS, STAGES, chosen
from scripts.attack_husky_panel import CACHE
from src.datahub.duckdb_frames import read_frame


def tickets(stage, arm):
    folder = DEST / stage / arm
    picks = pd.read_csv(folder / "picks.csv", parse_dates=["date"], float_precision="round_trip")
    orders = pd.read_csv(folder / "orders.csv", parse_dates=["date"])
    closed = pd.read_csv(folder / "trades.csv", parse_dates=["entry"]).rename(columns={"entry": "date"})
    f = picks.merge(
        orders.loc[orders.side.eq("buy"), KEY + ["wanted", "shares", "gross", "fees"]],
        on=KEY,
        how="left",
        validate="1:1",
    )
    f = f.merge(closed[KEY + ["pnl"]], on=KEY, how="left", validate="1:1")
    if f.shares.isna().any() or ((f.budget_fraction == 0) & (f.wanted != 0)).any():
        raise ValueError("Ticket mismatch")
    f.loc[f.shares.eq(0), "pnl"] = 0
    return f.set_index(["date", "position"], verify_integrity=True).sort_index()


def check_ticks():
    frames = []
    for stage in ("full", "early", "mixed"):
        for arm in ("r42", "joint"):
            f = pd.read_csv(
                DEST / stage / arm / "picks.csv",
                parse_dates=["date"],
                usecols=KEY + ["matched", "imbalance", "slope"],
            )
            f["clock"] = STAGES[stage]
            if stage == "mixed":
                f["clock"] = np.where(f.ts_code.str.endswith(".SZ"), "54", "57")
            frames.append(f.assign(stage=stage, arm=arm))
            if chosen("r42") == "liquid":
                check_weights(stage, arm)
    data = pd.concat(frames, ignore_index=True)
    fields = ["last", "bid_size1", "bid_size2", "ask_size2", "md_time"]
    cols = KEY + ["lastbase"] + [name + c for c in ("54", "57") for name in fields]
    for year, group in data.groupby(data.date.dt.year):
        raw = read_frame(CACHE / f"auction{year}.duckdb", columns=cols).set_index(KEY, verify_integrity=True)
        for c, part in group.groupby("clock"):
            q = raw.reindex(pd.MultiIndex.from_frame(part[KEY])).set_axis(part.index)
            p = q["last" + c]
            volume = q["bid_size1" + c]
            buy = q["bid_size2" + c]
            sell = q["ask_size2" + c]
            if not q["md_time" + c].le(92400000 + 1000 * int(c)).all():
                raise ValueError("Missing or late snapshot")
            for name, x in [
                ("matched", p * volume * 100),
                ("slope", p / q.lastbase - 1),
                ("imbalance", (buy - sell) / (volume + buy + sell)),
            ]:
                np.testing.assert_allclose(part[name], x, rtol=1e-12, atol=1e-12)
    return data.groupby(["stage", "arm", "clock"]).size().rename("verified").reset_index()


def check_weights(stage, arm):
    source = "r37" if arm == "r42" else "r43"
    base = tickets(stage, source)
    actual = tickets(stage, arm)
    pd.testing.assert_index_equal(base.index, actual.index)
    pd.testing.assert_series_equal(base.ts_code, actual.ts_code)
    pd.testing.assert_series_equal(base.limit, actual.limit)
    active = base.budget_fraction.gt(0)
    ranked = base.matched.where(active).groupby(level="date").rank(pct=True)
    weights = base.budget_fraction * np.exp(ranked.fillna(0))
    weights *= np.where((base.slope > 0) & (base.imbalance > 0), 1.5, 1)
    reserve = base.get("reserved", pd.Series(0.0, index=base.index))
    available = 1 - reserve.groupby(level="date").transform("sum")
    expected = weights * available / weights.groupby(level="date").transform("sum")
    np.testing.assert_allclose(actual.budget_fraction, expected.clip(upper=0.34), rtol=0, atol=1e-12)


def fixed(arm):
    ref = tickets("full", "r37")
    new = tickets("fixed", arm)
    pd.testing.assert_index_equal(ref.index, new.index)
    actual = tickets("full", arm)
    for field in ("ts_code", "limit", "budget_fraction"):
        pd.testing.assert_series_equal(new[field], actual[field])
    nav = nav_at(DEST / "full" / "r37")
    batch = np.minimum(nav.cash, nav.nav / 2).shift(1, fill_value=500000)
    budget = batch.reindex(new.index.get_level_values("date")).to_numpy()
    np.testing.assert_allclose(new.budget_cap, new.budget_fraction * budget, atol=1e-6, rtol=0)
    cols = ["ts_code", "budget_fraction", "wanted", "shares", "pnl", "matched", "slope", "imbalance"]
    f = ref[cols].add_prefix("old_").join(new[cols].add_prefix("new_"))
    f["stock"] = new.ts_code.ne(ref.ts_code)
    f["size"] = new.budget_fraction.ne(ref.budget_fraction)
    if arm == "r42" and (f.stock.any() or new.limit.ne(ref.limit).any()):
        raise ValueError("Selection drift")
    if arm == "r43":
        if f["size"].any() or (f.stock & (f.index.get_level_values("position") != 5)).any():
            raise ValueError("Unexpected fifth-seat sizing or selection")
        if chosen("r43") == "veto" and (f.stock & (~ref.slot.eq(-35) | new.slot.eq(-35))).any():
            raise ValueError("Unexpected substitute")
    same = ~(f.stock | f["size"])
    np.testing.assert_array_equal(ref.loc[same, ["wanted", "shares"]], new.loc[same, ["wanted", "shares"]])
    f["budget"] = budget
    f["delta"] = new.pnl - ref.pnl
    f["delta_bp"] = 10000 * f.delta / budget
    if arm == "r42":
        f["weak"] = new.weak
        f["support"] = new.supported
        f["rank"] = new.matched.groupby(level="date").rank()
    return f.reset_index()


def seat_stats():
    rows = []
    for stage in STAGES:
        for arm in ARMS:
            f = tickets(stage, arm).xs(5, level="position")
            for year, part in f.groupby(f.index.year):
                orders = part.wanted.gt(0)
                filled = part.shares.gt(0)
                rows.append(
                    {
                        "stage": stage,
                        "arm": arm,
                        "year": year,
                        "days": len(part),
                        "sent": orders.sum(),
                        "fills": filled.sum(),
                        "fill_rate": filled.sum() / max(1, orders.sum()),
                        "open": part.pnl.isna().sum(),
                        "replaced": part.slot.eq(-35).sum(),
                        "cash": part.budget_fraction.eq(0).sum(),
                        "closed_pnl": part.pnl.sum(),
                    }
                )
    return pd.DataFrame(rows)
