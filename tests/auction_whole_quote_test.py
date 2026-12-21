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


def test_attack_husky_paper_auction_uses_whole_quote_stream(tmp_path, monkeypatch):
    day = "2026-12-21"
    previous = "2026-12-18"
    directory = tmp_path / day
    directory.mkdir()
    premarket = pd.DataFrame(
        {
            "date": [pd.Timestamp(day)],
            "ts_code": ["603051.SH"],
            "signal_day": [previous],
            "bundle_id": ["bundle-1"],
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
    assert api.subscribed == [(101, ["SH", "SZ", "BJ"])]
    assert api.unsubscribed == [101]
    assert len(captured_raw) == 1
    assert set(captured_raw[0]["security_id"]) == {"603051.SH"}
    assert sorted(captured_raw[0]["md_time"].tolist()) == [92454000, 92457000]
    assert (directory / "ticks.parquet").is_file()
    assert (directory / "instructions.csv").is_file()
    assert (directory / "decision.parquet").is_file()
