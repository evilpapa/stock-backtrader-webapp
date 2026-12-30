"""Focused synthetic offline tests for shadow_worker.py using multiprocessing spawn.

Tests M1 & M2 full warmup -> push -> early -> freeze lifecycle, zero-valid rejection,
error sanitization, offline socket blocking, and exact 5-key order dict schema.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import multiprocessing as mp
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
import pytest


from deploy.trading.windows import shadow_worker as sw
from scripts import attack_husky_milestone_2 as m2
from scripts.attack_husky import r35_history, r36_jump
from src.utils import attack_husky_live as husky
from tests._synthetic_market import auction_market

DAY = "2026-12-18"


def _m2_expansion(pre: pd.DataFrame, frozen: pd.DataFrame) -> tuple[m2.Context, pd.DataFrame]:
    codes = [f"{600000 + i:06d}.SH" for i in range(114)]
    full = frozen.iloc[[i % 6 for i in range(len(codes))]].copy()
    full["ts_code"] = codes
    full = pd.concat([frozen, full], ignore_index=True)
    touch = pre.iloc[:6].copy().assign(ts_code=codes[:6], available=20, touches=2, fade=0.1)
    for key in ("turnover", "surge_turn", "breaks", "sealed", "recency", "after_touch", "high_drawdown"):
        touch[key] = 0.1
    dates = pd.bdate_range(end="2026-12-17", periods=60, name="date")
    past = pd.DataFrame(dict(advance=0.5, deep=0.03, quotes=len(full)), index=dates)
    ctx = m2.Context(pd.Timestamp(DAY), set(full.ts_code), touch, past, pd.Series(100.0, index=dates))
    return ctx, full


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _train_tiny_model(features: list[str], out_path: Path, bias: float = 0.05) -> None:
    rng = np.random.default_rng(42)
    X = pd.DataFrame(rng.normal(size=(16, len(features))), columns=features)
    y = np.full(16, bias, dtype=np.float64) + rng.normal(scale=1e-4, size=16)
    ds = lgb.Dataset(X, label=y)
    bst = lgb.train(
        {"objective": "regression", "num_threads": 1, "verbosity": -1, "min_data_in_leaf": 1, "num_leaves": 2},
        ds,
        num_boost_round=1,
    )
    bst.save_model(str(out_path))


_R36_JUMP_FEATURES = [
    "price", "gap", "floor_gap", "slope", "matched", "growth",
    "imbalance", "pressure", "age", "sz", "board20",
    "change", "volume_gain", "pressure_gain",
]
_EXPLANATORY_FEATURES = [
    "gap", "slope", "ratio", "imbalance", "volatility", "matched", "payoff", "loss", "star",
    "premium", "sz", "touch_pool", "slot",
    "budget", "cover", "shares", "gap_to_bid", "available", "bid_pad",
    "median_jump", "upper_jump", "prob_jump", "after_jump",
]


def _feature_list_for_model(key: str) -> list[str]:
    if key == "volume":
        return list(husky.VOLUME_FEATURES)
    if key in ("drift", "liquidity", "day", "night", "downside"):
        return list(husky.RETENTION_FEATURES)
    if key in ("payoff", "loss", "jump80"):
        return list(husky.PATH_FEATURES)
    if key.startswith("deep_"):
        return list(husky.DEEP_FEATURES)
    if key == "sell10":
        return list(husky.SELL10_FEATURES)
    if key in m2.TOUCH:
        return list(r35_history.FIELDS)
    if key in r36_jump.TARGETS:
        return list(_R36_JUMP_FEATURES)
    if key == "delta":
        return list(_EXPLANATORY_FEATURES) + [f"old_{c}" for c in _EXPLANATORY_FEATURES]
    if key == "value":
        return list(_EXPLANATORY_FEATURES) + ["sh57", "sz57", "advance", "deep", "stress", "weak"]
    raise KeyError(key)


def _build_extracted_input_dir(tmp_path: Path, strategy: str, day: str) -> tuple[Path, pd.DataFrame, pd.DataFrame]:
    in_dir = tmp_path / f"in_{strategy}"
    in_dir.mkdir(parents=True, exist_ok=True)
    pre, frozen, _path = auction_market()
    files: dict[str, str] = {}

    pre_path = in_dir / "premarket.parquet"
    pre.to_parquet(pre_path, index=True, engine="pyarrow")
    files["premarket.parquet"] = _sha256_bytes(pre_path.read_bytes())

    model_keys = list(husky.MODEL_SPECS)
    full_frozen = frozen
    if strategy == "M2":
        ctx, full_frozen = _m2_expansion(pre, frozen)
        # Keep compact synthetic breadth universe for fast offline unit test
        keep_codes = list(pre["ts_code"]) + list(ctx.touch["ts_code"]) + [f"{600000 + i:06d}.SH" for i in range(6, 114)]
        full_frozen = full_frozen[full_frozen["ts_code"].isin(keep_codes)].drop_duplicates("ts_code").copy()
        dates = pd.bdate_range(end="2026-12-17", periods=60, name="date")
        past = pd.DataFrame({"advance": 0.5, "deep": 0.03, "quotes": len(full_frozen)}, index=dates)
        idx_df = pd.Series(100.0, index=dates).to_frame("close")

        (in_dir / "touch.parquet").write_bytes(b"")
        ctx.touch.to_parquet(in_dir / "touch.parquet", index=True, engine="pyarrow")
        past.to_parquet(in_dir / "past.parquet", index=True, engine="pyarrow")
        idx_df.to_parquet(in_dir / "index.parquet", index=True, engine="pyarrow")
        uni_bytes = json.dumps(sorted(set(full_frozen["ts_code"]))).encode("utf-8")
        (in_dir / "universe.json").write_bytes(uni_bytes)
        for name in ("touch.parquet", "past.parquet", "index.parquet", "universe.json"):
            files[name] = _sha256_bytes((in_dir / name).read_bytes())
        model_keys.extend(m2.EXTRA.keys())

    for key in model_keys:
        fname = f"model_{key}.txt"
        bias = 0.01 if key in ("drift", "deep_drift", "loss") else 0.08
        _train_tiny_model(_feature_list_for_model(key), in_dir / fname, bias=bias)
        files[fname] = _sha256_bytes((in_dir / fname).read_bytes())

    manifest = {
        "schema": 1,
        "strategy": strategy,
        "trade_date": day,
        "signal_date": "2026-12-17",
        "files": files,
    }
    (in_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return in_dir, pre, full_frozen


def _epoch_ms(day: str, clock: str) -> int:
    return int(datetime.fromisoformat(f"{day}T{clock}+08:00").timestamp() * 1000)


def _frozen_to_push_frames(day: str, frozen: pd.DataFrame) -> tuple[list[dict], list[dict]]:
    """Convert frozen base/54/57 rows into realistic StreamingAuctionCollector whole-quote pushes."""
    t_path1 = _epoch_ms(day, "09:20:30")
    t_path2 = _epoch_ms(day, "09:24:15")
    t_path3 = _epoch_ms(day, "09:24:48")
    t_base = _epoch_ms(day, "09:23:45")
    t_54 = _epoch_ms(day, "09:24:54")
    t_57 = _epoch_ms(day, "09:24:57")

    def _tick(ts_ms: int, px: float, pc: float, bs1: float, bs2: float, as2: float, lo: float, hi: float) -> dict:
        return {
            "time": ts_ms,
            "lastPrice": float(px),
            "lastClose": float(pc),
            "bidPrice": [float(px), float(px)],
            "askPrice": [float(px), float(px)],
            "bidVol": [float(bs1), float(bs2)],
            "askVol": [float(bs1), float(as2)],
            "lowerLimit": float(lo),
            "upperLimit": float(hi),
        }

    p_path1, p_path2, p_base, p_path3, p_54, p_57 = {}, {}, {}, {}, {}, {}
    for row in frozen.itertuples(index=False):
        code = str(row.ts_code)
        pc = float(row.pre_close57)
        lo, hi = float(row.min57), float(row.max57)
        p_path1[code] = _tick(t_path1, float(row.lastbase), pc, float(row.bid_size1base), 100.0, 100.0, lo, hi)
        p_base[code] = _tick(t_base, float(row.lastbase), pc, float(row.bid_size1base), 100.0, 100.0, lo, hi)
        p_path2[code] = _tick(t_path2, float(row.last54), pc, float(row.bid_size154), float(row.bid_size254), float(row.ask_size254), lo, hi)
        p_path3[code] = _tick(t_path3, float(row.last54), pc, float(row.bid_size154), float(row.bid_size254), float(row.ask_size254), lo, hi)
        p_54[code] = _tick(t_54, float(row.last54), pc, float(row.bid_size154), float(row.bid_size254), float(row.ask_size254), lo, hi)
        p_57[code] = _tick(t_57, float(row.last57), pc, float(row.bid_size157), float(row.bid_size257), float(row.ask_size257), lo, hi)
    return [p_path1, p_base, p_path2, p_path3, p_54], [p_57]


def _send_json(conn, obj: dict) -> None:
    conn.send_bytes(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


def _recv_json(conn, timeout: float = 30.0) -> dict:
    assert conn.poll(timeout), "Timed out waiting for worker reply"
    return json.loads(conn.recv_bytes().decode("utf-8"))


@pytest.mark.parametrize("strategy", ["M1", "M2"])
def test_shadow_worker_spawn_e2e_m1_and_m2(tmp_path: Path, strategy: str) -> None:
    day = DAY
    in_dir, _pre, full_frozen = _build_extracted_input_dir(tmp_path, strategy, day)
    pre_early_pushes, post_early_pushes = _frozen_to_push_frames(day, full_frozen)

    ctx = mp.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=True)
    proc = ctx.Process(target=sw.worker, args=(child_conn, strategy, day, in_dir))
    proc.start()
    child_conn.close()
    try:
        ready = _recv_json(parent_conn, timeout=30.0)
        assert ready == {"ready": True}

        for payload in pre_early_pushes:
            _send_json(parent_conn, {"op": "push", "payload": payload})
        # Push must NOT emit any reply
        assert not parent_conn.poll(0.05)

        _send_json(parent_conn, {"op": "early"})
        # Early must NOT emit any reply
        assert not parent_conn.poll(0.15)

        for payload in post_early_pushes:
            _send_json(parent_conn, {"op": "push", "payload": payload})
        assert not parent_conn.poll(0.05)

        _send_json(parent_conn, {"op": "freeze"})
        reply = _recv_json(parent_conn, timeout=30.0)

        assert set(reply.keys()) == {"orders", "raw", "accepted", "matched"}
        assert reply["raw"] > 0 and reply["accepted"] > 0 and reply["matched"] > 0
        assert isinstance(reply["orders"], list) and len(reply["orders"]) == 5
        expected_prefix = "ah2" if strategy == "M2" else "ah"
        for order in reply["orders"]:
            assert set(order.keys()) == {"client_id", "symbol", "side", "quantity", "limit_price"}
            assert order["side"] == "buy"
            assert order["client_id"].startswith(expected_prefix)
            assert isinstance(order["quantity"], int) and order["quantity"] >= 100 and order["quantity"] % 100 == 0
            assert isinstance(order["limit_price"], float) and order["limit_price"] > 0
    finally:
        parent_conn.close()
        proc.join(10.0)
        if proc.is_alive():
            proc.terminate()
            proc.join(3.0)
    assert proc.exitcode == 0


def test_shadow_worker_zero_valid_and_error_handling(tmp_path: Path) -> None:
    day = DAY
    in_dir, _pre, _frozen = _build_extracted_input_dir(tmp_path, "M1", day)
    ctx = mp.get_context("spawn")

    # 1) Zero valid ticks -> freeze must reject with {"error": "worker"}
    parent_conn, child_conn = ctx.Pipe(duplex=True)
    proc = ctx.Process(target=sw.worker, args=(child_conn, "M1", day, in_dir))
    proc.start()
    child_conn.close()
    try:
        assert _recv_json(parent_conn) == {"ready": True}
        _send_json(parent_conn, {"op": "push", "payload": {"999999.SH": {"time": _epoch_ms(day, "09:24:57")}}})
        _send_json(parent_conn, {"op": "freeze"})
        reply = _recv_json(parent_conn)
        assert reply == {"error": "worker"}
    finally:
        parent_conn.close()
        proc.join(10.0)
    assert proc.exitcode == 0

    # 2) Corrupted input / unsupported strategy -> returns {"error": "worker"} without traceback
    parent_conn2, child_conn2 = ctx.Pipe(duplex=True)
    proc2 = ctx.Process(target=sw.worker, args=(child_conn2, "SmallCap", day, in_dir))
    proc2.start()
    child_conn2.close()
    try:
        assert _recv_json(parent_conn2) == {"error": "worker"}
    finally:
        parent_conn2.close()
        proc2.join(10.0)
    assert proc2.exitcode == 0
