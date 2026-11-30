"""Repository、缓存和历史版本存储实现。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import pandas as pd
from filelock import FileLock

from .duckdb_frames import frame_exists, frame_paths, read_frame, read_frame_with_metadata, write_frame
from .exceptions import StorageError
from .models import BAR_DATA_KINDS, DataKind, DataRequest, DataResult
from .normalizer import filter_financial_as_of
from .resource_lifecycle import close_on_error


_BAR_CONTEXT = {"frequency": "__request_frequency", "adjust": "__request_adjust"}


class DataRepository(Protocol):
    """Repository 模式的最小接口。"""

    def save(self, result: DataResult, request: DataRequest) -> str: ...

    def query(self, data_kind: DataKind | str, request: DataRequest, *, source: str | None = None) -> DataResult | None: ...

    def close(self) -> None: ...


@dataclass
class MemoryCache:
    """带 TTL 的进程内缓存；实时行情可以使用较短 TTL。"""

    ttl_seconds: float = 3600.0

    def __post_init__(self) -> None:
        self._items: dict[str, tuple[float, DataResult]] = {}

    def get(self, key: str) -> DataResult | None:
        item = self._items.get(key)
        if item is None:
            return None
        expires, result = item
        if expires < time.monotonic():
            self._items.pop(key, None)
            return None
        return DataResult(result.data.copy(), result.source, result.data_kind, result.request_id, result.timestamp_semantics, dict(result.metadata))

    def put(self, key: str, result: DataResult, ttl_seconds: float | None = None) -> None:
        self._items[key] = (time.monotonic() + (self.ttl_seconds if ttl_seconds is None else ttl_seconds), result)

    def clear(self) -> None:
        self._items.clear()


class DuckDBRepository:
    """按数据类型与查询口径、来源、证券分区的 DuckDB Repository。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, result: DataResult, request: DataRequest) -> str:
        frame = _stored_frame(result, request)
        version = str(frame.attrs.get("data_version") or _version(frame, result.source, request))
        frame["__data_version"] = version
        directory = self.root / _storage_kind(result.data_kind, request) / result.source
        try:
            groups = frame.groupby("symbol", dropna=False) if "symbol" in frame.columns else [(None, frame)]
            with FileLock(str(self.root / ".write.lock")):
                for symbol, group in groups:
                    path = directory / _symbol_partition(request, symbol) / "data.duckdb"
                    if frame_exists(path):
                        group = pd.concat([read_frame(path), group], ignore_index=True)
                    keys = [column for column in ("symbol", "datetime", "trade_date", "end_date", "ann_date") if column in group]
                    if result.data_kind in BAR_DATA_KINDS:
                        group = _bar_context(group)
                        keys.extend(_BAR_CONTEXT.values())
                    elif result.data_kind == DataKind.FINANCIAL:
                        keys.extend(column for column in ("table", "report_type") if column in group)
                    if keys:
                        group = group.drop_duplicates(keys, keep="last")
                    write_frame(path, group, metadata={
                        "source": result.source,
                        "data_version": version,
                        "request": request.cache_key(result.source),
                    })
        except Exception as exc:
            raise StorageError(f"DuckDB 写入失败: {exc}") from exc
        return version

    def query(self, data_kind: DataKind | str, request: DataRequest, *, source: str | None = None) -> DataResult | None:
        kind = DataKind(str(data_kind))
        directory = self.root / _storage_kind(kind, request)
        candidates = frame_paths(directory / source if source else directory, "**/data")
        frames = []
        for path in candidates:
            try:
                stored, metadata = read_frame_with_metadata(path)
                stored["__repository_source"] = metadata.get("source", stored.get("source", "storage"))
                frames.append(stored)
            except Exception as exc:
                raise StorageError(f"DuckDB 读取失败 {path}: {exc}") from exc
        if not frames:
            return None
        frame = pd.concat(frames, ignore_index=True)
        if "symbol" in frame and request.symbols:
            frame = frame[frame["symbol"].isin(request.symbols)]
        if kind in BAR_DATA_KINDS:
            frame = _filter_bar_context(frame, request)
        elif kind == DataKind.FINANCIAL:
            frame = filter_financial_as_of(frame, request)
        frame = _filter_dates(frame, request)
        if frame.empty:
            return None
        version = str(frame["__data_version"].iloc[0]) if "__data_version" in frame and not frame.empty else ""
        actual_source = source or str(frame["__repository_source"].iloc[0])
        frame = frame.drop(columns=["__data_version", "__repository_source", *_BAR_CONTEXT.values()], errors="ignore")
        return DataResult(frame, actual_source, kind, metadata={"storage": "duckdb", "data_version": version})

    def close(self) -> None:
        return None

class SQLiteRepository:
    """不依赖额外驱动的 SQLite Repository，支持幂等写入和版本追溯。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.connection = sqlite3.connect(self.path)
            with close_on_error((self.connection,)):
                self.connection.execute("""
                    CREATE TABLE IF NOT EXISTS data_records (
                        record_key TEXT PRIMARY KEY,
                        data_kind TEXT NOT NULL,
                        source TEXT NOT NULL,
                        symbol TEXT,
                        event_time TEXT,
                        version TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        request_key TEXT NOT NULL,
                        saved_at REAL NOT NULL
                    )
                """)
                self.connection.commit()
        except sqlite3.Error as exc:
            raise StorageError(f"SQLite 初始化失败: {exc}") from exc

    def save(self, result: DataResult, request: DataRequest) -> str:
        frame = _stored_frame(result, request)
        version = str(result.data.attrs.get("data_version") or _version(result.data, result.source, request))
        storage_kind = _storage_kind(result.data_kind, request)
        request_key = request.cache_key(result.source)
        try:
            for row in frame.to_dict(orient="records"):
                symbol = str(row.get("symbol", ""))
                event_time = str(row.get("datetime") or row.get("trade_date") or row.get("end_date") or "")
                record_key = hashlib.sha256(json.dumps({"kind": storage_kind, "source": result.source, "symbol": symbol, "time": event_time, "row": row}, sort_keys=True, default=str).encode()).hexdigest()
                self.connection.execute(
                    "INSERT OR REPLACE INTO data_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (record_key, storage_kind, result.source, symbol, event_time, version, json.dumps(row, ensure_ascii=False, default=str), request_key, time.time()),
                )
            self.connection.commit()
        except (sqlite3.Error, TypeError, ValueError) as exc:
            self.connection.rollback()
            raise StorageError(f"SQLite 写入失败: {exc}") from exc
        return version

    def query(self, data_kind: DataKind | str, request: DataRequest, *, source: str | None = None) -> DataResult | None:
        kind = DataKind(str(data_kind))
        where = ["data_kind = ?"]
        params: list[Any] = [_storage_kind(kind, request)]
        if source:
            where.append("source = ?")
            params.append(source)
        if request.symbols:
            where.append("symbol IN (%s)" % ",".join("?" for _ in request.symbols))
            params.extend(request.symbols)
        try:
            rows = self.connection.execute(f"SELECT source, version, payload FROM data_records WHERE {' AND '.join(where)} ORDER BY event_time", params).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"SQLite 查询失败: {exc}") from exc
        if not rows:
            return None
        frame = pd.DataFrame([json.loads(row[2]) for row in rows])
        frame["__data_version"] = [row[1] for row in rows]
        frame["__repository_source"] = [row[0] for row in rows]
        if kind in BAR_DATA_KINDS:
            frame = _filter_bar_context(frame, request)
        elif kind == DataKind.FINANCIAL:
            frame = filter_financial_as_of(frame, request)
        frame = _filter_dates(frame, request)
        if frame.empty:
            return None
        version = frame["__data_version"].iloc[0]
        actual_source = frame["__repository_source"].iloc[0]
        frame = frame.drop(columns=["__data_version", "__repository_source", *_BAR_CONTEXT.values()], errors="ignore")
        frame.attrs["data_version"] = version
        frame.attrs["storage"] = "sqlite"
        return DataResult(frame, actual_source, kind, metadata=dict(frame.attrs))

    def close(self) -> None:
        self.connection.close()


def _stored_frame(result: DataResult, request: DataRequest) -> pd.DataFrame:
    frame = result.data.copy()
    if result.data_kind in BAR_DATA_KINDS:
        for column, internal in _BAR_CONTEXT.items():
            expected = request.frequency if column == "frequency" else request.adjust.value
            if column in frame:
                if not (frame[column].notna() & frame[column].eq(expected)).all():
                    raise StorageError(f"行情 {column} 与存储请求不一致")
            else:
                frame[internal] = expected
    return frame


def _storage_kind(kind: DataKind, request: DataRequest) -> str:
    if kind != DataKind.FINANCIAL:
        return kind.value
    context = json.dumps([request.table, request.report_type]).encode("utf-8")
    return f"{kind.value}-context={hashlib.sha256(context).hexdigest()}"


def _symbol_partition(request: DataRequest, symbol: Any | None) -> str:
    value = request.symbol if symbol is None or pd.isna(symbol) else symbol
    return f"symbol={str(value or '_market').replace('.', '_')}"


def _bar_context(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    for column, internal in _BAR_CONTEXT.items():
        if internal not in frame:
            frame[internal] = pd.NA
        if column in frame:
            frame[internal] = frame[internal].fillna(frame[column])
    return frame


def _filter_bar_context(frame: pd.DataFrame, request: DataRequest) -> pd.DataFrame:
    frame = _bar_context(frame)
    frame = frame.loc[
        frame["__request_frequency"].eq(request.frequency)
        & frame["__request_adjust"].eq(request.adjust.value)
    ].reset_index(drop=True)
    for column, internal in _BAR_CONTEXT.items():
        if column in frame:
            if frame[column].isna().all():
                frame = frame.drop(columns=column)
            else:
                frame[column] = frame[column].fillna(frame[internal])
    return frame


def _version(frame: pd.DataFrame, source: str, request: DataRequest) -> str:
    value = json.dumps({"source": source, "request": request.cache_key(source), "data": frame.to_json(orient="split", date_format="iso")}, sort_keys=True).encode()
    return hashlib.sha256(value).hexdigest()[:20]


def _filter_dates(frame: pd.DataFrame, request: DataRequest) -> pd.DataFrame:
    """Repository 查询层的日期裁剪，保留可复现请求的边界语义。"""

    column = next((name for name in ("datetime", "trade_date", "end_date") if name in frame.columns), None)
    if column is None or (request.start is None and request.end is None):
        return frame
    values = pd.to_datetime(frame[column], errors="coerce")
    start = pd.to_datetime(request.start, errors="coerce") if request.start is not None else None
    end = pd.to_datetime(request.end, errors="coerce") if request.end is not None else None
    if start is not None and pd.notna(start):
        if getattr(values.dt, "tz", None) is not None and getattr(start, "tzinfo", None) is None:
            start = start.tz_localize(values.dt.tz)
        frame = frame[values >= start]
        values = values[frame.index]
    if end is not None and pd.notna(end):
        if getattr(values.dt, "tz", None) is not None and getattr(end, "tzinfo", None) is None:
            end = end.tz_localize(values.dt.tz)
        frame = frame[values <= end]
    return frame.reset_index(drop=True)
