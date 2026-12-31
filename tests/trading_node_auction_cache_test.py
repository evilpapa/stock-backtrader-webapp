"""Offline synthetic multiprocessing spawn tests for Acer full-market auction cache worker."""

from __future__ import annotations

from datetime import datetime
import json
import multiprocessing
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from deploy.trading.windows import auction_cache
from deploy.trading.windows import rolling


def _make_symbols(count: int) -> list[str]:
    out: list[str] = []
    for i in range(count):
        if i < 1500:
            out.append(f"{1 + i:06d}.SZ")
        elif i < 2300:
            out.append(f"{300001 + (i - 1500):06d}.SZ")
        else:
            out.append(f"{600001 + (i - 2300):06d}.SH")
    return out


def _seed_prev_daily(root: Path, prev_day: str, symbols: list[str]) -> None:
    n = len(symbols)
    close = np.full(n, 10.0, dtype=np.float64)
    daily = pd.DataFrame({
        "ts_code": symbols,
        "trade_date": prev_day,
        "open": close,
        "high": close * 1.01,
        "low": close * 0.99,
        "close": close,
        "pre_close": close,
        "vol": np.full(n, 1000.0),
        "amount": np.full(n, 10000.0),
    })
    basic = pd.DataFrame({
        "ts_code": symbols,
        "trade_date": prev_day,
        "turnover_rate": np.full(n, 2.0),
        "circ_mv": np.full(n, 1e6),
        "free_share": np.full(n, 1e5),
        "turnover_rate_f": np.full(n, 2.2),
        "pe_ttm": np.full(n, 20.0),
    })
    mf = pd.DataFrame({
        "ts_code": symbols,
        "trade_date": prev_day,
        "buy_lg_amount": np.full(n, 100.0),
        "buy_elg_amount": np.full(n, 50.0),
        "sell_lg_amount": np.full(n, 80.0),
        "sell_elg_amount": np.full(n, 40.0),
        "net_mf_amount": np.full(n, 30.0),
    })
    st = pd.DataFrame({"ts_code": pd.Series(dtype="object"), "trade_date": pd.Series(dtype="object")})
    rolling.write_daily_day(
        root,
        prev_day,
        daily=daily,
        daily_basic=basic,
        moneyflow=mf,
        stock_st=st,
        index_close=5800.0,
        source="synthetic",
    )


def _epoch_ms(day: str, hhmmss: str) -> int:
    return int(datetime.fromisoformat(f"{day}T{hhmmss}+08:00").timestamp() * 1000)


def _make_push_payload(day: str, hhmmss: str, symbols: list[str], price: float = 10.10, vol: float = 200.0) -> dict[str, Any]:
    ts_ms = _epoch_ms(day, hhmmss)
    return {
        code: {
            "time": ts_ms,
            "lastPrice": price,
            "lastClose": 10.00,
            "bidPrice": [price, round(price - 0.01, 2)],
            "askPrice": [price, round(price + 0.01, 2)],
            "bidVol": [vol, 20.0],
            "askVol": [vol, 15.0],
            "stockStatus": 2,
        }
        for code in symbols
    }


def _send_json(conn: Any, obj: dict[str, Any]) -> None:
    conn.send_bytes(json.dumps(obj, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _recv_json(conn: Any, timeout: float = 15.0) -> dict[str, Any]:
    assert conn.poll(timeout), "Timed out waiting for cache_worker response"
    return json.loads(conn.recv_bytes(131072).decode("utf-8"))


def _run_session(
    root: Path,
    day: str,
    pushes: list[dict[str, Any]],
    freeze_msg: dict[str, Any],
    *,
    send_early: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=auction_cache.cache_worker, args=(child, day, root), daemon=True)
    proc.start()
    child.close()
    try:
        ready = _recv_json(parent)
        if ready != {"ready": True}:
            return ready, None
        for payload in pushes:
            _send_json(parent, {"op": "push", "payload": payload})
        if send_early:
            _send_json(parent, {"op": "early"})
        _send_json(parent, freeze_msg)
        reply = _recv_json(parent)
        return ready, reply
    finally:
        parent.close()
        proc.join(10)
        if proc.is_alive():
            proc.terminate()
            proc.join(3)
        assert proc.exitcode == 0


def test_cache_worker_complete_flow_and_no_overwrite(tmp_path: Path) -> None:
    """Spawn worker persists complete full-market partition at 90% (>=3000) and refuses overwriting it."""
    root = tmp_path / "acer-node"
    day = "2027-01-05"
    symbols = _make_symbols(3500)  # 90% = 3150 (>= 3000)
    _seed_prev_daily(root, "2027-01-04", symbols + ["920001.BJ"])

    covered = symbols[:3150] + ["920001.BJ"]  # Neither numerator nor denominator includes BJ.
    pushes = [
        _make_push_payload(day, "09:24:54", covered, price=10.10, vol=200.0),
        _make_push_payload(day, "09:24:57", covered, price=10.12, vol=240.0),
    ]
    ready, reply = _run_session(root, day, pushes, {"op": "freeze", "verified": True}, send_early=True)
    assert ready == {"ready": True}
    assert reply == {"complete": True, "count": 3150}

    df, meta = rolling._read_verified_partition(root, rolling.AUCTION_KIND, day)
    assert meta["complete"] is True
    assert meta["symbols"] == 3150
    assert len(df) == 3150

    pq_path = root / "rolling" / "auction" / "20270105.parquet"
    meta_path = root / "rolling" / "auction" / "20270105.meta.json"
    orig_pq = pq_path.read_bytes()
    orig_meta = meta_path.read_bytes()

    # Second run for the same day must refuse to overwrite the existing complete partition
    ready2, reply2 = _run_session(
        root,
        day,
        [_make_push_payload(day, "09:24:54", symbols, price=10.20, vol=300.0)],
        {"op": "freeze", "verified": True},
    )
    assert ready2 == {"ready": True}
    assert reply2 == {"error": "cache"}
    assert pq_path.read_bytes() == orig_pq
    assert meta_path.read_bytes() == orig_meta


def test_cache_worker_unverified_and_coverage_thresholds(tmp_path: Path) -> None:
    """Unverified feed or coverage below max(90%, 3000) saves diagnostic-only (complete=False) and blocks rolling."""
    day = "2027-01-05"

    # 1. 3500 daily symbols -> threshold is 3150 (90%)
    root_a = tmp_path / "node_a"
    syms_3500 = _make_symbols(3500)
    _seed_prev_daily(root_a, "2027-01-04", syms_3500)

    # 1a. verified=False with 3200 symbols -> diagnostic only (complete=False), rejected by rolling
    _, r1 = _run_session(
        root_a,
        day,
        [_make_push_payload(day, "09:24:50", syms_3500[:3200])],
        {"op": "freeze", "verified": False},
    )
    assert r1 == {"complete": False, "count": 3200}
    meta1 = json.loads((root_a / "rolling" / "auction" / "20270105.meta.json").read_text(encoding="utf-8"))
    assert meta1["complete"] is False
    with pytest.raises(ValueError, match="Incomplete auction"):
        rolling._read_verified_partition(root_a, rolling.AUCTION_KIND, day)

    # 1b. verified=True with 3149/3500 (< 90%) -> still diagnostic only (replaces previous diagnostic)
    _, r2 = _run_session(
        root_a,
        day,
        [_make_push_payload(day, "09:24:50", syms_3500[:3149])],
        {"op": "freeze", "verified": True},
    )
    assert r2 == {"complete": False, "count": 3149}
    with pytest.raises(ValueError, match="Incomplete auction"):
        rolling._read_verified_partition(root_a, rolling.AUCTION_KIND, day)

    # 2. 3100 daily symbols -> 90% is 2790, so absolute floor 3000 applies
    root_b = tmp_path / "node_b"
    syms_3100 = _make_symbols(3100)
    _seed_prev_daily(root_b, "2027-01-04", syms_3100)

    # 2a. 2999/3100 (> 90% but < 3000) -> diagnostic only
    _, r3 = _run_session(
        root_b,
        day,
        [_make_push_payload(day, "09:24:50", syms_3100[:2999])],
        {"op": "freeze", "verified": True},
    )
    assert r3 == {"complete": False, "count": 2999}
    with pytest.raises(ValueError, match="Incomplete auction"):
        rolling._read_verified_partition(root_b, rolling.AUCTION_KIND, day)

    # 2b. Retry with 3000/3100 and verified=True promotes incomplete diagnostic to complete=True
    _, r4 = _run_session(
        root_b,
        day,
        [_make_push_payload(day, "09:24:50", syms_3100[:3000])],
        {"op": "freeze", "verified": True},
    )
    assert r4 == {"complete": True, "count": 3000}
    _, meta_ok = rolling._read_verified_partition(root_b, rolling.AUCTION_KIND, day)
    assert meta_ok["complete"] is True and meta_ok["symbols"] == 3000


def test_cache_worker_zero_ticks_errors_and_eof(tmp_path: Path) -> None:
    """Zero valid ticks, missing previous daily, bad IPC, and early EOF behave safely."""
    day = "2027-01-05"

    # 1. Missing previous daily -> init fails with {"error": "cache"}
    empty_root = tmp_path / "empty_node"
    ready_err, _ = _run_session(empty_root, day, [], {"op": "freeze", "verified": True})
    assert ready_err == {"error": "cache"}

    # 2. Zero valid ticks pushed -> {"complete": False, "count": 0}, no partition written
    root = tmp_path / "ok_node"
    symbols = _make_symbols(3100)
    _seed_prev_daily(root, "2027-01-04", symbols)
    ready, r_zero = _run_session(root, day, [], {"op": "freeze", "verified": True})
    assert ready == {"ready": True}
    assert r_zero == {"complete": False, "count": 0}
    assert not (root / "rolling" / "auction" / "20270105.parquet").exists()

    # 3. Non-bool verified flag -> {"error": "cache"}
    _, r_bad = _run_session(root, day, [], {"op": "freeze", "verified": 1})
    assert r_bad == {"error": "cache"}

    # 4. Parent closes pipe before freeze (EOF) -> clean exit 0, no partition
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=auction_cache.cache_worker, args=(child, day, root), daemon=True)
    proc.start()
    child.close()
    assert _recv_json(parent) == {"ready": True}
    parent.close()
    proc.join(10)
    assert proc.exitcode == 0
    assert not (root / "rolling" / "auction" / "20270105.parquet").exists()
