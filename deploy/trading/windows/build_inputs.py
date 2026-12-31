"""Build verified, flat, self-contained premarket input zips for Windows autonomous trading nodes.

Runs offline on the Linux research host using only already-published premarket inputs and
verified model bundles. Never reads accounts, ledgers, credentials, or network APIs, and
never embeds private data or absolute paths in the output archive.
"""

from __future__ import annotations

import argparse
from datetime import datetime, time as dt_time
import hashlib
import io
import json
import math
from pathlib import Path
import zipfile
from typing import Any

import pandas as pd

from scripts import attack_husky_milestone_2 as m2
from scripts import attack_husky_paper_book as paper_book
from scripts import attack_husky_rollover as rollover
from src.datahub.duckdb_frames import file_sha256
from src.execution_targets import iso_day
from src.trading.replay import read_targets
from src.trading.targets import target_weights
from src.utils import attack_husky_live as live
from src.utils import small_cap_live as small_cap

STRATEGIES = ("M1", "M2", "SmallCap")
MANIFEST_SCHEMA = 1
PREMARKET_SNAPSHOT_VERSION = 22
_POST_CLOSE_CUTOFF = dt_time(15, 0, 0)
_HUSKY_PREMARKET_CUTOFF = dt_time(9, 25, 0)
_SMALLCAP_PREMARKET_CUTOFF = dt_time(9, 30, 0)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(payload: Any) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        + "\n"
    ).encode("utf-8")


def _parquet_bytes(frame: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    frame.to_parquet(buf, index=True, engine="pyarrow")
    return buf.getvalue()


def _assert_flat_name(name: str) -> str:
    if not name or "/" in name or "\\" in name or name in (".", "..") or Path(name).name != name:
        raise ValueError(f"Non-flat archive member name forbidden: {name!r}")
    return name


def _parse_shanghai_dt(value: Any, *, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid timestamp field: {field_name}")
    parsed = datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp field {field_name} must include timezone offset")
    return parsed.astimezone(live.SHANGHAI)


def _validate_premarket_window(
    stamp: datetime,
    *,
    signal_date: str,
    trade_date: str,
    cutoff: dt_time,
    label: str,
) -> None:
    sig_close = datetime.combine(datetime.fromisoformat(signal_date).date(), _POST_CLOSE_CUTOFF, live.SHANGHAI)
    day_cutoff = datetime.combine(datetime.fromisoformat(trade_date).date(), cutoff, live.SHANGHAI)
    if not (sig_close <= stamp < day_cutoff):
        raise ValueError(
            f"{label} timestamp {stamp.isoformat()} outside valid premarket window "
            f"[{sig_close.isoformat()}, {day_cutoff.isoformat()})"
        )


def _load_verified_premarket(state_dir: Path, trade_date: str) -> tuple[str, pd.DataFrame]:
    """Load and validate an already-published premarket snapshot for trade_date."""
    day_tag = trade_date.replace("-", "")
    meta_path = state_dir / f"premarket_{day_tag}.json"
    duckdb_path = state_dir / f"premarket_{day_tag}.duckdb"
    if not meta_path.is_file() or not duckdb_path.is_file():
        raise FileNotFoundError(
            f"Published premarket files missing for {trade_date}: {duckdb_path.name} / {meta_path.name}"
        )

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("Premarket metadata must be a JSON object")
    if meta.get("strategy_id") != live.STRATEGY_ID:
        raise ValueError("Unexpected premarket strategy")
    if meta.get("snapshot_version") != PREMARKET_SNAPSHOT_VERSION:
        raise ValueError(
            f"Unexpected premarket snapshot_version: {meta.get('snapshot_version')!r} "
            f"(expected {PREMARKET_SNAPSHOT_VERSION})"
        )
    if iso_day(meta.get("trade_date", "")) != trade_date:
        raise ValueError(
            f"Premarket metadata trade_date mismatch: {meta.get('trade_date')!r} != {trade_date!r}"
        )

    signal_date = iso_day(meta.get("signal_date", ""))
    if not signal_date < trade_date:
        raise ValueError(f"Premarket signal_date {signal_date} must precede trade_date {trade_date}")

    expected_count = meta.get("candidate_count")
    if type(expected_count) is not int or expected_count <= 0:
        raise ValueError(f"Premarket candidate_count must be positive int, got {expected_count!r}")

    prepared_at = _parse_shanghai_dt(meta.get("prepared_at"), field_name="prepared_at")
    _validate_premarket_window(
        prepared_at,
        signal_date=signal_date,
        trade_date=trade_date,
        cutoff=_HUSKY_PREMARKET_CUTOFF,
        label="Premarket",
    )

    premarket = live.load_premarket_candidates(state_dir, trade_date)
    if premarket.empty:
        raise ValueError(f"Published premarket frame is empty for {trade_date}")
    if len(premarket) != expected_count:
        raise ValueError(
            f"Premarket candidate_count mismatch: frame has {len(premarket)} rows != metadata {expected_count}"
        )
    if "date" not in premarket.columns:
        raise ValueError("Premarket date missing")
    if "ts_code" not in premarket.columns:
        raise ValueError("Premarket frame missing ts_code column")
    if premarket["ts_code"].isna().any() or premarket["ts_code"].duplicated().any():
        raise ValueError("Premarket frame contains null or duplicate ts_code")

    for date_col in ("date", "trade_date"):
        if date_col in premarket.columns:
            col_days = pd.to_datetime(premarket[date_col], errors="raise").dt.strftime("%Y-%m-%d")
            if not col_days.eq(trade_date).all():
                raise ValueError(f"Premarket column {date_col} does not match trade_date {trade_date}")

    return signal_date, premarket


def _resolve_m1_models(trade_date: str, *, state_dir: Path, cache_dir: Path) -> dict[str, Path]:
    """Validate and resolve all 17 M1 model files (including sell10) for 2026 or approved 2027."""
    if trade_date == rollover.LAST_LABEL:
        raise ValueError(f"{rollover.LAST_LABEL} forbids new Attack Husky entries")

    year = pd.Timestamp(trade_date).year
    if year == live.DEFAULT_MODEL_YEAR:
        if not trade_date < live.DEFAULT_MAX_BUY_DATE:
            raise ValueError(f"M1 2026 model bundle not active for new entries on {trade_date}")
        if cache_dir.resolve() == live.DEFAULT_CACHE_DIR.resolve():
            paper_book.check_models()
            paths = {k: Path(v) for k, v in live.verify_frozen_models(cache_dir=cache_dir, year=year).items()}
        else:
            raw_paths = live.verify_frozen_models(cache_dir=cache_dir, year=year)
            paths = {k: Path(v) for k, v in raw_paths.items()}
            manifest = "".join(f"{k}:{file_sha256(paths[k])}\n" for k in sorted(paths))
            if _sha256_bytes(manifest.encode("utf-8")) != paper_book.MODEL_SHA:
                raise ValueError("milestone-1 model bundle changed")
        return paths

    if year == rollover.YEAR:
        model_dir = state_dir / "models" / str(rollover.YEAR)
        if not model_dir.is_dir():
            raise FileNotFoundError(f"Approved {rollover.YEAR} M1 model bundle missing: {model_dir.name}")
        # Strictly enforce approved annual non-preview manifest and active window.
        rollover.metadata(model_dir, preview=False)
        if not rollover.active(state_dir, trade_date):
            raise ValueError(f"M1 {rollover.YEAR} approved model bundle not active for new entries on {trade_date}")
        return {k: Path(v) for k, v in rollover.model_paths(model_dir).items()}

    raise ValueError(f"Unsupported M1 model year {year} for trade_date {trade_date}")


def _resolve_m2_models(trade_date: str, *, state_dir: Path, cache_dir: Path) -> dict[str, Path]:
    """Resolve the 26 files from the frozen release or the bound annual pair."""
    if trade_date == rollover.LAST_LABEL:
        raise ValueError(f"{rollover.LAST_LABEL} forbids new Attack Husky entries")

    year = pd.Timestamp(trade_date).year
    if year == rollover.YEAR:
        from scripts.attack_husky_m2_rollover import annual_paths

        return annual_paths(state_dir, state_dir.parent / live.PAPER_STATE_DIR.name, trade_date)
    if year != live.DEFAULT_MODEL_YEAR:
        raise ValueError(f"Unsupported M2 model year {year}")
    if not (m2.START <= trade_date < rollover.LAST_LABEL):
        raise ValueError(f"Outside milestone-2 allowed dates: {trade_date}")

    live.verify_frozen_models(cache_dir=cache_dir, year=year)
    specs = {**live.MODEL_SPECS, **m2.EXTRA}
    paths = {k: cache_dir / template.format(year=year) for k, template in specs.items()}
    missing = [k for k, p in paths.items() if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"Missing milestone-2 model files for keys: {sorted(missing)}")

    digest = _sha256_bytes(
        "".join(f"{k} {file_sha256(paths[k])}\n" for k in sorted(paths)).encode("utf-8")
    )
    if digest != m2.MODEL_SHA:
        raise ValueError("milestone-2 model fingerprint mismatch")
    return paths


def _build_husky_payload(
    strategy: str,
    trade_date: str,
    *,
    state_dir: Path,
    cache_dir: Path,
    raw_data_dir: Path,
) -> tuple[str, dict[str, bytes]]:
    if strategy == "M1":
        model_paths = _resolve_m1_models(trade_date, state_dir=state_dir, cache_dir=cache_dir)
    else:
        model_paths = _resolve_m2_models(trade_date, state_dir=state_dir, cache_dir=cache_dir)

    signal_date, premarket = _load_verified_premarket(state_dir, trade_date)
    premarket = live.husky_universe(premarket)
    if premarket.empty:
        raise ValueError("No Shanghai/Shenzhen auction candidates")
    blobs: dict[str, bytes] = {
        "premarket.parquet": _parquet_bytes(premarket),
    }
    for key in sorted(model_paths):
        blobs[f"model_{key}.txt"] = model_paths[key].read_bytes()

    if strategy == "M2":
        ctx = m2.prepare(raw_data_dir, signal_date, trade_date)
        if ctx.date != pd.Timestamp(trade_date):
            raise ValueError(f"M2 context date mismatch: {ctx.date} != {trade_date}")
        if ctx.touch.empty or ctx.past.empty or ctx.index.empty or not ctx.daily_symbols:
            raise ValueError("Incomplete M2 prepared context")
        if "date" not in ctx.touch or not pd.to_datetime(ctx.touch.date).eq(ctx.date).all():
            raise ValueError("M2 touch date mismatch")
        if not isinstance(ctx.past.index, pd.DatetimeIndex) or not isinstance(ctx.index.index, pd.DatetimeIndex):
            raise ValueError("M2 past and index must preserve DatetimeIndex")
        if not ctx.past.index.equals(ctx.index.index) or not ctx.index.index.is_monotonic_increasing or not ctx.index.index.is_unique:
            raise ValueError("M2 inconsistent historical dates")
        if ctx.index.index[-1] != pd.Timestamp(signal_date):
            raise ValueError("M2 context time index does not end at signal_date")

        blobs["touch.parquet"] = _parquet_bytes(ctx.touch)
        blobs["past.parquet"] = _parquet_bytes(ctx.past)
        blobs["index.parquet"] = _parquet_bytes(ctx.index.to_frame("close"))
        blobs["universe.json"] = _json_bytes(sorted(str(sym) for sym in ctx.daily_symbols))

    return signal_date, blobs


def _build_small_cap_payload(
    trade_date: str,
    *,
    state_dir: Path,
) -> tuple[str, dict[str, bytes]]:
    day_tag = trade_date.replace("-", "")
    targets_path = state_dir / f"targets_{day_tag}.csv"
    if not targets_path.is_file():
        raise FileNotFoundError(f"Published SmallCap targets file missing for {trade_date}: {targets_path.name}")

    frame = read_targets(targets_path)
    if "strategy_id" in frame.columns and set(frame["strategy_id"]) != {small_cap.STRATEGY_ID}:
        raise ValueError(f"SmallCap targets strategy_id mismatch (expected {small_cap.STRATEGY_ID})")
    if set(frame["trade_date"]) != {trade_date}:
        raise ValueError(f"SmallCap targets file must contain only trade_date={trade_date}")

    signal_date = iso_day(str(frame["signal_date"].iloc[0]))
    if set(frame["signal_date"]) != {signal_date} or not signal_date < trade_date:
        raise ValueError(f"SmallCap signal_date {signal_date} must precede trade_date {trade_date}")

    mtime = datetime.fromtimestamp(targets_path.stat().st_mtime, tz=live.SHANGHAI)
    _validate_premarket_window(
        mtime,
        signal_date=signal_date,
        trade_date=trade_date,
        cutoff=_SMALLCAP_PREMARKET_CUTOFF,
        label="SmallCap targets",
    )

    weights = target_weights(frame)
    clean_weights: dict[str, float] = {}
    for sym, weight in sorted(weights.items()):
        w = float(weight)
        if not (math.isfinite(w) and 0.0 < w <= 1.0):
            raise ValueError(f"Invalid weight for {sym}: {weight!r}")
        clean_weights[str(sym)] = w

    signal_diag_path = state_dir / f"signal_{day_tag}.json"
    if signal_diag_path.is_file():
        diag = json.loads(signal_diag_path.read_text(encoding="utf-8"))
        if diag.get("strategy_id") != small_cap.STRATEGY_ID:
            raise ValueError("SmallCap signal diagnostic strategy_id mismatch")
        if iso_day(diag.get("trade_date", "")) != trade_date or iso_day(diag.get("signal_date", "")) != signal_date:
            raise ValueError("SmallCap signal diagnostic date mismatch")
        if diag.get("target_position_count") != len(clean_weights):
            raise ValueError(
                f"SmallCap target_position_count mismatch: {diag.get('target_position_count')} != {len(clean_weights)}"
            )

    return signal_date, {"targets.json": _json_bytes(clean_weights)}


def build_inputs(
    strategy: str,
    day: str,
    output: Path,
    *,
    state_dir: Path | None = None,
    cache_dir: Path = live.DEFAULT_CACHE_DIR,
    raw_data_dir: Path = live.DEFAULT_RAW_DATA_DIR,
) -> str:
    """Build a flat, verified premarket input zip and return its SHA-256 hex digest."""
    if strategy not in STRATEGIES:
        raise ValueError(f"Unsupported strategy: {strategy!r} (expected one of {STRATEGIES})")
    trade_date = iso_day(day)
    output_path = Path(output)
    if output_path.exists():
        raise FileExistsError(f"Output zip already exists: {output_path}")

    if state_dir is None:
        state_dir = {
            "M1": live.PAPER_STATE_DIR,
            "M2": live.MILESTONE_2_STATE_DIR,
            "SmallCap": small_cap.DEFAULT_STATE_DIR,
        }[strategy]
    else:
        state_dir = Path(state_dir)

    if strategy in ("M1", "M2"):
        signal_date, blobs = _build_husky_payload(
            strategy,
            trade_date,
            state_dir=state_dir,
            cache_dir=Path(cache_dir),
            raw_data_dir=Path(raw_data_dir),
        )
    else:
        signal_date, blobs = _build_small_cap_payload(trade_date, state_dir=state_dir)

    file_hashes: dict[str, str] = {}
    for name in sorted(blobs):
        _assert_flat_name(name)
        if name == "manifest.json":
            raise ValueError("Reserved archive member name: manifest.json")
        file_hashes[name] = _sha256_bytes(blobs[name])

    manifest = {
        "schema": MANIFEST_SCHEMA,
        "strategy": strategy,
        "trade_date": trade_date,
        "signal_date": signal_date,
        "files": file_hashes,
    }
    all_entries = {**blobs, "manifest.json": _json_bytes(manifest)}

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "x") as archive:
        for name in sorted(all_entries):
            _assert_flat_name(name)
            info = zipfile.ZipInfo(name)
            archive.writestr(info, all_entries[name], compress_type=zipfile.ZIP_DEFLATED)

    return file_sha256(output_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build verified premarket input zip for Windows autonomous nodes.")
    parser.add_argument("--strategy", choices=STRATEGIES, required=True)
    parser.add_argument("--day", required=True, help="Target trade date (YYYY-MM-DD)")
    parser.add_argument("--output", required=True, type=Path, help="Path to new output zip file")
    args = parser.parse_args(argv)
    digest = build_inputs(args.strategy, args.day, args.output)
    print(digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
