"""Offline isolated Shanghai/Shenzhen auction cache worker for Acer M1 autonomous rolling.

Final repository location: ``deploy/trading/windows/auction_cache.py``.

Runs inside a standalone ``multiprocessing`` ``spawn`` child process using the same
length-prefixed byte-JSON IPC pattern as ``deploy.trading.windows.node_session.Channel``.
Loads the previous trading day's verified Shanghai/Shenzhen symbol set from
``<root>/rolling/daily/``, streams whole-market auction ticks through
``StreamingAuctionCollector``, and persists the frozen snapshot via
``deploy.trading.windows.rolling.save_auction``.

Rules:
- Never overwrites an existing complete auction partition for ``day``.
- Only marks ``complete=True`` (eligible for rolling) when ``verified is True`` and valid
  54s+57s matched coverage is at least ``max(3000, ceil(0.90 * daily_symbols))``.
- Otherwise saves ``complete=False`` for diagnostics only (rejected by ``rolling.prepare``).
- Never touches network sockets, credentials, accounts, or live broker APIs.
"""

from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd

_HERE = Path(__file__).resolve()
_REPO_ROOT = _HERE.parents[3] if len(_HERE.parents) > 3 else None

MAX_RECV_BYTES = 32 * 1024 * 1024
MAX_REPLY_BYTES = 65536
MIN_COVERAGE_COUNT = 3000
MIN_COVERAGE_NUM = 9
MIN_COVERAGE_DEN = 10


def _encode(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _configure_offline() -> None:
    if _REPO_ROOT is not None and (_REPO_ROOT / "deploy").is_dir() and str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    for key in list(os.environ):
        if key.startswith(("BIGQMT_", "QMT_", "TUSHARE_", "VALKEY_")):
            del os.environ[key]
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[key] = "1"

    def _offline_hook(event: str, _args: Any) -> None:
        if event in ("socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo"):
            raise PermissionError("auction cache worker is offline")

    sys.addaudithook(_offline_hook)


def _required_coverage(universe_size: int) -> int:
    return max(MIN_COVERAGE_COUNT, (universe_size * MIN_COVERAGE_NUM + MIN_COVERAGE_DEN - 1) // MIN_COVERAGE_DEN)


def _matched_counts(frozen: pd.DataFrame) -> tuple[int, int]:
    """Return ``(both_54_and_57_count, any_54_or_57_count)`` of valid positive matched symbols."""
    if frozen is None or frozen.empty:
        return 0, 0
    if not {"last54", "bid_size154", "last57", "bid_size157"}.issubset(frozen.columns):
        return 0, 0
    m54 = pd.to_numeric(frozen["last54"], errors="coerce") * pd.to_numeric(frozen["bid_size154"], errors="coerce")
    m57 = pd.to_numeric(frozen["last57"], errors="coerce") * pd.to_numeric(frozen["bid_size157"], errors="coerce")
    v54 = m54.gt(0) & np.isfinite(m54.to_numpy())
    v57 = m57.gt(0) & np.isfinite(m57.to_numpy())
    return int((v54 & v57).sum()), int((v54 | v57).sum())


def _assert_not_complete_partition(root: Path, day: str) -> None:
    """Refuse overwriting an existing complete (or non-diagnostic) auction partition."""
    tag = day.replace("-", "")
    auction_dir = root / "rolling" / "auction"
    parquet_path = auction_dir / f"{tag}.parquet"
    meta_path = auction_dir / f"{tag}.meta.json"
    if not parquet_path.exists() and not meta_path.exists():
        return
    if parquet_path.is_symlink() or meta_path.is_symlink():
        raise FileExistsError(f"Refusing to overwrite symlink auction partition for {day}")
    if not meta_path.is_file():
        raise FileExistsError(f"Refusing to overwrite auction partition without metadata for {day}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict) or meta.get("complete") is not False:
        raise FileExistsError(f"Complete auction partition already exists for {day}")


def cache_worker(pipe: Any, day: str, root: Path) -> None:
    """Entry point for ``multiprocessing`` ``spawn`` full-market auction cache worker.

    IPC protocol (``pipe.send_bytes`` / ``pipe.recv_bytes``, compact UTF-8 JSON):
    - Startup -> ``{"ready":true}`` (or ``{"error":"cache"}`` on init failure)
    - Inbound -> ``{"op":"push","payload":{...}}`` (0..N times), optional ``{"op":"early"}`` (no-op)
    - Inbound -> ``{"op":"freeze","verified":bool}``
    - Outbound -> ``{"complete":bool,"count":int}`` (or ``{"error":"cache"}`` on failure)
    """
    _configure_offline()
    with pipe:
        try:
            from deploy.trading.windows import rolling
            from src.atomic_file import exclusive_file
            from src.utils.auction_whole_quote import StreamingAuctionCollector

            root = Path(root)
            iso_day = rolling._parse_iso_day(day)
            if iso_day not in rolling.PREVIOUS:
                raise ValueError(f"Trade date {iso_day} has no previous session in SESSIONS")
            prev_day = rolling.PREVIOUS[iso_day]

            daily_df, _ = rolling._read_verified_partition(root, "daily", prev_day)
            # Use the same universe for the denominator and both cutoff snapshots.
            symbols = tuple(sorted({s for s in daily_df["ts_code"] if s.endswith((".SH", ".SZ"))}))
            if not symbols:
                raise ValueError(f"Previous daily partition for {prev_day} has no symbols")

            collector = StreamingAuctionCollector(iso_day, symbols)
            gc.collect()
            gc.freeze()
            pipe.send_bytes(_encode({"ready": True}))

            while True:
                try:
                    raw = pipe.recv_bytes(MAX_RECV_BYTES)
                except EOFError:
                    return
                msg = json.loads(raw.decode("utf-8"))
                if not isinstance(msg, dict):
                    raise ValueError("Cache worker message must be a JSON object")
                op = msg.get("op")
                if op == "push":
                    payload = msg.get("payload")
                    if not isinstance(payload, dict):
                        raise ValueError("Push payload must be a JSON object")
                    collector.on_push(payload)
                elif op == "early":
                    continue
                elif op == "freeze":
                    verified = msg.get("verified")
                    if type(verified) is not bool:
                        raise ValueError("Freeze verified flag must be a bool")

                    gc.disable()
                    try:
                        frozen = collector.extract_freeze_bundle()["frozen"]
                    finally:
                        gc.enable()

                    count, valid_any = _matched_counts(frozen)
                    required = _required_coverage(len(symbols))
                    complete = verified and count >= required

                    auction_dir = root / "rolling" / rolling.AUCTION_KIND
                    auction_dir.mkdir(parents=True, exist_ok=True)
                    with exclusive_file(auction_dir / ".cache.lock"):
                        _assert_not_complete_partition(root, iso_day)
                        if valid_any > 0:
                            rolling.save_auction(
                                root,
                                iso_day,
                                frozen,
                                source="qmt_shm",
                                complete=complete,
                                min_symbols=required if complete else 1,
                                replace=True,
                            )

                    reply = _encode({"complete": complete, "count": count})
                    if len(reply) > MAX_REPLY_BYTES:
                        raise ValueError("Oversized cache worker reply")
                    pipe.send_bytes(reply)
                    return
                else:
                    raise ValueError(f"Unknown cache worker op: {op!r}")
        except Exception:
            try:
                pipe.send_bytes(_encode({"error": "cache"}))
            except Exception:
                pass
