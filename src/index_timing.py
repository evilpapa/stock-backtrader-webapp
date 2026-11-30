"""Signal and return rules shared by the two index-timing research paths."""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.strategy_evaluation import evaluate_returns


@dataclass(frozen=True, slots=True)
class IndexTimingParams:
    ma_window: int = 20
    fast_ma: int = 10
    rsrs_window: int = 18
    zscore_window: int = 600
    slope_buy: float = 1.0
    slope_sell: float = 0.8
    zscore_buy: float = 0.7
    zscore_sell: float = -0.7


DEFAULT_INDEX_TIMING_PARAMS = IndexTimingParams()


def _threshold_position(score: pd.Series, buy_above: float, sell_below: float) -> pd.Series:
    orders = pd.Series(np.nan, index=score.index)
    orders.loc[score > buy_above] = 1.0
    orders.loc[score < sell_below] = 0.0
    return orders.ffill().fillna(0.0)


def build_signals(
    bars: pd.DataFrame, params: IndexTimingParams = DEFAULT_INDEX_TIMING_PARAMS,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Compute indicators and close-of-session targets from chronological bars, including warm-up."""
    close = bars["close"]
    ma_slow = close.rolling(params.ma_window).mean()
    ma_fast = close.rolling(params.fast_ma).mean()
    low_window = bars["low"].rolling(params.rsrs_window)
    beta = low_window.cov(bars["high"]).div(low_window.var().replace(0, np.nan))
    past_beta = beta.shift(1).rolling(params.zscore_window, min_periods=2)
    zscore = (beta - past_beta.mean()).div(past_beta.std().replace(0, np.nan))
    indicators = pd.DataFrame({
        "MA": close - ma_slow,
        "SMA_Cross": ma_fast - ma_slow,
        "RSRS_slope": beta,
        "RSRS_zscore": zscore,
    })
    targets = pd.DataFrame({
        "MA": _threshold_position(indicators["MA"], 0.0, 0.0),
        "SMA_Cross": _threshold_position(indicators["SMA_Cross"], 0.0, 0.0),
        "RSRS_slope": _threshold_position(beta, params.slope_buy, params.slope_sell),
        "RSRS_zscore": _threshold_position(zscore, params.zscore_buy, params.zscore_sell),
        "buy_hold": 1.0,
    }, index=bars.index)
    return indicators, targets


def backtest_period(
    bars: pd.DataFrame, targets: pd.DataFrame, start: str, end: str,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return daily gross returns and positions for an inclusive window, starting at its first execution."""
    position = targets.shift(1, fill_value=0.0).loc[start:end]
    previous_position = position.shift(1, fill_value=0.0)
    sample = bars.loc[start:end]
    execution_price = sample["open"].fillna(sample["close"])
    before_execution = (execution_price / sample["close"].shift(1) - 1.0).fillna(0.0)
    after_execution = sample["close"] / execution_price - 1.0
    returns = (
        (1.0 + previous_position.mul(before_execution, axis=0))
        * (1.0 + position.mul(after_execution, axis=0))
        - 1.0
    )
    return returns, position


def summarize(returns: pd.Series, position: pd.Series) -> dict:
    """Combine shared performance metrics with realized-window position statistics."""
    evaluation = evaluate_returns(returns)
    changes = position.diff()
    return evaluation.metrics | evaluation.scoring | {
        "entries": int(changes.fillna(position).gt(0).sum()),
        "exits": int(changes.lt(0).sum()),
        "invested_fraction": float(position.mean()),
    }
