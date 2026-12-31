"""QMT 全推集合竞价订阅、Attack Husky 竞价切流与 09:14–09:26 录制落盘单元测试（纯模拟数据）。"""

from __future__ import annotations

from datetime import datetime
from datetime import time as clock
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from scripts import attack_husky_paper as paper
from scripts import record_open_auction as recorder
from src.datahub import DataKind, DataRequest, MarketDataService
from src.datahub.auction_tick_repository import AUCTION_FIELDS, AuctionTickRepository
from src.datahub.providers.xtquant import XtQuantProvider
from src.datahub.router import DataRouter, RoutePolicy
from src.utils.auction_whole_quote import (
    SHANGHAI,
    WholeQuoteAuctionStream,
    is_a_share_symbol,
    parse_whole_quote_payload,
    write_auction_csv,
)


def _epoch_ms(day: str, hh: int, mm: int, ss: int) -> int:
    dt = datetime.fromisoformat(f"{day}T{hh:02d}:{mm:02d}:{ss:02d}+08:00")
    return int(dt.timestamp() * 1000)


class _FakeWholeQuoteXtData:
    def __init__(self, pushes: list[dict], supplement: dict | None = None, open_days: set[str] | None = None):
        self.pushes = list(pushes)
        self.supplement = dict(supplement or {})
        self.open_days = set(open_days or {"20261221"})
        self.subscribed: list[tuple[int, list[str]]] = []
        self.unsubscribed: list[int] = []
        self.full_tick_calls: list[tuple[list[str], object]] = []
        self._seq = 100

    def subscribe_whole_quote(self, code_list, callback=None):
        self._seq += 1
        seq = self._seq
        self.subscribed.append((seq, list(code_list)))
        if callback is not None:
            for payload in self.pushes:
                callback(payload)
        return seq

    def unsubscribe_quote(self, seq):
        self.unsubscribed.append(int(seq))
        return 0

    def get_full_tick(self, code_list, types=None, timeout_seconds=None):
        self.full_tick_calls.append((list(code_list), types))
        return dict(self.supplement)

    def get_trading_calendar(self, market, start, end):
        return sorted(self.open_days)


def _make_service(api: _FakeWholeQuoteXtData) -> MarketDataService:
    provider = XtQuantProvider(xtdata_client=api)
    router = DataRouter(
        {"xtquant": provider},
        {
            "realtime": RoutePolicy(("xtquant",), retries=0),
            "trade_calendar": RoutePolicy(("xtquant",), retries=0),
        },
    )
    return MarketDataService(router)


def test_a_share_filter_and_whole_quote_payload_parsing():
    assert is_a_share_symbol("000001.SZ")
    assert is_a_share_symbol("300638.SZ")
    assert is_a_share_symbol("603051.SH")
    assert is_a_share_symbol("688655.SH")
    assert is_a_share_symbol("920001.BJ")
    assert not is_a_share_symbol("510300.SH")
    assert not is_a_share_symbol("113050.SH")
    assert not is_a_share_symbol("10011096.SHO")

    day = "2026-12-21"
    payload = {
        "603051.SH": {
            "time": _epoch_ms(day, 9, 24, 57),
            "lastPrice": 0.0,
            "open": 0.0,
            "lastClose": 32.17,
            "volume": 0.0,
            "amount": 0.0,
            "transactionNum": 0,
            "bidPrice": [31.37, 0.0],
            "askPrice": [31.37, 0.0],
            "bidVol": [6106, 51],
            "askVol": [6106, 0],
        },
        "510300.SH": {
            "time": _epoch_ms(day, 9, 24, 57),
            "lastPrice": 4.0,
            "lastClose": 4.0,
            "bidPrice": [4.0, 0.0],
            "askPrice": [4.0, 0.0],
            "bidVol": [100, 0],
            "askVol": [100, 0],
        },
    }
    rows = parse_whole_quote_payload(payload, target_date=day)
    assert len(rows) == 1
    row = rows[0]
    assert row["security_id"] == "603051.SH"
    assert row["md_date"] == 20261221
    assert row["md_time"] == 92457000
    assert row["last"] == pytest.approx(31.37)
    assert row["min"] == pytest.approx(28.95)
    assert row["max"] == pytest.approx(35.39)
    assert row["bid_size1"] == 6106.0
    assert row["bid_size2"] == 51.0


def test_datahub_whole_quote_stream_and_record_open_auction_roundtrip(tmp_path, monkeypatch):
    day = "2026-12-21"
    pushes = [
        {
            "000001.SZ": {
                "time": _epoch_ms(day, 9, 24, 54),
                "lastPrice": 11.75,
                "open": 0.0,
                "lastClose": 11.78,
                "volume": 0,
                "amount": 0.0,
                "transactionNum": 0,
                "bidPrice": [11.75, 0.0],
                "askPrice": [11.75, 0.0],
                "bidVol": [4616, 0],
                "askVol": [4616, 1918],
            },
            "600000.SH": {
                "time": _epoch_ms(day, 9, 24, 57),
                "lastPrice": 10.48,
                "open": 0.0,
                "lastClose": 10.51,
                "volume": 0,
                "amount": 0.0,
                "transactionNum": 0,
                "bidPrice": [10.48, 0.0],
                "askPrice": [10.48, 0.0],
                "bidVol": [2694, 248],
                "askVol": [2694, 0],
            },
        },
        # 相同时间戳的修正推流应去重保最新，不能触发 AuctionTickRepository 冲突报错
        {
            "000001.SZ": {
                "time": _epoch_ms(day, 9, 24, 54),
                "lastPrice": 11.76,
                "open": 0.0,
                "lastClose": 11.78,
                "volume": 0,
                "amount": 0.0,
                "transactionNum": 0,
                "bidPrice": [11.76, 0.0],
                "askPrice": [11.76, 0.0],
                "bidVol": [4700, 0],
                "askVol": [4700, 1800],
            },
        },
    ]
    supplement = {
        "000001.SZ": {
            "time": _epoch_ms(day, 9, 25, 0),
            "lastPrice": 11.75,
            "open": 11.75,
            "lastClose": 11.78,
            "volume": 4986,
            "amount": 5858550.0,
            "transactionNum": 338,
            "bidPrice": [11.74, 11.73],
            "askPrice": [11.75, 11.76],
            "bidVol": [787, 1405],
            "askVol": [1978, 1256],
        },
        "600000.SH": {
            "time": _epoch_ms(day, 9, 25, 0),
            "lastPrice": 10.50,
            "open": 10.50,
            "lastClose": 10.51,
            "volume": 3022,
            "amount": 3173100.0,
            "transactionNum": 190,
            "bidPrice": [10.49, 10.48],
            "askPrice": [10.50, 10.51],
            "bidVol": [385, 1137],
            "askVol": [485, 23],
        },
    }
    api = _FakeWholeQuoteXtData(pushes, supplement=supplement)
    service = _make_service(api)

    ticks = iter(
        [
            datetime(2026, 12, 21, 9, 25, 10, tzinfo=SHANGHAI),
            datetime(2026, 12, 21, 9, 25, 25, tzinfo=SHANGHAI),
            datetime(2026, 12, 21, 9, 26, 1, tzinfo=SHANGHAI),
        ]
    )
    monkeypatch.setattr(recorder, "now", lambda: next(ticks))
    monkeypatch.setattr(recorder.time, "sleep", lambda *_: None)

    result = recorder.record_open_auction(
        service,
        day,
        output_dir=tmp_path,
        supplement_time=clock(9, 25, 20),
        end_time=clock(9, 26, 0),
    )
    assert result["status"] == "published"
    assert result["symbols"] == 2
    assert result["symbols_open"] == 2
    assert api.subscribed == [(101, ["SH", "SZ", "BJ"])]
    assert api.unsubscribed == [101]
    assert len(api.full_tick_calls) == 1

    repo = AuctionTickRepository(root=tmp_path, storage="csv")
    loaded = repo.query(
        DataKind.TICK,
        DataRequest(symbols=(), start="20261221", end="20261221", frequency="tick", adjust="none"),
    )
    assert loaded is not None
    assert list(loaded.data.columns) == AUCTION_FIELDS
    assert len(loaded.data) == 4
    sz_54 = loaded.data[(loaded.data["security_id"] == "000001.SZ") & (loaded.data["md_time"] == 92454000)].iloc[0]
    assert sz_54["last"] == pytest.approx(11.76)

    # 幂等跳过：已存在合法归档时不再重复订阅
    skipped = recorder.record_open_auction(service, day, output_dir=tmp_path)
    assert skipped["status"] == "skipped"


def test_xtquant_trade_calendar_normalizes_epoch_ms_timestamps():
    ts_ms = int(datetime(2026, 12, 22, 0, 0, tzinfo=SHANGHAI).timestamp() * 1000)
    api = _FakeWholeQuoteXtData([], open_days={str(ts_ms)})
    service = _make_service(api)
    assert recorder.is_open_trade_day(service, "2026-12-22") is True
    assert recorder.is_open_trade_day(service, "2026-12-23") is False


def test_attack_husky_paper_auction_uses_whole_quote_stream(tmp_path, monkeypatch):
    day = "2026-12-21"
    previous = "2026-12-18"
    directory = tmp_path / day
    directory.mkdir()
    premarket = pd.DataFrame(
        {
            "date": pd.Timestamp(day),
            "ts_code": ["603051.SH", "920001.BJ"],
            "signal_day": previous,
            "bundle_id": "bundle-1",
        }
    )
    premarket.to_parquet(directory / "premarket.parquet", index=False)

    pushes = [
        {
            "603051.SH": {
                "time": _epoch_ms(day, 9, 24, 54),
                "lastPrice": 31.37,
                "open": 0.0,
                "lastClose": 32.17,
                "bidPrice": [31.37, 0.0],
                "askPrice": [31.37, 0.0],
                "bidVol": [6106, 51],
                "askVol": [6106, 0],
            },
            "603051.SH_IGNORED": {"time": _epoch_ms(day, 9, 24, 54)},
            "000001.SZ": {
                "time": _epoch_ms(day, 9, 24, 54),
                "lastPrice": 11.75,
                "lastClose": 11.78,
                "bidPrice": [11.75, 0.0],
                "askPrice": [11.75, 0.0],
                "bidVol": [100, 0],
                "askVol": [100, 0],
            },
        },
        {
            "603051.SH": {
                "time": _epoch_ms(day, 9, 24, 57),
                "lastPrice": 31.50,
                "open": 0.0,
                "lastClose": 32.17,
                "bidPrice": [31.50, 0.0],
                "askPrice": [31.50, 0.0],
                "bidVol": [6500, 80],
                "askVol": [6500, 0],
            },
        },
    ]
    api = _FakeWholeQuoteXtData(pushes)
    service = _make_service(api)

    captured_raw: list[pd.DataFrame] = []
    fake_pool = pd.DataFrame(
        {
            "date": [pd.Timestamp(day)],
            "ts_code": ["603051.SH"],
            "star": [False],
            "slot": [1],
            "payoff": [0.01],
            "volatility": [0.02],
            "pred_night": [0.0],
            "pred_downside": [0.0],
            "deep_ret": [np.nan],
            "deep_sweet_ret": [np.nan],
            "limit": [32.52],
            "pred_price": [32.04],
            "indicative": [31.50],
        }
    )

    def fake_score(pm, raw, d, models):
        assert pm.ts_code.tolist() == ["603051.SH"]
        captured_raw.append(raw.copy())
        return fake_pool

    monkeypatch.setattr(paper, "create_service", lambda **_: service)
    monkeypatch.setattr(paper, "_sleep_until", lambda *_: None)
    monkeypatch.setattr(paper.rollover, "active", lambda *_: True)
    monkeypatch.setattr(paper.rollover, "bundle_id", lambda *_: "bundle-1")
    monkeypatch.setattr(paper.rollover, "load_models", lambda *_: {"volume": object()})
    monkeypatch.setattr(paper, "score_ticks", fake_score)
    clock_seq = iter(
        [
            datetime(2026, 12, 21, 9, 24, 58, tzinfo=SHANGHAI),
            datetime(2026, 12, 21, 9, 24, 58, 500000, tzinfo=SHANGHAI),
            datetime(2026, 12, 21, 9, 24, 59, tzinfo=SHANGHAI),
        ]
    )
    monkeypatch.setattr(paper, "now", lambda: next(clock_seq))

    outcome = paper.auction(tmp_path, day, previous)
    assert "模拟委托 1 笔" in outcome
    assert api.subscribed == [(101, ["SH", "SZ"])]
    assert api.unsubscribed == [101]
    assert len(captured_raw) == 1
    assert set(captured_raw[0]["security_id"]) == {"603051.SH"}
    assert sorted(captured_raw[0]["md_time"].tolist()) == [92454000, 92457000]
    assert (directory / "ticks.parquet").is_file()
    assert (directory / "instructions.csv").is_file()
    assert (directory / "decision.parquet").is_file()


def test_streaming_auction_collector_matches_offline_collector_bit_for_bit():
    from src.utils.attack_husky_live import AuctionCollector
    from src.utils.auction_whole_quote import StreamingAuctionCollector, WholeQuoteAuctionCollector

    day = "2026-12-22"
    candidates = {"000001.SZ", "600000.SH", "300001.SZ"}

    def _tick(hh: int, mm: int, ss: int, px: float, pc: float, bs1: float, bs2: float = 0.0, as2: float = 0.0, *, ask_px=None, ask_s1=None):
        return {
            "time": _epoch_ms(day, hh, mm, ss),
            "lastPrice": px,
            "open": 0.0,
            "lastClose": pc,
            "bidPrice": [px, 0.0],
            "askPrice": [px if ask_px is None else ask_px, 0.0],
            "bidVol": [bs1, bs2],
            "askVol": [bs1 if ask_s1 is None else ask_s1, as2],
        }

    pushes = [
        # 正常路径 + 过滤非候选 + 过滤不合法盘口
        {
            "000001.SZ": _tick(9, 20, 15, 9.60, 10.0, 1000, bs2=200, as2=50),
            "600000.SH": _tick(9, 21, 0, 10.10, 10.0, 500, bs2=0, as2=100),
            "000002.SZ": _tick(9, 21, 0, 10.00, 10.0, 500),  # 非候选
            "300001.SZ": _tick(9, 21, 0, 10.00, 10.0, 500, ask_px=10.05),  # bid1 != ask1 应忽略
        },
        # 09:23:45 base 窗口 + 09:24:15 prev30 窗口
        {
            "000001.SZ": _tick(9, 23, 45, 9.50, 10.0, 1200, bs2=100, as2=300),
            "600000.SH": _tick(9, 23, 50, 10.20, 10.0, 800, bs2=50, as2=0),
            "300001.SZ": _tick(9, 23, 55, 20.00, 20.0, 600, bs2=10, as2=10),
        },
        # 乱序更早时刻到达（成为新 first_gap 与新 worst_gap）
        {
            "000001.SZ": _tick(9, 20, 5, 9.40, 10.0, 900, bs2=0, as2=400),
        },
        # 09:24:51 路径末点 + 同毫秒重推（覆盖更深跌幅与压力）
        {
            "000001.SZ": _tick(9, 24, 51, 9.30, 10.0, 1500, bs2=0, as2=500),
            "600000.SH": _tick(9, 24, 51, 10.30, 10.0, 1000, bs2=300, as2=0),
        },
        {
            "000001.SZ": _tick(9, 24, 51, 9.80, 10.0, 1800, bs2=400, as2=50),
        },
        # 09:24:54 快照
        {
            "000001.SZ": _tick(9, 24, 54, 9.85, 10.0, 2000, bs2=500, as2=100),
            "600000.SH": _tick(9, 24, 54, 10.35, 10.0, 1200, bs2=200, as2=50),
            "300001.SZ": _tick(9, 24, 54, 20.40, 20.0, 700, bs2=80, as2=20),
        },
        # 09:24:57 快照 + 超窗 09:24:58（应忽略）
        {
            "000001.SZ": _tick(9, 24, 57, 9.90, 10.0, 2200, bs2=600, as2=80),
            "600000.SH": _tick(9, 24, 57, 10.40, 10.0, 1400, bs2=250, as2=30),
            "300001.SZ": _tick(9, 24, 58, 21.00, 20.0, 900),
        },
    ]

    streaming = StreamingAuctionCollector(day, candidates, min_md_time=92000000, max_md_time=92457000)
    columnar = WholeQuoteAuctionCollector(day, symbols=candidates, min_md_time=92000000, max_md_time=92457000)

    # 验证版本戳推进语义：54s 推进 early_version 不推进 path_version；57s 两者都不推进
    for p in pushes[:5]:
        streaming.on_push(p)
        columnar.on_push(p)
    path_ver_after_51 = streaming.path_version
    early_ver_after_51 = streaming.early_version
    assert path_ver_after_51 > 0

    streaming.on_push(pushes[5])
    columnar.on_push(pushes[5])
    assert streaming.path_version == path_ver_after_51
    assert streaming.early_version > early_ver_after_51
    early_ver_after_54 = streaming.early_version

    # 预提取 base+54 子表
    early_frozen = streaming.build_frozen_frame(cutoffs=("base", "54"))
    assert "last54" in early_frozen.columns and "last57" not in early_frozen.columns

    streaming.on_push(pushes[6])
    columnar.on_push(pushes[6])
    assert streaming.path_version == path_ver_after_51
    assert streaming.early_version == early_ver_after_54

    # 与离线 WholeQuoteAuctionCollector + AuctionCollector 逐列比对
    ah_frame = columnar.to_attack_husky_frame().rename(columns={"security_id": "ts_code"})
    offline = AuctionCollector(day)
    offline.ingest(ah_frame)
    ref_frozen, ref_path = offline.build_snapshots()
    str_frozen, str_path = streaming.build_snapshots()

    rf = ref_frozen.sort_values("ts_code").reset_index(drop=True)
    sf = str_frozen.sort_values("ts_code").reset_index(drop=True)
    assert list(rf.columns) == list(sf.columns)
    assert rf["ts_code"].tolist() == sf["ts_code"].tolist()
    for col in rf.columns:
        if col in ("ts_code", "date"):
            continue
        np.testing.assert_allclose(
            pd.to_numeric(rf[col], errors="coerce").to_numpy(),
            pd.to_numeric(sf[col], errors="coerce").to_numpy(),
            rtol=1e-12,
            atol=1e-12,
            equal_nan=True,
            err_msg=f"frozen mismatch on {col}",
        )

    rp = ref_path.sort_values("ts_code").reset_index(drop=True)
    sp = str_path.sort_values("ts_code").reset_index(drop=True)
    assert list(rp.columns) == list(sp.columns)
    assert rp["ts_code"].tolist() == sp["ts_code"].tolist()
    for col in rp.columns:
        if col in ("ts_code", "date"):
            continue
        np.testing.assert_allclose(
            pd.to_numeric(rp[col], errors="coerce").to_numpy(),
            pd.to_numeric(sp[col], errors="coerce").to_numpy(),
            rtol=1e-12,
            atol=1e-12,
            equal_nan=True,
            err_msg=f"path mismatch on {col}",
        )
    # 000001.SZ 同毫秒重推将 9.30 覆盖为 9.80，worst_gap 应回退到乱序插入的 9.40 (-0.06)
    row_sz = sp.set_index("ts_code").loc["000001.SZ"]
    assert row_sz["worst_gap"] == pytest.approx(-0.06)
    assert row_sz["first_gap"] == pytest.approx(-0.06)
    assert row_sz["price51"] == pytest.approx(9.80)


def test_write_auction_csv_columnar_roundtrip_and_validation(tmp_path):
    from src.utils.auction_whole_quote import WholeQuoteAuctionCollector

    day = "2026-12-22"
    col = WholeQuoteAuctionCollector(day, min_md_time=91500000, max_md_time=92605000)
    col.on_push(
        {
            "000001.SZ": {
                "time": _epoch_ms(day, 9, 25, 0),
                "lastPrice": 11.80,
                "open": 11.80,
                "lastClose": 11.75,
                "volume": 3200,
                "amount": 3776000.0,
                "transactionNum": 210,
                "bidPrice": [11.79, 11.78],
                "askPrice": [11.80, 11.81],
                "bidVol": [400, 500],
                "askVol": [300, 200],
            },
            "510300.SH": {
                "time": _epoch_ms(day, 9, 25, 0),
                "lastPrice": 4.0,
                "open": 4.0,
                "lastClose": 4.0,
                "bidPrice": [4.0, 0.0],
                "askPrice": [4.0, 0.0],
                "bidVol": [100, 0],
                "askVol": [100, 0],
            },
        }
    )
    frame = col.to_dataframe()
    assert list(frame["security_id"]) == ["000001.SZ"]
    out_path = tmp_path / "202612" / "20261222.csv"
    summary = write_auction_csv(frame, out_path, day)
    assert summary["rows"] == 1
    assert summary["symbols"] == 1
    assert summary["symbols_open"] == 1
    repo = AuctionTickRepository(root=tmp_path, storage="csv")
    loaded = repo.query(DataKind.TICK, DataRequest(symbols=(), start="20261222", end="20261222", frequency="tick", adjust="none"))
    assert list(loaded.data.columns) == AUCTION_FIELDS
    assert len(loaded.data) == 1


def test_streaming_collector_out_of_order_correction_invalidation_and_zero_denom_parity():
    from src.utils.attack_husky_live import AuctionCollector
    from src.utils.auction_whole_quote import StreamingAuctionCollector, WholeQuoteAuctionCollector

    day = "2026-12-22"
    sym = "600000.SH"

    def _tick(hh, mm, ss, px, bs1, bs2=0.0, as2=0.0, *, ask_px=None, sec_status=None):
        t = {
            "time": _epoch_ms(day, hh, mm, ss),
            "lastPrice": px,
            "open": 0.0,
            "lastClose": 10.0,
            "bidPrice": [px, 0.0],
            "askPrice": [px if ask_px is None else ask_px, 0.0],
            "bidVol": [bs1, bs2],
            "askVol": [bs1, as2],
        }
        if sec_status is not None:
            t["securityStatus"] = sec_status
        return t

    pushes = [
        {sym: _tick(9, 24, 45, 9.20, 100.0, bs2=10.0, as2=0.0)},
        {sym: _tick(9, 24, 51, 9.90, 100.0, bs2=20.0, as2=0.0)},
        # 1) 乱序更正更早的 45s：先含异常负买二（bs2=-100，零分母），再同毫秒更正为 9.80（离线应仅 2 条且 worst_gap=-0.02）
        {sym: _tick(9, 24, 45, 9.80, 100.0, bs2=-100.0, as2=0.0)},
        {sym: _tick(9, 24, 45, 9.80, 100.0, bs2=10.0, as2=0.0)},
        # 2) 先推合法 50s，再以同毫秒不合法盘口覆盖作废（离线 drop_duplicates 后该毫秒被过滤）
        {sym: _tick(9, 24, 50, 9.10, 100.0, bs2=5.0, as2=0.0)},
        {sym: _tick(9, 24, 50, 9.10, 100.0, ask_px=9.15)},
        # 3) 57s 携带 securityStatus
        {sym: _tick(9, 24, 57, 9.95, 200.0, bs2=30.0, as2=5.0, sec_status=12)},
    ]

    streaming = StreamingAuctionCollector(day, {sym}, min_md_time=92000000, max_md_time=92457000)
    columnar = WholeQuoteAuctionCollector(day, symbols={sym}, min_md_time=92000000, max_md_time=92457000)
    for p in pushes:
        streaming.on_push(p)
        columnar.on_push(p)

    offline = AuctionCollector(day)
    offline.ingest(columnar.to_attack_husky_frame().rename(columns={"security_id": "ts_code"}))
    ref_frozen, ref_path = offline.build_snapshots()
    bundle = streaming.extract_freeze_bundle()
    str_frozen, str_path = bundle["frozen"], bundle["path_df"]

    assert bundle["security_statuses"] == {sym: 12}

    # Big QMT 真实全推只提供 openInt（如 12=集合竞价，stockStatus=3 为废弃字段），必须优先读取 openInt
    streaming_qmt = StreamingAuctionCollector(day, {sym}, min_md_time=92000000, max_md_time=92457000)
    qmt_tick = _tick(9, 24, 57, 9.95, 200.0, bs2=30.0, as2=5.0)
    qmt_tick["openInt"] = 12
    qmt_tick["stockStatus"] = 3
    streaming_qmt.on_push({sym: qmt_tick})
    assert streaming_qmt.extract_freeze_bundle()["security_statuses"] == {sym: 12}
    assert int(str_path.loc[0, "ticks"]) == int(ref_path.loc[0, "ticks"]) == 2
    for col in ref_path.columns:
        if col in ("ts_code", "date"):
            continue
        np.testing.assert_allclose(
            pd.to_numeric(ref_path[col], errors="coerce").to_numpy(),
            pd.to_numeric(str_path[col], errors="coerce").to_numpy(),
            rtol=1e-12,
            atol=1e-12,
            equal_nan=True,
            err_msg=f"path mismatch on {col}",
        )
    assert str_path.loc[0, "worst_gap"] == pytest.approx(-0.02)
    assert np.isfinite(str_path.loc[0, "pressure_mean"])


def test_normalize_calendar_day_handles_compact_and_utc_iso_formats():
    from src.datahub.providers.xtquant import _normalize_calendar_day

    assert _normalize_calendar_day("20261222") == "2026-12-22"
    assert _normalize_calendar_day("20269999") == ""
    assert _normalize_calendar_day("20261222000000") == "2026-12-22"
    assert _normalize_calendar_day("2026-12-21T16:00:00Z") == "2026-12-22"


def test_record_open_auction_refuses_incomplete_pre_0924_archive(tmp_path, monkeypatch):
    day = "2026-12-21"
    pushes = [
        {
            "000001.SZ": {
                "time": _epoch_ms(day, 9, 18, 0),
                "lastPrice": 11.75,
                "open": 0.0,
                "lastClose": 11.78,
                "bidPrice": [11.75, 0.0],
                "askPrice": [11.75, 0.0],
                "bidVol": [100, 0],
                "askVol": [100, 0],
            }
        }
    ]
    api = _FakeWholeQuoteXtData(pushes, supplement={})
    api.get_full_tick = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bridge disconnected"))
    service = _make_service(api)
    ticks = iter(
        [
            datetime(2026, 12, 21, 9, 25, 25, tzinfo=SHANGHAI),
            datetime(2026, 12, 21, 9, 25, 25, tzinfo=SHANGHAI),
            datetime(2026, 12, 21, 9, 26, 1, tzinfo=SHANGHAI),
        ]
    )
    monkeypatch.setattr(recorder, "now", lambda: next(ticks))
    monkeypatch.setattr(recorder.time, "sleep", lambda *_: None)

    with pytest.raises(ValueError, match="采集不完整"):
        recorder.record_open_auction(
            service,
            day,
            output_dir=tmp_path,
            supplement_time=clock(9, 25, 20),
            end_time=clock(9, 26, 0),
        )
    assert not (tmp_path / "202612" / "20261221.csv").exists()
