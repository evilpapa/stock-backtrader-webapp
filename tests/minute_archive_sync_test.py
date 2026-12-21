"""盘后 1m 批量下载 + qmt-parser 本地 .dat 解析 + 校验补数 + Parquet 落盘测试（纯模拟数据）。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path
import struct

import pandas as pd
import pyarrow.parquet as pq
import pytest

from src.datahub import DataKind, MarketDataService
from src.datahub.intraday_windows import execution_bars
from src.datahub.normalizer import Normalizer, UnitConfig
from src.datahub.providers.xtquant import XtQuantProvider
from src.datahub.router import DataRouter, RoutePolicy
from src.utils.qmt_minute_archive import (
    DAY_RECORD_SIZE,
    MIN_RECORD_SIZE,
    REGULAR_MINUTES,
    SCHEMA,
    SHANGHAI,
    partition_path,
    sync_minute_archive_day,
)


def _pack_min_record(dt: datetime, o: float, h: float, l: float, c: float, vol_lots: int, amount_cny: int, pre_close: float) -> bytes:
    buf = bytearray(MIN_RECORD_SIZE)
    struct.pack_into("<I", buf, 8, int(dt.timestamp()))
    struct.pack_into("<I", buf, 12, round(o * 1000))
    struct.pack_into("<I", buf, 16, round(h * 1000))
    struct.pack_into("<I", buf, 20, round(l * 1000))
    struct.pack_into("<I", buf, 24, round(c * 1000))
    struct.pack_into("<I", buf, 32, int(vol_lots))
    struct.pack_into("<Q", buf, 40, int(amount_cny))
    struct.pack_into("<I", buf, 60, round(pre_close * 1000))
    return bytes(buf)


def _pack_day_record(day: date, o: float, h: float, l: float, c: float, vol_lots: int, amount_cny: float, pre_close: float) -> bytes:
    buf = bytearray(DAY_RECORD_SIZE)
    dt = datetime.combine(day, time(0, 0), SHANGHAI)
    struct.pack_into("<I", buf, 8, int(dt.timestamp()))
    struct.pack_into("<I", buf, 12, round(o * 1000))
    struct.pack_into("<I", buf, 16, round(h * 1000))
    struct.pack_into("<I", buf, 20, round(l * 1000))
    struct.pack_into("<I", buf, 24, round(c * 1000))
    struct.pack_into("<I", buf, 32, int(vol_lots))
    # qmt-parser day.py parses amount as read_u64(40) / 100.0 (hundred-CNY)
    struct.pack_into("<Q", buf, 40, int(round(amount_cny)))
    struct.pack_into("<I", buf, 60, round(pre_close * 1000))
    return bytes(buf)


def _write_full_day_dat(
    datadir: Path,
    symbol: str,
    day: date,
    *,
    base_price: float = 10.0,
    lots_per_bar: int = 10,
    include_prior_day: bool = True,
    truncate_bars: int | None = None,
) -> None:
    code, market = symbol.split(".")
    min_file = datadir / market / "60" / f"{code}.dat"
    day_file = datadir / market / "86400" / f"{code}.DAT"
    min_file.parent.mkdir(parents=True, exist_ok=True)
    day_file.parent.mkdir(parents=True, exist_ok=True)

    slots = sorted(REGULAR_MINUTES)
    min_chunks = bytearray()
    day_chunks = bytearray()

    if include_prior_day:
        prev = day - timedelta(days=3)
        for slot in slots:
            dt = datetime.combine(prev, time(slot // 60, slot % 60), SHANGHAI)
            min_chunks.extend(_pack_min_record(dt, base_price, base_price, base_price, base_price, 5, int(base_price * 500), base_price))
        day_chunks.extend(_pack_day_record(prev, base_price, base_price, base_price, base_price, 5 * len(slots), base_price * 500 * len(slots), base_price))

    target_slots = slots[:truncate_bars] if truncate_bars is not None else slots
    total_lots = 0
    total_amount = 0
    for idx, slot in enumerate(target_slots):
        dt = datetime.combine(day, time(slot // 60, slot % 60), SHANGHAI)
        o = base_price
        c = round(base_price + 0.05, 2) if idx == len(target_slots) - 1 else base_price
        h = round(base_price + 0.1, 2) if idx == 10 else max(o, c)
        l = round(base_price - 0.1, 2) if idx == 20 else min(o, c)
        amt = int(round(base_price * lots_per_bar * 100))
        total_lots += lots_per_bar
        total_amount += amt
        min_chunks.extend(_pack_min_record(dt, o, h, l, c, lots_per_bar, amt, base_price))

    # Full-day reference always reflects true 241-bar day totals
    full_lots = lots_per_bar * len(slots)
    full_amount = int(round(base_price * lots_per_bar * 100)) * len(slots)
    day_chunks.extend(
        _pack_day_record(
            day,
            base_price,
            round(base_price + 0.1, 2),
            round(base_price - 0.1, 2),
            round(base_price + 0.05, 2),
            full_lots,
            full_amount,
            base_price,
        )
    )
    min_file.write_bytes(bytes(min_chunks))
    day_file.write_bytes(bytes(day_chunks))


def _write_suspended_day_dat(datadir: Path, symbol: str, day: date, price: float = 8.0) -> None:
    code, market = symbol.split(".")
    day_file = datadir / market / "86400" / f"{code}.DAT"
    day_file.parent.mkdir(parents=True, exist_ok=True)
    day_file.write_bytes(_pack_day_record(day, price, price, price, price, 0, 0, price))


class _FakeArchiveXtData:
    def __init__(self, datadir: Path, day: date, sectors: dict[str, list[str]], rpc_fallback_symbol: str | None = None):
        self.datadir = datadir
        self.day = day
        self.sectors = sectors
        self.rpc_fallback_symbol = rpc_fallback_symbol
        self.download_calls: list[tuple[str, list[str]]] = []
        self._min_download_counts: dict[str, int] = {}

    def get_stock_list_in_sector(self, sector_name: str):
        return list(self.sectors[sector_name])

    def download_history_data2(self, stock_list, period, start_time="", end_time="", **kwargs):
        codes = list(stock_list)
        self.download_calls.append((period, codes))
        if period == "1m":
            for code in codes:
                self._min_download_counts[code] = self._min_download_counts.get(code, 0) + 1
                # 第二次补下载时把原本残缺的 600000.SH 补齐到本地 .dat
                if code == "600000.SH" and self._min_download_counts[code] >= 2:
                    _write_full_day_dat(self.datadir, code, self.day, base_price=12.0, lots_per_bar=8)
        return {"finished": len(codes), "total": len(codes)}

    def get_market_data_ex(self, field_list, stock_list, period, start_time="", end_time="", **kwargs):
        out = {}
        slots = sorted(REGULAR_MINUTES)
        for code in stock_list:
            if period == "1m" and code == self.rpc_fallback_symbol:
                rows = []
                for idx, slot in enumerate(slots):
                    dt = datetime.combine(self.day, time(slot // 60, slot % 60), SHANGHAI)
                    c = 15.05 if idx == len(slots) - 1 else 15.0
                    rows.append(
                        {
                            "time": int(dt.timestamp() * 1000),
                            "open": 15.0,
                            "high": 15.1 if idx == 10 else max(15.0, c),
                            "low": 14.9 if idx == 20 else min(15.0, c),
                            "close": c,
                            "volume": 6,  # lots; Normalizer converts *100 -> 600 shares
                            "amount": 15.0 * 600,
                        }
                    )
                out[code] = pd.DataFrame(rows)
        return out


def _make_archive_service(api: _FakeArchiveXtData) -> MarketDataService:
    provider = XtQuantProvider(xtdata_client=api)
    router = DataRouter(
        {"xtquant": provider},
        {
            "daily": RoutePolicy(("xtquant",), retries=0),
            "minute": RoutePolicy(("xtquant",), retries=0),
            "sector_member": RoutePolicy(("xtquant",), retries=0),
        },
    )
    normalizer = Normalizer(
        unit_configs={
            "xtquant": UnitConfig(volume_factor=100.0, amount_factor=1.0),
            "xtquant_daily": UnitConfig(volume_factor=100.0, amount_factor=1.0),
            "xtquant_minute": UnitConfig(volume_factor=100.0, amount_factor=1.0),
        }
    )
    return MarketDataService(router, normalizer=normalizer)


def test_sync_minute_archive_parses_dat_repairs_missing_and_publishes_parquet(tmp_path):
    day = date(2026, 12, 21)
    datadir = tmp_path / "datadir"
    output_dir = tmp_path / "stk_mins_1m"

    # 1. 000001.SZ: 首次解析即完整
    _write_full_day_dat(datadir, "000001.SZ", day, base_price=10.0, lots_per_bar=10)
    # 2. 600000.SH: 首次仅 100 根残缺，依赖自动补下载修复本地 .dat
    _write_full_day_dat(datadir, "600000.SH", day, base_price=12.0, lots_per_bar=8, truncate_bars=100)
    # 3. 920001.BJ: 本地 60/*.dat 始终缺失，依赖最终 bigqmt-adapter RPC 兜底补拉
    _write_full_day_dat(datadir, "920001.BJ", day, base_price=15.0, lots_per_bar=6)
    (datadir / "BJ" / "60" / "920001.dat").unlink()
    # 4. 000002.SZ: 当日停牌零成交
    _write_suspended_day_dat(datadir, "000002.SZ", day, price=8.0)

    sectors = {
        "沪深A股": ["000001.SZ", "000002.SZ", "600000.SH"],
        "京市A股": ["920001.BJ"],
        "沪深京A股": ["000001.SZ", "000002.SZ", "600000.SH", "920001.BJ"],
    }
    api = _FakeArchiveXtData(datadir, day, sectors, rpc_fallback_symbol="920001.BJ")
    service = _make_archive_service(api)

    summary = sync_minute_archive_day(
        service,
        day,
        datadir=datadir,
        output_dir=output_dir,
        max_repair_rounds=1,
        repair_wait_seconds=0.0,
    )
    assert summary["status"] == "published"
    assert summary["active_symbols"] == 3
    assert summary["inactive_symbols"] == 1
    assert summary["rows"] == 3 * 241
    assert summary["repaired_via_dat"] == 1
    assert summary["repaired_via_rpc"] == 1

    target = partition_path(output_dir, day)
    assert target.is_file()
    pf = pq.ParquetFile(target)
    assert pf.schema_arrow.equals(SCHEMA)
    df = pf.read().to_pandas()
    assert df["ts_code"].nunique() == 3
    assert set(df["ts_code"]) == {"000001.SZ", "600000.SH", "920001.BJ"}
    # 验证 1m 成交量已从手(lots)转换为股(shares)
    assert df.loc[df["ts_code"] == "000001.SZ", "vol"].iloc[0] == pytest.approx(1000.0)
    assert df.loc[df["ts_code"] == "600000.SH", "vol"].iloc[0] == pytest.approx(800.0)
    assert df.loc[df["ts_code"] == "920001.BJ", "vol"].iloc[0] == pytest.approx(600.0)

    # 验证与 Attack Husky / DataHub 下游 execution_bars 完全兼容
    req = pd.DataFrame({"date": [pd.Timestamp(day)], "ts_code": ["000001.SZ"]})
    bars = execution_bars(output_dir, 2026, req)
    assert len(bars) == 229

    # 幂等跳过
    again = sync_minute_archive_day(service, day, datadir=datadir, output_dir=output_dir)
    assert again["status"] == "skipped"
