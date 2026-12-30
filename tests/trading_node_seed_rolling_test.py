"""Offline synthetic tests for Linux M1 rolling seed export and Acer safe receive."""

from __future__ import annotations

from datetime import date, timedelta
import json
from pathlib import Path
import shutil
import zipfile

import numpy as np
import pandas as pd
import pytest

from deploy.trading.windows import rolling, seed_rolling
from deploy.trading.windows.node_inputs import SESSIONS
from src.datahub.duckdb_frames import file_sha256, write_frame


SYMBOLS: tuple[str, ...] = (
    "000001.SZ", "000002.SZ", "000063.SZ", "000333.SZ", "000651.SZ", "000858.SZ",
    "002027.SZ", "002230.SZ", "002415.SZ", "002594.SZ", "300015.SZ", "300059.SZ",
    "300124.SZ", "300750.SZ", "600000.SH", "600030.SH", "600036.SH", "600276.SH",
    "600519.SH", "601318.SH", "601899.SH", "688008.SH", "688111.SH", "688981.SH",
)


def _history_weekdays(before_iso: str, count: int) -> list[str]:
    cur = date.fromisoformat(before_iso) - timedelta(days=1)
    out: list[str] = []
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur -= timedelta(days=1)
    return list(reversed(out))


@pytest.fixture(scope="module")
def synthetic_linux_env(tmp_path_factory: pytest.TempPathFactory):
    """Build synthetic Linux raw_data_dir + cache_dir covering 120 sessions through 2027-01-04."""
    base = tmp_path_factory.mktemp("linux_seed")
    raw_dir = base / "raw_data"
    cache_dir = base / "cache"
    as_of = SESSIONS[4]  # "2027-01-04"
    sessions_prefix = list(SESSIONS[:5])  # 2026-12-28 .. 2027-01-04
    pre_days = _history_weekdays(SESSIONS[0], rolling.LOOKBACK_DAYS - len(sessions_prefix))
    sessions = pre_days + sessions_prefix
    assert len(sessions) == 120

    rng = np.random.default_rng(20261230)
    n_days, n_syms = len(sessions), len(SYMBOLS)
    cur = np.linspace(12.0, 65.0, n_syms)
    idx_cur = 5800.0
    idx_rows = []
    archive_2026_parts = []

    for i, d in enumerate(sessions):
        tag = d.replace("-", "")
        rets = rng.normal(0.001, 0.018, size=n_syms)
        if i >= n_days - 10:
            if i == n_days - 5:
                rets[12:20] = 0.085
            elif i == n_days - 4:
                rets[12:20] = 0.06
            elif i in (n_days - 2, n_days - 1):
                rets[12:20] = -0.025
        prev = cur.copy()
        nxt = np.maximum(2.0, np.round(prev * (1.0 + rets), 2))
        opens = np.maximum(2.0, np.round(prev * (1.0 + rng.normal(0.0, 0.005, size=n_syms)), 2))
        highs = np.round(np.maximum(opens, nxt) * 1.015, 2)
        lows = np.round(np.minimum(opens, nxt) * 0.988, 2)
        amt = np.round(np.linspace(5e4, 8e5, n_syms) * (1.5 if i >= n_days - 4 else 1.0), 2)
        vol = np.round(amt * 10.0 / nxt, 2)
        turn = np.round(np.linspace(1.5, 10.0, n_syms), 3)
        mv = np.round(np.linspace(2e5, 8e6, n_syms), 2)
        cur = nxt

        idx_cur = round(idx_cur * (1.0 + float(rng.normal(0.0005, 0.007))), 2)
        idx_rows.append({"ts_code": "000905.SH", "trade_date": tag, "close": idx_cur})

        write_frame(
            raw_dir / "raw" / "daily" / f"{tag}.duckdb",
            pd.DataFrame({
                "ts_code": list(SYMBOLS), "trade_date": tag,
                "open": opens, "high": highs, "low": lows, "close": nxt, "pre_close": prev,
                "vol": vol, "amount": amt,
            }),
        )
        write_frame(
            raw_dir / "raw" / "daily_basic" / f"{tag}.duckdb",
            pd.DataFrame({
                "ts_code": list(SYMBOLS), "trade_date": tag,
                "turnover_rate": turn, "circ_mv": mv, "free_share": np.round(mv / nxt * 0.7, 2),
                "turnover_rate_f": np.round(turn * 1.1, 3), "pe_ttm": np.linspace(12.0, 40.0, n_syms),
            }),
        )
        write_frame(
            raw_dir / "raw" / "moneyflow" / f"{tag}.duckdb",
            pd.DataFrame({
                "ts_code": list(SYMBOLS), "trade_date": tag,
                "buy_lg_amount": amt * 0.25, "buy_elg_amount": amt * 0.15,
                "sell_lg_amount": amt * 0.20, "sell_elg_amount": amt * 0.10,
                "net_mf_amount": amt * 0.10,
            }),
        )

        # Mix ST scenarios: 2026-12-30 confirmed via metadata, 2026-12-31 confirmed via arg, others have 1 ST stock
        if d == "2026-12-30":
            write_frame(
                raw_dir / "raw" / "stock_st" / f"{tag}.duckdb",
                pd.DataFrame({"ts_code": pd.Series(dtype="object"), "trade_date": pd.Series(dtype="object")}),
                metadata={"empty_confirmed": True},
            )
        elif d == "2026-12-31":
            write_frame(
                raw_dir / "raw" / "stock_st" / f"{tag}.duckdb",
                pd.DataFrame({"ts_code": pd.Series(dtype="object"), "trade_date": pd.Series(dtype="object")}),
            )
        else:
            write_frame(
                raw_dir / "raw" / "stock_st" / f"{tag}.duckdb",
                pd.DataFrame({"ts_code": [SYMBOLS[0]], "trade_date": [tag]}),
            )

        if i >= n_days - rolling.AUCTION_WINDOW:
            auc_df = pd.DataFrame({
                "date": pd.Timestamp(d).normalize(),
                "ts_code": list(SYMBOLS),
                "lastbase": prev,
                "bid_size1base": np.full(n_syms, 90.0),
                "last54": np.round(prev * 1.004, 2),
                "bid_size154": np.full(n_syms, 110.0 + i),
                "last57": np.round(prev * 1.006, 2),
                "bid_size157": np.full(n_syms, 130.0 + i),
            })
            if d.startswith("2026"):
                archive_2026_parts.append(auc_df)
            else:
                hist_dir = cache_dir / "r22" / "auction_history"
                write_frame(hist_dir / f"{tag}.duckdb", auc_df)
                (hist_dir / f"{tag}.meta.json").write_text(
                    json.dumps({"complete": True, "symbols": n_syms}), encoding="utf-8"
                )

    write_frame(raw_dir / "reference" / "index_000905.SH.duckdb", pd.DataFrame(idx_rows))
    write_frame(cache_dir / "auction2026.duckdb", pd.concat(archive_2026_parts, ignore_index=True))

    zip_path = base / "m1-seed.zip"
    digest = seed_rolling.export_seed(
        raw_dir,
        cache_dir,
        sessions,
        as_of,
        zip_path,
        model_cutoff="2027-12-31",
        confirmed_empty_st_days=("2026-12-31",),
        min_daily_symbols=len(SYMBOLS),
        min_auction_symbols=len(SYMBOLS),
    )
    return base, raw_dir, cache_dir, sessions, as_of, zip_path, digest


def test_export_receive_and_prepare_end_to_end(synthetic_linux_env, tmp_path: Path) -> None:
    """Exported zip has zero host paths/secrets, safely unpacks on Acer, and feeds rolling.prepare."""
    base, raw_dir, cache_dir, _, as_of, zip_path, digest = synthetic_linux_env
    assert len(digest) == 64

    # Hygiene check: no absolute paths, credentials, or account identifiers inside any JSON in the zip
    forbidden = (str(base), str(raw_dir), str(cache_dir), "/tmp/", "/home/", "token", "password", "account")
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        assert seed_rolling.MANIFEST_NAME in names
        for name in names:
            assert not name.startswith("/") and ".." not in name and "\\" not in name
            if name.endswith(".json"):
                text = zf.read(name).decode("utf-8")
                for bad in forbidden:
                    assert bad not in text, f"Forbidden token {bad!r} leaked in {name}"

    acer_root = tmp_path / "acer-node"
    receipt = seed_rolling.receive(acer_root, zip_path, digest)
    assert receipt["as_of"] == as_of
    assert receipt["daily_days"] == 120
    assert receipt["auction_days"] == 20
    assert (acer_root / "rolling").is_dir()

    # Immediately run M1 prepare for next trading day (2027-01-05)
    cand = rolling.prepare(acer_root, "2027-01-05")
    assert not cand.empty
    assert pd.to_datetime(cand["date"]).dt.strftime("%Y-%m-%d").eq("2027-01-05").all()
    assert cand["prior_matched_54"].notna().all()
    assert cand["prior_matched_57"].notna().all()

    # Build an independent reference from the same synthetic Linux DuckDB tables.
    # An empty symbols tuple keeps the lookup inside the synthetic caches.
    from src.utils import attack_husky_live as live
    daily, index = live._load_trailing_daily_frames(raw_dir, as_of)
    medians = live._load_prior_auction_medians(
        '2027-01-05', cache_dir=cache_dir, state_dir=tmp_path / 'empty', calendar=index.index,
    )
    reference = live.build_premarket_candidates(
        daily, index, trade_date='2027-01-05', prior_medians=medians,
    )
    pd.testing.assert_frame_equal(cand.reset_index(drop=True), reference.reset_index(drop=True),
                                  check_dtype=False, atol=1e-10, rtol=1e-10)


def test_export_rejects_unconfirmed_empty_st_missing_coverage_and_wrong_date(
    synthetic_linux_env, tmp_path: Path
) -> None:
    """Export fails closed on unconfirmed empty ST, missing partition, low coverage, wrong date, or short calendar."""
    _, raw_dir, cache_dir, sessions, as_of, _, _ = synthetic_linux_env

    def synthetic_export(*args, **kwargs):
        kwargs.setdefault('min_daily_symbols', len(SYMBOLS))
        kwargs.setdefault('min_auction_symbols', len(SYMBOLS))
        return seed_rolling.export_seed(*args, **kwargs)

    # 1. Unconfirmed empty ST (2026-12-31 without confirmed_empty_st_days) -> rejected
    with pytest.raises(ValueError, match="Unconfirmed empty raw stock_st"):
        synthetic_export(raw_dir, cache_dir, sessions, as_of, tmp_path / "s1.zip")

    # 2. Coverage too low -> rejected
    with pytest.raises(ValueError, match="coverage insufficient"):
        synthetic_export(
            raw_dir, cache_dir, sessions, as_of, tmp_path / "s2.zip",
            confirmed_empty_st_days=("2026-12-31",), min_daily_symbols=len(SYMBOLS) + 1,
        )

    # 3. Short calendar (< 120 sessions) -> rejected
    with pytest.raises(ValueError, match="need 120"):
        synthetic_export(
            raw_dir, cache_dir, sessions[-100:], as_of, tmp_path / "s3.zip",
            confirmed_empty_st_days=("2026-12-31",),
        )

    # 4. Mutate cloned raw/cache to test missing partition, wrong date, and incomplete auction
    raw_copy = tmp_path / "raw_copy"
    cache_copy = tmp_path / "cache_copy"
    shutil.copytree(raw_dir, raw_copy)
    shutil.copytree(cache_dir, cache_copy)

    # Missing daily partition
    daily_file = raw_copy / "raw" / "moneyflow" / "20270104.duckdb"
    daily_backup = daily_file.read_bytes()
    daily_file.unlink()
    with pytest.raises(FileNotFoundError, match="moneyflow"):
        synthetic_export(
            raw_copy, cache_copy, sessions, as_of, tmp_path / "s4.zip",
            confirmed_empty_st_days=("2026-12-31",),
        )
    daily_file.write_bytes(daily_backup)

    # Wrong trade_date inside raw/daily/20270104.duckdb
    d_path = raw_copy / "raw" / "daily" / "20270104.duckdb"
    d_backup = d_path.read_bytes()
    bad_df = pd.read_parquet(d_path) if d_path.suffix == ".parquet" else seed_rolling.read_frame(d_path)
    bad_df["trade_date"] = "20261231"
    write_frame(d_path, bad_df)
    with pytest.raises(ValueError, match="wrong trade_date"):
        synthetic_export(
            raw_copy, cache_copy, sessions, as_of, tmp_path / "s5.zip",
            confirmed_empty_st_days=("2026-12-31",),
        )
    d_path.write_bytes(d_backup)

    # Incomplete auction meta -> rejected
    auc_meta = cache_copy / "r22" / "auction_history" / "20270104.meta.json"
    auc_meta.write_text(json.dumps({"complete": False}), encoding="utf-8")
    with pytest.raises(ValueError, match="Incomplete auction"):
        synthetic_export(
            raw_copy, cache_copy, sessions, as_of, tmp_path / "s6.zip",
            confirmed_empty_st_days=("2026-12-31",),
        )


def test_receive_refuses_overwrite_bad_digest_tampering_and_traversal(
    synthetic_linux_env, tmp_path: Path
) -> None:
    """receive() refuses to overwrite existing rolling/, rejects wrong digest, tampered member, or path traversal."""
    _, _, _, _, _, zip_path, digest = synthetic_linux_env

    # 1. Refuses to overwrite existing <root>/rolling
    existing_root = tmp_path / "existing"
    sentinel = existing_root / "rolling" / "sentinel.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        seed_rolling.receive(existing_root, zip_path, digest)
    assert sentinel.read_text(encoding="utf-8") == "keep"

    # 2. Wrong digest -> rejected and leaves no rolling/
    bad_root = tmp_path / "bad_digest"
    with pytest.raises(ValueError, match="digest mismatch"):
        seed_rolling.receive(bad_root, zip_path, "0" * 64)
    assert not (bad_root / "rolling").exists()

    # 3. Tampered member inside re-hashed zip -> manifest checksum mismatch, cleans stage
    tampered_zip = tmp_path / "tampered.zip"
    with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(tampered_zip, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "rolling/daily/20270104.parquet":
                data = data[:-1] + bytes([data[-1] ^ 0xFF])
            zout.writestr(info, data)
    tampered_root = tmp_path / "tampered_root"
    with pytest.raises(ValueError, match="Member checksum mismatch"):
        seed_rolling.receive(tampered_root, tampered_zip, file_sha256(tampered_zip))
    assert not (tampered_root / "rolling").exists()

    # 4. Path traversal entry -> rejected before unpacking
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(evil_zip, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info, zin.read(info.filename))
        zout.writestr("../escape.txt", b"boom")
    evil_root = tmp_path / "evil_root"
    with pytest.raises(ValueError, match="Unsafe archive"):
        seed_rolling.receive(evil_root, evil_zip, file_sha256(evil_zip))
    assert not (evil_root / "rolling").exists()
