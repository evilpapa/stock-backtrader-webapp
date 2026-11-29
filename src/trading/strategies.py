"""Strategy catalog and adapters from native signals to executable portfolios.

No adapter infers symbols from display names, guesses exchange holidays, or
turns a research index into a traded security. Callers supply those mappings.
"""
from __future__ import annotations

import math

import pandas as pd

from src.execution_targets import (
    STRATEGIES as STRATEGIES,
    StrategySpec as StrategySpec,
    TargetPortfolio as TargetPortfolio,
    backtrader_targets as backtrader_targets,
    export_backtrader_targets as export_backtrader_targets,
    mapped_weights as mapped_weights,
    next_trade_date as next_trade_date,
    strategy_spec as strategy_spec,
    trading_calendar as trading_calendar,
    weight_targets as weight_targets,
    write_targets as write_targets,
)


def dual_rotation_targets(result, calendar, *, symbol_map=None):
    """Combine overlapping positive/reverse baskets using native allocation w."""
    weights = {}
    for day, baskets in result.holdings.items():
        w = float(result.weights.loc[day, "w"])
        if not math.isfinite(w) or not 0 <= w <= 1:
            raise ValueError("invalid dual rotation allocation")
        combined = {}
        for codes, allocation in ((baskets["pos"], w), (baskets["rev"], 1 - w)):
            if len(codes) != len(set(codes)):
                raise ValueError("duplicate ETF in basket")
            for code in codes:
                combined[code] = combined.get(code, 0.) + allocation / len(codes)
        weights[day] = combined
    return weight_targets("sector_rotation_dual", weights, calendar, symbol_map=symbol_map)


def dual_rotation_latest_target(strategy, data, calendar, *, symbol_map=None):
    """Export the original latest_target, with the actual next session date."""
    native = strategy.latest_target(data)
    signal = pd.Timestamp(native["signal_date"])
    trade = next_trade_date(signal, calendar)
    if signal.to_period("W-SUN") == pd.Timestamp(trade).to_period("W-SUN"):
        raise ValueError("latest dual signal must be the final trading session of its week")
    return weight_targets("sector_rotation_dual", {signal: native["target"]}, calendar,
                          symbol_map=symbol_map)[0]


def timing_targets(positions, constituents, calendar):
    """Apply the unshifted timing exposure to an explicit investable basket.

    constituents is a mapping of signal dates to symbol weights, or a DataFrame
    indexed by signal date. An abstract microcap index is never sent as a stock.
    """
    if positions.index.has_duplicates:
        raise ValueError("duplicate timing date")
    baskets = constituents.to_dict(orient="index") if isinstance(constituents, pd.DataFrame) else constituents
    baskets = {pd.Timestamp(day).normalize(): weights for day, weights in baskets.items()}
    weights = {}
    for day, exposure in positions.items():
        day = pd.Timestamp(day).normalize()
        exposure = float(exposure)
        if not math.isfinite(exposure) or not 0 <= exposure <= 1:
            raise ValueError("invalid timing exposure")
        if not exposure:
            weights[day] = {}
            continue
        if day not in baskets:
            raise ValueError(f"missing point-in-time constituent basket: {day.date()}")
        basket = mapped_weights(baskets[day])
        if not basket:
            raise ValueError("positive timing exposure requires constituents")
        weights[day] = {code: exposure * weight for code, weight in basket.items()}
    return weight_targets("micro_cap_timing_plus", weights, calendar)


def write_native_weights(weights_by_date, path):
    """Export unshifted native portfolios, preserving all-cash signal dates."""
    from pathlib import Path

    rows = []
    for day, weights in weights_by_date.items():
        weights = mapped_weights(weights)
        for symbol, weight in (weights or {"": 0.}).items():
            rows.append({"date": pd.Timestamp(day).date().isoformat(), "symbol": symbol, "weight": weight})
    if not rows:
        raise ValueError("no native target portfolios")
    frame = pd.DataFrame(rows)
    if frame.duplicated(["date", "symbol"]).any():
        raise ValueError("duplicate native target/date")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False)
    return frame


def to_backtrader_ohlcv(raw):
    """Adapt normalized DataHub bars without changing units or adjustment.

    Keep amount for SmallCapPandasData and attrs for source/version tracing.
    """
    frame = raw.copy()
    required = ["open", "high", "low", "close", "volume"]
    if set(required) - set(frame) or frame.empty:
        raise ValueError("normalized OHLCV columns are required")
    values = frame["date"] if "date" in frame else frame["datetime"] if "datetime" in frame else frame.index
    if pd.api.types.is_numeric_dtype(values):
        values = values.astype(str)
    dates = pd.DatetimeIndex(pd.to_datetime(values, errors="raise"))
    if dates.tz is not None:
        dates = dates.tz_convert("Asia/Shanghai").tz_localize(None)
    dates = dates.normalize()
    if dates.hasnans or dates.has_duplicates:
        raise ValueError("one daily bar per symbol/session is required")
    frame["date"] = dates
    frame.index = dates
    extra = ["amount"] if "amount" in frame else []
    result = frame[["date", *required, *extra]].sort_index()
    result.attrs.update(raw.attrs)
    return result


def run_backtrader_signals(strategy_id, price_data, calendar, *, params=None, initial_cash=1_000_000.,
                           stake=100, symbol_map=None):
    """Run original strategy code on supplied OHLCV; return next-session signals.

    price_data is already acquired/normalized by DataHub, or synthetic in tests.
    Supply the full trading calendar, including the session after the final bar.
    """
    import backtrader as bt
    import src.strategy as strategy_module
    from src.strategy.small_cap import SmallCapPandasData
    from src.utils.commission import ChinaStockCommission

    spec = strategy_spec(strategy_id)
    if spec.kind != "backtrader":
        raise ValueError("use the native adapter for this strategy")
    params = dict(params or {})
    if strategy_id == "turtle_trading" and params.get("allow_short") is not False:
        raise ValueError("set allow_short=False explicitly for cash execution")
    if not price_data:
        raise ValueError("price_data is required")
    if not math.isfinite(initial_cash) or initial_cash <= 0 or stake <= 0:
        raise ValueError("positive initial cash and stake are required")
    days = trading_calendar(calendar)
    cerebro = bt.Cerebro(stdstats=False, cheat_on_open=strategy_id == "mysterious_spiral")
    for name, raw in price_data.items():
        frame = to_backtrader_ohlcv(raw)
        if not frame.index.isin(days).all():
            raise ValueError("price dates are absent from trading calendar")
        frame = frame.sort_index()
        feed = SmallCapPandasData if strategy_id == "small_cap" else bt.feeds.PandasData
        cerebro.adddata(feed(dataname=frame), name=name)
    cerebro.broker.setcash(initial_cash)
    cerebro.broker.addcommissioninfo(ChinaStockCommission())
    cerebro.addsizer(bt.sizers.FixedSize, stake=stake)
    cerebro.addstrategy(getattr(strategy_module, spec.class_name), **params)
    strategy = cerebro.run()[0]
    return backtrader_targets(strategy, days, strategy_id=strategy_id, symbol_map=symbol_map)
