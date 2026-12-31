"""Focused synthetic offline regression tests for build_inputs.py.

Never touches live data, real accounts, Windows hosts, or network APIs.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import zipfile

import lightgbm as lgb
import pandas as pd
import pytest


from deploy.trading.windows import build_inputs as bi
from scripts import attack_husky_milestone_2 as m2
from scripts import attack_husky_paper_book as paper_book
from scripts import attack_husky_rollover as rollover
from src.datahub.duckdb_frames import file_sha256, write_frame
from src.execution_targets import TargetPortfolio, write_targets
from src.utils import attack_husky_live as live
from src.utils import small_cap_live as small_cap


def _write_synthetic_premarket(
    state_dir: Path,
    trade_date: str,
    signal_date: str,
    *,
    prepared_at: str | None = None,
    snapshot_version: int = 22,
    meta_candidate_count: int | None = None,
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    day_tag = trade_date.replace("-", "")
    frame = pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "600000.SH"],
            "date": [pd.Timestamp(trade_date), pd.Timestamp(trade_date)],
            "r1": [0.02, -0.01],
            "prior_matched_57": [1_500_000.0, 2_200_000.0],
        }
    )
    duckdb_path = state_dir / f"premarket_{day_tag}.duckdb"
    write_frame(duckdb_path, frame)
    meta = {
        "strategy_id": live.STRATEGY_ID,
        "trade_date": trade_date,
        "signal_date": signal_date,
        "candidate_count": len(frame) if meta_candidate_count is None else meta_candidate_count,
        "snapshot_version": snapshot_version,
        "premarket_path": str(duckdb_path),
        "prepared_at": prepared_at or f"{trade_date}T08:35:00+08:00",
    }
    (state_dir / f"premarket_{day_tag}.json").write_text(json.dumps(meta), encoding="utf-8")
    return duckdb_path


def _populate_synthetic_models(cache_dir: Path, specs: dict[str, str], year: int) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for key, template in specs.items():
        p = cache_dir / template.format(year=year)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"synthetic-model-{key}-{year}\n", encoding="utf-8")
        paths[key] = p
    frozen_path = cache_dir / "volume" / "frozen.json"
    frozen_path.parent.mkdir(parents=True, exist_ok=True)
    frozen_path.write_text(
        json.dumps({"models": {f"models/{year}/q1.txt": file_sha256(paths["volume"])}}),
        encoding="utf-8",
    )
    return paths


def _verify_zip_contract(zip_path: Path, expected_strategy: str, trade_date: str, signal_date: str) -> dict:
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        assert all("/" not in n and "\\" not in n for n in names), f"non-flat names: {names}"
        assert "manifest.json" in names
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["schema"] == 1
        assert manifest["strategy"] == expected_strategy
        assert manifest["trade_date"] == trade_date
        assert manifest["signal_date"] == signal_date
        other_names = sorted(n for n in names if n != "manifest.json")
        assert sorted(manifest["files"].keys()) == other_names
        for name in other_names:
            assert manifest["files"][name] == hashlib.sha256(zf.read(name)).hexdigest()
        # Ensure zero absolute paths leaked into manifest
        raw_manifest = zf.read("manifest.json").decode("utf-8")
        assert "/tmp/" not in raw_manifest and "/data1/" not in raw_manifest
        return manifest


def test_m1_2026_success_and_flat_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    state_dir = tmp_path / "m1_state"
    paths = _populate_synthetic_models(cache_dir, live.MODEL_SPECS, 2026)
    expected_sha = hashlib.sha256(
        "".join(f"{k}:{file_sha256(paths[k])}\n" for k in sorted(paths)).encode("utf-8")
    ).hexdigest()
    monkeypatch.setattr(paper_book, "MODEL_SHA", expected_sha)
    _write_synthetic_premarket(state_dir, "2026-12-30", "2026-12-29")

    out_zip = tmp_path / "m1_20261230.zip"
    digest = bi.build_inputs("M1", "2026-12-30", out_zip, state_dir=state_dir, cache_dir=cache_dir)
    assert digest == file_sha256(out_zip)

    manifest = _verify_zip_contract(out_zip, "M1", "2026-12-30", "2026-12-29")
    expected_files = {"premarket.parquet", *(f"model_{k}.txt" for k in live.MODEL_SPECS)}
    assert set(manifest["files"]) == expected_files
    assert "model_sell10.txt" in manifest["files"]

    with zipfile.ZipFile(out_zip, "r") as zf:
        pm = pd.read_parquet(io.BytesIO(zf.read("premarket.parquet")))
        assert list(pm["ts_code"]) == ["000001.SZ", "600000.SH"]

    # Must refuse overwriting existing zip
    with pytest.raises(FileExistsError):
        bi.build_inputs("M1", "2026-12-30", out_zip, state_dir=state_dir, cache_dir=cache_dir)


def test_husky_forbids_2026_12_31(tmp_path: Path) -> None:
    for strat in ("M1", "M2"):
        with pytest.raises(ValueError, match="2026-12-31"):
            bi.build_inputs(strat, "2026-12-31", tmp_path / f"{strat}.zip", state_dir=tmp_path, cache_dir=tmp_path)


def test_m1_2027_approved_vs_preview_rejected(tmp_path: Path) -> None:
    state_dir = tmp_path / "m1_2027_state"
    model_dir = state_dir / "models" / "2027"
    paths = _populate_synthetic_models(model_dir, live.MODEL_SPECS, 2027)
    _write_synthetic_premarket(state_dir, "2027-01-04", "2026-12-31")

    def _write_rollover_manifest(*, preview: bool) -> None:
        training = {
            fam: {
                "rows": 100,
                "start": "2022-01-04",
                "last_signal": "2026-12-31" if fam == "sell10" else "2026-12-30",
                "last_label": "2026-12-31",
                "sha256": "0" * 64,
            }
            for fam in rollover.FAMILIES
        }
        manifest = {
            "version": paper_book.VERSION,
            "year": 2027,
            "preview": preview,
            "through": "2026-12-31",
            "training": training,
            "first": rollover.FIRST_SESSION,
            "last": rollover.LAST_SESSION,
            "year_end": rollover.LAST_LABEL,
            "models": {k: file_sha256(paths[k]) for k in sorted(paths)},
            "lightgbm": lgb.__version__,
            "seed": 42,
        }
        (model_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Preview manifest MUST be rejected for 2027 M1
    _write_rollover_manifest(preview=True)
    with pytest.raises(ValueError, match="Unapproved model vintage"):
        bi.build_inputs("M1", "2027-01-04", tmp_path / "m1_preview.zip", state_dir=state_dir)

    # Approved non-preview manifest succeeds
    _write_rollover_manifest(preview=False)
    out_zip = tmp_path / "m1_20270104.zip"
    digest = bi.build_inputs("M1", "2027-01-04", out_zip, state_dir=state_dir)
    assert digest == file_sha256(out_zip)
    manifest = _verify_zip_contract(out_zip, "M1", "2027-01-04", "2026-12-31")
    assert "model_sell10.txt" in manifest["files"]
    assert len(manifest["files"]) == 18


def test_m2_2026_with_extra_models_and_context_time_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    state_dir = tmp_path / "m2_state"
    all_specs = {**live.MODEL_SPECS, **m2.EXTRA}
    paths = _populate_synthetic_models(cache_dir, all_specs, 2026)
    m2_sha = hashlib.sha256(
        "".join(f"{k} {file_sha256(paths[k])}\n" for k in sorted(paths)).encode("utf-8")
    ).hexdigest()
    monkeypatch.setattr(m2, "MODEL_SHA", m2_sha)
    _write_synthetic_premarket(state_dir, "2026-12-30", "2026-12-29")

    dates = pd.DatetimeIndex(["2026-12-25", "2026-12-28", "2026-12-29"], name="date")
    fake_ctx = m2.Context(
        date=pd.Timestamp("2026-12-30"),
        daily_symbols={"600000.SH", "000001.SZ", "300001.SZ"},
        touch=pd.DataFrame({"date": [pd.Timestamp("2026-12-30")], "ts_code": ["000001.SZ"], "touches": [2]}),
        past=pd.DataFrame({"quotes": [4000, 4100, 4050], "breadth": [0.51, 0.48, 0.55]}, index=dates),
        index=pd.Series([5500.0, 5520.5, 5510.25], index=dates, name="close"),
    )
    monkeypatch.setattr(m2, "prepare", lambda raw, sig, day: fake_ctx)

    out_zip = tmp_path / "m2_20261230.zip"
    digest = bi.build_inputs(
        "M2", "2026-12-30", out_zip, state_dir=state_dir, cache_dir=cache_dir, raw_data_dir=tmp_path / "raw"
    )
    assert digest == file_sha256(out_zip)

    manifest = _verify_zip_contract(out_zip, "M2", "2026-12-30", "2026-12-29")
    expected_files = {
        "premarket.parquet",
        "touch.parquet",
        "past.parquet",
        "index.parquet",
        "universe.json",
        *(f"model_{k}.txt" for k in all_specs),
    }
    assert set(manifest["files"]) == expected_files
    assert "model_sell10.txt" in manifest["files"]
    assert "model_delta.txt" in manifest["files"] and "model_value.txt" in manifest["files"]

    with zipfile.ZipFile(out_zip, "r") as zf:
        past_df = pd.read_parquet(io.BytesIO(zf.read("past.parquet")))
        idx_df = pd.read_parquet(io.BytesIO(zf.read("index.parquet")))
        universe = json.loads(zf.read("universe.json").decode("utf-8"))

        assert isinstance(past_df.index, pd.DatetimeIndex)
        pd.testing.assert_index_equal(past_df.index, dates)
        assert isinstance(idx_df.index, pd.DatetimeIndex)
        pd.testing.assert_index_equal(idx_df.index, dates)
        assert list(idx_df.columns) == ["close"]
        assert universe == ["000001.SZ", "300001.SZ", "600000.SH"]

    fake_ctx.touch.loc[:, "date"] = pd.Timestamp("2026-12-18")
    with pytest.raises(ValueError, match="touch date mismatch"):
        bi.build_inputs("M2", "2026-12-30", tmp_path / "wrong.zip", state_dir=state_dir,
                        cache_dir=cache_dir, raw_data_dir=tmp_path / "raw")


def test_premarket_rejects_bad_count_and_post_open_timestamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    state_dir = tmp_path / "m1_bad"
    paths = _populate_synthetic_models(cache_dir, live.MODEL_SPECS, 2026)
    expected_sha = hashlib.sha256(
        "".join(f"{k}:{file_sha256(paths[k])}\n" for k in sorted(paths)).encode("utf-8")
    ).hexdigest()
    monkeypatch.setattr(paper_book, "MODEL_SHA", expected_sha)

    # Wrong candidate_count
    _write_synthetic_premarket(state_dir, "2026-12-30", "2026-12-29", meta_candidate_count=99)
    with pytest.raises(ValueError, match="candidate_count mismatch"):
        bi.build_inputs("M1", "2026-12-30", tmp_path / "bad_cnt.zip", state_dir=state_dir, cache_dir=cache_dir)

    # Post-auction timestamp (>= 09:25:00)
    _write_synthetic_premarket(state_dir, "2026-12-30", "2026-12-29", prepared_at="2026-12-30T09:31:00+08:00")
    with pytest.raises(ValueError, match="outside valid premarket window"):
        bi.build_inputs("M1", "2026-12-30", tmp_path / "bad_time.zip", state_dir=state_dir, cache_dir=cache_dir)


def test_small_cap_nonempty_and_empty_all_cash_portfolio(tmp_path: Path) -> None:
    state_dir = tmp_path / "sc_state"
    state_dir.mkdir()
    premarket_ts = datetime.fromisoformat("2026-12-30T08:30:00+08:00").timestamp()

    # 1) Non-empty portfolio
    p1 = TargetPortfolio(
        strategy_id=small_cap.STRATEGY_ID,
        signal_date="2026-12-29",
        trade_date="2026-12-30",
        weights={"000001.SZ": 0.4, "600000.SH": 0.6},
    )
    t1_path = state_dir / "targets_20261230.csv"
    write_targets([p1], t1_path)
    os.utime(t1_path, (premarket_ts, premarket_ts))
    (state_dir / "signal_20261230.json").write_text(
        json.dumps(
            {
                "strategy_id": small_cap.STRATEGY_ID,
                "signal_date": "2026-12-29",
                "trade_date": "2026-12-30",
                "target_position_count": 2,
            }
        ),
        encoding="utf-8",
    )

    out1 = tmp_path / "sc_nonempty.zip"
    digest1 = bi.build_inputs("SmallCap", "2026-12-30", out1, state_dir=state_dir)
    assert digest1 == file_sha256(out1)
    manifest1 = _verify_zip_contract(out1, "SmallCap", "2026-12-30", "2026-12-29")
    assert set(manifest1["files"]) == {"targets.json"}
    with zipfile.ZipFile(out1, "r") as zf:
        assert json.loads(zf.read("targets.json").decode("utf-8")) == {"000001.SZ": 0.4, "600000.SH": 0.6}

    # 2) Empty (all-cash) portfolio
    premarket_ts2 = datetime.fromisoformat("2026-12-31T08:30:00+08:00").timestamp()
    p2 = TargetPortfolio(
        strategy_id=small_cap.STRATEGY_ID,
        signal_date="2026-12-30",
        trade_date="2026-12-31",
        weights={},
    )
    t2_path = state_dir / "targets_20261231.csv"
    write_targets([p2], t2_path)
    os.utime(t2_path, (premarket_ts2, premarket_ts2))

    out2 = tmp_path / "sc_empty.zip"
    digest2 = bi.build_inputs("SmallCap", "2026-12-31", out2, state_dir=state_dir)
    assert digest2 == file_sha256(out2)
    manifest2 = _verify_zip_contract(out2, "SmallCap", "2026-12-31", "2026-12-30")
    assert set(manifest2["files"]) == {"targets.json"}
    with zipfile.ZipFile(out2, "r") as zf:
        assert json.loads(zf.read("targets.json").decode("utf-8")) == {}


def test_cli_stdout_sha256_and_negative_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1) CLI prints exact zip sha256 on stdout
    state_dir = tmp_path / "cli_sc"
    state_dir.mkdir()
    premarket_ts = datetime.fromisoformat("2026-12-30T08:30:00+08:00").timestamp()
    p = TargetPortfolio(
        strategy_id=small_cap.STRATEGY_ID,
        signal_date="2026-12-29",
        trade_date="2026-12-30",
        weights={"000001.SZ": 0.5},
    )
    t_path = state_dir / "targets_20261230.csv"
    write_targets([p], t_path)
    os.utime(t_path, (premarket_ts, premarket_ts))
    monkeypatch.setattr(small_cap, "DEFAULT_STATE_DIR", state_dir)

    out_zip = tmp_path / "cli_out.zip"
    rc = bi.main(["--strategy", "SmallCap", "--day", "2026-12-30", "--output", str(out_zip)])
    assert rc == 0
    printed = capsys.readouterr().out.strip()
    assert len(printed) == 64 and printed == file_sha256(out_zip)

    # 2) SmallCap rejects post-open mtime and missing dated targets (no targets_latest fallback)
    post_open_ts = datetime.fromisoformat("2026-12-30T09:35:00+08:00").timestamp()
    os.utime(t_path, (post_open_ts, post_open_ts))
    with pytest.raises(ValueError, match="outside valid premarket window"):
        bi.build_inputs("SmallCap", "2026-12-30", tmp_path / "late.zip", state_dir=state_dir)

    write_targets([p], state_dir / "targets_latest.csv")
    t_path.unlink()
    with pytest.raises(FileNotFoundError):
        bi.build_inputs("SmallCap", "2026-12-30", tmp_path / "missing_dated.zip", state_dir=state_dir)

    # 3) M2 rejects a missing annual bundle instead of silently using the 2026 files.
    with pytest.raises(FileNotFoundError, match="manifest.json"):
        bi.build_inputs("M2", "2027-01-04", tmp_path / "m2_2027.zip", state_dir=tmp_path, cache_dir=tmp_path)

