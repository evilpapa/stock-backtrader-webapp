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
from src.datahub.auction_tick_repository import AUCTION_FIELDS
from src.datahub.exceptions import TickerMappingError
from src.datahub.ticker import TickerMapper

SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_WHOLE_MARKETS: tuple[str, ...] = ("SH", "SZ", "BJ")
DEEP_THRESHOLD = -0.03000001
_MISSING = object()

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


def _md_time_to_offset_ms(md_time: int) -> int:
    hh = md_time // 10_000_000
    mm = (md_time // 100_000) % 100
    ss = (md_time // 1_000) % 100
    ms = md_time % 1_000
    return ((hh * 60 + mm) * 60 + ss) * 1000 + ms


class _DayClockBounds:
    """将目标交易日的时间窗预编译为整数毫秒边界，热路径零 datetime 分配。"""

    __slots__ = ("iso_date", "expected_date", "day_start_ms", "min_md_time", "max_md_time", "min_epoch_ms", "max_epoch_ms")

    def __init__(self, target_date: str, min_md_time: int, max_md_time: int) -> None:
        self.iso_date = _iso_date(target_date)
        self.expected_date = int(self.iso_date.replace("-", ""))
        self.day_start_ms = int(datetime.fromisoformat(f"{self.iso_date}T00:00:00+08:00").timestamp() * 1000)
        self.min_md_time = int(min_md_time)
        self.max_md_time = int(max_md_time)
        self.min_epoch_ms = self.day_start_ms + _md_time_to_offset_ms(self.min_md_time)
        self.max_epoch_ms = self.day_start_ms + _md_time_to_offset_ms(self.max_md_time)

    def parse_md_time(self, tick: Mapping[str, Any]) -> int | None:
        raw = tick.get("time")
        if raw is None or raw == "":
            raw = tick.get("timetag") or tick.get("datetime")
        if raw is None or raw == "":
            return None
        if isinstance(raw, (int, float, np.integer, np.floating)):
            numeric = float(raw)
            if not math.isfinite(numeric):
                return None
            if numeric >= 1e11:
                ms = int(numeric)
            elif numeric >= 1e8:
                ms = int(numeric * 1000.0)
            else:
                return None
            if ms < self.min_epoch_ms or ms > self.max_epoch_ms:
                return None
            rem = ms - self.day_start_ms
            hh = rem // 3_600_000
            rem -= hh * 3_600_000
            mm = rem // 60_000
            rem -= mm * 60_000
            ss = rem // 1_000
            msec = rem - ss * 1_000
            return hh * 10_000_000 + mm * 100_000 + ss * 1_000 + msec
        parsed = _parse_tick_timestamp(tick)
        if parsed is None:
            return None
        md_date, md_time = parsed
        if md_date != self.expected_date or not (self.min_md_time <= md_time <= self.max_md_time):
            return None
        return md_time


def _price_limit_mult(code: str) -> float:
    if code.endswith(".BJ"):
        return 0.30
    if code.startswith(("688", "689", "30")):
        return 0.20
    return 0.10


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
        mult = _price_limit_mult(code)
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
    """线程安全的集合竞价全推列式采集器，避免 20 万级 dict 分配与 GC 抖动。"""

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
        self._bounds = _DayClockBounds(self.target_date, self.min_md_time, self.max_md_time)
        self._sym_cache: dict[str, tuple[str, float] | None] = {}
        self._lock = threading.Lock()
        self._cols: dict[str, list[Any]] = {col: [] for col in AUCTION_FIELDS}
        self._push_count = 0
        self._raw_symbol_events = 0

    def _resolve_symbol(self, raw_symbol: str) -> tuple[str, float] | None:
        cached = self._sym_cache.get(raw_symbol, _MISSING)
        if cached is not _MISSING:
            return cached  # type: ignore[return-value]
        try:
            code = TickerMapper.normalize(raw_symbol)
        except TickerMappingError:
            self._sym_cache[raw_symbol] = None
            return None
        if self.symbols is not None:
            if code not in self.symbols:
                self._sym_cache[raw_symbol] = None
                return None
        elif self.a_share_only and not is_a_share_symbol(code):
            self._sym_cache[raw_symbol] = None
            return None
        entry = (code, _price_limit_mult(code))
        self._sym_cache[raw_symbol] = entry
        return entry

    def on_push(self, payload: Any) -> int:
        if not isinstance(payload, Mapping) or not payload:
            with self._lock:
                self._push_count += 1
            return 0
        bounds = self._bounds
        expected_date = bounds.expected_date
        limits = self.limits
        batch: dict[str, list[Any]] = {col: [] for col in AUCTION_FIELDS}
        c_sec = batch["security_id"]
        c_date = batch["md_date"]
        c_time = batch["md_time"]
        c_min = batch["min"]
        c_max = batch["max"]
        c_pc = batch["pre_close"]
        c_last = batch["last"]
        c_open = batch["open"]
        c_nt = batch["num_trades"]
        c_vol = batch["total_volume_trade"]
        c_val = batch["total_value_trade"]
        c_b1 = batch["bid1"]
        c_b2 = batch["bid2"]
        c_bs1 = batch["bid_size1"]
        c_bs2 = batch["bid_size2"]
        c_a1 = batch["ask1"]
        c_a2 = batch["ask2"]
        c_as1 = batch["ask_size1"]
        c_as2 = batch["ask_size2"]

        raw_count = len(payload)
        for raw_symbol, tick in payload.items():
            if not isinstance(tick, Mapping):
                continue
            sym_info = self._resolve_symbol(str(raw_symbol))
            if sym_info is None:
                continue
            md_time = bounds.parse_md_time(tick)
            if md_time is None:
                continue
            code, mult = sym_info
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
            lo = _finite_float(tick.get("lowerLimit") or tick.get("min"), 0.0)
            hi = _finite_float(tick.get("upperLimit") or tick.get("max"), 0.0)
            if not (lo > 0 and hi > 0 and lo <= hi):
                if limits and code in limits and limits[code][0] > 0 and limits[code][1] > 0:
                    lo, hi = float(limits[code][0]), float(limits[code][1])
                elif pre_close > 0:
                    hi = math.floor(pre_close * (1.0 + mult) * 100 + 0.500001) / 100.0
                    lo = math.floor(pre_close * (1.0 - mult) * 100 + 0.500001) / 100.0
                else:
                    lo, hi = 0.0, 0.0
            c_sec.append(code)
            c_date.append(expected_date)
            c_time.append(md_time)
            c_min.append(lo)
            c_max.append(hi)
            c_pc.append(pre_close)
            c_last.append(last_px)
            c_open.append(_finite_float(tick.get("open"), 0.0))
            c_nt.append(_finite_int(tick.get("transactionNum"), 0))
            c_vol.append(_finite_float(tick.get("volume"), 0.0))
            c_val.append(_finite_float(tick.get("amount"), 0.0))
            c_b1.append(bid1)
            c_b2.append(bid2)
            c_bs1.append(bid_size1)
            c_bs2.append(bid_size2)
            c_a1.append(ask1)
            c_a2.append(ask2)
            c_as1.append(ask_size1)
            c_as2.append(ask_size2)

        accepted = len(c_sec)
        with self._lock:
            self._push_count += 1
            self._raw_symbol_events += raw_count
            if accepted:
                for col in AUCTION_FIELDS:
                    self._cols[col].extend(batch[col])
        return accepted

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "pushes": self._push_count,
                "raw_events": self._raw_symbol_events,
                "accepted_rows": len(self._cols["security_id"]),
            }

    def raw_frame(self) -> pd.DataFrame:
        """Snapshot in arrival order, retaining duplicate timestamps for feed diagnostics."""
        with self._lock:
            return pd.DataFrame(self._cols, columns=AUCTION_FIELDS)

    def to_dataframe(
        self,
        *,
        min_md_time: int | None = None,
        max_md_time: int | None = None,
    ) -> pd.DataFrame:
        with self._lock:
            if not self._cols["security_id"]:
                return _empty_auction_frame()
            snapshot = {col: list(values) for col, values in self._cols.items()}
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
        iso_date = self._bounds.iso_date
        return frame.assign(trade_date=iso_date)[ATTACK_HUSKY_TICK_COLUMNS].copy()


class StreamingAuctionCollector:
    """Attack Husky 专用在线 O(1) 流式状态机（Struct-of-Arrays）。

    在 09:20:00–09:24:57 全推回调中按候选股固定下标原地更新：
    - 3 个快照槽（base / 54s / 57s），零排序、零去重扫描；
    - 09:20:00–09:24:51 路径统计量（ticks / first_gap / worst_gap / underwater / bid_share /
      pressure_mean / pressure_end / recovery51 / late_flow / late_move / price51 / amount51），
      支持 O(1) 同时间戳覆盖，与离线 ``AuctionCollector.build_snapshots()`` 逐字段等价。
    """

    def __init__(
        self,
        target_date: str,
        symbols: Collection[str],
        *,
        limits: Mapping[str, tuple[float, float]] | None = None,
        min_md_time: int = 92000000,
        max_md_time: int = 92457000,
    ) -> None:
        self.target_date = _iso_date(target_date)
        self.trade_ts = pd.Timestamp(self.target_date).normalize()
        self.min_md_time = int(min_md_time)
        self.max_md_time = int(max_md_time)
        self._bounds = _DayClockBounds(self.target_date, self.min_md_time, self.max_md_time)

        ordered = tuple(sorted({TickerMapper.normalize(s) for s in symbols}))
        n = len(ordered)
        self._codes = ordered
        self._codes_arr = np.array(ordered, dtype=object)
        self._sym_to_idx: dict[str, int] = {code: idx for idx, code in enumerate(ordered)}
        # 缓存原始键 -> 下标（-1 表示非候选股），热回调无需反复做代码规范化
        self._alias_to_idx: dict[str, int] = dict(self._sym_to_idx)
        self._limit_mult = np.array([_price_limit_mult(code) for code in ordered], dtype=np.float64)
        self._ext_lo = np.zeros(n, dtype=np.float64)
        self._ext_hi = np.zeros(n, dtype=np.float64)

        # base 槽 (09:23:30..09:24:00)
        self._base_md = np.full(n, -1, dtype=np.int64)
        self._base_last = np.full(n, np.nan, dtype=np.float64)
        self._base_bs1 = np.full(n, np.nan, dtype=np.float64)

        # 54s 槽 (09:24:39..09:24:54)
        self._s54_md = np.full(n, -1, dtype=np.int64)
        self._s54_last = np.full(n, np.nan, dtype=np.float64)
        self._s54_bs1 = np.full(n, np.nan, dtype=np.float64)
        self._s54_bs2 = np.full(n, np.nan, dtype=np.float64)
        self._s54_as2 = np.full(n, np.nan, dtype=np.float64)
        self._s54_pc = np.full(n, np.nan, dtype=np.float64)
        self._s54_min = np.full(n, np.nan, dtype=np.float64)
        self._s54_max = np.full(n, np.nan, dtype=np.float64)

        # 57s 槽 (09:24:42..09:24:57)
        self._s57_md = np.full(n, -1, dtype=np.int64)
        self._s57_last = np.full(n, np.nan, dtype=np.float64)
        self._s57_bs1 = np.full(n, np.nan, dtype=np.float64)
        self._s57_bs2 = np.full(n, np.nan, dtype=np.float64)
        self._s57_as2 = np.full(n, np.nan, dtype=np.float64)
        self._s57_pc = np.full(n, np.nan, dtype=np.float64)
        self._s57_min = np.full(n, np.nan, dtype=np.float64)
        self._s57_max = np.full(n, np.nan, dtype=np.float64)
        self._s57_status = np.full(n, -1, dtype=np.int64)

        # 09:20:00..09:24:51 路径增量状态
        self._p_ticks = np.zeros(n, dtype=np.int64)
        self._p_first_md = np.full(n, 1_000_000_000, dtype=np.int64)
        self._p_last_md = np.full(n, -1, dtype=np.int64)
        self._p_first_gap = np.full(n, np.nan, dtype=np.float64)
        self._p_worst_gap = np.full(n, np.inf, dtype=np.float64)
        self._p_deep_cnt = np.zeros(n, dtype=np.int64)
        self._p_bid_cnt = np.zeros(n, dtype=np.int64)
        self._p_pres_sum = np.zeros(n, dtype=np.float64)
        self._p_pres_cnt = np.zeros(n, dtype=np.int64)
        self._p_last_pres = np.full(n, np.nan, dtype=np.float64)
        self._p_last_jump = np.full(n, np.nan, dtype=np.float64)
        self._p_last_price = np.full(n, np.nan, dtype=np.float64)
        self._p_last_bs1 = np.full(n, np.nan, dtype=np.float64)
        self._p_prev30_md = np.full(n, -1, dtype=np.int64)
        self._p_prev30_price = np.full(n, np.nan, dtype=np.float64)
        self._p_prev30_bs1 = np.full(n, np.nan, dtype=np.float64)

        # 单票时间戳赢家表（None 表示该毫秒被后续不合法推送作废），
        # 正常单调推进走 O(1) SoA 热路径；乱序修正或同毫秒作废时仅重算受影响单票，确保与离线口径 100% 数学等价。
        self._sym_max_md = np.full(n, -1, dtype=np.int64)
        self._sym_ticks: list[dict[int, tuple[float, float, float, float, float, float, float, int] | None]] = [
            {} for _ in range(n)
        ]

        self._lock = threading.Lock()
        self._push_count = 0
        self._raw_symbol_events = 0
        self._accepted_rows = 0
        self._path_version = 0
        self._early_version = 0
        if limits:
            self.update_limits(limits)

    def update_limits(self, limits: Mapping[str, tuple[float, float]]) -> int:
        """线程安全地增量写入外部核验的涨跌停价（允许在全推启动后异步补全）。"""
        if not limits:
            return 0
        pairs: list[tuple[int, float, float]] = []
        for sym, pair in limits.items():
            try:
                norm = TickerMapper.normalize(sym)
            except TickerMappingError:
                continue
            idx = self._sym_to_idx.get(norm)
            if idx is not None and pair[0] > 0 and pair[1] > 0:
                pairs.append((idx, float(pair[0]), float(pair[1])))
        if not pairs:
            return 0
        with self._lock:
            for idx, lo, hi in pairs:
                self._ext_lo[idx] = lo
                self._ext_hi[idx] = hi
        return len(pairs)

    def _resolve_idx(self, raw_symbol: str) -> int:
        idx = self._alias_to_idx.get(raw_symbol, _MISSING)
        if idx is not _MISSING:
            return idx  # type: ignore[return-value]
        try:
            norm = TickerMapper.normalize(raw_symbol)
        except TickerMappingError:
            self._alias_to_idx[raw_symbol] = -1
            return -1
        resolved = self._sym_to_idx.get(norm, -1)
        self._alias_to_idx[raw_symbol] = resolved
        return resolved

    def on_push(self, payload: Any) -> int:
        if not isinstance(payload, Mapping) or not payload:
            with self._lock:
                self._push_count += 1
            return 0
        bounds = self._bounds
        limit_mult = self._limit_mult
        ext_lo = self._ext_lo
        ext_hi = self._ext_hi
        updates: list[tuple[int, int, tuple[float, float, float, float, float, float, float, int] | None]] = []
        raw_count = len(payload)
        accepted = 0

        for raw_symbol, tick in payload.items():
            if not isinstance(tick, Mapping):
                continue
            idx = self._resolve_idx(str(raw_symbol))
            if idx < 0:
                continue
            md_time = bounds.parse_md_time(tick)
            if md_time is None:
                continue
            bid_prices = tick.get("bidPrice")
            ask_prices = tick.get("askPrice")
            bid_vols = tick.get("bidVol")
            ask_vols = tick.get("askVol")
            bid1 = _book_level(bid_prices, 0, 0.0)
            ask1 = _book_level(ask_prices, 0, 0.0)
            bid_size1 = _book_level(bid_vols, 0, 0.0)
            ask_size1 = _book_level(ask_vols, 0, 0.0)
            last_px = _finite_float(tick.get("lastPrice"), 0.0)
            if last_px <= 0.0 and bid1 > 0.0 and bid1 == ask1:
                last_px = bid1
            pre_close = _finite_float(
                tick.get("lastClose") if tick.get("lastClose") is not None else tick.get("preClose", tick.get("pre_close")),
                0.0,
            )
            lo = _finite_float(tick.get("lowerLimit") or tick.get("min"), 0.0)
            hi = _finite_float(tick.get("upperLimit") or tick.get("max"), 0.0)
            if not (lo > 0.0 and hi > 0.0 and lo <= hi):
                if ext_lo[idx] > 0.0 and ext_hi[idx] > 0.0:
                    lo = float(ext_lo[idx])
                    hi = float(ext_hi[idx])
                elif pre_close > 0.0:
                    mult = float(limit_mult[idx])
                    hi = math.floor(pre_close * (1.0 + mult) * 100.0 + 0.500001) / 100.0
                    lo = math.floor(pre_close * (1.0 - mult) * 100.0 + 0.500001) / 100.0
                else:
                    lo, hi = 0.0, 0.0
            bid_size2 = _book_level(bid_vols, 1, 0.0)
            ask_size2 = _book_level(ask_vols, 1, 0.0)
            valid = (
                bid1 > 0.0
                and bid1 == ask1
                and bid_size1 > 0.0
                and bid_size1 == ask_size1
                and bid_size2 >= 0.0
                and ask_size2 >= 0.0
                and last_px > 0.0
                and last_px == bid1
                and pre_close > 0.0
                and lo > 0.0
                and lo <= last_px <= hi
            )
            if not valid:
                # 保留同毫秒作废信号：仅当该毫秒曾落入历史时才会触发单票重算
                updates.append((idx, md_time, None))
                continue
            raw_status = None
            for status_key in ("openInt", "securityStatus", "security_status", "stockStatus"):
                candidate_status = tick.get(status_key)
                if candidate_status is not None and candidate_status != "":
                    raw_status = candidate_status
                    break
            sec_status = _finite_int(raw_status, -1) if raw_status is not None else -1
            updates.append((idx, md_time, (last_px, bid_size1, bid_size2, ask_size2, pre_close, lo, hi, sec_status)))
            accepted += 1

        with self._lock:
            self._push_count += 1
            self._raw_symbol_events += raw_count
            if updates:
                self._accepted_rows += accepted
                self._apply_updates_locked(updates)
        return accepted

    def _apply_valid_entry_locked(
        self,
        idx: int,
        md_time: int,
        entry: tuple[float, float, float, float, float, float, float, int],
        *,
        bump_versions: bool = True,
    ) -> None:
        last_px, bs1, bs2, as2, pre_close, lo, hi, sec_status = entry
        # 1. base (09:23:30..09:24:00)
        if 92330000 <= md_time <= 92400000 and md_time >= self._base_md[idx]:
            self._base_md[idx] = md_time
            self._base_last[idx] = last_px
            self._base_bs1[idx] = bs1
            if bump_versions:
                self._early_version += 1
        # 2. 54s (09:24:39..09:24:54)
        if 92439000 <= md_time <= 92454000 and md_time >= self._s54_md[idx]:
            self._s54_md[idx] = md_time
            self._s54_last[idx] = last_px
            self._s54_bs1[idx] = bs1
            self._s54_bs2[idx] = bs2
            self._s54_as2[idx] = as2
            self._s54_pc[idx] = pre_close
            self._s54_min[idx] = lo
            self._s54_max[idx] = hi
            if bump_versions:
                self._early_version += 1
        # 3. 57s (09:24:42..09:24:57)
        if 92442000 <= md_time <= 92457000 and md_time >= self._s57_md[idx]:
            self._s57_md[idx] = md_time
            self._s57_last[idx] = last_px
            self._s57_bs1[idx] = bs1
            self._s57_bs2[idx] = bs2
            self._s57_as2[idx] = as2
            self._s57_pc[idx] = pre_close
            self._s57_min[idx] = lo
            self._s57_max[idx] = hi
            self._s57_status[idx] = sec_status
        # 4. path (09:20:00..09:24:51)
        if 92000000 <= md_time <= 92451000:
            if bump_versions:
                self._path_version += 1
            jump = last_px / pre_close - 1.0
            is_deep = 1 if jump < DEEP_THRESHOLD else 0
            denom = bs1 + bs2 + as2
            pressure = (bs2 - as2) / denom if denom != 0.0 else math.nan
            is_bid = 1 if pressure > 0.0 else 0
            self._p_ticks[idx] += 1
            self._p_deep_cnt[idx] += is_deep
            self._p_bid_cnt[idx] += is_bid
            if math.isfinite(pressure):
                self._p_pres_sum[idx] += pressure
                self._p_pres_cnt[idx] += 1
            if md_time <= self._p_first_md[idx]:
                self._p_first_md[idx] = md_time
                self._p_first_gap[idx] = jump
            if jump < float(self._p_worst_gap[idx]):
                self._p_worst_gap[idx] = jump
            if md_time >= self._p_last_md[idx]:
                self._p_last_md[idx] = md_time
                self._p_last_pres[idx] = pressure
                self._p_last_jump[idx] = jump
                self._p_last_price[idx] = last_px
                self._p_last_bs1[idx] = bs1
            if md_time <= 92430000 and md_time >= self._p_prev30_md[idx]:
                self._p_prev30_md[idx] = md_time
                self._p_prev30_price[idx] = last_px
                self._p_prev30_bs1[idx] = bs1

    def _rebuild_symbol_locked(self, idx: int) -> None:
        self._base_md[idx] = -1
        self._base_last[idx] = np.nan
        self._base_bs1[idx] = np.nan
        self._s54_md[idx] = -1
        self._s54_last[idx] = np.nan
        self._s54_bs1[idx] = np.nan
        self._s54_bs2[idx] = np.nan
        self._s54_as2[idx] = np.nan
        self._s54_pc[idx] = np.nan
        self._s54_min[idx] = np.nan
        self._s54_max[idx] = np.nan
        self._s57_md[idx] = -1
        self._s57_last[idx] = np.nan
        self._s57_bs1[idx] = np.nan
        self._s57_bs2[idx] = np.nan
        self._s57_as2[idx] = np.nan
        self._s57_pc[idx] = np.nan
        self._s57_min[idx] = np.nan
        self._s57_max[idx] = np.nan
        self._s57_status[idx] = -1
        self._p_ticks[idx] = 0
        self._p_first_md[idx] = 1_000_000_000
        self._p_last_md[idx] = -1
        self._p_first_gap[idx] = np.nan
        self._p_worst_gap[idx] = np.inf
        self._p_deep_cnt[idx] = 0
        self._p_bid_cnt[idx] = 0
        self._p_pres_sum[idx] = 0.0
        self._p_pres_cnt[idx] = 0
        self._p_last_pres[idx] = np.nan
        self._p_last_jump[idx] = np.nan
        self._p_last_price[idx] = np.nan
        self._p_last_bs1[idx] = np.nan
        self._p_prev30_md[idx] = -1
        self._p_prev30_price[idx] = np.nan
        self._p_prev30_bs1[idx] = np.nan

        max_md = -1
        for md_t, entry in sorted(self._sym_ticks[idx].items()):
            if md_t > max_md:
                max_md = md_t
            if entry is not None:
                self._apply_valid_entry_locked(idx, md_t, entry, bump_versions=False)
        self._sym_max_md[idx] = max_md

    def _apply_updates_locked(
        self,
        updates: list[tuple[int, int, tuple[float, float, float, float, float, float, float, int] | None]],
    ) -> None:
        sym_ticks = self._sym_ticks
        sym_max_md = self._sym_max_md
        dirty_symbols: set[int] = set()

        for idx, md_time, entry in updates:
            hist = sym_ticks[idx]
            if entry is None:
                # 无效推送仅在覆盖已有有效毫秒记录时才需作废并重算该票
                if hist.get(md_time) is not None:
                    hist[md_time] = None
                    dirty_symbols.add(idx)
                    if 92000000 <= md_time <= 92451000:
                        self._path_version += 1
                    if 92330000 <= md_time <= 92400000 or 92439000 <= md_time <= 92454000:
                        self._early_version += 1
                continue

            if md_time > sym_max_md[idx] and idx not in dirty_symbols:
                hist[md_time] = entry
                sym_max_md[idx] = md_time
                self._apply_valid_entry_locked(idx, md_time, entry, bump_versions=True)
            else:
                hist[md_time] = entry
                dirty_symbols.add(idx)
                if 92000000 <= md_time <= 92451000:
                    self._path_version += 1
                if 92330000 <= md_time <= 92400000 or 92439000 <= md_time <= 92454000:
                    self._early_version += 1

        for idx in dirty_symbols:
            self._rebuild_symbol_locked(idx)

    @property
    def path_version(self) -> int:
        with self._lock:
            return self._path_version

    @property
    def early_version(self) -> int:
        with self._lock:
            return self._early_version

    def _stats_locked(self) -> dict[str, int]:
        matched_symbols = int(np.count_nonzero((self._base_md >= 0) | (self._s54_md >= 0) | (self._s57_md >= 0)))
        return {
            "pushes": self._push_count,
            "raw_events": self._raw_symbol_events,
            "accepted_rows": self._accepted_rows,
            "matched_symbols": matched_symbols,
        }

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return self._stats_locked()

    def _build_frozen_locked(self, *, cutoffs: tuple[str, ...] = ("base", "54", "57")) -> pd.DataFrame:
        mask = np.zeros(len(self._codes), dtype=bool)
        if "base" in cutoffs:
            mask |= self._base_md >= 0
        if "54" in cutoffs:
            mask |= self._s54_md >= 0
        if "57" in cutoffs:
            mask |= self._s57_md >= 0
        if not mask.any():
            return pd.DataFrame(columns=["ts_code"])
        data: dict[str, Any] = {"ts_code": self._codes_arr[mask].copy()}
        if "base" in cutoffs:
            data["lastbase"] = self._base_last[mask].copy()
            data["bid_size1base"] = self._base_bs1[mask].copy()
        if "54" in cutoffs:
            md54 = self._s54_md[mask]
            data["last54"] = self._s54_last[mask].copy()
            data["bid_size154"] = self._s54_bs1[mask].copy()
            data["bid_size254"] = self._s54_bs2[mask].copy()
            data["ask_size254"] = self._s54_as2[mask].copy()
            data["pre_close54"] = self._s54_pc[mask].copy()
            data["min54"] = self._s54_min[mask].copy()
            data["max54"] = self._s54_max[mask].copy()
            data["md_time54"] = np.where(md54 >= 0, md54.astype(np.float64), np.nan)
        if "57" in cutoffs:
            md57 = self._s57_md[mask]
            data["last57"] = self._s57_last[mask].copy()
            data["bid_size157"] = self._s57_bs1[mask].copy()
            data["bid_size257"] = self._s57_bs2[mask].copy()
            data["ask_size257"] = self._s57_as2[mask].copy()
            data["pre_close57"] = self._s57_pc[mask].copy()
            data["min57"] = self._s57_min[mask].copy()
            data["max57"] = self._s57_max[mask].copy()
            data["md_time57"] = np.where(md57 >= 0, md57.astype(np.float64), np.nan)
        frame = pd.DataFrame(data)
        frame["date"] = self.trade_ts
        return frame

    def build_frozen_frame(self, *, cutoffs: tuple[str, ...] = ("base", "54", "57")) -> pd.DataFrame:
        with self._lock:
            return self._build_frozen_locked(cutoffs=cutoffs)

    def _build_path_locked(self) -> pd.DataFrame:
        mask = self._p_ticks > 0
        if not mask.any():
            return pd.DataFrame(columns=["ts_code"])
        codes = self._codes_arr[mask].copy()
        ticks = self._p_ticks[mask].copy()
        first_gap = self._p_first_gap[mask].copy()
        worst_gap = self._p_worst_gap[mask].copy()
        deep_cnt = self._p_deep_cnt[mask].copy()
        bid_cnt = self._p_bid_cnt[mask].copy()
        pres_sum = self._p_pres_sum[mask].copy()
        pres_cnt = self._p_pres_cnt[mask].copy()
        last_pres = self._p_last_pres[mask].copy()
        last_jump = self._p_last_jump[mask].copy()
        last_price = self._p_last_price[mask].copy()
        last_bs1 = self._p_last_bs1[mask].copy()
        prev30_price = self._p_prev30_price[mask].copy()
        prev30_bs1 = self._p_prev30_bs1[mask].copy()
        ticks_f = ticks.astype(np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            pressure_mean = np.where(pres_cnt > 0, pres_sum / pres_cnt.astype(np.float64), np.nan)
            late_flow = last_bs1 / prev30_bs1 - 1.0
            late_move = last_price / prev30_price - 1.0
        frame = pd.DataFrame(
            {
                "ts_code": codes,
                "ticks": ticks,
                "first_gap": first_gap,
                "worst_gap": worst_gap,
                "underwater": deep_cnt / ticks_f,
                "bid_share": bid_cnt / ticks_f,
                "pressure_mean": pressure_mean,
                "pressure_end": last_pres,
                "recovery51": last_jump - worst_gap,
                "late_flow": late_flow,
                "late_move": late_move,
                "price51": last_price,
                "amount51": last_price * last_bs1 * 100.0,
            }
        )
        frame["date"] = self.trade_ts
        return frame

    def build_path_frame(self) -> pd.DataFrame:
        with self._lock:
            return self._build_path_locked()

    def build_snapshots(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        with self._lock:
            return self._build_frozen_locked(), self._build_path_locked()

    def snapshot_path_with_version(self) -> tuple[int, pd.DataFrame]:
        """在单次锁内同时返回当前 path_version 与路径表，避免版本戳与快照错代。"""
        with self._lock:
            return self._path_version, self._build_path_locked()

    def snapshot_early_with_version(self) -> tuple[int, pd.DataFrame]:
        """在单次锁内同时返回当前 early_version 与 base+54s 截面表，避免版本戳与快照错代。"""
        with self._lock:
            return self._early_version, self._build_frozen_locked(cutoffs=("base", "54"))

    def extract_freeze_bundle(
        self,
        *,
        expected_path_version: int | None = None,
        expected_early_version: int | None = None,
    ) -> dict[str, Any]:
        """在单次锁内原子提取冻结截面、路径表、版本一致性标记与 57s 证券状态，杜绝跨代混用。"""
        with self._lock:
            frozen = self._build_frozen_locked()
            path_reused = expected_path_version is not None and self._path_version == expected_path_version
            path_df = None if path_reused else self._build_path_locked()
            early_reused = expected_early_version is not None and self._early_version == expected_early_version
            status_mask = (self._s57_md >= 0) & (self._s57_status >= 0)
            sec_statuses = {
                str(code): int(status)
                for code, status in zip(self._codes_arr[status_mask], self._s57_status[status_mask], strict=True)
            }
            stats = self._stats_locked()
        return {
            "frozen": frozen,
            "path_df": path_df,
            "path_reused": path_reused,
            "early_reused": early_reused,
            "security_statuses": sec_statuses,
            "stats": stats,
        }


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
        collector: Any | None = None,
    ) -> None:
        self.service = service
        self.markets = tuple(markets)
        self.collector = (
            collector
            if collector is not None
            else WholeQuoteAuctionCollector(
                target_date,
                symbols=symbols,
                limits=limits,
                min_md_time=min_md_time,
                max_md_time=max_md_time,
                a_share_only=a_share_only,
            )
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
    """原子写入标准 19 列集合竞价 CSV，并在原子发布前通过标准解析器校验临时文件。"""
    day_tag = str(trade_date).replace("-", "")[:8]
    if frame is None or frame.empty:
        raise ValueError(f"{day_tag} 集合竞价录制结果为空，拒绝落盘")
    cleaned = frame[AUCTION_FIELDS].drop_duplicates(["security_id", "md_date", "md_time"], keep="last")
    cleaned = cleaned.sort_values(["security_id", "md_time"], kind="stable").reset_index(drop=True)
    cleaned = _coerce_auction_dtypes(cleaned)
    if not cleaned["md_date"].eq(int(day_tag)).all():
        raise ValueError(f"{day_tag} 集合竞价记录包含非当日日期")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    expected_header = ",".join(AUCTION_FIELDS)
    with atomic_file(output_path) as staged:
        cleaned.to_csv(staged, index=False)
        with staged.open("r", encoding="utf-8") as fh:
            header = fh.readline().strip()
            row_count = sum(1 for _ in fh)
        if header != expected_header or row_count != len(cleaned):
            raise ValueError(f"集合竞价 CSV 暂存文件头/行数校验失败: {staged}")
        reloaded = pd.read_csv(staged, dtype={"security_id": str})
        if (
            list(reloaded.columns) != AUCTION_FIELDS
            or len(reloaded) != len(cleaned)
            or reloaded[["security_id", "md_date", "md_time"]].isna().any().any()
            or not pd.to_numeric(reloaded["md_date"], errors="coerce").eq(int(day_tag)).all()
        ):
            raise ValueError(f"集合竞价 CSV 暂存文件回读解析校验失败: {staged}")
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
