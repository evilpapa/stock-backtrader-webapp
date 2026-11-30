"""Adapt normalized market bars to the Backtrader session feed."""

import pandas as pd


def to_backtrader_ohlcv(raw: pd.DataFrame, *, require_unique_sessions: bool = True) -> pd.DataFrame:
    """Index normalized bars by local session while preserving amount and provenance."""
    required = ["open", "high", "low", "close", "volume"]
    if set(required) - set(raw) or raw.empty:
        raise ValueError("normalized OHLCV columns are required")
    values = raw["date"] if "date" in raw else raw["datetime"] if "datetime" in raw else raw.index
    if pd.api.types.is_numeric_dtype(values):
        values = values.astype(str)
    dates = pd.DatetimeIndex(pd.to_datetime(values, errors="raise"))
    if dates.tz is not None:
        dates = dates.tz_convert("Asia/Shanghai").tz_localize(None)
    dates = dates.normalize()
    if dates.hasnans or (require_unique_sessions and dates.has_duplicates):
        raise ValueError("one daily bar per symbol/session is required")
    extra = ["amount"] if "amount" in raw else []
    frame = raw[[*required, *extra]].copy()
    frame.insert(0, "date", dates)
    frame.index = dates
    return frame.sort_index(kind="stable")
