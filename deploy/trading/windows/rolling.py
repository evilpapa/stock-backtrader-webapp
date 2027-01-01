"""Acer local rolling data maintenance and M1 premarket candidate generation.

Final repository location: ``deploy/trading/windows/rolling.py``.

Implements Section 4 of ``docs/trading/architecture.md`` for Attack Husky milestone-1 (M1):
- Strict exchange-calendar & M1 model-cutoff validation via ``deploy.trading.windows.node_inputs.SESSIONS``.
- Atomic, hash-verified local partition cache under ``<root>/rolling/`` for:
  - Daily market tables (``daily``, ``daily_basic``, ``moneyflow``, ``stock_st``, ``index_000905.SH``),
    strictly separating "missing ST partition" from "confirmed zero ST symbols on that day".
  - Trailing 20 trading-day whole-market auction freeze snapshots saved via
    ``save_auction(root, day, frozen)`` directly from
    ``StreamingAuctionCollector.extract_freeze_bundle()["frozen"]``.
- Incremental daily updates via an optional caller-supplied DataHub-compatible client or
  offline synthetic frames (never reads credentials, env tokens, accounts, or opens network sockets).
- Local M1 candidate generation via ``prepare(root, day) -> pandas.DataFrame``, reusing
  ``src.utils.attack_husky_live.build_premarket_candidates`` and atomically persisting a verified
  premarket cache under ``<root>/rolling/premarket/``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

import numpy as np
import pandas as pd

from deploy.trading.windows.node_inputs import PREVIOUS, SESSIONS, SYMBOL, eligible
from src.atomic_file import atomic_file, atomic_file_batch
from src.datahub.duckdb_frames import file_sha256
from src.datahub.ticker import TickerMapper
from src.utils.attack_husky_live import SHANGHAI, build_premarket_candidates

SCHEMA_VERSION = 1
LOOKBACK_DAYS = 120
MIN_DAILY_DAYS = 90
AUCTION_WINDOW = 20
INDEX_CODE = "000905.SH"
INDEX_KIND = f"index_{INDEX_CODE}"
DAILY_KINDS: tuple[str, ...] = ("daily", "daily_basic", "moneyflow", "stock_st", INDEX_KIND)
AUCTION_KIND = "auction"
YEAR_END_BLOCKED: frozenset[str] = frozenset({"2026-12-31", "2027-12-31"})

_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TAG_RE = re.compile(r"^\d{8}$")
_SYMBOL_RE = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_SESSIONS_SET: frozenset[str] = frozenset(SESSIONS)
_FIRST_SESSION: str = SESSIONS[0]
_LAST_SESSION: str = SESSIONS[-1]

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "daily": ("ts_code", "trade_date", "open", "high", "low", "close", "pre_close", "vol", "amount"),
    "daily_basic": (
        "ts_code",
        "trade_date",
        "turnover_rate",
        "circ_mv",
        "free_share",
        "turnover_rate_f",
        "pe_ttm",
    ),
    "moneyflow": (
        "ts_code",
        "trade_date",
        "buy_lg_amount",
        "buy_elg_amount",
        "sell_lg_amount",
        "sell_elg_amount",
        "net_mf_amount",
    ),
    "stock_st": ("ts_code", "trade_date"),
    INDEX_KIND: ("ts_code", "trade_date", "close"),
    AUCTION_KIND: ("date", "ts_code", "last54", "bid_size154", "last57", "bid_size157"),
}

_AUCTION_OPTIONAL_COLUMNS: tuple[str, ...] = (
    "lastbase",
    "bid_size1base",
    "bid_size254",
    "ask_size254",
    "pre_close54",
    "min54",
    "max54",
    "md_time54",
    "bid_size257",
    "ask_size257",
    "pre_close57",
    "min57",
    "max57",
    "md_time57",
)


def _now_iso() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def _parse_iso_day(day: str, *, label: str = "day") -> str:
    if not isinstance(day, str) or not _ISO_RE.fullmatch(day):
        raise ValueError(f"Invalid {label} format (expected YYYY-MM-DD): {day!r}")
    try:
        parsed = date.fromisoformat(day)
    except ValueError as exc:
        raise ValueError(f"Invalid calendar {label}: {day!r}") from exc
    return parsed.isoformat()


def _day_to_tag(day: str) -> str:
    return day.replace("-", "")


def _tag_to_day(tag: str) -> str:
    if not _TAG_RE.fullmatch(tag):
        raise ValueError(f"Invalid partition date tag: {tag!r}")
    return _parse_iso_day(f"{tag[:4]}-{tag[4:6]}-{tag[6:8]}", label="partition date")


def _rolling_dir(root: Path) -> Path:
    return Path(root) / "rolling"


def _json_dumps(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _normalize_date_series(series: pd.Series, *, label: str) -> pd.Series:
    if pd.api.types.is_integer_dtype(series):
        series = series.astype(str)
    parsed = pd.to_datetime(series, errors="coerce")
    if parsed.isna().any():
        raise ValueError(f"{label} contains invalid or null date values")
    if getattr(parsed.dt, "tz", None) is not None:
        parsed = parsed.dt.tz_convert(SHANGHAI).dt.tz_localize(None)
    return parsed.dt.strftime("%Y-%m-%d")


def _normalize_codes(series: pd.Series, *, label: str) -> pd.Series:
    if series.isna().any():
        raise ValueError(f"{label} contains null ts_code")
    normalized: list[str] = []
    for raw in series.tolist():
        code = TickerMapper.normalize(str(raw).strip())
        if not _SYMBOL_RE.fullmatch(code) or not SYMBOL.fullmatch(code):
            raise ValueError(f"{label} contains invalid ts_code: {raw!r}")
        normalized.append(code)
    result = pd.Series(normalized, index=series.index, dtype="object")
    if result.duplicated().any():
        raise ValueError(f"{label} contains duplicate ts_code")
    return result


def _validate_partition_day(day: str, *, allow_history: bool) -> str:
    iso = _parse_iso_day(day)
    if iso >= _FIRST_SESSION:
        if iso > _LAST_SESSION or iso not in _SESSIONS_SET:
            raise ValueError(f"Date {iso} is not a valid exchange session in SESSIONS")
    elif not allow_history:
        raise ValueError(f"Date {iso} precedes SESSIONS[0]={_FIRST_SESSION} (set allow_history=True for history seed)")
    else:
        if date.fromisoformat(iso).weekday() >= 5:
            raise ValueError(f"Historical date {iso} falls on a weekend")
    return iso


def _load_config_model_cutoff(root: Path) -> str | None:
    cfg_path = _rolling_dir(root) / "config.json"
    if not cfg_path.exists():
        return None
    if cfg_path.is_symlink() or not cfg_path.is_file():
        raise ValueError(f"Invalid rolling config file: {cfg_path}")
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Invalid rolling/config.json schema")
    cutoff = data.get("model_cutoff")
    if cutoff is None:
        return None
    return _parse_iso_day(cutoff, label="model_cutoff")


def save_config(
    root: Path,
    *,
    model_cutoff: str | None = None,
    source: str = "release",
) -> dict[str, Any]:
    """Atomically save rolling policy metadata (e.g. M1 ``model_cutoff``) under ``<root>/rolling/config.json``."""
    cutoff_iso = _parse_iso_day(model_cutoff, label="model_cutoff") if model_cutoff is not None else None
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "strategy": "M1",
        "model_cutoff": cutoff_iso,
        "source": str(source),
        "updated_at": _now_iso(),
    }
    cfg_path = _rolling_dir(root) / "config.json"
    with atomic_file(cfg_path) as staged:
        staged.write_text(_json_dumps(payload), encoding="utf-8")
    return payload


def save_calendar(
    root: Path,
    history_days: Sequence[str],
    *,
    source: str = "seed",
) -> dict[str, Any]:
    """Persist verified historical trading sessions (typically before ``SESSIONS[0]``) to ``rolling/calendar.json``."""
    normalized = [_parse_iso_day(d, label="calendar day") for d in history_days]
    if not normalized:
        raise ValueError("history_days must not be empty")
    if normalized != sorted(set(normalized)):
        raise ValueError("history_days must be strictly increasing without duplicates")
    for d in normalized:
        if d >= _FIRST_SESSION:
            if d not in _SESSIONS_SET:
                raise ValueError(f"Calendar conflict: {d} is not in SESSIONS")
        elif date.fromisoformat(d).weekday() >= 5:
            raise ValueError(f"Historical calendar day {d} falls on a weekend")
    overlap = [d for d in normalized if d >= _FIRST_SESSION]
    if overlap:
        expected_prefix = [d for d in SESSIONS if d <= overlap[-1]]
        if overlap != expected_prefix:
            raise ValueError("Calendar conflict: overlap with SESSIONS does not match exact session sequence")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "source": str(source),
        "count": len(normalized),
        "start": normalized[0],
        "end": normalized[-1],
        "days": normalized,
        "updated_at": _now_iso(),
    }
    cal_path = _rolling_dir(root) / "calendar.json"
    with atomic_file(cal_path) as staged:
        staged.write_text(_json_dumps(payload), encoding="utf-8")
    return payload


def _load_calendar_history(root: Path) -> list[str]:
    cal_path = _rolling_dir(root) / "calendar.json"
    if not cal_path.exists():
        return []
    if cal_path.is_symlink() or not cal_path.is_file():
        raise ValueError(f"Invalid calendar file: {cal_path}")
    data = json.loads(cal_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Invalid rolling/calendar.json schema")
    days = data.get("days")
    if not isinstance(days, list) or not days:
        raise ValueError("rolling/calendar.json days must be a non-empty list")
    normalized = [_parse_iso_day(d, label="calendar day") for d in days]
    if normalized != sorted(set(normalized)):
        raise ValueError("rolling/calendar.json days must be strictly increasing without duplicates")
    overlap = [d for d in normalized if d >= _FIRST_SESSION]
    if overlap:
        if any(d not in _SESSIONS_SET for d in overlap):
            raise ValueError("rolling/calendar.json contains dates absent from SESSIONS")
        expected_prefix = [d for d in SESSIONS if d <= overlap[-1]]
        if overlap != expected_prefix:
            raise ValueError("rolling/calendar.json diverges from SESSIONS on overlapping dates")
    return normalized


def signal_date_for(
    day: str,
    *,
    model_cutoff: str | None = None,
) -> str:
    """Validate target M1 trade ``day`` against ``SESSIONS`` & model cutoff and return ``signal_date``."""
    iso = _parse_iso_day(day)
    if iso not in _SESSIONS_SET:
        raise ValueError(f"Trade date {iso} is not an open trading session in SESSIONS")
    if iso not in PREVIOUS:
        raise ValueError(f"Trade date {iso} has no previous session in SESSIONS")
    if not eligible(iso, "M1") or iso in YEAR_END_BLOCKED:
        raise ValueError(f"Trade date {iso} is blocked by M1 annual model cutoff")
    if model_cutoff is not None:
        cutoff_iso = _parse_iso_day(model_cutoff, label="model_cutoff")
        if iso >= cutoff_iso:
            raise ValueError(f"Trade date {iso} reached or exceeded model_cutoff={cutoff_iso}")
    return PREVIOUS[iso]


def _prepare_daily_frame(kind: str, day: str, frame: Any) -> tuple[pd.DataFrame, bool]:
    if not isinstance(frame, pd.DataFrame):
        raise ValueError(f"{kind} partition for {day} must be a pandas.DataFrame")
    req = REQUIRED_COLUMNS[kind]

    if kind == "stock_st":
        if frame.empty:
            empty_df = pd.DataFrame(
                {
                    "ts_code": pd.Series(dtype="object"),
                    "trade_date": pd.Series(dtype="object"),
                }
            )
            return empty_df, True
        missing = [c for c in req if c not in frame.columns]
        if missing:
            raise ValueError(f"stock_st partition for {day} missing columns: {missing}")
        clean = frame.loc[:, list(req)].copy()
        clean["ts_code"] = _normalize_codes(clean["ts_code"], label=f"stock_st/{day}")
        days = _normalize_date_series(clean["trade_date"], label=f"stock_st/{day}")
        if not days.eq(day).all():
            raise ValueError(f"stock_st partition for {day} contains mismatched trade_date")
        clean["trade_date"] = day
        clean = clean.sort_values("ts_code", kind="stable").reset_index(drop=True)
        return clean, False

    if frame.empty:
        raise ValueError(f"{kind} partition for {day} must not be empty")
    missing = [c for c in req if c not in frame.columns]
    if missing:
        raise ValueError(f"{kind} partition for {day} missing columns: {missing}")
    clean = frame.loc[:, list(req)].copy()

    if kind == INDEX_KIND:
        clean["ts_code"] = clean["ts_code"].astype(str).str.strip()
        if len(clean) != 1 or clean["ts_code"].iloc[0] != INDEX_CODE:
            raise ValueError(f"{INDEX_KIND} partition for {day} must contain exactly one row for {INDEX_CODE}")
        days = _normalize_date_series(clean["trade_date"], label=f"{INDEX_KIND}/{day}")
        if not days.eq(day).all():
            raise ValueError(f"{INDEX_KIND} partition for {day} contains mismatched trade_date")
        clean["trade_date"] = day
        close_val = pd.to_numeric(clean["close"], errors="coerce")
        if close_val.isna().any() or not np.isfinite(close_val.to_numpy()).all() or not close_val.gt(0).all():
            raise ValueError(f"{INDEX_KIND} partition for {day} has invalid close price")
        clean["close"] = close_val.astype("float64")
        return clean.reset_index(drop=True), False

    clean["ts_code"] = _normalize_codes(clean["ts_code"], label=f"{kind}/{day}")
    days = _normalize_date_series(clean["trade_date"], label=f"{kind}/{day}")
    if not days.eq(day).all():
        raise ValueError(f"{kind} partition for {day} contains mismatched trade_date")
    clean["trade_date"] = day

    for col in req:
        if col in ("ts_code", "trade_date"):
            continue
        clean[col] = pd.to_numeric(clean[col], errors="coerce").astype("float64")

    if kind == "daily":
        for col in ("open", "high", "low", "close", "pre_close"):
            vals = clean[col]
            if vals.isna().any() or not np.isfinite(vals.to_numpy()).all() or not vals.gt(0).all():
                raise ValueError(f"daily partition for {day} has invalid {col} values")
        for col in ("vol", "amount"):
            vals = clean[col]
            if vals.isna().any() or not np.isfinite(vals.to_numpy()).all() or not vals.ge(0).all():
                raise ValueError(f"daily partition for {day} has invalid {col} values")
        if (clean["high"] < clean["low"]).any():
            raise ValueError(f"daily partition for {day} has high < low")

    clean = clean.sort_values("ts_code", kind="stable").reset_index(drop=True)
    return clean, False


def _write_partition_files(
    directory: Path,
    tag: str,
    frame: pd.DataFrame,
    meta: dict[str, Any],
    *,
    replace: bool = True,
) -> dict[str, Any]:
    parquet_name = f"{tag}.parquet"
    meta_name = f"{tag}.meta.json"
    parquet_target = directory / parquet_name
    meta_target = directory / meta_name
    if not replace and (parquet_target.exists() or meta_target.exists()):
        raise FileExistsError(f"Partition already exists: {parquet_target}")

    with atomic_file_batch(directory) as batch:
        staged_parquet = batch.path(parquet_name)
        staged_meta = batch.path(meta_name)
        # DataHub attaches request IDs and upstream provenance to DataFrame.attrs.
        # Keep only the approved columns in the file whose digest identifies the data.
        canonical = frame.copy(deep=False)
        canonical.attrs = {}
        canonical.to_parquet(staged_parquet, index=False, engine="pyarrow")
        # Read-back verification before publishing.
        reloaded = pd.read_parquet(staged_parquet)
        if len(reloaded) != len(frame) or list(reloaded.columns) != list(frame.columns):
            raise ValueError(f"Staged partition read-back mismatch for {directory.name}/{tag}")
        sha = file_sha256(staged_parquet)
        final_meta = {**meta, "sha256": sha}
        staged_meta.write_text(_json_dumps(final_meta), encoding="utf-8")

    return {
        **final_meta,
        "path": str(parquet_target),
        "meta_path": str(meta_target),
    }


def _read_verified_partition(
    root: Path,
    kind: str,
    day: str,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    tag = _day_to_tag(day)
    directory = _rolling_dir(root) / kind
    parquet_path = directory / f"{tag}.parquet"
    meta_path = directory / f"{tag}.meta.json"

    if not parquet_path.exists() or not meta_path.exists():
        raise FileNotFoundError(f"Missing {kind} partition for {day}: {parquet_path.name}")
    if parquet_path.is_symlink() or meta_path.is_symlink():
        raise ValueError(f"Symlink partition rejected: {kind}/{tag}")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError(f"Invalid metadata object for {kind}/{day}")
    if meta.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported schema_version for {kind}/{day}: {meta.get('schema_version')!r}")
    if meta.get("kind") != kind:
        raise ValueError(f"Partition kind mismatch for {kind}/{day}: {meta.get('kind')!r}")
    if meta.get("trade_date") != day:
        raise ValueError(f"Partition trade_date mismatch for {kind}/{day}: {meta.get('trade_date')!r}")

    expected_sha = meta.get("sha256")
    if not isinstance(expected_sha, str) or len(expected_sha) != 64:
        raise ValueError(f"Missing or invalid sha256 in metadata for {kind}/{day}")
    actual_sha = file_sha256(parquet_path)
    if actual_sha != expected_sha:
        raise ValueError(f"Partition checksum mismatch for {kind}/{day}: {actual_sha} != {expected_sha}")

    df = pd.read_parquet(parquet_path)
    if meta.get("rows") != len(df):
        raise ValueError(f"Partition row count mismatch for {kind}/{day}: frame={len(df)} != meta={meta.get('rows')}")

    if kind == AUCTION_KIND:
        if meta.get("complete") is not True:
            raise ValueError(f"Incomplete auction partition for {day} (complete={meta.get('complete')!r})")
        clean, stats = _validate_auction_frame(day, df, min_symbols=1)
        if meta.get("symbols") != stats["symbols"]:
            raise ValueError(f"Auction symbol count mismatch for {day}")
        return clean, meta

    if kind == "stock_st":
        if df.empty:
            if meta.get("empty_confirmed") is not True:
                raise ValueError(f"Unconfirmed empty stock_st partition for {day}")
            clean, _ = _prepare_daily_frame(kind, day, df)
            return clean, meta
        if meta.get("empty_confirmed") is True:
            raise ValueError(f"stock_st partition for {day} has rows but empty_confirmed=True")
        clean, _ = _prepare_daily_frame(kind, day, df)
        return clean, meta

    clean, _ = _prepare_daily_frame(kind, day, df)
    return clean, meta


def _validate_auction_frame(
    day: str,
    frozen: Any,
    *,
    min_symbols: int = 1,
    complete: bool = True,
) -> tuple[pd.DataFrame, dict[str, int]]:
    if not isinstance(frozen, pd.DataFrame) or frozen.empty:
        raise ValueError(f"Auction frozen frame for {day} must be a non-empty DataFrame")
    req = REQUIRED_COLUMNS[AUCTION_KIND]
    missing = [c for c in req if c not in frozen.columns]
    if missing:
        raise ValueError(f"Auction frozen frame for {day} missing columns: {missing}")

    keep_cols = list(req) + [c for c in _AUCTION_OPTIONAL_COLUMNS if c in frozen.columns]
    clean = frozen.loc[:, keep_cols].copy()
    days = _normalize_date_series(clean["date"], label=f"auction/{day}")
    if not days.eq(day).all():
        raise ValueError(f"Auction frozen frame for {day} contains mismatched date values")
    clean["date"] = pd.Timestamp(day).normalize().as_unit("ns")
    clean["ts_code"] = _normalize_codes(clean["ts_code"], label=f"auction/{day}")

    for col in clean.columns:
        if col not in ("date", "ts_code"):
            clean[col] = pd.to_numeric(clean[col], errors="coerce").astype("float64")

    m54 = clean["last54"] * clean["bid_size154"] * 100.0
    m57 = clean["last57"] * clean["bid_size157"] * 100.0
    valid54 = m54.gt(0) & np.isfinite(m54.to_numpy())
    valid57 = m57.gt(0) & np.isfinite(m57.to_numpy())
    symbols_54 = int(valid54.sum())
    symbols_57 = int(valid57.sum())
    # The same securities must be represented at both cutoffs. Two different
    # subsets can individually meet the threshold without enough paired rows.
    covered = (valid54 & valid57) if complete else (valid54 | valid57)
    valid_symbols = int(covered.sum())
    if valid_symbols < max(1, int(min_symbols)):
        raise ValueError(
            f"Auction frozen frame for {day} has insufficient valid symbols: {valid_symbols} < {min_symbols}"
        )

    clean = clean.sort_values("ts_code", kind="stable").reset_index(drop=True)
    return clean, {
        "rows": int(len(clean)),
        "symbols": int(clean["ts_code"].nunique()),
        "symbols_54": symbols_54,
        "symbols_57": symbols_57,
    }


def save_auction(
    root: Path,
    day: str,
    frozen: pd.DataFrame,
    *,
    source: str = "qmt_shm",
    complete: bool = True,
    min_symbols: int = 1,
    allow_history: bool = False,
    replace: bool = True,
) -> dict[str, Any]:
    """Validate and atomically save whole-market auction freeze frame for ``day``.

    Designed to consume ``StreamingAuctionCollector.extract_freeze_bundle()["frozen"]``
    directly and store it under ``<root>/rolling/auction/<YYYYMMDD>.parquet`` with a
    verified sibling ``<YYYYMMDD>.meta.json``.
    """
    iso = _validate_partition_day(day, allow_history=allow_history)
    clean, stats = _validate_auction_frame(iso, frozen, min_symbols=min_symbols, complete=complete)
    meta = {
        "schema_version": SCHEMA_VERSION,
        "kind": AUCTION_KIND,
        "trade_date": iso,
        "source": str(source),
        "complete": bool(complete),
        "columns": list(clean.columns),
        **stats,
        "updated_at": _now_iso(),
    }
    return _write_partition_files(
        _rolling_dir(root) / AUCTION_KIND,
        _day_to_tag(iso),
        clean,
        meta,
        replace=replace,
    )


def write_daily_day(
    root: Path,
    day: str,
    *,
    daily: pd.DataFrame,
    daily_basic: pd.DataFrame,
    moneyflow: pd.DataFrame,
    stock_st: pd.DataFrame,
    index_close: float | pd.DataFrame,
    source: str = "synthetic",
    allow_history: bool = False,
    replace: bool = True,
) -> dict[str, dict[str, Any]]:
    """Validate and atomically write all 5 daily partitions for one trading day ``day``.

    ``stock_st`` must be an explicit ``DataFrame`` (never ``None``): passing a 0-row
    ``DataFrame`` marks ``empty_confirmed=True`` so missing ST partitions remain distinguishable
    from days with genuinely zero ST symbols.
    """
    iso = _validate_partition_day(day, allow_history=allow_history)
    if stock_st is None:
        raise ValueError(f"stock_st for {iso} must not be None (pass empty DataFrame if confirmed zero ST)")

    if isinstance(index_close, pd.DataFrame):
        idx_df = index_close
    else:
        val = float(index_close)
        if not math.isfinite(val) or val <= 0:
            raise ValueError(f"Invalid index_close for {iso}: {index_close!r}")
        idx_df = pd.DataFrame({"ts_code": [INDEX_CODE], "trade_date": [iso], "close": [val]})

    payloads: dict[str, pd.DataFrame] = {
        "daily": daily,
        "daily_basic": daily_basic,
        "moneyflow": moneyflow,
        "stock_st": stock_st,
        INDEX_KIND: idx_df,
    }
    prepared: dict[str, tuple[pd.DataFrame, bool]] = {
        kind: _prepare_daily_frame(kind, iso, frame) for kind, frame in payloads.items()
    }

    tag = _day_to_tag(iso)
    receipts: dict[str, dict[str, Any]] = {}
    for kind, (clean, empty_confirmed) in prepared.items():
        meta = {
            "schema_version": SCHEMA_VERSION,
            "kind": kind,
            "trade_date": iso,
            "source": str(source),
            "columns": list(clean.columns),
            "rows": int(len(clean)),
            "symbols": int(clean["ts_code"].nunique()) if not clean.empty else 0,
            "empty_confirmed": bool(empty_confirmed),
            "updated_at": _now_iso(),
        }
        receipts[kind] = _write_partition_files(
            _rolling_dir(root) / kind,
            tag,
            clean,
            meta,
            replace=replace,
        )
    return receipts


def _partition_is_valid(root: Path, kind: str, day: str) -> bool:
    try:
        _read_verified_partition(root, kind, day)
        return True
    except Exception:
        return False


def update_daily(
    root: Path,
    through_day: str,
    *,
    client: Any,
    days: Sequence[str] | None = None,
    source: str = "datahub",
    allow_history: bool = False,
    repair: bool = False,
    min_symbols: int = 1,
    confirmed_empty_st_days: Sequence[str] = (),
) -> dict[str, Any]:
    """Incrementally update missing daily partitions up to ``through_day`` via an injected client.

    The caller owns ``client`` (any object implementing ``query(api, **kwargs) -> pd.DataFrame``,
    such as an offline synthetic adapter or a caller-configured ``DataHubClient``). This module
    never reads credentials or initiates unconfigured network calls. Empty ST
    responses need independent confirmation for that exact trading session.
    """
    if client is None or not hasattr(client, "query"):
        raise ValueError("update_daily requires a client object with a .query(api, **kwargs) method")
    end_iso = _validate_partition_day(through_day, allow_history=allow_history)
    empty_st = {_validate_partition_day(d, allow_history=allow_history) for d in confirmed_empty_st_days}

    if days is not None:
        target_days = [_validate_partition_day(d, allow_history=allow_history) for d in days]
        if any(d > end_iso for d in target_days):
            raise ValueError(f"Requested update day exceeds through_day={end_iso}")
        target_days = sorted(set(target_days))
    else:
        history_cal = _load_calendar_history(root)
        all_sessions = sorted(set(history_cal) | set(SESSIONS))
        latest_per_kind = [
            k_days[-1]
            for kind in DAILY_KINDS
            if (k_days := _scan_partition_days(_rolling_dir(root) / kind))
        ]
        if latest_per_kind:
            start_iso = min(min(latest_per_kind), end_iso)
            target_days = [d for d in all_sessions if start_iso <= d <= end_iso]
        else:
            target_days = [end_iso]

    updated: dict[str, list[str]] = {kind: [] for kind in DAILY_KINDS}
    skipped = 0

    for d in target_days:
        tag = _day_to_tag(d)
        for kind in DAILY_KINDS:
            if not repair and _partition_is_valid(root, kind, d):
                skipped += 1
                continue
            if kind == INDEX_KIND:
                raw = client.query("index_daily", ts_code=INDEX_CODE, start_date=tag, end_date=tag)
                if raw is None or not isinstance(raw, pd.DataFrame) or raw.empty:
                    raise ValueError(f"Client returned empty {INDEX_KIND} frame for {d}")
            else:
                raw = client.query(kind, trade_date=tag)
                if raw is None or not isinstance(raw, pd.DataFrame):
                    raise ValueError(f"Client returned missing {kind} frame for {d}")
                if kind == "stock_st" and raw.empty and d not in empty_st:
                    raise ValueError(f"Unconfirmed empty stock_st response for {d}")

            clean, empty_confirmed = _prepare_daily_frame(kind, d, raw)
            if kind not in (INDEX_KIND, "stock_st") and len(clean) < min_symbols:
                raise ValueError("Low daily coverage")
            meta = {
                "schema_version": SCHEMA_VERSION,
                "kind": kind,
                "trade_date": d,
                "source": str(source),
                "columns": list(clean.columns),
                "rows": int(len(clean)),
                "symbols": int(clean["ts_code"].nunique()) if not clean.empty else 0,
                "empty_confirmed": bool(empty_confirmed),
                "updated_at": _now_iso(),
            }
            _write_partition_files(_rolling_dir(root) / kind, tag, clean, meta, replace=True)
            updated[kind].append(d)

    return {
        "through_day": end_iso,
        "checked_days": len(target_days),
        "updated": updated,
        "skipped_partitions": skipped,
    }


def _scan_partition_days(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    days: set[str] = set()
    for path in directory.iterdir():
        if path.name.startswith("."):
            continue
        if path.suffix == ".parquet":
            days.add(_tag_to_day(path.stem))
        elif path.name.endswith(".meta.json"):
            days.add(_tag_to_day(path.name[: -len(".meta.json")]))
    return sorted(days)


def _resolve_windows(
    root: Path,
    signal_date: str,
    *,
    lookback_days: int = LOOKBACK_DAYS,
) -> tuple[list[str], list[str]]:
    if lookback_days < MIN_DAILY_DAYS:
        raise ValueError(f"lookback_days must be >= {MIN_DAILY_DAYS}, got {lookback_days}")

    rolling_root = _rolling_dir(root)
    if not rolling_root.is_dir():
        raise FileNotFoundError(f"Rolling directory missing: {rolling_root}")

    session_days = [d for d in SESSIONS if d <= signal_date]
    history_days = [d for d in _load_calendar_history(root) if d <= signal_date]

    scanned_daily_days: set[str] = set()
    for kind in DAILY_KINDS:
        for d in _scan_partition_days(rolling_root / kind):
            if d >= _FIRST_SESSION and d not in _SESSIONS_SET:
                raise ValueError(f"Invalid non-trading date partition found in {kind}: {d}")
            if d <= signal_date:
                scanned_daily_days.add(d)

    for d in _scan_partition_days(rolling_root / AUCTION_KIND):
        if d >= _FIRST_SESSION and d not in _SESSIONS_SET:
            raise ValueError(f"Invalid non-trading date partition found in {AUCTION_KIND}: {d}")

    known_days = sorted(set(session_days) | set(history_days))
    if not scanned_daily_days.issubset(known_days):
        raise ValueError('Unregistered history outside the exchange calendar')
    if not known_days or known_days[-1] != signal_date:
        raise ValueError(
            f"Rolling cache does not reach signal_date={signal_date} (latest={known_days[-1] if known_days else None})"
        )
    if len(known_days) < MIN_DAILY_DAYS:
        raise ValueError(
            f"Insufficient daily history before {signal_date}: {len(known_days)} < {MIN_DAILY_DAYS} sessions"
        )

    daily_window = known_days[-lookback_days:]
    if len(daily_window) < AUCTION_WINDOW:
        raise ValueError(f"Insufficient sessions for {AUCTION_WINDOW}-day auction window")
    auction_window = daily_window[-AUCTION_WINDOW:]
    return daily_window, auction_window


def _load_daily_and_index(
    root: Path,
    daily_window: Sequence[str],
) -> tuple[pd.DataFrame, pd.Series, list[tuple[str, str, str]]]:
    parts: list[pd.DataFrame] = []
    idx_values: dict[pd.Timestamp, float] = {}
    digests: list[tuple[str, str, str]] = []

    for d in daily_window:
        d_df, d_meta = _read_verified_partition(root, "daily", d)
        b_df, b_meta = _read_verified_partition(root, "daily_basic", d)
        m_df, m_meta = _read_verified_partition(root, "moneyflow", d)
        st_df, st_meta = _read_verified_partition(root, "stock_st", d)
        idx_df, idx_meta = _read_verified_partition(root, INDEX_KIND, d)

        digests.extend(
            [
                ("daily", d, d_meta["sha256"]),
                ("daily_basic", d, b_meta["sha256"]),
                ("moneyflow", d, m_meta["sha256"]),
                ("stock_st", d, st_meta["sha256"]),
                (INDEX_KIND, d, idx_meta["sha256"]),
            ]
        )

        day_ts = pd.Timestamp(d).normalize()
        idx_values[day_ts] = float(idx_df["close"].iloc[0])

        d_indexed = d_df.set_index("ts_code", verify_integrity=True)
        b_indexed = b_df.set_index("ts_code", verify_integrity=True)
        m_indexed = m_df.set_index("ts_code", verify_integrity=True)
        st_codes = set(st_df["ts_code"].tolist()) if not st_df.empty else set()

        frame = d_indexed[["open", "high", "low", "close", "pre_close", "vol", "amount"]].copy()
        frame["st"] = frame.index.isin(st_codes)
        for col in ("turnover_rate", "circ_mv", "free_share", "turnover_rate_f", "pe_ttm"):
            frame[col] = b_indexed[col].reindex(frame.index)
        large = (
            m_indexed["buy_lg_amount"]
            + m_indexed["buy_elg_amount"]
            - m_indexed["sell_lg_amount"]
            - m_indexed["sell_elg_amount"]
        ) * 10.0
        frame["large"] = large.reindex(frame.index)
        frame["net"] = (m_indexed["net_mf_amount"] * 10.0).reindex(frame.index)
        frame["date"] = day_ts
        parts.append(frame.reset_index())

    daily = pd.concat(parts, ignore_index=True)
    daily = daily[daily["ts_code"].astype(str).str.startswith(("00", "30", "60", "688"))].copy()
    daily = daily.set_index(["date", "ts_code"], verify_integrity=True).sort_index()
    index_close = pd.Series(idx_values, name="close").sort_index()
    return daily, index_close, digests


def _load_prior_medians(
    root: Path,
    auction_window: Sequence[str],
) -> tuple[pd.DataFrame, list[tuple[str, str, str]]]:
    fields = ["prior_matched_54", "prior_matched_57"]
    frames: list[pd.DataFrame] = []
    digests: list[tuple[str, str, str]] = []

    for d in auction_window:
        df, meta = _read_verified_partition(root, AUCTION_KIND, d)
        digests.append((AUCTION_KIND, d, meta["sha256"]))
        part = pd.DataFrame(
            {
                "date": pd.Timestamp(d).normalize(),
                "ts_code": df["ts_code"].values,
            }
        )
        for cutoff, col in zip((54, 57), fields, strict=True):
            value = pd.to_numeric(df[f"last{cutoff}"], errors="coerce") * pd.to_numeric(
                df[f"bid_size1{cutoff}"], errors="coerce"
            ) * 100.0
            part[col] = value.where(value.gt(0) & np.isfinite(value.to_numpy()))
        part = part.dropna(subset=fields, how="all")
        if not part.empty:
            frames.append(part)

    if not frames:
        return pd.DataFrame(columns=["ts_code", *fields]), digests

    recent = pd.concat(frames, ignore_index=True)
    unique = recent.groupby(["date", "ts_code"], sort=False)[fields].last()
    groups = unique.groupby(level="ts_code")
    medians = groups.median().where(groups.count().eq(len(auction_window))).reset_index()
    return medians, digests


def _compute_input_digest(digests: Sequence[tuple[str, str, str]]) -> str:
    payload = "".join(f"{kind}:{d}:{sha}\n" for kind, d, sha in sorted(digests))
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def verify_rolling(
    root: Path,
    day: str,
    *,
    model_cutoff: str | None = None,
    lookback_days: int = LOOKBACK_DAYS,
) -> dict[str, Any]:
    """Read-only verification of all M1 rolling inputs required for ``day``."""
    effective_cutoff = model_cutoff if model_cutoff is not None else _load_config_model_cutoff(root)
    signal_date = signal_date_for(day, model_cutoff=effective_cutoff)
    daily_window, auction_window = _resolve_windows(root, signal_date, lookback_days=lookback_days)

    digests: list[tuple[str, str, str]] = []
    empty_st_days: list[str] = []
    for d in daily_window:
        for kind in DAILY_KINDS:
            _, meta = _read_verified_partition(root, kind, d)
            digests.append((kind, d, meta["sha256"]))
            if kind == "stock_st" and meta.get("empty_confirmed") is True:
                empty_st_days.append(d)
    for d in auction_window:
        _, meta = _read_verified_partition(root, AUCTION_KIND, d)
        digests.append((AUCTION_KIND, d, meta["sha256"]))

    return {
        "trade_date": day,
        "signal_date": signal_date,
        "model_cutoff": effective_cutoff,
        "daily_days": len(daily_window),
        "daily_start": daily_window[0],
        "daily_end": daily_window[-1],
        "auction_days": len(auction_window),
        "auction_start": auction_window[0],
        "auction_end": auction_window[-1],
        "empty_st_days": empty_st_days,
        "input_digest": _compute_input_digest(digests),
    }


def load_cached_premarket(root: Path, day: str) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Read and checksum-verify a previously persisted M1 premarket candidate cache."""
    iso = _parse_iso_day(day)
    premarket_dir = _rolling_dir(root) / "premarket"
    parquet_path = premarket_dir / f"{iso}.parquet"
    meta_path = premarket_dir / f"{iso}.meta.json"
    if not parquet_path.exists() or not meta_path.exists():
        raise FileNotFoundError(f"Cached premarket missing for {iso}")
    if parquet_path.is_symlink() or meta_path.is_symlink():
        raise ValueError(f"Symlink premarket cache rejected for {iso}")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if (
        not isinstance(meta, dict)
        or meta.get("schema_version") != SCHEMA_VERSION
        or meta.get("strategy") != "M1"
        or meta.get("trade_date") != iso
    ):
        raise ValueError(f"Invalid premarket cache metadata for {iso}")
    actual_sha = file_sha256(parquet_path)
    if actual_sha != meta.get("sha256"):
        raise ValueError(f"Premarket cache checksum mismatch for {iso}")

    frame = pd.read_parquet(parquet_path)
    if len(frame) != meta.get("candidate_count"):
        raise ValueError(f"Premarket cache row count mismatch for {iso}")
    if "date" not in frame.columns or "ts_code" not in frame.columns:
        raise ValueError(f"Premarket cache missing required columns for {iso}")
    if not _normalize_date_series(frame["date"], label=f"premarket/{iso}").eq(iso).all():
        raise ValueError(f"Premarket cache date column mismatch for {iso}")
    frame["date"] = pd.to_datetime(frame["date"]).astype("datetime64[ns]")
    return frame, meta


def prepare(
    root: Path,
    day: str,
    *,
    model_cutoff: str | None = None,
    lookback_days: int = LOOKBACK_DAYS,
) -> pd.DataFrame:
    """Verify rolling daily + 20-day auction caches, build M1 candidates, and persist verified cache.

    Args:
        root: Node root directory (e.g. ``%LOCALAPPDATA%/sbw-node``); rolling partitions live under ``<root>/rolling/``.
        day: Target M1 trade date in strict ``YYYY-MM-DD`` format (validated against ``SESSIONS`` and model cutoff).
        model_cutoff: Optional exclusive upper-bound cutoff date (``YYYY-MM-DD``); falls back to ``rolling/config.json``.
        lookback_days: Trailing daily lookback window (default 120, minimum 90).

    Returns:
        ``pandas.DataFrame`` produced by ``src.utils.attack_husky_live.build_premarket_candidates`` for ``day``.
    """
    root = Path(root)
    effective_cutoff = model_cutoff if model_cutoff is not None else _load_config_model_cutoff(root)
    signal_date = signal_date_for(day, model_cutoff=effective_cutoff)
    daily_window, auction_window = _resolve_windows(root, signal_date, lookback_days=lookback_days)

    daily, index_close, daily_digests = _load_daily_and_index(root, daily_window)
    prior_medians, auction_digests = _load_prior_medians(root, auction_window)
    input_digest = _compute_input_digest(daily_digests + auction_digests)

    candidates = build_premarket_candidates(
        daily,
        index_close,
        trade_date=day,
        prior_medians=prior_medians,
    )
    if candidates.empty:
        raise ValueError(f"M1 premarket candidates empty for trade_date={day} (signal_date={signal_date})")
    if "date" not in candidates.columns or "ts_code" not in candidates.columns:
        raise ValueError("build_premarket_candidates returned frame missing date or ts_code")
    if candidates["ts_code"].isna().any() or candidates["ts_code"].duplicated().any():
        raise ValueError("M1 premarket candidates contain null or duplicate ts_code")
    if not _normalize_date_series(candidates["date"], label=f"candidates/{day}").eq(day).all():
        raise ValueError(f"M1 premarket candidates date mismatch for {day}")
    candidates["date"] = pd.to_datetime(candidates["date"]).astype("datetime64[ns]")

    premarket_dir = _rolling_dir(root) / "premarket"
    meta = {
        "schema_version": SCHEMA_VERSION,
        "strategy": "M1",
        "trade_date": day,
        "signal_date": signal_date,
        "model_cutoff": effective_cutoff,
        "daily_days": len(daily_window),
        "daily_start": daily_window[0],
        "daily_end": daily_window[-1],
        "auction_days": len(auction_window),
        "auction_start": auction_window[0],
        "auction_end": auction_window[-1],
        "candidate_count": int(len(candidates)),
        "old_pool_count": int(candidates["old_pool"].sum()) if "old_pool" in candidates.columns else 0,
        "prior_54_coverage": int(candidates["prior_matched_54"].notna().sum())
        if "prior_matched_54" in candidates.columns
        else 0,
        "prior_57_coverage": int(candidates["prior_matched_57"].notna().sum())
        if "prior_matched_57" in candidates.columns
        else 0,
        "input_digest": input_digest,
        "prepared_at": _now_iso(),
    }

    with atomic_file_batch(premarket_dir) as batch:
        staged_parquet = batch.path(f"{day}.parquet")
        staged_meta = batch.path(f"{day}.meta.json")
        candidates.to_parquet(staged_parquet, index=False, engine="pyarrow")
        reloaded = pd.read_parquet(staged_parquet)
        if len(reloaded) != len(candidates) or list(reloaded.columns) != list(candidates.columns):
            raise ValueError(f"Staged premarket cache read-back mismatch for {day}")
        final_meta = {**meta, "sha256": file_sha256(staged_parquet)}
        staged_meta.write_text(_json_dumps(final_meta), encoding="utf-8")

    state_payload = {
        "schema_version": SCHEMA_VERSION,
        "strategy": "M1",
        "latest_trade_date": day,
        "latest_signal_date": signal_date,
        "daily_end": daily_window[-1],
        "auction_end": auction_window[-1],
        "candidate_count": final_meta["candidate_count"],
        "input_digest": input_digest,
        "premarket_sha256": final_meta["sha256"],
        "updated_at": _now_iso(),
    }
    with atomic_file(_rolling_dir(root) / "state.json") as staged_state:
        staged_state.write_text(_json_dumps(state_payload), encoding="utf-8")

    return candidates
