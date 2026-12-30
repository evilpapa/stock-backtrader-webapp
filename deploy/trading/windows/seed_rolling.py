"""Export and safely receive M1 rolling seed bundles (120 daily + 20 auction sessions).

Linux side validates existing ``raw_data_dir`` and ``cache_dir`` against an explicit
trading calendar ending at ``as_of`` (T) and exports a clean, self-contained zip with no
credentials, accounts, or host paths. Acer side verifies digest, archive safety, and all
partitions via ``deploy.trading.windows.rolling`` before atomically publishing a brand-new
``<root>/rolling`` directory (never overwriting an existing one).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from contextlib import closing
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from typing import Any
import uuid
import zipfile

import pandas as pd

from deploy.trading.windows import rolling
from src.atomic_file import atomic_file, exclusive_file
from src.datahub.duckdb_frames import file_sha256, frame_exists, frame_metadata, read_frame

SEED_SCHEMA = 1
SEED_KIND = "m1_rolling_seed"
MANIFEST_NAME = "seed_manifest.json"
MAX_ZIP_BYTES = 512 << 20
MAX_UNPACK_BYTES = 1024 << 20

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_KINDS = frozenset((*rolling.DAILY_KINDS, rolling.AUCTION_KIND))
_PARTITION_FILE_RE = re.compile(r"^\d{8}\.(?:parquet|meta\.json)$")


def _norm_dates(series: pd.Series, *, label: str) -> pd.Series:
    if pd.api.types.is_integer_dtype(series):
        series = series.astype(str)
    parsed = pd.to_datetime(series, errors="coerce")
    if parsed.isna().any():
        raise ValueError(f"{label} contains invalid date values")
    if getattr(parsed.dt, "tz", None) is not None:
        parsed = parsed.dt.tz_convert(rolling.SHANGHAI).dt.tz_localize(None)
    return parsed.dt.strftime("%Y-%m-%d")


def _validate_calendar(sessions: Sequence[str], as_of: str) -> tuple[list[str], list[str], list[str]]:
    if not sessions:
        raise ValueError("sessions calendar must not be empty")
    cal = [rolling._parse_iso_day(d, label="session") for d in sessions]
    if cal != sorted(set(cal)):
        raise ValueError("sessions calendar must be strictly increasing without duplicates")
    first_node = rolling.SESSIONS[0]
    node_set = set(rolling.SESSIONS)
    overlap: list[str] = []
    for d in cal:
        if d >= first_node:
            if d not in node_set:
                raise ValueError(f"Calendar conflict: {d} is not in node SESSIONS")
            overlap.append(d)
        elif date.fromisoformat(d).weekday() >= 5:
            raise ValueError(f"Calendar contains weekend date: {d}")
    if overlap:
        expected = [d for d in rolling.SESSIONS if overlap[0] <= d <= overlap[-1]]
        if overlap != expected:
            raise ValueError("Calendar diverges from node SESSIONS on overlapping range")

    target = rolling._parse_iso_day(as_of, label="as_of")
    if target not in cal:
        raise ValueError(f"as_of={target} is not in provided sessions calendar")

    upto = [d for d in cal if d <= target]
    if len(upto) < rolling.LOOKBACK_DAYS:
        raise ValueError(
            f"Calendar has only {len(upto)} sessions through {target} (need {rolling.LOOKBACK_DAYS})"
        )
    daily_days = upto[-rolling.LOOKBACK_DAYS :]
    auction_days = daily_days[-rolling.AUCTION_WINDOW :]
    pre_history = [d for d in daily_days if d < first_node]
    return daily_days, auction_days, pre_history


def _load_index_series(raw_data_dir: Path, daily_days: Sequence[str]) -> dict[str, float]:
    idx_path = Path(raw_data_dir) / "reference" / f"{rolling.INDEX_KIND}.duckdb"
    if not frame_exists(idx_path):
        raise FileNotFoundError(f"Missing index cache: {idx_path.name}")
    idx_df = read_frame(idx_path)
    if idx_df.empty or not {"trade_date", "close"}.issubset(idx_df.columns):
        raise ValueError("Invalid index_000905.SH cache schema")
    days = _norm_dates(idx_df["trade_date"], label=rolling.INDEX_KIND)
    closes = pd.to_numeric(idx_df["close"], errors="coerce")
    cleaned = pd.DataFrame({"day": days, "close": closes}).dropna(subset=["close"])
    if cleaned["day"].duplicated().any():
        raise ValueError("Duplicate dates in index_000905.SH cache")
    lookup = dict(zip(cleaned["day"], cleaned["close"].astype(float), strict=True))
    missing = [d for d in daily_days if d not in lookup]
    if missing:
        raise ValueError(f"index_000905.SH missing dates: {missing[:5]}")
    return {d: lookup[d] for d in daily_days}


def _load_raw_daily_day(
    raw_data_dir: Path,
    day: str,
    *,
    confirmed_empty_st: set[str],
    min_daily_symbols: int,
) -> dict[str, pd.DataFrame]:
    raw_root = Path(raw_data_dir) / "raw"
    tag = day.replace("-", "")
    out: dict[str, pd.DataFrame] = {}

    for kind in ("daily", "daily_basic", "moneyflow", "stock_st"):
        path = raw_root / kind / f"{tag}.duckdb"
        if not frame_exists(path):
            raise FileNotFoundError(f"Missing raw {kind} partition for {day}")
        df = read_frame(path)
        if kind == "stock_st":
            if df.empty:
                meta = frame_metadata(path)
                if meta.get("empty_confirmed") is not True and day not in confirmed_empty_st:
                    raise ValueError(
                        f"Unconfirmed empty raw stock_st partition for {day} "
                        "(confirm via partition metadata or confirmed_empty_st_days)"
                    )
                out[kind] = pd.DataFrame(
                    {"ts_code": pd.Series(dtype="object"), "trade_date": pd.Series(dtype="object")}
                )
            else:
                if "trade_date" not in df.columns:
                    raise ValueError(f"Raw stock_st for {day} missing trade_date column")
                if not _norm_dates(df["trade_date"], label=f"raw/stock_st/{day}").eq(day).all():
                    raise ValueError(f"Raw stock_st for {day} contains wrong trade_date")
                out[kind] = df
            continue

        if df.empty:
            raise ValueError(f"Raw {kind} partition for {day} is empty")
        if "trade_date" not in df.columns or "ts_code" not in df.columns:
            raise ValueError(f"Raw {kind} for {day} missing ts_code or trade_date")
        if not _norm_dates(df["trade_date"], label=f"raw/{kind}/{day}").eq(day).all():
            raise ValueError(f"Raw {kind} for {day} contains wrong trade_date")
        if int(df["ts_code"].nunique()) < min_daily_symbols:
            raise ValueError(
                f"Raw {kind} coverage insufficient for {day}: {df['ts_code'].nunique()} < {min_daily_symbols}"
            )
        out[kind] = df

    return out


def _load_auction_frames(
    cache_dir: Path,
    auction_days: Sequence[str],
    *,
    state_dir: Path | None = None,
) -> dict[str, pd.DataFrame]:
    cache_dir = Path(cache_dir)
    per_day: dict[str, pd.DataFrame] = {}

    # The paper strategy can retain only its own shortlist. Prefer the market
    # history, and never substitute the paper subset for an incomplete archive.
    hist_dirs = [cache_dir / "r22" / "auction_history"]
    if state_dir is not None:
        hist_dirs.append(Path(state_dir) / "auction_history")

    for d in auction_days:
        tag = d.replace("-", "")
        for hist_dir in hist_dirs:
            path = hist_dir / f"{tag}.duckdb"
            if not frame_exists(path):
                continue
            meta_file = hist_dir / f"{tag}.meta.json"
            if meta_file.is_file():
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                if meta.get("complete") is False:
                    raise ValueError(f"Incomplete auction cache partition for {d}")
            df = read_frame(path)
            if df.empty or "date" not in df.columns:
                raise ValueError(f"Invalid auction history partition for {d}")
            if not _norm_dates(df["date"], label=f"auction/{d}").eq(d).all():
                raise ValueError(f"Auction history partition for {d} contains wrong date")
            per_day[d] = df
            break

    missing = [d for d in auction_days if d not in per_day]
    if missing:
        years = sorted({int(d[:4]) for d in missing})
        archives = [cache_dir / f"auction{y}.duckdb" for y in years]
        archives.append(cache_dir / "volume" / "auction_dec.duckdb")
        need = set(missing)
        for arc in archives:
            if not need or not frame_exists(arc):
                continue
            df = read_frame(arc)
            if df.empty or "date" not in df.columns:
                continue
            norm = _norm_dates(df["date"], label=arc.name)
            for d in list(need):
                sub = df.loc[norm.eq(d)].copy()
                if not sub.empty:
                    per_day[d] = sub
                    need.remove(d)
        if need:
            raise FileNotFoundError(f"Missing auction cache dates: {sorted(need)[:5]}")

    return per_day


def _check_safe_relpath(name: str) -> Path:
    if (
        not name
        or "\\" in name
        or ":" in name
        or name.startswith("/")
        or name.endswith("/")
    ):
        raise ValueError(f"Unsafe archive member name: {name!r}")
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Unsafe archive path component: {name!r}")
    if name == MANIFEST_NAME:
        return Path(name)
    if parts[0] != "rolling":
        raise ValueError(f"Unexpected archive top-level path: {name!r}")
    if len(parts) == 2 and parts[1] in ("calendar.json", "config.json"):
        return Path(*parts)
    if len(parts) == 3 and parts[1] in _ALLOWED_KINDS and _PARTITION_FILE_RE.fullmatch(parts[2]):
        return Path(*parts)
    raise ValueError(f"Disallowed archive member: {name!r}")


def _last_auction(day: str) -> pd.DataFrame:
    """Rebuild the final session from an already recorded, single-day CSV."""
    from src.datahub.auction_tick_repository import AuctionTickRepository
    from src.datahub.models import DataKind, DataRequest
    from src.utils.attack_husky_live import AuctionCollector

    tag = day.replace('-', '')
    request = DataRequest(start=tag, end=tag, frequency='tick', adjust='none')
    with closing(AuctionTickRepository()) as repo:
        result = repo.query(DataKind.TICK, request)
    if result is None or result.data.empty:
        raise FileNotFoundError('missing final auction archive')
    collector = AuctionCollector(day)
    collector.ingest(result.data.rename(columns={'security_id': 'ts_code'}))
    frozen, _ = collector.build_snapshots()
    return frozen


def export_seed(
    raw_data_dir: Path,
    cache_dir: Path,
    sessions: Sequence[str],
    as_of: str,
    output: Path,
    *,
    state_dir: Path | None = None,
    model_cutoff: str | None = None,
    confirmed_empty_st_days: Collection[str] = (),
    min_daily_symbols: int = 3000,
    min_auction_symbols: int = 3000,
    refresh_client: Any | None = None,
) -> str:
    """Validate 120 daily + 20 auction sessions through ``as_of`` and export a clean seed zip.

    Returns the SHA-256 hex digest of ``output``. Never embeds credentials, accounts, or host paths.
    """
    output_path = Path(output)
    if output_path.exists():
        raise FileExistsError(f"Seed archive already exists: {output_path}")

    daily_days, auction_days, pre_history = _validate_calendar(sessions, as_of)
    confirmed_st = {rolling._parse_iso_day(d, label="confirmed_empty_st") for d in confirmed_empty_st_days}
    cached_days = daily_days if refresh_client is None else daily_days[:-1]
    cached_auctions = auction_days if refresh_client is None else auction_days[:-1]
    idx_lookup = _load_index_series(Path(raw_data_dir), cached_days)
    auction_frames = _load_auction_frames(Path(cache_dir), cached_auctions, state_dir=state_dir)

    with TemporaryDirectory(prefix="sbw-seed-") as tmp:
        stage_root = Path(tmp)
        if pre_history:
            rolling.save_calendar(stage_root, pre_history, source="seed")
        if model_cutoff is not None:
            rolling.save_config(stage_root, model_cutoff=model_cutoff, source="seed")

        first_node = rolling.SESSIONS[0]
        if refresh_client is not None:
            auction_frames[as_of] = _last_auction(as_of)
            rolling.update_daily(stage_root, as_of, client=refresh_client, days=[as_of],
                                 min_symbols=min_daily_symbols, confirmed_empty_st_days=list(confirmed_st),
                                 allow_history=as_of < first_node)
        for d in cached_days:
            raw_day = _load_raw_daily_day(
                Path(raw_data_dir),
                d,
                confirmed_empty_st=confirmed_st,
                min_daily_symbols=min_daily_symbols,
            )
            rolling.write_daily_day(
                stage_root,
                d,
                daily=raw_day["daily"],
                daily_basic=raw_day["daily_basic"],
                moneyflow=raw_day["moneyflow"],
                stock_st=raw_day["stock_st"],
                index_close=idx_lookup[d],
                source="seed",
                allow_history=(d < first_node),
                replace=False,
            )

        for d in auction_days:
            rolling.save_auction(
                stage_root,
                d,
                auction_frames[d],
                source="seed",
                complete=True,
                min_symbols=min_auction_symbols,
                allow_history=(d < first_node),
                replace=False,
            )

        _verify_staged_rolling(stage_root, daily_days, auction_days)

        rolling_root = stage_root / "rolling"
        file_entries: dict[str, Path] = {}
        file_hashes: dict[str, str] = {}
        for path in sorted(rolling_root.rglob("*")):
            if path.is_dir():
                continue
            rel = path.relative_to(stage_root).as_posix()
            _check_safe_relpath(rel)
            file_entries[rel] = path
            file_hashes[rel] = file_sha256(path)

        manifest = {
            "schema": SEED_SCHEMA,
            "kind": SEED_KIND,
            "strategy": "M1",
            "as_of": daily_days[-1],
            "daily_days": len(daily_days),
            "daily_start": daily_days[0],
            "daily_end": daily_days[-1],
            "auction_days": len(auction_days),
            "auction_start": auction_days[0],
            "auction_end": auction_days[-1],
            "model_cutoff": rolling._parse_iso_day(model_cutoff, label="model_cutoff")
            if model_cutoff is not None
            else None,
            "files": file_hashes,
        }
        manifest_bytes = (
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode("utf-8")

        with atomic_file(output_path, replace=False, exist_ok=False) as staged_zip:
            with zipfile.ZipFile(staged_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for rel in sorted(file_entries):
                    info = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))
                    zf.writestr(info, file_entries[rel].read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
                m_info = zipfile.ZipInfo(MANIFEST_NAME, date_time=(2026, 1, 1, 0, 0, 0))
                zf.writestr(m_info, manifest_bytes, compress_type=zipfile.ZIP_DEFLATED)

    return file_sha256(output_path)


def _verify_staged_rolling(
    stage_root: Path,
    expected_daily: Sequence[str] | None,
    expected_auction: Sequence[str] | None,
    *,
    as_of: str | None = None,
) -> tuple[list[str], list[str]]:
    target = as_of or (expected_daily[-1] if expected_daily else None)
    if target is None:
        raise ValueError("Missing target as_of date")
    rolling._load_config_model_cutoff(stage_root)
    daily_window, auction_window = rolling._resolve_windows(
        stage_root, target, lookback_days=rolling.LOOKBACK_DAYS
    )
    if len(daily_window) != rolling.LOOKBACK_DAYS:
        raise ValueError(f"Expected {rolling.LOOKBACK_DAYS} daily sessions, got {len(daily_window)}")
    if len(auction_window) != rolling.AUCTION_WINDOW:
        raise ValueError(f"Expected {rolling.AUCTION_WINDOW} auction sessions, got {len(auction_window)}")
    if expected_daily is not None and list(daily_window) != list(expected_daily):
        raise ValueError("Staged daily window does not match expected calendar")
    if expected_auction is not None and list(auction_window) != list(expected_auction):
        raise ValueError("Staged auction window does not match expected calendar")
    for d in daily_window:
        for kind in rolling.DAILY_KINDS:
            rolling._read_verified_partition(stage_root, kind, d)
    for d in auction_window:
        rolling._read_verified_partition(stage_root, rolling.AUCTION_KIND, d)
    return daily_window, auction_window


def receive(root: Path, source: Path, digest: str) -> dict[str, Any]:
    """Safely verify and unpack a seed archive into a brand-new ``<root>/rolling`` directory.

    Refuses to overwrite an existing ``<root>/rolling`` directory, enforces archive digest,
    path-traversal/symlink/size guards, manifest file hashes, and full ``rolling`` verification.
    """
    root = Path(root)
    source = Path(source)
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise ValueError(f"Invalid SHA-256 digest: {digest!r}")
    if source.is_symlink() or not source.is_file():
        raise FileNotFoundError(f"Seed archive missing or invalid: {source}")
    if source.stat().st_size > MAX_ZIP_BYTES:
        raise ValueError("Seed archive exceeds size limit")
    if file_sha256(source) != digest:
        raise ValueError("Seed archive SHA-256 digest mismatch")

    root.mkdir(parents=True, exist_ok=True)
    target = root / "rolling"

    with exclusive_file(root / ".rolling-seed.lock"):
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"Refusing to overwrite existing rolling directory: {target}")

        stage = root / f".rolling-seed-{uuid.uuid4().hex}"
        stage.mkdir()
        try:
            with zipfile.ZipFile(source, "r") as zf:
                infos = zf.infolist()
                names = [i.filename for i in infos]
                if len(names) != len(set(names)):
                    raise ValueError("Duplicate archive member names")
                if MANIFEST_NAME not in names:
                    raise ValueError("Seed archive missing seed_manifest.json")

                total_size = 0
                for info in infos:
                    if info.is_dir():
                        raise ValueError(f"Unexpected directory entry in archive: {info.filename!r}")
                    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                        raise ValueError(f"Symlink entry forbidden in archive: {info.filename!r}")
                    _check_safe_relpath(info.filename)
                    total_size += info.file_size
                    if total_size > MAX_UNPACK_BYTES:
                        raise ValueError("Seed archive exceeds unpacked size limit")

                manifest = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
                if (
                    not isinstance(manifest, dict)
                    or manifest.get("schema") != SEED_SCHEMA
                    or manifest.get("kind") != SEED_KIND
                    or manifest.get("strategy") != "M1"
                    or manifest.get("daily_days") != rolling.LOOKBACK_DAYS
                    or manifest.get("auction_days") != rolling.AUCTION_WINDOW
                    or not isinstance(manifest.get("files"), dict)
                ):
                    raise ValueError("Invalid seed_manifest.json")

                as_of = rolling._parse_iso_day(manifest.get("as_of", ""), label="as_of")
                if manifest.get("daily_end") != as_of or manifest.get("auction_end") != as_of:
                    raise ValueError("Manifest end dates do not match as_of")

                expected_files: dict[str, str] = manifest["files"]
                if set(expected_files) != set(names) - {MANIFEST_NAME}:
                    raise ValueError("Archive members do not match seed_manifest.json")

                for rel, expected_sha in expected_files.items():
                    if not isinstance(expected_sha, str) or not _SHA256_RE.fullmatch(expected_sha):
                        raise ValueError(f"Invalid manifest hash for {rel}")
                    data = zf.read(rel)
                    if hashlib.sha256(data).hexdigest() != expected_sha:
                        raise ValueError(f"Member checksum mismatch: {rel}")
                    dest = stage / _check_safe_relpath(rel)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)

            daily_window, auction_window = _verify_staged_rolling(stage, None, None, as_of=as_of)
            if (
                daily_window[0] != manifest.get("daily_start")
                or auction_window[0] != manifest.get("auction_start")
            ):
                raise ValueError("Verified rolling window bounds do not match manifest")

            if target.exists() or target.is_symlink():
                raise FileExistsError(f"Refusing to overwrite existing rolling directory: {target}")
            (stage / "rolling").rename(target)
            return {
                "as_of": as_of,
                "digest": digest,
                "daily_days": len(daily_window),
                "daily_start": daily_window[0],
                "daily_end": daily_window[-1],
                "auction_days": len(auction_window),
                "auction_start": auction_window[0],
                "auction_end": auction_window[-1],
                "files": len(expected_files),
            }
        finally:
            if stage.exists():
                shutil.rmtree(stage)
