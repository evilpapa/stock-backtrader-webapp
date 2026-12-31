"""Offline isolated shadow auction strategy worker for Windows autonomous nodes.

Final repository location: ``deploy/trading/windows/shadow_worker.py``.
Runs inside a disposable ``multiprocessing`` ``spawn`` child process with network sockets
blocked via an audit hook. Loads only verified files from a pre-extracted ``build_inputs.py``
directory, ingests pushed whole-quote frames through ``StreamingAuctionCollector``,
precomputes 54s early features on demand, and emits a strict-JSON virtual 1,000,000-CNY
buy plan on 57s freeze with zero broker/account access.
"""

from __future__ import annotations

import gc
import hashlib
import json
import math
import os
from pathlib import Path
import sys
from typing import Any

import pandas as pd

from src.datahub.ticker import TickerMapper
from src.execution_targets import iso_day
from src.utils import attack_husky_live as husky
from src.utils.auction_whole_quote import StreamingAuctionCollector
from src.utils.commission import ChinaStockCommission

ROOT = Path(__file__).resolve().parents[3]
STRATEGIES = ("M1", "M2")
VIRTUAL_CAPITAL = 1_000_000.0
MAX_RECV_BYTES = 32 * 1024 * 1024
MAX_REPLY_BYTES = 65536
ENTRY_MODEL_KEYS: tuple[str, ...] = tuple(k for k in husky.MODEL_SPECS if k != "sell10")


class _SingleThreadBooster:
    """Thin LightGBM Booster wrapper enforcing single-threaded inference on 8 GB Windows nodes."""

    __slots__ = ("_booster",)

    def __init__(self, booster: Any) -> None:
        self._booster = booster

    def feature_name(self) -> list[str]:
        return list(self._booster.feature_name())

    def num_feature(self) -> int:
        return int(self._booster.num_feature())

    def num_trees(self) -> int:
        return int(self._booster.num_trees())

    def predict(self, data: Any, **kwargs: Any) -> Any:
        kwargs["num_threads"] = 1
        return self._booster.predict(data, **kwargs)


def _encode_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_input_dir(directory: Path, strategy: str, day: str) -> dict[str, Any]:
    if not directory.is_dir():
        raise FileNotFoundError(f"Input directory missing: {directory}")
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError("manifest.json missing in input directory")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Invalid manifest.json")
    if manifest.get("schema") != 1:
        raise ValueError("Unsupported manifest schema")
    if manifest.get("strategy") != strategy:
        raise ValueError("Manifest strategy mismatch")
    if manifest.get("trade_date") != day:
        raise ValueError("Manifest trade_date mismatch")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("Manifest files table missing")

    for name, expected_sha in files.items():
        if not isinstance(name, str) or "/" in name or "\\" in name or Path(name).name != name:
            raise ValueError("Non-flat filename in manifest")
        target = directory / name
        if not target.is_file():
            raise FileNotFoundError(f"Missing manifest file: {name}")
        if _sha256_file(target) != expected_sha:
            raise ValueError(f"Checksum mismatch for {name}")
    return manifest


def _load_booster(model_path: Path) -> _SingleThreadBooster:
    import lightgbm as lgb

    return _SingleThreadBooster(lgb.Booster(model_file=str(model_path)))


class ShadowAuction:
    """Live-interface shadow auction engine reusing Attack Husky M1/M2 scoring & planning."""

    def __init__(self, strategy: str, day: str, directory: Path) -> None:
        if strategy not in STRATEGIES:
            raise ValueError(f"Unsupported shadow strategy: {strategy!r}")
        self.strategy = strategy
        self.day = iso_day(day)
        self.directory = Path(directory)

        manifest = _verify_input_dir(self.directory, self.strategy, self.day)
        files = set(manifest["files"])
        if "premarket.parquet" not in files:
            raise FileNotFoundError("premarket.parquet missing")
        self.premarket = pd.read_parquet(self.directory / "premarket.parquet")
        if self.premarket.empty or "ts_code" not in self.premarket.columns:
            raise ValueError("Invalid premarket.parquet")
        if strategy == "M1":
            self.premarket = husky.m1_universe(self.premarket)

        model_keys: list[str] = list(ENTRY_MODEL_KEYS)
        self.ctx: Any = None
        if self.strategy == "M2":
            from scripts import attack_husky_milestone_2 as m2

            model_keys.extend(m2.EXTRA.keys())
            for req in ("touch.parquet", "past.parquet", "index.parquet", "universe.json"):
                if req not in files:
                    raise FileNotFoundError(f"Missing M2 input file: {req}")
            touch = pd.read_parquet(self.directory / "touch.parquet")
            past = pd.read_parquet(self.directory / "past.parquet")
            idx_df = pd.read_parquet(self.directory / "index.parquet")
            if "close" not in idx_df.columns:
                raise ValueError("index.parquet missing close column")
            index_series = idx_df["close"]
            universe_raw = json.loads((self.directory / "universe.json").read_text(encoding="utf-8"))
            if not isinstance(universe_raw, list) or not universe_raw:
                raise ValueError("universe.json must be a non-empty list")
            universe = {TickerMapper.normalize(str(s)) for s in universe_raw}
            self.ctx = m2.Context(pd.Timestamp(self.day), universe, touch, past, index_series)

        self.models: dict[str, Any] = {}
        for key in model_keys:
            fname = f"model_{key}.txt"
            if fname not in files:
                raise FileNotFoundError(f"Missing model file: {fname}")
            self.models[key] = _load_booster(self.directory / fname)

        self.commission = ChinaStockCommission()

        symbols = {TickerMapper.normalize(str(c)) for c in self.premarket["ts_code"].dropna()}
        if self.strategy == "M2" and self.ctx is not None:
            symbols |= set(self.ctx.daily_symbols)
            if "ts_code" in self.ctx.touch.columns:
                symbols |= {TickerMapper.normalize(str(c)) for c in self.ctx.touch["ts_code"].dropna()}
        if not symbols:
            raise ValueError("Empty collector symbol universe")

        self.collector = StreamingAuctionCollector(self.day, symbols)
        self._early_version: int | None = None
        self._early_panel: pd.DataFrame | None = None
        self._path_version: int | None = None
        self._path_df: pd.DataFrame | None = None

    def on_push(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            raise ValueError("Push payload must be a JSON object")
        self.collector.on_push(payload)

    def early(self) -> None:
        early_ver, early_frozen = self.collector.snapshot_early_with_version()
        path_ver, path_df = self.collector.snapshot_path_with_version()
        self._path_version = path_ver
        self._path_df = path_df
        if not early_frozen.empty:
            self._early_panel = husky.prepare_early_cutoff_panel(self.premarket, early_frozen, self.models)
            self._early_version = early_ver
        else:
            self._early_panel = None
            self._early_version = None

    def freeze(self) -> dict[str, Any]:
        bundle = self.collector.extract_freeze_bundle(
            expected_path_version=self._path_version,
            expected_early_version=self._early_version,
        )
        stats = bundle["stats"]
        raw_count = int(stats["raw_events"])
        accepted_count = int(stats["accepted_rows"])
        matched_count = int(stats["matched_symbols"])
        frozen = bundle["frozen"]
        if accepted_count <= 0 or matched_count <= 0 or frozen.empty:
            raise ValueError("Zero valid auction quotes at freeze")

        path_df = self._path_df if bundle["path_reused"] and self._path_df is not None else bundle["path_df"]
        if path_df is None:
            path_df = self.collector.build_path_frame()
        early_panel = self._early_panel if bundle["early_reused"] else None

        if self.strategy == "M2":
            from scripts import attack_husky_milestone_2 as m2

            picks, _ = m2.score(
                self.ctx,
                self.premarket,
                frozen,
                path_df,
                self.models,
                VIRTUAL_CAPITAL / 2.0,
                precomputed_early=early_panel,
            )
            prefix = "ah2"
        else:
            picks, _ = husky.score_milestone_1_candidates(
                self.premarket,
                frozen,
                path_df,
                self.models,
                precomputed_early=early_panel,
            )
            prefix = "ah"

        plans = husky.plan_auction_buy_orders(
            picks,
            trade_date=self.day,
            prev_nav=VIRTUAL_CAPITAL,
            available_cash=VIRTUAL_CAPITAL,
            fee_fn=lambda amount: self.commission.getcommission(1, amount),
            prefix=prefix,
        )
        orders: list[dict[str, Any]] = []
        for p in plans:
            qty = int(p.quantity)
            limit_price = float(p.limit_price)
            if qty <= 0 or not math.isfinite(limit_price) or limit_price <= 0:
                raise ValueError("Invalid planned order quantity or limit_price")
            orders.append(
                {
                    "client_id": str(p.client_id),
                    "symbol": str(p.symbol),
                    "side": "buy",
                    "quantity": qty,
                    "limit_price": limit_price,
                }
            )
        return {
            "orders": orders,
            "raw": raw_count,
            "accepted": accepted_count,
            "matched": matched_count,
        }


def _configure_offline() -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    for key in list(os.environ):
        if key.startswith(("BIGQMT_", "QMT_", "TUSHARE_", "VALKEY_")):
            del os.environ[key]
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[key] = "1"

    def _offline_hook(event: str, _args: Any) -> None:
        if event in ("socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo"):
            raise PermissionError("shadow worker is offline")

    sys.addaudithook(_offline_hook)


def worker(conn: Any, strategy: str, day: str, directory: Path) -> None:
    """Entry point for ``multiprocessing`` ``spawn`` isolated shadow worker."""
    _configure_offline()
    with conn:
        try:
            engine = ShadowAuction(strategy, day, Path(directory))
            gc.collect()
            gc.freeze()
            conn.send_bytes(_encode_json_bytes({"ready": True}))

            while True:
                try:
                    raw = conn.recv_bytes(MAX_RECV_BYTES)
                except EOFError:
                    return
                msg = json.loads(raw.decode("utf-8"))
                if not isinstance(msg, dict):
                    raise ValueError("Worker command must be a JSON object")
                op = msg.get("op")
                if op == "push":
                    if "payload" not in msg:
                        raise ValueError("Push message missing payload")
                    engine.on_push(msg["payload"])
                elif op == "early":
                    engine.early()
                elif op == "freeze":
                    gc.disable()
                    try:
                        result = engine.freeze()
                    finally:
                        gc.enable()
                    reply = _encode_json_bytes(result)
                    if len(reply) > MAX_REPLY_BYTES:
                        raise ValueError("Oversized worker freeze reply")
                    conn.send_bytes(reply)
                    return
                else:
                    raise ValueError(f"Unknown worker op: {op!r}")
        except Exception:
            try:
                conn.send_bytes(_encode_json_bytes({"error": "worker"}))
            except Exception:
                pass
