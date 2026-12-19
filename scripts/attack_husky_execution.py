"""Cash-constrained T+1 cohort accounting and its fixed-ticket research label."""

import itertools
from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd

from scripts.attack_husky_panel import CACHE, KEY, index_prices
from src.datahub.duckdb_frames import read_frame


def fees(gross, date, sell=False, commission_rate=0.00025):
    transfer = np.where(date < pd.Timestamp("2022-04-29"), 0.00002, 0.00001)
    stamp = np.where(date < pd.Timestamp("2023-08-28"), 0.001, 0.0005) if sell else 0
    return np.where(gross > 0, np.maximum(5.0, gross * commission_rate) + gross * (transfer + stamp), 0.0)


def order_size(limit, budget, star, commission_rate=0.00025):
    # Reserve the minimum fee and a conservative transfer buffer before rounding.
    rate = 1.0 + commission_rate + 0.00002
    shares = np.maximum(0, np.floor((budget - 5) / (rate * limit) / 100)) * 100
    return np.where(star & (shares < 200), 0, shares)


def quantities(order, auction, limit, lots, participation, star):
    cap = np.floor(lots * participation) * 100
    filled = np.minimum(order, cap)
    return np.where((auction > 0) & (auction < limit) & (filled >= np.where(star, 200, 100)), filled, 0)


def split(shares, weight, star):
    minimum = np.where(star, 200, 100)
    am = np.floor(shares * weight / 100) * 100
    return np.where((am < minimum) | (shares - am < minimum), shares, am)


def year_data(year, cutoff=57):
    index = index_prices()
    index = index[index.index.year == year]
    panel = read_frame(CACHE / f"panel{year}_{cutoff}.duckdb")
    exits = read_frame(CACHE / f"exit{year}.duckdb").set_index(KEY, verify_integrity=True)
    days = index.index
    # Remove the last potential entry by calendar, including for training labels.
    panel = panel[panel.date < days[-1]].sort_values(KEY).reset_index(drop=True)
    panel["union"] = panel.u1 | panel.u2 | panel.u3
    panel["eligible"] = panel.gap.abs().le(0.03000001) & panel.ratio.notna() & panel.slope.notna()
    panel["random"] = np.random.default_rng(42).random(len(panel))
    panel["star"] = panel.ts_code.str.startswith("688")
    return panel, exits, index


def labels(panel, exits, index):
    """T+1 net proceeds for a 50k ticket. Keep unfilled/censored rows for diagnostics."""
    days = index.index
    tomorrow = panel.date.map(dict(itertools.pairwise(days)))
    sales = exits.reindex(pd.MultiIndex.from_arrays([tomorrow, panel.ts_code])).reset_index(drop=True)
    order = order_size(panel.limit, 50000, panel.star)
    qty = quantities(order, panel.auction, panel.limit, panel.lots, 0.15, panel.star)
    cost = qty * panel.auction
    cost += fees(cost, panel.date)
    am = np.minimum(split(qty, sales.weight, panel.star), sales.am_cap)
    am = np.where(panel.star & ((am < 200) | ((qty > am) & (qty - am < 200))), 0, am)
    pm = qty - am
    price_scale = panel.close / sales.pre_close
    proceeds = np.zeros(len(panel))
    for side, size in [("am", am), ("pm", pm)]:
        gross = size * sales[side] * price_scale * 0.9985
        net = gross - fees(gross, tomorrow, True)
        proceeds += np.where(size == 0, 0, np.where(sales[side + "_cap"] >= size, net, np.nan))
    panel["filled"] = qty > 0
    panel["label"] = proceeds / cost.where(cost > 0) - 1
    return panel


@dataclass
class Lot:
    code: str
    bought: pd.Timestamp
    qty: int
    mark: float
    scale: float = 1.0
    missing_days: int = 0


@dataclass
class PortfolioState:
    cash: float
    nav: float
    holdings: list[Lot] = field(default_factory=list)


def simulate(
    picks,
    exits,
    index,
    *,
    capital=1_000_000,
    count=10,
    participation=0.15,
    slip=15,
    dynamic=False,
    residual=False,
    buy_impact=0,
    stale_days=None,
    sell_plan=None,
    weighted=False,
    commission_rate=0.00025,
    state: PortfolioState | None = None,
):
    cash = nav = capital
    holdings = []
    if state is not None:
        cash, nav = state.cash, state.nav
        holdings = [replace(lot) for lot in state.holdings]
    activity, curve = [], []
    sell_slices = 0
    by_date = {date: list(group.itertuples()) for date, group in picks.groupby("date")}
    if count <= 0 or any(len(rows) > count for rows in by_date.values()) or picks.duplicated(KEY).any():
        raise ValueError("Expected at most one buy per symbol and at most count buys per day")
    if weighted:
        weights = picks["budget_fraction"]
        if not weights.between(0, 1).all() or weights.groupby(picks.date).sum().gt(1 + 1e-10).any():
            raise ValueError("Invalid daily allocation")
        if not picks.budget_cap.ge(0).all():
            raise ValueError("Invalid cash cap")
    # Index the scheduled exits in one pass. Retry blocked lots on later days.
    days = index.index
    scheduled = picks.date.map(dict(itertools.pairwise(days)))
    keys = pd.MultiIndex.from_arrays([scheduled, picks.ts_code])
    quotes = {
        (r.date, r.ts_code): r
        for r in exits.reindex(keys).dropna(subset=["close"]).reset_index().itertuples()
    }
    for date in index.index:
        batch = min(cash, nav / 2)
        buys = []
        for row in by_date.get(date, []):
            if not (row.limit > 0):
                activity.append((date, row.ts_code, date, "skip", 0, 0, 0, 0, cash))
                continue
            ticket = min(batch * row.budget_fraction, row.budget_cap) if weighted else batch / count
            budget = ticket / (1 + buy_impact / 10000)
            order = int(order_size(row.limit, budget, row.star, commission_rate))
            qty = int(quantities(order, row.auction, row.limit, row.lots, participation, row.star))
            gross = qty * row.auction if qty else 0.0
            if residual and qty < order and row.early_low < row.limit and row.early_volume > 0:
                extra = min(order - qty, int(row.early_volume // 10000) * 100)
                if qty + extra >= (200 if row.star else 100):
                    qty += extra
                    gross += extra * row.limit
            fee = float(fees(gross, date, commission_rate=commission_rate)) + gross * buy_impact / 10000
            cash -= gross + fee
            if cash < -1e-6:
                raise ArithmeticError("Budget exceeded")
            if qty:
                if not row.close > 0:
                    raise ValueError("Missing close on filled buy")
                buys.append(Lot(row.ts_code, date, qty, row.close))
            activity.append((date, row.ts_code, date, "buy", order, qty, gross, fee, cash))
        consumed = {}
        for lot in holdings:
            quote = quotes.get((date, lot.code))
            if quote is None and (date, lot.code) in exits.index:
                quote = exits.loc[(date, lot.code)]
            if quote is None or not (quote.close > 0 and quote.pre_close > 0):
                lot.missing_days += 1
                continue
            lot.missing_days = 0
            # Synthetic total-return units preserve the mark through ex-dates.
            lot.scale = lot.mark / quote.pre_close
            lot.mark = quote.close * lot.scale
            star = lot.code.startswith("688")
            windows = sell_plan(date, lot, quote) if sell_plan is not None else None
            if windows is None:
                accelerate = dynamic and quote.fast
                morning = lot.qty if accelerate else int(split(lot.qty, quote.weight, star))
                windows = [
                    ("am", morning, quote.am_cap, quote.am),
                    ("pm", None, quote.pm_cap, quote.pm),
                ]
            for side, target, capacity, vwap, *per_minute in windows:
                if not lot.qty:
                    break
                wanted = lot.qty if target is None else target
                key = (lot.code, side)
                used = consumed.get(key, 0)
                qty = int(min(wanted, capacity - used))
                if star and (qty < 200 or 0 < lot.qty - qty < 200):
                    qty = 0
                gross = qty * lot.scale * vwap * (1 - slip / 10000) if qty else 0.0
                if per_minute:
                    minute_fills, minute_prices = per_minute[0]
                    if int(minute_fills.sum()) != qty:
                        raise ArithmeticError("Minute and window fills do not reconcile")
                    sell_slices += np.count_nonzero(minute_fills)
                    minute_gross = minute_fills * (lot.scale * (1 - slip / 10000)) * minute_prices
                    fee = float(fees(minute_gross, date, True, commission_rate).sum())
                else:
                    fee = float(fees(gross, date, True, commission_rate))
                lot.qty -= qty
                consumed[key] = used + qty
                cash += gross - fee
                activity.append((date, lot.code, lot.bought, side, wanted, qty, gross, fee, cash))
        holdings = [lot for lot in holdings if lot.qty] + buys
        # Haircut stale marks without releasing cash or discarding the lot on resumption.
        nav = cash + sum(
            lot.qty * lot.mark for lot in holdings if stale_days is None or lot.missing_days < stale_days
        )
        curve.append((date, cash, nav, len(holdings), len(holdings) - len(buys)))
    log = pd.DataFrame(
        activity, columns=["date", "ts_code", "entry", "side", "wanted", "shares", "gross", "fees", "cash"]
    )
    equity = pd.DataFrame(curve, columns=["date", "cash", "nav", "lots", "overdue"]).set_index("date")
    log.attrs["sell_slices"] = sell_slices
    if state is not None:
        state.cash, state.nav, state.holdings = cash, nav, holdings
    return equity, log
