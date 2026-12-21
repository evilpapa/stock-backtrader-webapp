"""基于 QMT 全推订阅（subscribe_whole_quote）的共享集合竞价采集与落盘工具。

同时服务于：
1. Attack Husky 早盘集合竞价阶段（09:19:30 预订阅，09:20:00–09:24:57 收集候选池 tick）；
2. 每日全市场集合竞价实时录制脚本（09:14–09:26 落盘至 /data3/stock_data/stk_open_auction/YYYYMM/YYYYMMDD.csv）。

双方默认订阅相同的全市场组合 ``("SH", "SZ", "BJ")``，在 bigqmt-adapter 0.8.1 服务端按组合引用计数复用，
各自按进程 PID 隔离句柄，互不干扰。
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timezone
import math
from pathlib import Path
import threading
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from src.atomic_file import atomic_file
from src.datahub.auction_tick_repository import AUCTION_FIELDS, AuctionTickRepository
from src.datahub.exceptions import TickerMappingError
from src.datahub.models import DataKind, DataRequest
from src.datahub.ticker import TickerMapper

SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_WHOLE_MARKETS: tuple[str, ...] = ("SH", "SZ", "BJ")

_SH_A_PREFIXES = ("600", "601", "603", "605", "688", "689")
_SZ_A_PREFIXES = ("000", "001", "002", "003", "300", "301", "302")
_BJ_A_PREFIXES = ("43", "83", "87", "920")

ATTACK_HUSKY_TICK_COLUMNS = [
    "security_id",
    "trade_date",
    "md_time",
    "last",
    "bid1",
    "ask1",
    "bid_size1",
    "ask_size1",
    "bid_size2",
    "ask_size2",
    "pre_close",
    "min",
    "max",
]


def is_a_share_symbol(symbol: str) -> bool:
    """判断是否为沪深京 A 股证券代码（排除债券、ETF、期权、指数）。"""
    try:
        normalized = TickerMapper.normalize(symbol)
    except TickerMappingError:
        return False
    code, exchange = normalized.split(".")
    if exchange == "SH":
        return code.startswith(_SH_A_PREFIXES)
    if exchange == "SZ":
        return code.startswith(_SZ_A_PREFIXES)
    if exchange == "BJ":
        return code.startswith(_BJ_A_PREFIXES)
    return False


def _finite_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _finite_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return int(number) if math.isfinite(number) else default


def _book_level(values: Any, index: int, default: float = 0.0) -> float:
    if values is None:
        return default
    if isinstance(values, np.ndarray):
        values = values.tolist()
    if isinstance(values, (list, tuple)) and len(values) > index:
        return _finite_float(values[index], default)
    return default


def _parse_tick_timestamp(tick: Mapping[str, Any]) -> tuple[int, int] | None:
    """将 QMT tick 中的 time / timetag 解析为北京时间 (md_date: YYYYMMDD, md_time: HHMMSSmmm)。"""
    raw = tick.get("time")
    if raw is None or raw == "":
        raw = tick.get("timetag") or tick.get("datetime")
    if raw is None or raw == "":
        return None
    dt: datetime | None = None
    if isinstance(raw, (int, float, np.integer, np.floating)):
        numeric = float(raw)
        if not math.isfinite(numeric) or numeric <= 0:
            return None
        if numeric >= 1e11:
            dt = datetime.fromtimestamp(numeric / 1000.0, tz=timezone.utc).astimezone(SHANGHAI)
        elif numeric >= 1e8:
            dt = datetime.fromtimestamp(numeric, tz=timezone.utc).astimezone(SHANGHAI)
        else:
            return None
    else:
        text = str(raw).strip()
        if not text:
            return None
        if text.isdigit():
            return _parse_tick_timestamp({"time": int(text)})
        stamp = pd.to_datetime(text, errors="coerce")
        if pd.isna(stamp):
            return None
        localized = stamp.tz_localize(SHANGHAI) if stamp.tzinfo is None else stamp.tz_convert(SHANGHAI)
        dt = localized.to_pydatetime()
    md_date = dt.year * 10_000 + dt.month * 100 + dt.day
    md_time = dt.hour * 10_000_000 + dt.minute * 100_000 + dt.second * 1_000 + dt.microsecond // 1_000
    return md_date, md_time


def _resolve_price_limits(
    code: str,
    pre_close: float,
    tick: Mapping[str, Any],
    limits: Mapping[str, tuple[float, float]] | None = None,
) -> tuple[float, float]:
    lo = _finite_float(tick.get("lowerLimit") or tick.get("min"), 0.0)
    hi = _finite_float(tick.get("upperLimit") or tick.get("max"), 0.0)
    if lo > 0 and hi > 0 and lo <= hi:
        return lo, hi
    if limits and code in limits:
        pair = limits[code]
        if pair[0] > 0 and pair[1] > 0:
            return float(pair[0]), float(pair[1])
    if pre_close > 0:
        if code.endswith(".BJ"):
            mult = 0.30
        elif code.startswith(("688", "689", "30")):
            mult = 0.20
        else:
            mult = 0.10
        hi = math.floor(pre_close * (1.0 + mult) * 100 + 0.500001) / 100.0
        lo = math.floor(pre_close * (1.0 - mult) * 100 + 0.500001) / 100.0
        return lo, hi
    return 0.0, 0.0


def parse_whole_quote_payload(
    payload: Any,
    *,
    target_date: str,
    symbols: Collection[str] | None = None,
    limits: Mapping[str, tuple[float, float]] | None = None,
    min_md_time: int = 91500000,
    max_md_time: int = 92605000,
    a_share_only: bool = True,
) -> list[dict[str, Any]]:
    """解析全推回调载荷 ``{symbol: tick_dict}`` 为标准 ``AUCTION_FIELDS`` 行列表。"""
    if not isinstance(payload, Mapping) or not payload:
        return []
    expected_date = int(str(target_date).replace("-", "")[:8])
    allowed = {TickerMapper.normalize(s) for s in symbols} if symbols is not None else None
    rows: list[dict[str, Any]] = []
    for raw_symbol, tick in payload.items():
        if not isinstance(tick, Mapping):
            continue
        try:
            code = TickerMapper.normalize(str(raw_symbol))
        except TickerMappingError:
            continue
        if allowed is not None:
            if code not in allowed:
                continue
        elif a_share_only and not is_a_share_symbol(code):
            continue
        parsed_time = _parse_tick_timestamp(tick)
        if parsed_time is None:
            continue
        md_date, md_time = parsed_time
        if md_date != expected_date or not (min_md_time <= md_time <= max_md_time):
            continue
        bid_prices = tick.get("bidPrice")
        ask_prices = tick.get("askPrice")
        bid_vols = tick.get("bidVol")
        ask_vols = tick.get("askVol")
        bid1 = _book_level(bid_prices, 0, 0.0)
        bid2 = _book_level(bid_prices, 1, 0.0)
        ask1 = _book_level(ask_prices, 0, 0.0)
        ask2 = _book_level(ask_prices, 1, 0.0)
        bid_size1 = _book_level(bid_vols, 0, 0.0)
        bid_size2 = _book_level(bid_vols, 1, 0.0)
        ask_size1 = _book_level(ask_vols, 0, 0.0)
        ask_size2 = _book_level(ask_vols, 1, 0.0)
        pre_close = _finite_float(
            tick.get("lastClose") if tick.get("lastClose") is not None else tick.get("preClose", tick.get("pre_close")),
            0.0,
        )
        last_px = _finite_float(tick.get("lastPrice"), 0.0)
        if last_px <= 0 and bid1 > 0 and bid1 == ask1:
            last_px = bid1
        open_px = _finite_float(tick.get("open"), 0.0)
        num_trades = _finite_int(tick.get("transactionNum"), 0)
        total_volume = _finite_float(tick.get("volume"), 0.0)
        total_value = _finite_float(tick.get("amount"), 0.0)
        lo, hi = _resolve_price_limits(code, pre_close, tick, limits)
        rows.append(
            {
                "security_id": code,
                "md_date": md_date,
                "md_time": md_time,
                "min": lo,
                "max": hi,
                "pre_close": pre_close,
                "last": last_px,
                "open": open_px,
                "num_trades": num_trades,
                "total_volume_trade": total_volume,
                "total_value_trade": total_value,
                "bid1": bid1,
                "bid2": bid2,
                "bid_size1": bid_size1,
                "bid_size2": bid_size2,
                "ask1": ask1,
                "ask2": ask2,
                "ask_size1": ask_size1,
                "ask_size2": ask_size2,
            }
        )
    return rows


class WholeQuoteAuctionCollector:
    """线程安全的集合竞价全推快照采集器，支持实时回调累积与标准 CSV / Attack Husky 表导出。"""

    def __init__(
        self,
        target_date: str,
        *,
        symbols: Collection[str] | None = None,
        limits: Mapping[str, tuple[float, float]] | None = None,
        min_md_time: int = 91500000,
        max_md_time: int = 92605000,
        a_share_only: bool = True,
    ) -> None:
        self.target_date = str(target_date)
        self.symbols = {TickerMapper.normalize(s) for s in symbols} if symbols is not None else None
        self.limits = dict(limits) if limits else None
        self.min_md_time = int(min_md_time)
        self.max_md_time = int(max_md_time)
        self.a_share_only = bool(a_share_only)
        self._lock = threading.Lock()
        self._rows: list[dict[str, Any]] = []
        self._push_count = 0
        self._raw_symbol_events = 0

    def on_push(self, payload: Any) -> int:
        parsed = parse_whole_quote_payload(
            payload,
            target_date=self.target_date,
            symbols=self.symbols,
            limits=self.limits,
            min_md_time=self.min_md_time,
            max_md_time=self.max_md_time,
            a_share_only=self.a_share_only,
        )
        raw_count = len(payload) if isinstance(payload, Mapping) else 0
        with self._lock:
            self._push_count += 1
            self._raw_symbol_events += raw_count
            if parsed:
                self._rows.extend(parsed)
        return len(parsed)

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "pushes": self._push_count,
                "raw_events": self._raw_symbol_events,
                "accepted_rows": len(self._rows),
            }

    def to_dataframe(
        self,
        *,
        min_md_time: int | None = None,
        max_md_time: int | None = None,
    ) -> pd.DataFrame:
        with self._lock:
            snapshot = list(self._rows)
        if not snapshot:
            return _empty_auction_frame()
        frame = pd.DataFrame(snapshot, columns=AUCTION_FIELDS)
        if min_md_time is not None:
            frame = frame.loc[frame["md_time"] >= int(min_md_time)]
        if max_md_time is not None:
            frame = frame.loc[frame["md_time"] <= int(max_md_time)]
        if frame.empty:
            return _empty_auction_frame()
        frame = frame.drop_duplicates(["security_id", "md_date", "md_time"], keep="last")
        frame = frame.sort_values(["security_id", "md_time"], kind="stable").reset_index(drop=True)
        return _coerce_auction_dtypes(frame)

    def to_attack_husky_frame(
        self,
        *,
        min_md_time: int = 92000000,
        max_md_time: int = 92457000,
    ) -> pd.DataFrame:
        frame = self.to_dataframe(min_md_time=min_md_time, max_md_time=max_md_time)
        if frame.empty:
            return pd.DataFrame(columns=ATTACK_HUSKY_TICK_COLUMNS)
        iso_date = _iso_date(self.target_date)
        return frame.assign(trade_date=iso_date)[ATTACK_HUSKY_TICK_COLUMNS].copy()


class WholeQuoteAuctionStream:
    """全推集合竞价订阅上下文管理器，进入时订阅，退出时释放句柄。"""

    def __init__(
        self,
        service: Any,
        *,
        target_date: str,
        markets: Sequence[str] = DEFAULT_WHOLE_MARKETS,
        symbols: Collection[str] | None = None,
        limits: Mapping[str, tuple[float, float]] | None = None,
        min_md_time: int = 91500000,
        max_md_time: int = 92605000,
        a_share_only: bool = True,
    ) -> None:
        self.service = service
        self.markets = tuple(markets)
        self.collector = WholeQuoteAuctionCollector(
            target_date,
            symbols=symbols,
            limits=limits,
            min_md_time=min_md_time,
            max_md_time=max_md_time,
            a_share_only=a_share_only,
        )
        self.subscription_id: str | None = None

    def __enter__(self) -> WholeQuoteAuctionStream:
        self.subscription_id = self.service.subscribe_whole_quote(self.markets, callback=self.collector.on_push)
        return self

    def supplement_snapshot(
        self,
        *,
        types: Sequence[str] | None = ("stock",),
        timeout_seconds: float | None = 30.0,
    ) -> int:
        """拉取一次全市场全推快照并并入采集器，用于 09:25 后补齐静默标的开盘终值。"""
        payload = self.service.get_whole_tick(self.markets, types=types, timeout_seconds=timeout_seconds)
        return self.collector.on_push(payload)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.subscription_id is not None:
            sub_id = self.subscription_id
            self.subscription_id = None
            self.service.unsubscribe_quote(sub_id)


def write_auction_csv(frame: pd.DataFrame, output_path: Path, trade_date: str) -> dict[str, Any]:
    """原子写入标准 19 列集合竞价 CSV，并通过 AuctionTickRepository 回读校验。"""
    day_tag = str(trade_date).replace("-", "")[:8]
    if frame is None or frame.empty:
        raise ValueError(f"{day_tag} 集合竞价录制结果为空，拒绝落盘")
    cleaned = frame[AUCTION_FIELDS].drop_duplicates(["security_id", "md_date", "md_time"], keep="last")
    cleaned = cleaned.sort_values(["security_id", "md_time"], kind="stable").reset_index(drop=True)
    cleaned = _coerce_auction_dtypes(cleaned)
    if not cleaned["md_date"].eq(int(day_tag)).all():
        raise ValueError(f"{day_tag} 集合竞价记录包含非当日日期")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_file(output_path) as staged:
        cleaned.to_csv(staged, index=False)
    repo = AuctionTickRepository(root=output_path.parents[1], storage="csv")
    verified = repo.query(
        DataKind.TICK,
        DataRequest(symbols=(), start=day_tag, end=day_tag, frequency="tick", adjust="none"),
    )
    if verified is None or len(verified.data) != len(cleaned):
        raise ValueError(f"集合竞价 CSV 写后回读校验失败: {output_path}")
    after25 = cleaned.loc[(cleaned["md_time"] >= 92500000) & (cleaned["open"] > 0)]
    window57 = cleaned.loc[cleaned["md_time"].between(92442000, 92457000)]
    return {
        "path": str(output_path),
        "rows": int(len(cleaned)),
        "symbols": int(cleaned["security_id"].nunique()),
        "symbols_57": int(window57["security_id"].nunique()),
        "symbols_open": int(after25["security_id"].nunique()),
    }


def _empty_auction_frame() -> pd.DataFrame:
    return _coerce_auction_dtypes(pd.DataFrame(columns=AUCTION_FIELDS))


def _coerce_auction_dtypes(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["security_id"] = out["security_id"].astype(str)
    for col in ("md_date", "md_time", "num_trades"):
        out[col] = pd.to_numeric(out[col], errors="coerce").fillna(0).astype("int64")
    for col in AUCTION_FIELDS:
        if col not in ("security_id", "md_date", "md_time", "num_trades"):
            out[col] = pd.to_numeric(out[col], errors="coerce").fillna(0.0).astype("float64")
    return out[AUCTION_FIELDS]


def _iso_date(day: str) -> str:
    digits = str(day).replace("-", "")[:8]
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
