"""Executable strategy targets and their signal-date and trading-date contract."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Mapping

import pandas as pd

from src.datahub.ticker import TickerMapper


def iso_day(value: str | date) -> str:
    return date.fromisoformat(str(value)).isoformat()


TARGET_COLUMNS = ["signal_date", "trade_date", "symbol", "target_weight"]


def validate_targets(frame: pd.DataFrame) -> pd.DataFrame:
    missing = set(TARGET_COLUMNS) - set(frame)
    if missing:
        raise ValueError(f"missing target columns: {sorted(missing)}")
    frame = frame.copy()
    if "strategy_id" in frame and (frame.strategy_id.isna().any()
            or frame.strategy_id.astype(str).str.strip().eq("").any()
            or frame.strategy_id.nunique() != 1):
        raise ValueError("one nonempty strategy_id per target file is required")
    if frame.empty:
        raise ValueError("no target portfolios")
    for column in ("signal_date", "trade_date"):
        dates = pd.to_datetime(frame[column], errors="raise")
        if dates.isna().any():
            raise ValueError("missing target date")
        frame[column] = dates.dt.strftime("%Y-%m-%d")
    frame["symbol"] = frame.symbol.fillna("").map(
        lambda value: TickerMapper.normalize(str(value)) if str(value).strip() else "")
    frame["target_weight"] = pd.to_numeric(frame.target_weight, errors="raise")
    if (not frame.signal_date.lt(frame.trade_date).all()
            or not frame.target_weight.between(0, 1).all()):
        raise ValueError("invalid target dates/weights")
    if frame.duplicated(["trade_date", "symbol"]).any():
        raise ValueError("duplicate target/date")
    for _, group in frame.groupby("trade_date", sort=False):
        if group.signal_date.nunique() != 1 or group.target_weight.sum() > 1 + 1e-8:
            raise ValueError("invalid rebalance target")
        cash = group.symbol.eq("")
        if cash.any() and (len(group) != 1 or group.target_weight.iloc[0] != 0):
            raise ValueError("cash rebalance must be a single empty symbol with zero weight")
    return frame.sort_values(["trade_date", "symbol"]).reset_index(drop=True)


def target_weights(frame: pd.DataFrame) -> dict[str, float]:
    """Read one validated portfolio, including the explicit all-cash marker."""
    frame = validate_targets(frame)
    if frame.trade_date.nunique() != 1:
        raise ValueError("select exactly one trade date")
    return {row.symbol: float(row.target_weight) for row in frame.itertuples()
            if row.symbol and row.target_weight > 0}


@dataclass(frozen=True)
class TargetPortfolio:
    strategy_id: str
    signal_date: str
    trade_date: str
    weights: Mapping[str, float]

    def to_frame(self) -> pd.DataFrame:
        if not self.strategy_id or not self.strategy_id.strip():
            raise ValueError("strategy_id is required")
        signal, trade = iso_day(self.signal_date), iso_day(self.trade_date)
        rows = [{"signal_date": signal, "trade_date": trade,
                 "symbol": symbol, "target_weight": weight}
                for symbol, weight in self.weights.items()]
        if not rows:
            rows = [{"signal_date": signal, "trade_date": trade,
                     "symbol": "", "target_weight": 0.}]
        frame = validate_targets(pd.DataFrame(rows))
        frame["strategy_id"] = self.strategy_id
        return frame

    def execute(self, engine, quotes, *, now):
        if engine.strategy_id != self.strategy_id:
            raise ValueError("signal strategy differs from execution portfolio")
        return engine.rebalance(target_weights(self.to_frame()), quotes,
                                signal_date=self.signal_date, trade_date=self.trade_date, now=now)


def write_targets(portfolios, path: str | Path) -> pd.DataFrame:
    frames = [portfolio.to_frame() for portfolio in portfolios]
    if not frames:
        raise ValueError("no target portfolios")
    frame = pd.concat(frames, ignore_index=True)
    if frame.strategy_id.nunique() != 1:
        raise ValueError("one strategy per target file is required")
    frame = validate_targets(frame)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False)
    return frame


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: str
    title: str
    kind: str
    class_name: str | None = None


STRATEGIES = {
    spec.strategy_id: spec for spec in (
        StrategySpec("ma", "单均线", "backtrader", "MaStrategy"),
        StrategySpec("macross", "双均线", "backtrader", "MaCrossStrategy"),
        StrategySpec("etf_momentum", "ETF动量", "backtrader", "EtfMomentumStrategy"),
        StrategySpec("qb_etf_momentum", "QB ETF动量", "backtrader", "QbEtfMomentumStrategy"),
        StrategySpec("leading_rotation", "龙头轮动", "backtrader", "LeadingRotationStrategy"),
        StrategySpec("sector_rotation", "行业轮动", "backtrader", "SectorRotationStrategy"),
        StrategySpec("small_cap", "小市值", "backtrader", "SmallCapStrategy"),
        StrategySpec("mysterious_spiral", "神秘螺旋", "backtrader", "MysteriousSpiralStrategy"),
        StrategySpec("turtle_trading", "海龟交易（现金多头）", "backtrader", "TurtleTradingStrategy"),
        StrategySpec("equal_weight", "等权持有", "backtrader", "EqualWeightStrategy"),
        StrategySpec("just_buy_hold", "买入持有", "backtrader", "JustBuyHoldStrategy"),
        StrategySpec("sector_rotation_dual", "双轮行业ETF", "dual"),
        StrategySpec("micro_cap_timing_plus", "微盘择时增强", "timing"),
        StrategySpec("free_cash_flow", "自由现金流", "weights"),
        StrategySpec("free_cash_flow_account", "自由现金流约束账户", "weights"),
        StrategySpec("intraday46", "46因子中证500", "targets"),
    )
}


def strategy_spec(strategy_id):
    try:
        return STRATEGIES[strategy_id]
    except KeyError as exc:
        raise ValueError(f"unknown strategy {strategy_id!r}; choose from {', '.join(STRATEGIES)}") from exc


def trading_calendar(calendar) -> pd.DatetimeIndex:
    days = pd.DatetimeIndex(pd.to_datetime(calendar)).normalize()
    if days.empty or days.hasnans or days.has_duplicates or days.tz is not None:
        raise ValueError("calendar must contain unique, timezone-naive trading dates")
    return days.sort_values()


def next_trade_date(signal_date, calendar):
    days = trading_calendar(calendar)
    day = pd.Timestamp(signal_date).normalize()
    if day not in days:
        raise ValueError(f"signal date is not in trading calendar: {day.date()}")
    following = days[days > day]
    if following.empty:
        raise ValueError(f"calendar needs a trading date after signal {day.date()}")
    return following[0].date().isoformat()


def mapped_weights(weights: Mapping, symbol_map=None):
    symbol_map = symbol_map or {}
    result = {}
    for name, weight in weights.items():
        weight = float(weight)
        if not math.isfinite(weight) or weight < 0:
            raise ValueError("cash execution does not support short/nonfinite weights")
        if weight == 0:
            continue
        symbol = TickerMapper.normalize(symbol_map.get(name, name))
        if symbol in result:
            raise ValueError(f"multiple asset names map to the same security: {symbol}")
        result[symbol] = weight
    if sum(result.values()) > 1 + 1e-8:
        raise ValueError("cash execution does not support leveraged target weights")
    return result


def weight_targets(strategy_id, weights_by_date, calendar, *, symbol_map=None):
    """Unshifted close-time target weights, including explicit empty portfolios."""
    strategy_spec(strategy_id)
    days = trading_calendar(calendar)
    result = []
    seen = set()
    for day, weights in sorted(weights_by_date.items(), key=lambda pair: pd.Timestamp(pair[0])):
        signal = pd.Timestamp(day).date().isoformat()
        if signal in seen:
            raise ValueError(f"duplicate signal date: {signal}")
        seen.add(signal)
        result.append(TargetPortfolio(strategy_id, signal, next_trade_date(signal, days),
                                      mapped_weights(weights, symbol_map)))
    return result


def backtrader_targets(strategy, calendar, *, strategy_id=None, symbol_map=None):
    if strategy_id is None:
        matches = [spec.strategy_id for spec in STRATEGIES.values()
                   if spec.class_name and any(cls.__name__ == spec.class_name for cls in type(strategy).__mro__)]
        if len(matches) != 1:
            raise ValueError("supply a registered strategy_id")
        strategy_id = matches[0]
    spec = strategy_spec(strategy_id)
    if spec.kind != "backtrader":
        raise ValueError("strategy is not a Backtrader strategy")
    if not any(cls.__name__ == spec.class_name for cls in type(strategy).__mro__):
        raise ValueError("strategy class does not match strategy_id")
    if strategy_id == "turtle_trading" and strategy.p.allow_short:
        raise ValueError("cash execution requires TurtleTradingStrategy(allow_short=False)")
    names = [data._name for data in strategy.datas]
    if len(names) != len(set(names)):
        raise ValueError("data feeds need unique names")
    native = {}
    for row in getattr(strategy, "rebalance_history", []):
        weights = row.get("target_weights_by_name")
        if weights is None:
            weights = row.get("target_weights", row.get("weights"))
        if weights is None:
            continue
        if not isinstance(weights, Mapping):
            if len(weights) != len(names):
                raise ValueError("target array does not match feed names")
            weights = dict(zip(names, weights))
        signal = pd.Timestamp(row.get("signal_date", row.get("date"))).date().isoformat()
        if "execution_date" in row and next_trade_date(signal, calendar) != str(row["execution_date"]):
            raise ValueError("native execution date differs from trading calendar")
        native[signal] = dict(weights)
    for day, row in getattr(strategy, "execution_order_history", {}).items():
        if day in native:
            continue
        if not math.isfinite(row["equity"]) or row["equity"] <= 0:
            raise ValueError("invalid signal-time equity")
        native[day] = {name: size * row["prices"][name] / row["equity"]
                       for name, size in row["sizes"].items() if size != 0}
    return weight_targets(strategy_id, native, calendar, symbol_map=symbol_map)


def export_backtrader_targets(strategy, calendar, output_path, *, strategy_id=None, symbol_map=None):
    return write_targets(backtrader_targets(strategy, calendar, strategy_id=strategy_id,
                                            symbol_map=symbol_map), output_path)
