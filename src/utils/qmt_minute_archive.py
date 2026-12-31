"""盘后 1 分钟 K 线批量下载、qmt-parser 本地解析、日线核验补数与 Parquet 原子落盘。

流程：
1. 通过 DataHub（bigqmt-adapter）获取当日沪深京 A 股列表并批量触发 1m / 1d 历史下载；
2. 使用 ``qmt_parser`` 高效尾部扫描 ``/mnt/gjzqqmt_ceshi/datadir/{SH,SZ,BJ}/{60,86400}/*.dat`` 解析当日 1m 与 1d；
3. 按 241 根常规交易分钟、OHLC/成交量/成交额与日线严格核验，并检查停牌零成交标的；
4. 对缺失或核验不通过的标的自动触发 ``bigqmt-adapter`` 补下载并重读本地 ``.dat``，仍未落盘时经 DataHub RPC 补拉兜底；
5. 通过原子写与回读校验发布至 ``/data3/stock_data/stk_mins_1m/year=YYYY/month=MM/day=DD/YYYYMMDD.parquet``。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
import json
import logging
import os
from pathlib import Path
import time as time_mod
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import qmt_parser as qp
from qmt_parser.day import DailyKlineData, RECORD_SIZE as DAY_RECORD_SIZE, _parse_record as parse_day_record
from qmt_parser.min import MinKlineData, RECORD_SIZE as MIN_RECORD_SIZE, _parse_record as parse_min_record

from src.atomic_file import atomic_file
from src.datahub.exceptions import DataValidationError
from src.datahub.models import DataKind, DataRequest
from src.datahub.ticker import TickerMapper

LOGGER = logging.getLogger("market_data.minute_archive")
SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_QMT_ARCHIVE_CONFIG = Path("src") / "datahub" / "config" / "qmt_archive.yaml"
DEFAULT_QMT_DATADIR = Path("/mnt/gjzqqmt_ceshi/datadir")
DEFAULT_MINUTE_OUTPUT_DIR = Path("/data3/stock_data/stk_mins_1m")

MARKETS = {"SH", "SZ", "BJ"}
PRICE_FIELDS = ["open", "high", "low", "close"]
VALUE_FIELDS = [*PRICE_FIELDS, "vol", "amount"]
REGULAR_MINUTES = frozenset(range(9 * 60 + 30, 11 * 60 + 31)) | frozenset(range(13 * 60 + 1, 15 * 60 + 1))
ALLOWED_MINUTES = REGULAR_MINUTES | frozenset(range(15 * 60 + 1, 15 * 60 + 31))

VERSION = "qmt-parser-postclose-1m-v1"
SCHEMA = pa.schema(
    [
        ("ts_code", pa.string()),
        ("trade_time", pa.string()),
        ("close", pa.float64()),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("vol", pa.float64()),
        ("amount", pa.float64()),
    ]
)

# qmt-parser 单位契约（已用 /mnt/gjzqqmt_ceshi/datadir 与生产 Parquet 实测对齐）：
# - MinKlineData.volume 为手（×100 -> 股），MinKlineData.amount 为元（×1）
# - DailyKlineData.volume 为手（×100 -> 股），DailyKlineData.amount 为百元（×100 -> 元）
MIN_DAT_VOLUME_FACTOR = 100.0
MIN_DAT_AMOUNT_FACTOR = 1.0
DAY_DAT_VOLUME_FACTOR = 100.0
DAY_DAT_AMOUNT_FACTOR = 100.0


def _batched(items: Sequence[str], size: int) -> list[tuple[str, ...]]:
    step = max(1, int(size))
    return [tuple(items[i : i + step]) for i in range(0, len(items), step)]


def _day_epoch_bounds_ms(day: date) -> tuple[int, int]:
    start = datetime.combine(day, time(0, 0), SHANGHAI)
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def partition_path(output_dir: Path, day: date) -> Path:
    return output_dir / f"year={day:%Y}" / f"month={day:%m}" / f"day={day:%d}" / f"{day:%Y%m%d}.parquet"


def is_valid_published_parquet(path: Path, day: date) -> bool:
    if not path.is_file():
        return False
    try:
        pf = pq.ParquetFile(path)
    except (OSError, pa.ArrowInvalid):
        return False
    if not pf.schema_arrow.equals(SCHEMA):
        return False
    metadata = pf.schema_arrow.metadata or {}
    if metadata.get(b"trade_date") == day.isoformat().encode() and metadata.get(b"rows") == str(
        pf.metadata.num_rows
    ).encode():
        return pf.metadata.num_rows > 0
    return False


def _read_tail_records(
    path: str | Path,
    record_size: int,
    parser: Any,
    start_ms: int,
    end_ms: int,
    *,
    chunk_records: int = 512,
) -> list[Any]:
    """从固定步长二进制 .dat 文件末尾向前定位目标交易日记录，避免全量扫盘。"""
    file_size = os.path.getsize(path)
    total_records = file_size // record_size
    if total_records <= 0:
        return []
    matched: list[Any] = []
    with open(path, "rb") as handle:
        cursor = total_records
        saw_earlier = False
        while cursor > 0:
            take = min(chunk_records, cursor)
            cursor -= take
            handle.seek(cursor * record_size)
            raw = handle.read(take * record_size)
            chunk = [parser(raw[i : i + record_size]) for i in range(0, len(raw) - (len(raw) % record_size), record_size)]
            if not chunk:
                break
            for item in chunk:
                if start_ms <= item.timestamp_ms < end_ms:
                    matched.append(item)
            if chunk[0].timestamp_ms < start_ms:
                saw_earlier = True
                break
        if matched:
            matched.sort(key=lambda item: item.timestamp_ms)
            return matched
        if saw_earlier:
            return []
    return []


def read_symbol_minutes_from_datadir(datadir: qp.QmtDataDir, symbol: str, day: date) -> list[dict[str, Any]]:
    """通过 qmt-parser 从本地 QMT datadir/60/*.dat 读取单只股票指定交易日的 1 分钟线。"""
    market, code = qp.parse_security_code(symbol)
    try:
        path = datadir.min_path(market, code)
    except qp.DataDirError:
        return []
    start_ms, end_ms = _day_epoch_bounds_ms(day)
    try:
        records: list[MinKlineData] = _read_tail_records(path, MIN_RECORD_SIZE, parse_min_record, start_ms, end_ms)
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for item in records:
        dt = datetime.fromtimestamp(item.timestamp_ms / 1000.0, tz=SHANGHAI)
        if dt.date() != day:
            continue
        rows.append(
            {
                "ts_code": symbol,
                "trade_time": dt.strftime("%Y-%m-%d %H:%M:%S"),
                "open": float(item.open),
                "high": float(item.high),
                "low": float(item.low),
                "close": float(item.close),
                "vol": float(item.volume) * MIN_DAT_VOLUME_FACTOR,
                "amount": float(item.amount) * MIN_DAT_AMOUNT_FACTOR,
            }
        )
    return rows


def read_symbol_daily_from_datadir(datadir: qp.QmtDataDir, symbol: str, day: date) -> dict[str, Any] | None:
    """通过 qmt-parser 从本地 QMT datadir/86400/*.DAT 读取单只股票指定交易日的日线参考。"""
    market, code = qp.parse_security_code(symbol)
    try:
        path = datadir.day_path(market, code)
    except qp.DataDirError:
        return None
    start_ms, end_ms = _day_epoch_bounds_ms(day)
    try:
        records: list[DailyKlineData] = _read_tail_records(
            path, DAY_RECORD_SIZE, lambda rec: parse_day_record(rec, None, None), start_ms, end_ms, chunk_records=64
        )
    except OSError:
        return None
    if not records:
        return None
    item = records[-1]
    return {
        "ts_code": symbol,
        "open": float(item.open),
        "high": float(item.high),
        "low": float(item.low),
        "close": float(item.close),
        "vol": float(item.volume) * DAY_DAT_VOLUME_FACTOR,
        "amount": float(item.amount) * DAY_DAT_AMOUNT_FACTOR,
    }


def parse_minutes_from_datadir(datadir: Path, symbols: Sequence[str], day: date, *, max_workers: int = 16) -> pd.DataFrame:
    """批量从本地 QMT datadir 解析指定交易日 1 分钟 K 线。"""
    if not datadir.is_dir():
        return pd.DataFrame(columns=SCHEMA.names)
    qmt_dir = qp.QmtDataDir(str(datadir))
    symbol_list = list(symbols)
    rows: list[dict[str, Any]] = []
    workers = min(max(1, int(max_workers)), len(symbol_list)) if symbol_list else 1
    if workers > 1 and len(symbol_list) > 16:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for item_rows in pool.map(lambda sym: read_symbol_minutes_from_datadir(qmt_dir, sym, day), symbol_list):
                rows.extend(item_rows)
    else:
        for symbol in symbol_list:
            rows.extend(read_symbol_minutes_from_datadir(qmt_dir, symbol, day))
    if not rows:
        return pd.DataFrame(columns=SCHEMA.names)
    return pd.DataFrame(rows, columns=SCHEMA.names)


def parse_daily_from_datadir(datadir: Path, symbols: Sequence[str], day: date, *, max_workers: int = 16) -> pd.DataFrame:
    """批量从本地 QMT datadir 解析指定交易日日线参考。"""
    cols = ["ts_code", *VALUE_FIELDS]
    if not datadir.is_dir():
        return pd.DataFrame(columns=cols)
    qmt_dir = qp.QmtDataDir(str(datadir))
    symbol_list = list(symbols)
    rows: list[dict[str, Any]] = []
    workers = min(max(1, int(max_workers)), len(symbol_list)) if symbol_list else 1
    if workers > 1 and len(symbol_list) > 16:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for record in pool.map(lambda sym: read_symbol_daily_from_datadir(qmt_dir, sym, day), symbol_list):
                if record is not None:
                    rows.append(record)
    else:
        for symbol in symbol_list:
            record = read_symbol_daily_from_datadir(qmt_dir, symbol, day)
            if record is not None:
                rows.append(record)
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows, columns=cols).drop_duplicates("ts_code", keep="last")


def fetch_a_share_universe(service: Any) -> tuple[str, ...]:
    """通过 DataHub 获取并交叉校验当日沪深京 A 股全量列表。"""
    sectors = {"沪深A股": {"SH", "SZ"}, "京市A股": {"BJ"}}
    market_sets: dict[str, set[str]] = {}
    for sector, expected_markets in sectors.items():
        frame = service.query(
            DataKind.SECTOR_MEMBER,
            DataRequest(options={"sector_name": sector}),
            use_cache=False,
        )
        raw_codes = frame["symbol"].dropna().astype(str).tolist() if not frame.empty and "symbol" in frame else []
        codes = {TickerMapper.normalize(code) for code in raw_codes}
        observed = {TickerMapper.to_exchange(code) for code in codes}
        if observed != expected_markets:
            raise DataValidationError(f"QMT {sector} 股票池不完整 {sorted(observed)}")
        market_sets[sector] = codes
    combined_frame = service.query(
        DataKind.SECTOR_MEMBER,
        DataRequest(options={"sector_name": "沪深京A股"}),
        use_cache=False,
    )
    combined = (
        {TickerMapper.normalize(code) for code in combined_frame["symbol"].dropna().astype(str)}
        if not combined_frame.empty and "symbol" in combined_frame
        else set()
    )
    expected_union = set.union(*market_sets.values())
    if combined and combined != expected_union:
        raise DataValidationError("QMT 沪深京 A 股总板块与分板块成分不一致")
    return tuple(sorted(expected_union))


def fetch_daily_reference_via_rpc(
    service: Any,
    day: date,
    symbols: Sequence[str],
    *,
    batch_size: int = 100,
    download: bool = True,
    confirm_zero_trade_via_tick: bool | None = None,
) -> pd.DataFrame:
    """经 DataHub RPC 拉取缺失日线参考（不启用 fill_data 伪造 0 值 OHLC；当日缺失标的用全推快照确认零成交停牌/待上市）。"""
    cols = ["ts_code", *VALUE_FIELDS]
    if not symbols:
        return pd.DataFrame(columns=cols)
    tag = day.strftime("%Y%m%d")
    frames: list[pd.DataFrame] = []
    for chunk in _batched(list(symbols), batch_size):
        req = DataRequest(
            symbols=chunk,
            start=tag,
            end=tag,
            frequency="1d",
            adjust="none",
            options={"download": download, "fill_data": False},
        )
        df = service.get_daily(req, use_cache=False)
        if df is None or df.empty:
            continue
        dt_series = pd.to_datetime(df["datetime"], errors="coerce")
        df = df.loc[dt_series.dt.date.eq(day)].copy()
        if df.empty:
            continue
        frames.append(
            pd.DataFrame(
                {
                    "ts_code": df["symbol"].astype(str),
                    "open": pd.to_numeric(df["open"], errors="coerce"),
                    "high": pd.to_numeric(df["high"], errors="coerce"),
                    "low": pd.to_numeric(df["low"], errors="coerce"),
                    "close": pd.to_numeric(df["close"], errors="coerce"),
                    "vol": pd.to_numeric(df["volume"], errors="coerce"),
                    "amount": pd.to_numeric(df["amount"], errors="coerce"),
                }
            )
        )
    resolved = pd.concat(frames, ignore_index=True).drop_duplicates("ts_code", keep="last") if frames else pd.DataFrame(columns=cols)
    remaining = sorted(set(symbols) - set(resolved["ts_code"]))
    use_tick = (day == datetime.now(SHANGHAI).date()) if confirm_zero_trade_via_tick is None else bool(confirm_zero_trade_via_tick)
    if remaining and use_tick and callable(getattr(service, "get_whole_tick", None)):
        ticks = service.get_whole_tick(remaining) or {}
        zero_rows: list[dict[str, Any]] = []
        for symbol in remaining:
            quote = ticks.get(symbol)
            if not isinstance(quote, dict):
                continue
            vol = quote.get("volume")
            amt = quote.get("amount")
            ref_price = float(quote.get("lastPrice") or quote.get("lastClose") or 0.0)
            if vol is not None and amt is not None and float(vol) == 0.0 and float(amt) == 0.0 and ref_price > 0.0:
                zero_rows.append(
                    {
                        "ts_code": symbol,
                        "open": ref_price,
                        "high": ref_price,
                        "low": ref_price,
                        "close": ref_price,
                        "vol": 0.0,
                        "amount": 0.0,
                    }
                )
        if zero_rows:
            zero_frame = pd.DataFrame(zero_rows, columns=cols)
            if resolved.empty:
                resolved = zero_frame.drop_duplicates("ts_code", keep="last")
            else:
                resolved = pd.concat([resolved, zero_frame], ignore_index=True).drop_duplicates(
                    "ts_code", keep="last"
                )
    return resolved


def fetch_minutes_via_rpc(
    service: Any,
    day: date,
    symbols: Sequence[str],
    *,
    batch_size: int = 32,
    download: bool = True,
) -> pd.DataFrame:
    """经 DataHub RPC 兜底拉取缺失 1m 数据（当本地 .dat 下载后仍有缺漏时启用）。"""
    if not symbols:
        return pd.DataFrame(columns=SCHEMA.names)
    tag = day.strftime("%Y%m%d")
    start = f"{tag}093000"
    end = f"{tag}160000"
    frames: list[pd.DataFrame] = []
    for chunk in _batched(list(symbols), batch_size):
        req = DataRequest(
            symbols=chunk,
            start=start,
            end=end,
            frequency="1m",
            adjust="none",
            options={"download": download, "fill_data": False},
        )
        df = service.get_minute(req, use_cache=False)
        if df is None or df.empty:
            continue
        dt_series = pd.to_datetime(df["datetime"], errors="coerce")
        if dt_series.dt.tz is not None:
            dt_series = dt_series.dt.tz_convert(SHANGHAI)
        mask = dt_series.dt.date.eq(day)
        df = df.loc[mask].copy()
        dt_series = dt_series.loc[mask]
        if df.empty:
            continue
        frames.append(
            pd.DataFrame(
                {
                    "ts_code": df["symbol"].astype(str),
                    "trade_time": dt_series.dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "close": pd.to_numeric(df["close"], errors="coerce"),
                    "open": pd.to_numeric(df["open"], errors="coerce"),
                    "high": pd.to_numeric(df["high"], errors="coerce"),
                    "low": pd.to_numeric(df["low"], errors="coerce"),
                    "vol": pd.to_numeric(df["volume"], errors="coerce"),
                    "amount": pd.to_numeric(df["amount"], errors="coerce"),
                },
                columns=SCHEMA.names,
            )
        )
    if not frames:
        return pd.DataFrame(columns=SCHEMA.names)
    return pd.concat(frames, ignore_index=True)


def validate_day_minutes(
    universe: Sequence[str],
    daily_ref: pd.DataFrame,
    minutes: pd.DataFrame,
    day: date,
) -> tuple[pd.DataFrame, dict[str, str], list[str]]:
    """逐只校验当日 1 分钟线完整性、数值合法性与日线一致性。

    返回 ``(validated_active_bars, issues_by_symbol, confirmed_inactive_symbols)``。
    """
    universe_set = set(universe)
    issues: dict[str, str] = {}
    daily = (
        daily_ref.loc[daily_ref["ts_code"].isin(universe_set)].drop_duplicates("ts_code", keep="last").set_index("ts_code")
        if daily_ref is not None and not daily_ref.empty
        else pd.DataFrame(columns=VALUE_FIELDS).rename_axis("ts_code")
    )
    missing_daily = sorted(universe_set - set(daily.index))
    for symbol in missing_daily:
        issues[symbol] = "缺少日线参考"

    traded = daily.loc[daily["vol"].gt(0) & daily["amount"].gt(0)]
    inactive = sorted(set(daily.index) - set(traded.index))

    if minutes is None or minutes.empty:
        for symbol in traded.index:
            issues.setdefault(symbol, "缺少 1m 数据")
        return pd.DataFrame(columns=SCHEMA.names), issues, inactive

    bars = minutes.loc[minutes["ts_code"].isin(universe_set)].copy()
    bars = bars.sort_values(["ts_code", "trade_time"], kind="stable")

    # 检查重复主键与数值合法性
    dup_syms = bars.loc[bars.duplicated(["ts_code", "trade_time"], keep=False), "ts_code"].unique()
    for symbol in dup_syms:
        issues.setdefault(symbol, "存在重复分钟时间戳")

    values = bars[VALUE_FIELDS].to_numpy(dtype="float64", na_value=np.nan)
    bad_val_mask = ~np.isfinite(values).all(axis=1) | (values[:, -2:] < 0).any(axis=1)
    for symbol in bars.loc[bad_val_mask, "ts_code"].unique():
        issues.setdefault(symbol, "包含非有限或负成交量/成交额")

    parsed_ts = pd.to_datetime(bars["trade_time"], format="%Y-%m-%d %H:%M:%S", errors="coerce")
    bad_date_mask = parsed_ts.isna() | ~parsed_ts.dt.date.eq(day)
    for symbol in bars.loc[bad_date_mask, "ts_code"].unique():
        issues.setdefault(symbol, "分钟时间戳日期异常")

    slots = parsed_ts.dt.hour * 60 + parsed_ts.dt.minute
    invalid_slot_mask = (~bad_date_mask) & (~parsed_ts.dt.second.eq(0) | ~slots.isin(ALLOWED_MINUTES))
    for symbol in bars.loc[invalid_slot_mask, "ts_code"].unique():
        issues.setdefault(symbol, "分钟时间戳超出交易时段")

    # 零成交/停牌股票不得出现非零分钟成交
    if inactive:
        unexpected = bars.loc[
            bars["ts_code"].isin(inactive) & (bars["vol"].gt(0) | bars["amount"].gt(0)),
            "ts_code",
        ].unique()
        for symbol in unexpected:
            issues.setdefault(symbol, "零成交日线与有成交分钟线冲突")

    active_bars = bars.loc[bars["ts_code"].isin(traded.index)].copy()
    if active_bars.empty:
        for symbol in traded.index:
            issues.setdefault(symbol, "活跃股票缺少分钟线")
        return pd.DataFrame(columns=SCHEMA.names), issues, inactive

    active_ts = parsed_ts.loc[active_bars.index]
    active_bars["_slot"] = active_ts.dt.hour * 60 + active_ts.dt.minute
    regular_counts = active_bars.loc[active_bars["_slot"].isin(REGULAR_MINUTES)].groupby("ts_code")["_slot"].nunique()
    missing_slots = regular_counts.reindex(traded.index, fill_value=0).ne(len(REGULAR_MINUTES))
    for symbol in traded.index[missing_slots]:
        issues.setdefault(symbol, "缺少常规交易时段分钟（不足241根）")

    has_trade = active_bars["vol"].gt(0) | active_bars["amount"].gt(0)
    traded_bars = active_bars.loc[has_trade]
    prices = (
        traded_bars.groupby("ts_code")
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
        .reindex(traded.index)
    )
    # 上交所/科创板尾盘集合竞价无成交（15:00 vol=0）时，交易所按最后一笔成交前一分钟加权均价定收盘价，
    # 该官方收盘价直接落在 15:00 分钟 bar 上，故 close 校验同时认可最后一根常规分钟收盘价。
    last_bar_close = active_bars.groupby("ts_code")["close"].last().reindex(traded.index)
    turnover = active_bars.groupby("ts_code")[["vol", "amount"]].sum().reindex(traded.index)
    is_bj = traded.index.to_series().str.endswith(".BJ")
    fields_ok = pd.DataFrame(
        np.isclose(prices, traded[PRICE_FIELDS], rtol=0, atol=1e-4),
        index=traded.index,
        columns=PRICE_FIELDS,
    )
    # 北交所允许不足 1 手（100 股）碎股成交，QMT 1m 按手取整后可能记录为 vol=0、amount=0，
    # 但成交价仍会体现在该分钟 OHLC 及日线极值中；仅对发生价格变动的 .BJ 零量分钟补充核验。
    prev_close = active_bars.groupby("ts_code")["close"].shift(1)
    bj_odd_lot_bar = (
        active_bars["ts_code"].str.endswith(".BJ")
        & ~has_trade
        & (
            ~np.isclose(active_bars["high"], active_bars["low"], rtol=0, atol=1e-4)
            | ~np.isclose(active_bars["open"], active_bars["close"], rtol=0, atol=1e-4)
            | (
                prev_close.notna()
                & (
                    ~np.isclose(active_bars["open"], prev_close, rtol=0, atol=1e-4)
                    | ~np.isclose(active_bars["close"], prev_close, rtol=0, atol=1e-4)
                )
            )
        )
    )
    if bj_odd_lot_bar.any():
        odd_lot_syms = set(active_bars.loc[bj_odd_lot_bar, "ts_code"].unique())
        odd_lot_bars = active_bars.loc[active_bars["ts_code"].isin(odd_lot_syms) & (has_trade | bj_odd_lot_bar)]
        bj_prices = (
            odd_lot_bars.groupby("ts_code")
            .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
            .reindex(traded.index)
        )
        bj_fields_ok = pd.DataFrame(
            np.isclose(bj_prices, traded[PRICE_FIELDS], rtol=0, atol=1e-4),
            index=traded.index,
            columns=PRICE_FIELDS,
        )
        for col in PRICE_FIELDS:
            fields_ok[col] = fields_ok[col] | (is_bj & bj_fields_ok[col])
    fields_ok["close"] = fields_ok["close"] | np.isclose(last_bar_close, traded["close"], rtol=0, atol=1e-4)
    vol_tol = traded["vol"].mul(0.0005).clip(lower=100.0)
    rel_amt_tol = pd.Series(np.where(is_bj, 0.005, 0.001), index=traded.index)
    lot_amt_floor = traded["high"].mul(np.where(is_bj, 200.0, 100.0)).clip(lower=np.where(is_bj, 1000.0, 500.0))
    amt_tol = traded["amount"].mul(rel_amt_tol).clip(lower=lot_amt_floor)
    fields_ok["vol"] = (turnover["vol"] - traded["vol"]).abs().le(vol_tol)
    fields_ok["amount"] = (turnover["amount"] - traded["amount"]).abs().le(amt_tol)
    for symbol in fields_ok.index[~fields_ok.all(axis=1) & ~missing_slots]:
        bad_cols = fields_ok.columns[~fields_ok.loc[symbol]]
        issues.setdefault(symbol, f"分钟汇总与日线不符({','.join(bad_cols)})")

    clean_active = active_bars.loc[~active_bars["ts_code"].isin(issues), SCHEMA.names].reset_index(drop=True)
    return clean_active, issues, inactive


def publish_minute_parquet(
    frame: pd.DataFrame,
    output_dir: Path,
    day: date,
    *,
    inactive_symbols: Sequence[str],
    source: str = "qmt_parser+xtquant",
) -> dict[str, Any]:
    """原子发布单日 1m Parquet 分区并执行写后回读一致性校验。"""
    target = partition_path(output_dir, day)
    ordered = frame[SCHEMA.names].sort_values(["ts_code", "trade_time"], kind="stable").reset_index(drop=True)
    counts = Counter(TickerMapper.to_exchange(code) for code in ordered["ts_code"].unique())
    metadata = {
        "validation": VERSION,
        "source": source,
        "trade_date": day.isoformat(),
        "frequency": "1m",
        "adjust": "none",
        "timezone": str(SHANGHAI),
        "rows": str(len(ordered)),
        "volume_unit": "share",
        "amount_unit": "CNY",
        "market_symbol_counts": json.dumps(dict(sorted(counts.items()))),
        "zero_trade_symbols": json.dumps(sorted(set(inactive_symbols))),
    }
    table = pa.Table.from_pandas(ordered, schema=SCHEMA, preserve_index=False).replace_schema_metadata(metadata)
    target.parent.mkdir(parents=True, exist_ok=True)
    with atomic_file(target) as staged:
        pq.write_table(table, staged, compression="zstd")
        persisted = pq.read_table(staged, partitioning=None)
        if not persisted.equals(table, check_metadata=True):
            raise DataValidationError(f"1m Parquet 写后回读校验失败: {target}")
    return {
        "path": str(target),
        "rows": int(table.num_rows),
        "active_symbols": int(ordered["ts_code"].nunique()),
        "inactive_symbols": len(set(inactive_symbols)),
        "market_counts": dict(sorted(counts.items())),
    }


def _merge_by_symbol(base: pd.DataFrame, replacement: pd.DataFrame, replaced_symbols: set[str], columns: list[str]) -> pd.DataFrame:
    if replacement is None or replacement.empty:
        return base
    kept = base.loc[~base["ts_code"].isin(replaced_symbols)] if base is not None and not base.empty else pd.DataFrame(columns=columns)
    if kept.empty:
        return replacement[columns].copy()
    return pd.concat([kept[columns], replacement[columns]], ignore_index=True)


def _download_in_chunks(
    service: Any,
    symbols: Sequence[str],
    *,
    period: str,
    start: str,
    end: str,
    chunk_size: int,
    inter_chunk_sleep: float,
    logger: logging.Logger,
    stage: str,
) -> None:
    total = len(symbols)
    if total == 0:
        return
    chunks = list(_batched(list(symbols), chunk_size))
    done = 0
    for idx, chunk in enumerate(chunks, 1):
        service.download_history(
            chunk,
            period=period,
            start=start,
            end=end,
            chunk_size=chunk_size,
            incrementally=False,
            server_only=True,
        )
        done += len(chunk)
        if idx == 1 or idx % 10 == 0 or idx == len(chunks):
            logger.info(
                "批量下载进度 | stage=%s period=%s done=%d/%d chunks=%d/%d",
                stage,
                period,
                done,
                total,
                idx,
                len(chunks),
            )
        if inter_chunk_sleep > 0 and idx < len(chunks):
            time_mod.sleep(inter_chunk_sleep)


def sync_minute_archive_day(
    service: Any,
    day: date,
    *,
    datadir: Path = DEFAULT_QMT_DATADIR,
    output_dir: Path = DEFAULT_MINUTE_OUTPUT_DIR,
    universe: Sequence[str] | None = None,
    download_chunk_size: int = 50,
    max_repair_rounds: int = 2,
    repair_wait_seconds: float = 1.5,
    inter_chunk_sleep: float = 0.05,
    overwrite: bool = False,
    log: logging.Logger | None = None,
) -> dict[str, Any]:
    """执行单交易日 1m 数据完整闭环：本地预检 -> 差量批量下载 -> qmt-parser 解析 -> 校验 -> 自动补下/兜底 -> 原子落盘。"""
    logger = log or LOGGER
    target = partition_path(output_dir, day)
    if not overwrite and is_valid_published_parquet(target, day):
        return {"status": "skipped", "path": str(target), "reason": "已存在通过校验的 1m 分区"}

    symbols = tuple(sorted(universe)) if universe is not None else fetch_a_share_universe(service)
    if not symbols:
        raise DataValidationError(f"{day} 股票池为空")
    tag = day.strftime("%Y%m%d")
    min_start, min_end = f"{tag}093000", f"{tag}160000"

    # 1. 本地 1d 预检：已落地 86400/*.DAT 的标的跳过重复下载，仅对缺失标的触发 1d 批量下载
    daily_ref = parse_daily_from_datadir(datadir, symbols, day)
    missing_daily = sorted(set(symbols) - set(daily_ref["ts_code"]))
    logger.info(
        "1d 本地预检完成 | day=%s total=%d cached=%d missing=%d",
        day,
        len(symbols),
        len(symbols) - len(missing_daily),
        len(missing_daily),
    )
    if missing_daily:
        _download_in_chunks(
            service,
            missing_daily,
            period="1d",
            start=tag,
            end=tag,
            chunk_size=download_chunk_size,
            inter_chunk_sleep=inter_chunk_sleep,
            logger=logger,
            stage="initial",
        )
        if repair_wait_seconds > 0:
            time_mod.sleep(repair_wait_seconds)
        downloaded_daily = parse_daily_from_datadir(datadir, missing_daily, day)
        daily_ref = _merge_by_symbol(daily_ref, downloaded_daily, set(missing_daily), ["ts_code", *VALUE_FIELDS])
        still_missing_daily = sorted(set(symbols) - set(daily_ref["ts_code"]))
        if still_missing_daily:
            rpc_daily = fetch_daily_reference_via_rpc(service, day, still_missing_daily, download=True)
            daily_ref = _merge_by_symbol(daily_ref, rpc_daily, set(still_missing_daily), ["ts_code", *VALUE_FIELDS])

    # 2. 本地 1m 预检：跳过零成交/停牌及已完整通过校验的标的，仅差量触发 1m 批量下载（支持断点续传）
    traded_symbols = sorted(
        daily_ref.loc[daily_ref["vol"].gt(0) & daily_ref["amount"].gt(0), "ts_code"].astype(str).unique()
    )
    minutes = parse_minutes_from_datadir(datadir, traded_symbols, day)
    validated, issues, inactive = validate_day_minutes(symbols, daily_ref, minutes, day)
    need_1m = [s for s in sorted(issues) if issues.get(s) != "缺少日线参考"]
    logger.info(
        "1m 本地预检完成 | day=%s traded=%d valid=%d need_download=%d inactive=%d",
        day,
        len(traded_symbols),
        int(validated["ts_code"].nunique()) if not validated.empty else 0,
        len(need_1m),
        len(inactive),
    )
    if need_1m:
        _download_in_chunks(
            service,
            need_1m,
            period="1m",
            start=min_start,
            end=min_end,
            chunk_size=download_chunk_size,
            inter_chunk_sleep=inter_chunk_sleep,
            logger=logger,
            stage="initial",
        )
        if repair_wait_seconds > 0:
            time_mod.sleep(repair_wait_seconds)
        downloaded_minutes = parse_minutes_from_datadir(datadir, need_1m, day)
        minutes = _merge_by_symbol(minutes, downloaded_minutes, set(need_1m), SCHEMA.names)
        validated, issues, inactive = validate_day_minutes(symbols, daily_ref, minutes, day)
    logger.info(
        "首轮下载校验完成 | day=%s valid=%d issues=%d inactive=%d",
        day,
        int(validated["ts_code"].nunique()) if not validated.empty else 0,
        len(issues),
        len(inactive),
    )

    # 3. 逐只校验，并对缺失或异常标的自动通过 bigqmt-adapter 补下载 + 重解析
    repaired_via_dat = 0
    repaired_via_rpc = 0

    for round_idx in range(1, max(0, int(max_repair_rounds)) + 1):
        if not issues:
            break
        bad_symbols = sorted(issues)
        logger.warning(
            "第 %d 轮补数开始 | day=%s bad_count=%d sample=%s",
            round_idx,
            day,
            len(bad_symbols),
            bad_symbols[:8],
        )
        need_daily = [s for s in bad_symbols if issues.get(s) == "缺少日线参考"]
        if need_daily:
            _download_in_chunks(
                service,
                need_daily,
                period="1d",
                start=tag,
                end=tag,
                chunk_size=download_chunk_size,
                inter_chunk_sleep=inter_chunk_sleep,
                logger=logger,
                stage=f"repair_{round_idx}",
            )
            local_daily = parse_daily_from_datadir(datadir, need_daily, day)
            daily_ref = _merge_by_symbol(daily_ref, local_daily, set(need_daily), ["ts_code", *VALUE_FIELDS])
            still_no_daily = sorted(set(need_daily) - set(daily_ref["ts_code"]))
            if still_no_daily:
                rpc_daily = fetch_daily_reference_via_rpc(service, day, still_no_daily, download=True)
                daily_ref = _merge_by_symbol(daily_ref, rpc_daily, set(still_no_daily), ["ts_code", *VALUE_FIELDS])

        _download_in_chunks(
            service,
            bad_symbols,
            period="1m",
            start=min_start,
            end=min_end,
            chunk_size=download_chunk_size,
            inter_chunk_sleep=inter_chunk_sleep,
            logger=logger,
            stage=f"repair_{round_idx}",
        )
        if repair_wait_seconds > 0:
            time_mod.sleep(repair_wait_seconds)

        re_parsed = parse_minutes_from_datadir(datadir, bad_symbols, day)
        minutes = _merge_by_symbol(minutes, re_parsed, set(bad_symbols), SCHEMA.names)
        before_count = len(issues)
        validated, issues, inactive = validate_day_minutes(symbols, daily_ref, minutes, day)
        repaired_via_dat += max(0, before_count - len(issues))

    # 4. 若经本地 .dat 补下重读后仍有残留缺口（如 CIFS 挂载刷新延迟），通过 bigqmt-adapter RPC 直接补拉
    if issues:
        still_bad = sorted(issues)
        logger.warning("本地 .dat 仍有 %d 只未通过校验，改走 bigqmt-adapter RPC 补拉 | sample=%s", len(still_bad), still_bad[:8])
        rpc_minutes = fetch_minutes_via_rpc(service, day, still_bad, download=True)
        minutes = _merge_by_symbol(minutes, rpc_minutes, set(still_bad), SCHEMA.names)
        before_count = len(issues)
        validated, issues, inactive = validate_day_minutes(symbols, daily_ref, minutes, day)
        repaired_via_rpc += max(0, before_count - len(issues))

    if issues:
        sample = "; ".join(f"{code}({reason})" for code, reason in sorted(issues.items())[:10])
        raise DataValidationError(f"{day} 1m 归档校验未通过，仍有 {len(issues)} 只缺失/异常: {sample}")

    expected_active = len(symbols) - len(inactive)
    if validated["ts_code"].nunique() != expected_active:
        raise DataValidationError(
            f"{day} 1m 归档数量核对失败：期望活跃 {expected_active} 只，实得 {validated['ts_code'].nunique()} 只"
        )

    published = publish_minute_parquet(validated, output_dir, day, inactive_symbols=inactive)
    return {
        "status": "published",
        "repaired_via_dat": repaired_via_dat,
        "repaired_via_rpc": repaired_via_rpc,
        **published,
    }
