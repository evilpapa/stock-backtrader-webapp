"""统一数据标准化 Pipeline 和质量校验。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .exceptions import DataValidationError
from .models import BAR_DATA_KINDS, Adjust, DataKind, DataRequest, DataResult
from .ticker import TickerMapper


BAR_COLUMNS = [
    "symbol", "datetime", "open", "high", "low", "close", "volume", "amount",
    "pre_close", "adj_factor", "source", "frequency", "adjust",
]
TICK_FIELD_ALIASES = {
    "last": "lastPrice",
    "bid": "bidPrice",
    "ask": "askPrice",
    "bid_volume": "bidVol",
    "ask_volume": "askVol",
}
BASIC_COLUMNS = [
    "symbol", "name", "exchange", "market", "security_type", "industry",
    "list_date", "delist_date", "status", "source",
]
FINANCIAL_REQUIRED_COLUMNS = ["symbol", "end_date", "ann_date", "f_ann_date", "report_type", "source"]


@dataclass(frozen=True)
class UnitConfig:
    """Provider 原始单位到统一单位的乘数。

    Tushare 的 ``vol`` 按接口文档是手、``amount`` 是千元，因此默认是
    ``100`` 和 ``1000``；XtQuant 单位由本地终端/桥接返回，默认显式配置为
    原值，同时允许在 YAML 中覆盖，避免把单位差异藏在业务代码里。
    """

    volume_factor: float = 1.0
    amount_factor: float = 1.0
    volume_unit: str = "share"
    amount_unit: str = "CNY"


@dataclass
class Normalizer:
    """按 Pipeline 顺序执行字段、时间、单位、类型、去重和校验。"""

    ticker_mapper: TickerMapper = field(default_factory=TickerMapper)
    unit_configs: Mapping[str, UnitConfig] = field(default_factory=lambda: {
        "tushare": UnitConfig(volume_factor=100.0, amount_factor=1000.0, volume_unit="share", amount_unit="CNY"),
        "xtquant": UnitConfig(),
        "xtquant_minute": UnitConfig(volume_factor=100.0),
        # QMT 同步到 DuckDB 后已经是股、元，不再做 Tushare 的手/千元换算。
        "cache": UnitConfig(),
        "mock": UnitConfig(),
    })
    timezone: str = "Asia/Shanghai"

    def normalize(self, result: DataResult, request: DataRequest) -> DataResult:
        frame = result.data.copy() if isinstance(result.data, pd.DataFrame) else pd.DataFrame(result.data)
        is_bar = result.data_kind in BAR_DATA_KINDS
        if is_bar:
            frame = self._normalize_bars(frame, result, request)
        elif result.data_kind == DataKind.STOCK_BASIC:
            frame = self._normalize_basic(frame, result)
        elif result.data_kind == DataKind.TRADE_CALENDAR:
            frame = self._normalize_calendar(frame, result)
        elif result.data_kind == DataKind.FINANCIAL:
            frame = self._normalize_financial(frame, result, request)
        elif result.data_kind == DataKind.ADJ_FACTOR:
            frame = self._normalize_adj_factor(frame, result)
        frame.attrs.update(result.metadata)
        if is_bar:
            frame.attrs.update(frequency=request.frequency, adjust=request.adjust.value)
        frame.attrs.update({
            "source": result.source,
            "data_kind": result.data_kind.value,
            "timestamp_semantics": result.timestamp_semantics.value,
            "request_id": result.request_id or request.request_id,
            "data_version": self.version(frame, result.source, request),
        })
        return DataResult(
            frame, result.source, result.data_kind, result.request_id or request.request_id,
            result.timestamp_semantics, dict(frame.attrs),
        )

    def _normalize_bars(self, frame: pd.DataFrame, result: DataResult, request: DataRequest) -> pd.DataFrame:
        is_tick = result.data_kind == DataKind.TICK
        columns = [*BAR_COLUMNS, *TICK_FIELD_ALIASES] if is_tick else BAR_COLUMNS
        if frame.empty:
            return pd.DataFrame(columns=columns)
        if is_tick:
            for column, native in TICK_FIELD_ALIASES.items():
                values = frame.get(column, frame.get(native))
                frame[column] = np.nan if values is None else pd.to_numeric(
                    values.map(self._first_book_level), errors="coerce"
                )
        frame = self._rename(frame, {
            "ts_code": "symbol", "code": "symbol", "ticker": "symbol",
            "trade_date": "datetime", "trade_time": "datetime", "date": "datetime", "time": "datetime", "bar_time": "datetime",
            "vol": "volume", "lastPrice": "close", "lastClose": "pre_close",
            "preClose": "pre_close", "adj": "adj_factor",
        })
        if "symbol" not in frame:
            symbols = self.ticker_mapper.normalize_many(request.symbols)
            frame["symbol"] = symbols[0] if len(symbols) == 1 else None
        frame["symbol"] = frame["symbol"].map(self.ticker_mapper.normalize)
        if "datetime" not in frame:
            raise DataValidationError(f"{result.source} 行情缺少时间字段")
        frame["datetime"] = _datetime(frame["datetime"], self.timezone)
        unit_key = f"{result.source}_{result.data_kind.value}"
        config = self.unit_configs.get(unit_key, self.unit_configs.get(result.source, UnitConfig()))
        if result.metadata.get("provider_unit_contract") == "tushare-stk-mins-share-cny":
            config = UnitConfig()
        for column in ("open", "high", "low", "close", "pre_close", "adj_factor", "volume", "amount"):
            if column not in frame:
                frame[column] = pd.NA
            if column not in {"volume", "amount"}:
                frame[column] = pd.to_numeric(frame[column], errors="coerce")
        frame["volume"] = pd.to_numeric(frame["volume"], errors="coerce") * config.volume_factor
        frame["amount"] = pd.to_numeric(frame["amount"], errors="coerce") * config.amount_factor
        frame["source"] = result.source
        frame["frequency"] = request.frequency
        frame["adjust"] = Adjust(request.adjust).value
        keys = ["symbol", "datetime"]
        frame = frame.drop_duplicates(subset=keys, keep="last")
        frame = frame.sort_values(["symbol", "datetime"]).reset_index(drop=True)
        if result.data_kind == DataKind.REALTIME and result.source == "xtquant":
            # Before the opening match QMT publishes the book with zero placeholders
            # for the unformed daily range. Keep the indicative book in execution_state.
            local = frame["datetime"].dt.tz_convert("Asia/Shanghai")
            auction = local.dt.hour.eq(9) & local.dt.minute.between(15, 24)
            unformed = auction & frame[["open", "high", "low"]].eq(0).all(axis=1) & frame["close"].ge(0)
            if unformed.any():
                frame.loc[unformed, ["open", "high", "low"]] = np.nan
                frame.loc[unformed & frame["close"].eq(0), "close"] = np.nan
        self._validate_ohlc(frame, result.source)
        return frame[columns]

    @staticmethod
    def _first_book_level(value: Any) -> Any:
        if isinstance(value, (list, tuple, np.ndarray)):
            return next(iter(value), np.nan)
        return value

    def _normalize_basic(self, frame: pd.DataFrame, result: DataResult) -> pd.DataFrame:
        frame = self._rename(frame, {
            "ts_code": "symbol", "stock_code": "symbol", "market": "market",
            "InstrumentName": "name", "OpenDate": "list_date", "ExpireDate": "delist_date",
            "stock_type": "security_type", "list_date": "list_date", "delist_date": "delist_date",
        })
        if "symbol" in frame:
            frame["symbol"] = frame["symbol"].map(self.ticker_mapper.normalize)
        for column in BASIC_COLUMNS:
            if column not in frame:
                frame[column] = pd.NA
        frame["exchange"] = frame["exchange"].fillna(frame["symbol"].map(self.ticker_mapper.to_exchange))
        for column in ("list_date", "delist_date"):
            frame[column] = _datetime(frame[column], self.timezone)
        frame["source"] = result.source
        return frame.drop_duplicates(subset=["symbol"], keep="last")[BASIC_COLUMNS]

    def _normalize_calendar(self, frame: pd.DataFrame, result: DataResult) -> pd.DataFrame:
        frame = self._rename(frame, {"cal_date": "trade_date", "pretrade_date": "pre_trade_date", "exchange": "exchange"})
        if "trade_date" not in frame:
            raise DataValidationError(f"{result.source} 交易日历缺少 trade_date")
        for column in ("exchange", "is_open", "pre_trade_date"):
            if column not in frame:
                frame[column] = pd.NA
        frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce")
        frame["pre_trade_date"] = pd.to_datetime(frame["pre_trade_date"], errors="coerce")
        frame["is_open"] = pd.to_numeric(frame["is_open"], errors="coerce").astype("Int64")
        frame["source"] = result.source
        return frame[["exchange", "trade_date", "is_open", "pre_trade_date", "source"]].drop_duplicates(
            ["exchange", "trade_date"], keep="last"
        ).sort_values(["exchange", "trade_date"]).reset_index(drop=True)

    def _normalize_financial(self, frame: pd.DataFrame, result: DataResult, request: DataRequest) -> pd.DataFrame:
        frame = self._rename(frame, {"ts_code": "symbol", "report_date": "end_date"})
        for column in FINANCIAL_REQUIRED_COLUMNS:
            if column not in frame:
                frame[column] = pd.NA
        frame["symbol"] = frame["symbol"].map(self.ticker_mapper.normalize)
        for column in ("end_date", "ann_date", "f_ann_date"):
            frame[column] = _datetime(frame[column], self.timezone)
        frame = filter_financial_as_of(frame, request, timezone=self.timezone)
        frame["source"] = result.source
        return frame.drop_duplicates(subset=["symbol", "end_date", "ann_date", "report_type"], keep="last").sort_values(
            ["symbol", "end_date"]
        ).reset_index(drop=True)

    def _normalize_adj_factor(self, frame: pd.DataFrame, result: DataResult) -> pd.DataFrame:
        frame = self._rename(frame, {"ts_code": "symbol", "trade_date": "datetime"})
        if "symbol" in frame:
            frame["symbol"] = frame["symbol"].map(self.ticker_mapper.normalize)
        frame["datetime"] = _datetime(frame["datetime"], self.timezone)
        frame["adj_factor"] = pd.to_numeric(frame.get("adj_factor"), errors="coerce")
        frame["source"] = result.source
        return frame[["symbol", "datetime", "adj_factor", "source"]].drop_duplicates(
            ["symbol", "datetime"], keep="last"
        ).sort_values(["symbol", "datetime"]).reset_index(drop=True)

    @staticmethod
    def _rename(frame: pd.DataFrame, aliases: Mapping[str, str]) -> pd.DataFrame:
        existing = {key: value for key, value in aliases.items() if key in frame.columns and value not in frame.columns}
        return frame.rename(columns=existing)

    @staticmethod
    def _validate_ohlc(frame: pd.DataFrame, source: str) -> None:
        numeric = frame[["open", "high", "low", "close"]].notna().all(axis=1)
        invalid = numeric & (
            (frame["high"] < frame[["open", "close", "low"]].max(axis=1))
            | (frame["low"] > frame[["open", "close", "high"]].min(axis=1))
            | (frame[["open", "high", "low", "close"]] <= 0).any(axis=1)
        )
        if invalid.any():
            raise DataValidationError(f"{source} 返回 {int(invalid.sum())} 条 OHLC 不合理记录")
        if frame.duplicated(["symbol", "datetime"]).any():
            raise DataValidationError(f"{source} 返回重复行情主键")

    @staticmethod
    def version(frame: pd.DataFrame, source: str, request: DataRequest) -> str:
        payload = frame.to_json(orient="split", date_format="iso", date_unit="ns")
        encoded = json.dumps({"source": source, "request": request.cache_key(source), "data": payload}, sort_keys=True).encode()
        return hashlib.sha256(encoded).hexdigest()[:20]


def filter_financial_as_of(
    frame: pd.DataFrame, request: DataRequest, *, timezone: str = "Asia/Shanghai",
) -> pd.DataFrame:
    """按既有公告截止规则筛选财务帧，保留未知公告日及原始列表示。"""

    if request.as_of is None or "ann_date" not in frame or frame.empty:
        return frame
    announcements = _datetime(frame["ann_date"], timezone)
    cutoff = _datetime(pd.Series([request.as_of]), timezone).iloc[0]
    return frame.loc[announcements.isna() | announcements.le(cutoff)]


def _datetime(values: pd.Series, timezone: str) -> pd.Series:
    if values.empty:
        return pd.to_datetime(values)
    if pd.api.types.is_datetime64_any_dtype(values.dtype):
        if values.dt.tz is None:
            return values.dt.tz_localize(timezone)
        return values.dt.tz_convert(timezone)
    numeric = pd.to_numeric(values, errors="coerce")
    if numeric.notna().all() and numeric.abs().between(10_000_000, 99_999_999).all():
        return pd.to_datetime(numeric.astype("Int64").astype(str), format="%Y%m%d", errors="coerce").dt.tz_localize(timezone)
    text = values.astype(str).str.replace(r"\.0$", "", regex=True)
    if text.str.fullmatch(r"\d{14}").all():
        return pd.to_datetime(text, format="%Y%m%d%H%M%S", errors="coerce").dt.tz_localize(timezone)
    if numeric.notna().all() and numeric.abs().median() > 1e17:
        return pd.to_datetime(numeric, unit="ns", utc=True, errors="coerce").dt.tz_convert(timezone)
    if numeric.notna().all() and numeric.abs().median() > 1e14:
        return pd.to_datetime(numeric, unit="us", utc=True, errors="coerce").dt.tz_convert(timezone)
    if numeric.notna().all() and numeric.abs().median() > 1e10:
        return pd.to_datetime(numeric, unit="ms", utc=True, errors="coerce").dt.tz_convert(timezone)
    parsed = pd.to_datetime(text, format="mixed", errors="coerce")
    if isinstance(parsed.dtype, pd.DatetimeTZDtype):
        return parsed.dt.tz_convert(timezone)
    if pd.api.types.is_datetime64_any_dtype(parsed.dtype):
        return parsed.dt.tz_localize(timezone)
    localized = parsed.map(
        lambda value: pd.Timestamp(value).tz_localize(timezone) if pd.notna(value) and value.tzinfo is None else value
    )
    return pd.to_datetime(localized, utc=True).dt.tz_convert(timezone)
