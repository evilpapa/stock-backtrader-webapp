"""Construct point-in-time candidates separately from fill and exit outcomes."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from src.datahub.duckdb_frames import read_frame, write_frame

CACHE = Path("data/attack_husky")
KEY = ["date", "ts_code"]
DAILY = [
    "r1",
    "r3",
    "r5",
    "r10",
    "r20",
    "r60",
    "excess",
    "dd",
    "volatility",
    "peak",
    "body",
    "upper",
    "lower",
    "range",
    "turn",
    "turn20",
    "activity",
    "relative_volume",
    "cap",
    "price",
    "amplitude",
    "gap_yesterday",
    "market",
    "breadth",
    "board20",
]
QUOTE = ["gap", "slope", "ratio", "intensity", "growth", "gap_relative", "age", "gap_vol"]
DEPTH = ["imbalance", "pressure", "buy_depth", "sell_depth", "net_flow", "large_flow", "flow5"]


def index_prices():
    data = read_frame(CACHE / "index.duckdb")
    data.index = pd.to_datetime(data.trade_date)
    return data.close.sort_index()


def history(kind, year, days):
    start = max(2019 if kind == "daily" else 2020, year - 1)
    frame = pd.concat([read_frame(CACHE / f"{kind}{y}.duckdb") for y in range(start, year + 1)])
    frame = frame[frame.date.isin(days) & frame.ts_code.str.startswith(("00", "30", "60", "688"))]
    if set(frame.date.unique()) != set(days[days.year >= start]):
        raise ValueError(f"Missing {kind} partition {year}")
    return frame.set_index(KEY, verify_integrity=True).sort_index()


def rank(values):
    return values.rank(axis=1, pct=True)


def daily_signals(daily, index, year, *, volume_study=False, last_only=False):
    def wide(name):
        return daily[name].unstack().reindex(index.index)

    close = wide("close")
    amount = wide("amount")
    turnover = wide("turnover_rate")
    price_return = close / wide("pre_close") - 1
    adjusted = (1 + price_return).cumprod()
    opening = wide("open")
    high, low = wide("high"), wide("low")
    spread = (high - low).replace(0, np.nan)
    cap = rank(wide("circ_mv"))
    avg = amount.rolling(20).mean()
    turn20 = turnover.rolling(20).mean()
    vol = price_return.rolling(20).std()
    peak = price_return.rolling(20).max()
    ret3 = adjusted / adjusted.shift(3) - 1
    ret5 = adjusted / adjusted.shift(5) - 1
    ret60 = adjusted / adjusted.shift(60) - 1
    excess = ret5.sub(index.pct_change(5), axis=0)
    drawdown = adjusted / adjusted.rolling(10).max() - 1
    upper = (high - np.maximum(opening, close)) / spread
    activity = rank(amount).rolling(20).max()
    observations = close.rolling(90).count()
    enough = observations.eq(90)
    if volume_study:
        enough = observations.ge(80) & close.rolling(20).count().eq(20)
    eligible = (
        enough
        & (cap > 0.10)
        & wide("st").eq(False)
        & turnover.notna()
        & (amount > 0)
    )
    active = (peak > 0.05) & (activity > 0.8)
    u1 = active & (drawdown >= -0.12) & (drawdown <= -0.04) & (ret3 < 0)
    disagreement = (amount > 1.3 * avg) & ((close / opening < 0.97) | (upper > 0.5))
    u2 = (price_return.rolling(10).max() >= 0.08) & (drawdown > -0.15) & disagreement.rolling(3).max().eq(1)
    u3 = (excess < -0.04) & (rank(avg) > 0.7) & (rank(turn20) > 0.6) & (rank(vol) > 0.6) & (ret60 > -0.20)
    universe = eligible & (active | u2 | u3)
    if volume_study:
        # High turnover can qualify a previously popular name without a limit-up.
        rotation = (rank(turn20) > 0.7) & (rank(avg) > 0.5) & (drawdown < -0.02)
        universe |= eligible & rotation
    row, col = np.where(universe.to_numpy()[:-1])
    in_year = index.index.year[row + 1] == year
    if last_only:
        in_year &= row == len(index) - 2
    row, col = row[in_year], col[in_year]
    signals = pd.DataFrame({"date": index.index[row + 1], "ts_code": close.columns[col]})

    def take(matrix):
        return matrix.to_numpy()[row, col]

    for name, matrix in {
        "active": active,
        "u1": u1,
        "u2": u2,
        "u3": u3,
        "r1": price_return,
        "r3": ret3,
        "r5": ret5,
        "r60": ret60,
        "excess": excess,
        "dd": drawdown,
        "volatility": vol,
        "peak": peak,
        "upper": upper,
        "turn": turnover,
        "turn20": turn20,
        "activity": activity,
        "cap": cap,
        "price": close,
        "amount": amount,
    }.items():
        signals[name] = take(matrix)
    for n in (10, 20):
        signals[f"r{n}"] = take(adjusted / adjusted.shift(n) - 1)
    signals["body"] = take(close / opening - 1)
    signals["lower"] = take((np.minimum(close, opening) - low) / spread)
    signals["range"] = take((high - low) / close)
    signals["relative_volume"] = take(amount / avg)
    signals["amplitude"] = take(((high - low) / close).rolling(20).mean())
    signals["gap_yesterday"] = take(opening / wide("pre_close") - 1)
    signals["market"] = index.pct_change(5).to_numpy()[row]
    signals["breadth"] = (price_return.gt(0).sum(axis=1) / price_return.count(axis=1)).to_numpy()[row]
    signals["board20"] = signals.ts_code.str.startswith("688") | (
        signals.ts_code.str.startswith("30") & (signals.date >= "2020-08-24")
    )
    signals["large_flow"] = take(wide("large") / amount)
    signals["net_flow"] = take(wide("net") / amount)
    signals["flow5"] = take((wide("large") / amount).rolling(5).mean())
    if volume_study:
        volume = wide("vol")
        typical = volume.rolling(20).median()
        signals["observations"] = take(observations)
        signals["rotation"] = take(rotation)
        signals["shrink"] = take(volume.rolling(3).mean() / typical)
        signals["surge"] = take(volume.rolling(20).max() / typical)
        signals["vol_yday"] = take(volume / typical)
        signals["amount20"] = take(avg)
        signals["free_cap"] = take(wide("free_share") * close)
        signals["pe"] = take(wide("pe_ttm"))
        signals["turn_f"] = take(wide("turnover_rate_f"))
        signals["turn_rank"] = take(rank(turnover))
        signals["preceding_peak"] = take(price_return.rolling(5).max())
        signals["prev_gap"] = take((opening / wide("pre_close") - 1).rolling(5).mean())
        signals["limit_count"] = take(wide("limit_hit").rolling(30, min_periods=20).sum())
    return signals.set_index(KEY)


def add_quote(signals, ticks, cutoff):
    suffix = str(cutoff)
    matched = ticks["last" + suffix] * ticks["bid_size1" + suffix] * 100
    prior = matched.unstack().shift().rolling(20).median().stack(future_stack=True)
    quote = ticks.reindex(signals.index)
    price = quote["last" + suffix]
    volume = quote["bid_size1" + suffix]
    buy, sell = quote["bid_size2" + suffix], quote["ask_size2" + suffix]
    out = signals.copy()
    out["gap"] = price / quote["pre_close" + suffix] - 1
    out["slope"] = price / quote.lastbase - 1
    out["ratio"] = matched.reindex(out.index) / prior.reindex(out.index)
    out["intensity"] = price * volume / (10 * out.amount)
    out["growth"] = volume / quote.bid_size1base - 1
    out["gap_relative"] = out.gap - out.gap.groupby(level="date").transform("median")
    out["age"] = (92400000 + 1000 * cutoff - quote["md_time" + suffix]) / 1000
    out["gap_vol"] = out.gap / out.volatility
    out["imbalance"] = (buy - sell) / (volume + buy + sell)
    out["pressure"] = (buy - sell) / volume
    out["buy_depth"] = buy / volume
    out["sell_depth"] = sell / volume
    out["limit"] = np.minimum(np.floor(price * 100.5 + 1e-7) / 100, quote["max" + suffix])
    out["floor"] = quote["min" + suffix]
    out["indicative"] = price
    out = out.replace([np.inf, -np.inf], np.nan)
    return out


def execution(daily, minute, ticks, year):
    bars = minute.reindex(daily.index)
    am, pm = bars.am_vol, bars.pm_vol
    # Historical time-of-day allocation is known before the exit day.
    mix = (am / (am + pm)).unstack().shift().rolling(20, min_periods=10).mean()
    result = daily[["open", "close", "pre_close", "high", "low"]].copy()
    result["weight"] = mix.stack(future_stack=True).reindex(daily.index).fillna(0.5)
    result["fast"] = (result.open >= 1.02 * result.pre_close) & (bars.ten < result.open)
    floor = ticks.min57.reindex(daily.index)
    # Locked limit quotes can have no valid matched bid. Fall back to board rules.
    codes = result.index.get_level_values("ts_code")
    dates = result.index.get_level_values("date")
    growth = codes.str.startswith("688") | (codes.str.startswith("30") & (dates >= "2020-08-24"))
    fallback = np.where(growth, 0.80, np.where(daily.st, 0.95, 0.90))
    floor = floor.fillna(np.floor(result.pre_close * fallback * 100 + 0.500001) / 100)
    for side in ("am", "pm"):
        volume = bars[side + "_vol"]
        vwap = bars[side + "_amount"] / volume.where(volume > 0)
        valid = (vwap > floor + 0.0001) & vwap.between(result.low - 0.011, result.high + 0.011)
        result[side] = vwap.where(valid)
        result[side + "_cap"] = (volume * 0.01).where(valid, 0).floordiv(100) * 100
    return result.loc[dates.year == year]


def panel(year):
    prices = index_prices()
    prices = pd.concat([prices[prices.index.year < year].tail(100), prices[prices.index.year == year]])
    daily = history("daily", year, prices.index)
    ticks = history("auction", year, prices.index)
    bars = history("minute", year, prices.index)
    signals = daily_signals(daily, prices, year)
    exits = execution(daily, bars, ticks, year)
    write_frame(CACHE / f"exit{year}.duckdb", exits.reset_index())
    for cutoff in (57, 54):
        if cutoff == 54 and year == 2020:
            continue
        data = add_quote(signals, ticks, cutoff)
        data = data.join(ticks[["auction", "lots", "value"]]).join(exits[["close", "open"]])
        print(
            year,
            cutoff,
            len(data),
            data.gap.count(),
            data.ratio.count(),
            "mismatch",
            ((data.auction - data.open).abs() > 0.005).sum(),
            flush=True,
        )
        write_frame(CACHE / f"panel{year}_{cutoff}.duckdb", data.reset_index())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("years", type=int, nargs="+")
    for selected in parser.parse_args().years:
        panel(selected)
