"""Synthetic tests for 2027 V2_vol50 shadow / dual-track paper trading."""

from __future__ import annotations

import fcntl
import json
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from scripts import attack_husky_daily as daily
from scripts import attack_husky_paper as paper
from scripts import attack_husky_rollover as roll
from scripts import attack_husky_shadow as shadow
from scripts.attack_husky_execution import PortfolioState
from src.utils import attack_husky_live as live


def _make_shortlist(day: str = "2027-01-04", *, include_deep: bool = True) -> pd.DataFrame:
    rows = [
        {
            "date": pd.Timestamp(day),
            "ts_code": f"00000{i}.SZ",
            "star": False,
            "slot": i,
            "payoff": 0.015 - i * 0.001,
            "volatility": 0.02 if i != 2 else 0.04,
            "pred_night": 0.0,
            "pred_downside": 0.0,
            "deep_ret": np.nan,
            "deep_sweet_ret": np.nan,
            "limit": 11.0,
            "pred_price": 10.0,
            "indicative": 9.8,
            "hit_prob": prob,
        }
        for i, prob in enumerate([0.10, 0.20, 0.20, 0.40, 0.05, 0.30], start=1)
    ]
    if include_deep:
        rows.append(
            {
                "date": pd.Timestamp(day),
                "ts_code": "688888.SH",
                "star": True,
                "slot": -11,
                "payoff": 0.020,
                "volatility": 0.03,
                "pred_night": 0.0,
                "pred_downside": 0.0,
                "deep_ret": 0.02,
                "deep_sweet_ret": 0.02,
                "limit": 11.0,
                "pred_price": 10.0,
                "indicative": 9.0,
                "hit_prob": np.nan,
            }
        )
    return pd.DataFrame(rows)


def _fake_base_build(directory, root, days, next_days, cutoff, preview):
    hashes = {}
    for key, filename in roll.model_paths(directory).items():
        filename.parent.mkdir(parents=True, exist_ok=True)
        filename.write_text(key, encoding="utf-8")
        hashes[key] = roll.file_sha256(filename)
    manifest = {
        "version": roll.VERSION,
        "year": 2027,
        "preview": preview,
        "first": roll.FIRST_SESSION,
        "last": roll.LAST_SESSION,
        "year_end": roll.LAST_LABEL,
        "through": str(cutoff.date()),
        "training": {
            name: {"rows": 20, "last_signal": "2026-12-30", "last_label": str(cutoff.date())}
            for name in roll.FAMILIES
        },
        "models": hashes,
        "lightgbm": roll.lgb.__version__,
        "seed": 42,
    }
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _fake_hit_build(directory, base_root, days, next_days, cutoff, preview):
    out = shadow.hit_model_path(directory)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("synthetic-hit-model", encoding="utf-8")
    manifest = {
        "version": shadow.VERSION,
        "base_version": roll.VERSION,
        "year": 2027,
        "tilt": shadow.TILT,
        "preview": preview,
        "first": shadow.FIRST_SESSION,
        "last": shadow.LAST_SESSION,
        "year_end": shadow.LAST_LABEL,
        "through": str(cutoff.date()),
        "features_sha256": shadow._features_sha256(),
        "training": {
            "hit": {
                "rows": 100,
                "years": shadow.EXPECTED_TRAIN_YEARS,
                "hit_rate": 0.02,
                "start": "2022-01-04",
                "last_signal": str(cutoff.date()),
                "last_label": str(cutoff.date()),
                "sha256": "0" * 64,
            }
        },
        "models": {"hit": shadow.file_sha256(out)},
        "lightgbm": shadow.lgb.__version__,
        "seed": 42,
        "num_boost_round": shadow.HIT_BOOST_ROUNDS,
    }
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.fixture
def calendar_client():
    dates = pd.date_range("2026-01-01", "2027-12-31")
    mock = Mock()
    mock.query.return_value = pd.DataFrame(
        {"trade_date": dates, "is_open": ((dates.weekday < 5) & (dates != "2027-01-01")).astype(int)}
    )
    return mock


def test_apply_v2_vol50_weights_exact_math_ties_cap_and_deep_neutral():
    shortlist = pd.DataFrame(
        {
            "date": pd.Timestamp("2027-01-04"),
            "ts_code": ["A", "B", "C", "D"],
            "slot": [1, 2, 3, 4],
            "volatility": [0.02, 0.02, 0.02, 0.02],
            "hit_prob": [0.1, 0.2, 0.2, 0.4],
            "limit": [10.15, 10.15, 10.15, 10.15],
        }
    )
    picks = shortlist.copy()
    picks["position"] = [1, 2, 3, 4]
    picks["budget_fraction"] = 0.25

    res = live.apply_v2_vol50_weights(picks, shortlist, tilt=0.50)
    np.testing.assert_allclose(res["budget_fraction"].to_numpy(), [0.15625, 0.25, 0.25, 0.34], atol=1e-12)
    assert res["budget_fraction"].sum() == pytest.approx(0.99625)
    assert res["limit"].tolist() == [10.15] * 4

    full = _make_shortlist("2027-01-04", include_deep=True)
    state = PortfolioState(paper.CAPITAL, paper.CAPITAL)
    base_picks = paper.instructions(full, state)
    v2_picks = shadow.shadow_instructions(full, state)

    assert base_picks["ts_code"].tolist() == v2_picks["ts_code"].tolist()
    assert base_picks["slot"].tolist() == v2_picks["slot"].tolist()
    assert base_picks["limit"].tolist() == v2_picks["limit"].tolist()
    assert v2_picks["slot"].iloc[-1] == -11
    assert pd.isna(v2_picks["hit_prob"].iloc[-1])

    expected_raw = np.array([50 * 0.75, 25 * 1.0, 50 * 1.0, 50 * (1 + 0.5 * (11 / 6 - 1)), (1 / 0.03) * 1.0])
    expected_bf = np.minimum(expected_raw / expected_raw.sum(), 0.34)
    np.testing.assert_allclose(v2_picks["budget_fraction"].to_numpy(), expected_bf, atol=1e-12)


def test_apply_v2_vol50_weights_fails_closed_on_missing_duplicate_or_oob():
    shortlist = _make_shortlist("2027-01-04", include_deep=False)
    picks = shortlist.head(4).assign(position=[1, 2, 3, 4], budget_fraction=0.25)

    with pytest.raises(ValueError, match="hit_prob"):
        live.apply_v2_vol50_weights(picks, shortlist.drop(columns=["hit_prob"]))

    bad_oob = shortlist.copy()
    bad_oob.loc[0, "hit_prob"] = 1.2
    with pytest.raises(ValueError, match="越界"):
        live.apply_v2_vol50_weights(picks, bad_oob)

    bad_dup = pd.concat([shortlist, shortlist.iloc[[0]]], ignore_index=True)
    with pytest.raises(ValueError, match="重复"):
        live.apply_v2_vol50_weights(picks, bad_dup)


def test_hit_rollover_coverage_bounds_archive_cutoff_and_readonly_status(tmp_path, monkeypatch, calendar_client):
    base_root = tmp_path / "base"
    shadow_root = tmp_path / "shadow"
    monkeypatch.setattr(roll, "build", _fake_base_build)
    monkeypatch.setattr(shadow, "build_hit", _fake_hit_build)

    preview = shadow.train_hit(shadow_root, base_root, calendar_client, "2026-12-18", preview=True)
    assert not shadow.hit_active(shadow_root, shadow.FIRST_SESSION)
    with pytest.raises(ValueError, match="vintage"):
        shadow.hit_metadata(preview)

    mpath = preview / "manifest.json"
    bad = json.loads(mpath.read_text(encoding="utf-8"))
    bad["training"]["hit"]["start"] = "2021-01-04"
    bad["training"]["hit"]["years"] = [2021, 2023, 2024, 2025, 2026]
    mpath.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError, match="coverage"):
        shadow.hit_metadata(preview, preview=True)

    def fake_hist(year):
        d = pd.Timestamp(f"{year}-11-27") if year == 2026 else pd.Timestamp(f"{year}-06-01")
        row = {"date": d, "ts_code": "000001.SZ", "hit": 1}
        for col in shadow.FEATURES:
            row[col] = 0.0
        return pd.DataFrame([row])

    monkeypatch.setattr(shadow, "_history_hit_frame", fake_hist)
    sample = shadow.hit_samples(base_root, pd.DatetimeIndex(["2026-11-27"]), pd.Timestamp("2026-11-27"))
    assert sorted(sample["date"].dt.year.unique().tolist()) == shadow.EXPECTED_TRAIN_YEARS

    bundle = shadow.train_hit(shadow_root, base_root, calendar_client, shadow.LAST_LABEL)
    roll.train(base_root, calendar_client, roll.LAST_LABEL)
    st = shadow.read_status(shadow_root, base_root)
    assert st["dual_track_ready"] is True
    assert not (shadow_root / "paired_summary.json").exists()

    shadow.hit_model_path(bundle).write_text("tampered", encoding="utf-8")
    st_bad = shadow.read_status(shadow_root, base_root)
    assert st_bad["hit_model_2027_ready"] is False
    assert st_bad["dual_track_ready"] is False
    assert "hash" in (st_bad["hit_model_2027_error"] or "")


def test_freeze_attestation_cutoffs_tamper_rejection_idempotence_and_t1_sell(tmp_path, monkeypatch, calendar_client):
    base_root = tmp_path / "base"
    shadow_root = tmp_path / "shadow"
    monkeypatch.setattr(roll, "build", _fake_base_build)
    monkeypatch.setattr(shadow, "build_hit", _fake_hit_build)
    roll.train(base_root, calendar_client, roll.LAST_LABEL)
    shadow.train_hit(shadow_root, base_root, calendar_client, shadow.LAST_LABEL)

    day1 = "2027-01-04"
    prev1 = "2026-12-31"
    pool1 = _make_shortlist(day1, include_deep=True)
    pm_ok = pd.DataFrame({"date": [pd.Timestamp(day1)], "ts_code": ["000001.SZ"], "signal_day": [prev1]})
    fr_ok = pd.DataFrame({"ts_code": ["000001.SZ"], "md_time54": [92454000], "md_time57": [92457000]})
    pa_ok = pd.DataFrame({"date": [pd.Timestamp(day1)], "ts_code": ["000001.SZ"]})

    # Reject wrong date, md_time54 > 92454000, md_time57 > 92457000, negative/NaN/non-numeric timestamps, invalid source
    with pytest.raises(ValueError, match="date mismatch"):
        shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok.assign(date=pd.Timestamp("2027-01-05")), fr_ok, pa_ok)
    with pytest.raises(ValueError, match="out of"):
        shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok.assign(md_time54=92457000), pa_ok)
    with pytest.raises(ValueError, match="out of"):
        shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok.assign(md_time57=92500000), pa_ok)
    with pytest.raises(ValueError, match="out of"):
        shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok.assign(md_time57=-1), pa_ok)
    with pytest.raises(ValueError, match="Missing md_time57"):
        shadow.freeze_decision(
            shadow_root, base_root, day1, prev1, pm_ok, fr_ok.assign(last57=10.0, md_time57=np.nan), pa_ok
        )
    with pytest.raises(ValueError, match="non-numeric"):
        shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok.assign(md_time57="bad_ts"), pa_ok)
    with pytest.raises(ValueError, match="source"):
        shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok, pa_ok, source="debug")

    load_base_mock = Mock(return_value={"volume": "verified_2027"})
    load_hit_mock = Mock(return_value="verified_hit_2027")
    monkeypatch.setattr(roll, "load_models", load_base_mock)
    monkeypatch.setattr(shadow, "load_hit_model", load_hit_mock)
    monkeypatch.setattr(live, "score_auction_shortlist", lambda pm, fr, pa, models: pool1.copy())

    # Missing base auction evidence MUST block shadow freeze (no nullable evidence digest)
    with pytest.raises(ValueError, match="Missing verified base auction evidence"):
        shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok, pa_ok, source="daily")

    # Prepare immutable daily auction_frozen.json evidence
    ev_dir = base_root / "runs" / "20270104"
    ev_dir.mkdir(parents=True)
    (ev_dir / "auction_frozen.json").write_text(
        json.dumps({"trade_date": day1, "status": "ok", "picks_count": 5, "planned_count": 5}), encoding="utf-8"
    )

    msg = shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok, pa_ok, source="daily")
    assert "影子委托 5 笔" in msg
    load_base_mock.assert_called_once()
    load_hit_mock.assert_called_once()
    # Repeated freeze with same source passes; conflicting source is rejected
    assert shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok, pa_ok, source="daily") == "影子竞价已冻结"
    with pytest.raises(ValueError, match="different source"):
        shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok, pa_ok, source="paper")

    # Deleting decision.parquet while other freeze artifacts remain MUST raise partial-freeze error (NOT settle as 1M cash!)
    dec_path = shadow_root / day1 / "decision.parquet"
    dec_bytes = dec_path.read_bytes()
    dec_path.unlink()
    with pytest.raises(ValueError, match="Partial or corrupted shadow freeze"):
        shadow.settle_shadow_day(shadow_root, base_root, day1, prev1)
    with pytest.raises(ValueError, match="Partial or corrupted shadow freeze"):
        shadow.freeze_decision(shadow_root, base_root, day1, prev1, pm_ok, fr_ok, pa_ok, source="daily")
    dec_path.write_bytes(dec_bytes)

    meta_path = shadow_root / day1 / "decision_meta.json"
    orig_meta = meta_path.read_text(encoding="utf-8")
    meta = json.loads(orig_meta)
    assert meta["previous"] == prev1 and meta["source"] == "daily"
    assert len(meta["path_sha256"]) == 64 and len(meta["decision_sha256"]) == 64
    assert len(meta["base_evidence_sha256"]) == 64

    # Equal-length fake input digest OR null base evidence OR changing source daily -> paper MUST be rejected at settle time
    for field in ("premarket_sha256", "frozen_sha256", "path_sha256"):
        meta_path.write_text(json.dumps(dict(meta, **{field: "f" * 64})), encoding="utf-8")
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            shadow.settle_shadow_day(shadow_root, base_root, day1, prev1)
    meta_path.write_text(json.dumps(dict(meta, base_evidence_sha256=None)), encoding="utf-8")
    with pytest.raises(ValueError, match="base source evidence SHA-256 mismatch"):
        shadow.settle_shadow_day(shadow_root, base_root, day1, prev1)
    meta_path.write_text(json.dumps(dict(meta, source="paper")), encoding="utf-8")
    with pytest.raises(ValueError, match="Missing verified base auction evidence|base source evidence"):
        shadow.settle_shadow_day(shadow_root, base_root, day1, prev1)
    meta_path.write_text(json.dumps(dict(meta, previous="2026-12-30")), encoding="utf-8")
    with pytest.raises(ValueError, match="attestation"):
        shadow.settle_shadow_day(shadow_root, base_root, day1, prev1)
    meta_path.write_text(orig_meta, encoding="utf-8")

    inst_path = shadow_root / day1 / "instructions.csv"
    orig_inst = inst_path.read_text(encoding="utf-8")
    inst_path.write_text(orig_inst + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="instructions.csv SHA-256"):
        shadow.settle_shadow_day(shadow_root, base_root, day1, prev1)
    inst_path.write_text(orig_inst, encoding="utf-8")

    # Settle T0 + verify idempotence + verify deleting decision.parquet after settle blocks republish!
    match1 = pd.DataFrame(
        {"auction": [10.0, 10.15, 11.0, 11.0, 11.0, 11.0, 9.0], "lots": [200, 2000, 2000, 2000, 2000, 2000, 10]},
        index=pool1["ts_code"],
    )
    quotes1 = pool1.assign(close=10.2, pre_close=10.0, open=10.0, board20=False).set_index(paper.KEY)
    monkeypatch.setattr(shadow, "matching", lambda *_: match1)
    monkeypatch.setattr(paper, "daily_quotes", lambda *_: quotes1)
    shadow.settle_shadow_day(shadow_root, base_root, day1, prev1)
    payload1 = (shadow_root / day1 / "state.json").read_text(encoding="utf-8")
    shadow.settle_shadow_day(shadow_root, base_root, day1, prev1)
    assert (shadow_root / day1 / "state.json").read_text(encoding="utf-8") == payload1

    dec_after = shadow_root / day1 / "decision.parquet"
    dec_saved = dec_after.read_bytes()
    dec_after.unlink()
    with pytest.raises(ValueError, match="Partial or corrupted shadow freeze"):
        shadow.settle_shadow_day(shadow_root, base_root, day1, prev1)
    dec_after.write_bytes(dec_saved)

    # Settle T+1 (no new decision -> never buys retroactively, sells T0 lot)
    day2 = "2027-01-05"
    quotes2 = pd.DataFrame(
        {"open": [10.5], "pre_close": [10.2], "close": [10.6], "board20": [False]},
        index=pd.MultiIndex.from_tuples([(pd.Timestamp(day2), "000001.SZ")], names=paper.KEY),
    )
    book = paper.FullMinuteBook([])
    prices = np.full(229, 10.5)
    book.paths[(pd.Timestamp(day2), "000001.SZ")] = (prices, prices, np.full(229, 10000), 10.5)
    monkeypatch.setattr(paper, "daily_quotes", lambda *_: quotes2)
    monkeypatch.setattr(shadow, "matching", lambda *_: pd.DataFrame({"auction": [10.5], "lots": [100]}, index=["000001.SZ"]))
    monkeypatch.setattr(paper, "execution_inputs", lambda *args, **kwargs: (book, {(pd.Timestamp(day2), "000001.SZ"): -0.01}))
    shadow.settle_shadow_day(shadow_root, base_root, day2, day1)
    state2, _ = shadow.opening_shadow(shadow_root, day2)
    assert not state2.holdings and state2.nav > paper.CAPITAL


def test_paired_comparison_calendar_gaps_dirty_prev_contiguous_gate_and_pinned_source(tmp_path):
    base_root = tmp_path / "base"
    shadow_root = tmp_path / "shadow"
    base_root.mkdir()
    shadow_root.mkdir()
    cal = ["2026-12-31", "2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"]

    # Case 1: Cross-year carried NAV (1.20 -> 1.212 = +1%) vs shadow (1.00 -> 1.01 = +1%) => 0 bp;
    # Both legs miss 2027-01-05 -> 2027-01-06 is caught as non-contiguous against calendar (NOT treated as 1-day 2.01%);
    # Base has NaN/unreconciled NAV on 2027-01-07 -> BOTH 01-07 and 01-08 (dirty prev) are excluded (NO -2020 bp artifact!).
    pd.DataFrame(
        [
            {"trade_date": "2026-12-31", "account_id": "99021736", "strategy_id": live.MILESTONE_1_STRATEGY_ID,
             "equity": 1_200_000.0, "cash": 1_200_000.0, "nav": 1.20, "unresolved_count": 0, "reconciliation_ok": True,
             "missed_auction": False, "updated_at": "2026-12-31T16:05:00+08:00"},
            {"trade_date": "2027-01-04", "account_id": "99021736", "strategy_id": live.MILESTONE_1_STRATEGY_ID,
             "equity": 1_212_000.0, "cash": 600_000.0, "nav": 1.212, "unresolved_count": 0, "reconciliation_ok": True,
             "missed_auction": False, "updated_at": "2027-01-04T16:05:00+08:00"},
            # Both legs miss 2027-01-05!
            {"trade_date": "2027-01-06", "account_id": "99021736", "strategy_id": live.MILESTONE_1_STRATEGY_ID,
             "equity": 1_236_361.2, "cash": 600_000.0, "nav": 1.212 * 1.0201, "unresolved_count": 0, "reconciliation_ok": True,
             "missed_auction": False, "updated_at": "2027-01-06T16:05:00+08:00"},
            {"trade_date": "2027-01-07", "account_id": "99021736", "strategy_id": live.MILESTONE_1_STRATEGY_ID,
             "equity": np.nan, "cash": 600_000.0, "nav": np.nan, "unresolved_count": 1, "reconciliation_ok": False,
             "missed_auction": False, "updated_at": "2027-01-07T16:05:00+08:00"},
            {"trade_date": "2027-01-08", "account_id": "99021736", "strategy_id": live.MILESTONE_1_STRATEGY_ID,
             "equity": 1_240_000.0, "cash": 600_000.0, "nav": 1.24, "unresolved_count": 0, "reconciliation_ok": True,
             "missed_auction": False, "updated_at": "2027-01-08T16:05:00+08:00"},
        ]
    ).to_csv(base_root / "daily_nav_log.csv", index=False)

    pd.DataFrame(
        [
            {"trade_date": "2027-01-04", "account_id": "shadow", "strategy_id": shadow.VERSION,
             "equity": 1_010_000.0, "cash": 500_000.0, "nav": 1.01, "unresolved_count": 0, "reconciliation_ok": True,
             "missed_auction": False, "updated_at": "2027-01-04T16:05:00+08:00"},
            {"trade_date": "2027-01-06", "account_id": "shadow", "strategy_id": shadow.VERSION,
             "equity": 1_030_301.0, "cash": 500_000.0, "nav": 1.01 * 1.0201, "unresolved_count": 0, "reconciliation_ok": True,
             "missed_auction": False, "updated_at": "2027-01-06T16:05:00+08:00"},
            {"trade_date": "2027-01-07", "account_id": "shadow", "strategy_id": shadow.VERSION,
             "equity": 1_031_000.0, "cash": 500_000.0, "nav": 1.031, "unresolved_count": 0, "reconciliation_ok": True,
             "missed_auction": False, "updated_at": "2027-01-07T16:05:00+08:00"},
            {"trade_date": "2027-01-08", "account_id": "shadow", "strategy_id": shadow.VERSION,
             "equity": 1_032_000.0, "cash": 500_000.0, "nav": 1.032, "unresolved_count": 0, "reconciliation_ok": True,
             "missed_auction": False, "updated_at": "2027-01-08T16:05:00+08:00"},
        ]
    ).to_csv(shadow_root / "daily_nav_log.csv", index=False)

    summary = shadow.refresh_paired_comparison(shadow_root, base_root, base_source="sim", calendar_dates=cal)
    assert summary["paired_days"] == 4
    assert summary["valid_paired_days"] == 1  # ONLY 2027-01-04 is clean & contiguous!
    assert summary["longest_contiguous_valid_days"] == 1
    assert summary["mean_diff_bp"] == pytest.approx(0.0, abs=1e-6)

    # Empty or partial calendar MUST NOT count uncovered dates toward valid/ready
    s_empty_cal = shadow.refresh_paired_comparison(shadow_root, base_root, calendar_dates=[])
    assert s_empty_cal["calendar_checked"] is False
    assert s_empty_cal["valid_paired_days"] == 0
    assert s_empty_cal["review_ready"] is False

    # Reject silent switch from pinned "sim" to "paper", AND reject zero-byte corrupted paired_config.json
    with pytest.raises(ValueError, match="base_source conflict"):
        shadow.refresh_paired_comparison(shadow_root, base_root, base_source="paper", calendar_dates=cal)
    (shadow_root / "paired_config.json").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="Corrupted or empty paired_config.json"):
        shadow.refresh_paired_comparison(shadow_root, base_root, base_source="paper", calendar_dates=cal)
    (shadow_root / "paired_config.json").unlink()

    # Case 2: 61 sessions; first verify missing missed_auction column on paper leg is rejected!
    dates61 = pd.bdate_range("2027-01-04", periods=61).strftime("%Y-%m-%d").tolist()
    cal61 = ["2026-12-31", *dates61]
    base_navs = np.cumprod(1.0 + np.full(61, 0.002))
    shadow_navs = np.cumprod(1.0 + np.full(61, 0.003))
    missed_flags = ["unknown" if i == 30 else False for i in range(61)]

    base_rows = pd.DataFrame(
        {
            "trade_date": dates61,
            "account_id": "paper",
            "strategy_id": live.PAPER_VERSION,
            "equity": base_navs * 1_000_000.0,
            "cash": 500_000.0,
            "nav": base_navs,
            "unresolved_count": 0,
            "reconciliation_ok": True,
            "missed_auction": False,
            "updated_at": "2027-04-01T16:05:00+08:00",
        }
    )
    pd.DataFrame(
        {
            "trade_date": dates61,
            "account_id": "shadow",
            "strategy_id": shadow.VERSION,
            "equity": shadow_navs * 1_000_000.0,
            "cash": 500_000.0,
            "nav": shadow_navs,
            "unresolved_count": 0,
            "reconciliation_ok": True,
            "missed_auction": False,
            "updated_at": "2027-04-01T16:05:00+08:00",
        }
    ).to_csv(shadow_root / "daily_nav_log.csv", index=False)
    base_rows.drop(columns=["missed_auction"]).to_csv(base_root / "daily_nav_log.csv", index=False)
    s_no_col = shadow.refresh_paired_comparison(shadow_root, base_root, base_source="paper", calendar_dates=cal61)
    assert s_no_col["valid_paired_days"] == 0
    assert s_no_col["review_ready"] is False
    (shadow_root / "paired_config.json").unlink()
    extra_sim = pd.DataFrame(
        {
            "trade_date": pd.bdate_range("2027-01-04", periods=70).strftime("%Y-%m-%d").tolist(),
            "account_id": "99021736",
            "strategy_id": live.MILESTONE_1_STRATEGY_ID,
            "equity": 900_000.0,
            "cash": 900_000.0,
            "nav": 0.9,
            "unresolved_count": 0,
            "reconciliation_ok": True,
            "missed_auction": False,
            "updated_at": "2027-04-01T16:05:00+08:00",
        }
    )
    pd.concat([base_rows, extra_sim], ignore_index=True).to_csv(base_root / "daily_nav_log.csv", index=False)
    pd.DataFrame(
        {
            "trade_date": dates61,
            "account_id": "shadow",
            "strategy_id": shadow.VERSION,
            "equity": shadow_navs * 1_000_000.0,
            "cash": 500_000.0,
            "nav": shadow_navs,
            "unresolved_count": 0,
            "reconciliation_ok": True,
            "missed_auction": missed_flags,
            "updated_at": "2027-04-01T16:05:00+08:00",
        }
    ).to_csv(shadow_root / "daily_nav_log.csv", index=False)

    # Partial calendar covering only first 29 days -> calendar_checked=False and longest run <= 29
    s_part = shadow.refresh_paired_comparison(shadow_root, base_root, base_source="paper", calendar_dates=cal61[:30])
    assert s_part["calendar_checked"] is False
    assert s_part["longest_contiguous_valid_days"] == 29
    assert s_part["review_ready"] is False

    # Full calendar: "unknown" at index 30 splits 61 days into 30 + 30 -> NOT ready, mean matches bootstrap!
    s61 = shadow.refresh_paired_comparison(shadow_root, base_root, calendar_dates=cal61)
    assert s61["base_source"] == "paper"
    assert s61["calendar_checked"] is True
    assert s61["valid_paired_days"] == 60
    assert s61["longest_contiguous_valid_days"] == 30
    assert s61["review_ready"] is False
    assert s61["bootstrap_window_days"] == 30
    assert s61["mean_diff_bp"] == pytest.approx(s61["bootstrap_daily_diff_bp"], abs=1e-6)
    assert s61["bootstrap_daily_diff_bp"] == pytest.approx(10.0, abs=1e-6)

    # Case 3: Empty paired comparison removes stale paired artifacts
    (base_root / "daily_nav_log.csv").unlink()
    s_empty = shadow.refresh_paired_comparison(shadow_root, base_root, calendar_dates=cal61)
    assert s_empty["paired_days"] == 0
    assert not (shadow_root / "paired_nav_log.csv").exists()
    assert not (shadow_root / "paired_summary.json").exists()


def test_daily_routing_abs_path_post_lock_error_guard_and_paper_lock_release(tmp_path, monkeypatch, calendar_client):
    # Absolute path to PAPER_STATE_DIR maps to SHADOW_V2_VOL50_STATE_DIR, not hidden subdir
    assert daily._resolve_shadow_state_dir(live.PAPER_STATE_DIR.resolve()) == live.SHADOW_V2_VOL50_STATE_DIR
    assert paper._shadow_root(live.PAPER_STATE_DIR.resolve()) == live.SHADOW_V2_VOL50_STATE_DIR

    args = daily.parse_args(["auction", "--variant", "milestone-1"])
    assert args.strategy == live.MILESTONE_1_STRATEGY_ID
    assert args.state_dir == live.PAPER_STATE_DIR
    assert args.max_buy_date == "2027-12-30"
    assert daily._milestone_buy_blocked_reason(args, "2026-12-31") is not None
    assert daily._milestone_buy_blocked_reason(args, "2027-12-31") is not None

    # Pre-queued hook MUST NOT run when _run_daily exits non-zero, AND JSON null auction_frozen.json must NOT crash reconcile
    hook_called = []
    fake_state = tmp_path / "daily_state"
    fake_state.mkdir()
    (fake_state / "picks_20270104.csv").write_text("", encoding="utf-8")
    (fake_state / "runs" / "20270104").mkdir(parents=True)
    (fake_state / "runs" / "20270104" / "auction_frozen.json").write_text("null", encoding="utf-8")
    test_args = daily.parse_args(
        ["reconcile", "--variant", "milestone-1", "--state-dir", str(fake_state), "--skip-calendar-check"]
    )
    monkeypatch.setattr(
        daily,
        "open_daily_trading_context",
        lambda *a, **kw: (
            Mock(create_portfolio=Mock(), positions=Mock(return_value={})),
            Mock(account_id="99021736"),
            Mock(),
            Mock(sync=Mock()),
        ),
    )
    def fake_export(*a, **kw):
        test_args._post_lock_hooks.append(lambda: hook_called.append("prequeued"))
        return {
            "equity": 1e6,
            "cash": 1e6,
            "initial_cash": 1e6,
            "units": 1e6,
            "net_flow": 0.0,
            "positions_count": 0,
            "unresolved_count": 1,
            "reconciliation_ok": False,
        }

    monkeypatch.setattr(daily, "export_v5_run_snapshot", fake_export)
    code, _ = daily._run_daily(test_args, "2027-01-04")
    assert code == 4
    assert hook_called == []
    nav_logged = pd.read_csv(fake_state / "daily_nav_log.csv")
    assert bool(nav_logged["missed_auction"].iloc[-1]) is True

    # 09:26 zero-planned auction (missed window) MUST return 5 and NEVER write auction_frozen.json
    day_miss = "2027-01-05"
    run_miss = fake_state / "runs" / "20270105"
    (fake_state / "premarket_20270105.json").write_text(
        json.dumps({"snapshot_version": 22, "signal_date": "2027-01-04"}), encoding="utf-8"
    )
    from src.datahub.duckdb_frames import write_frame

    write_frame(
        fake_state / "premarket_20270105.duckdb",
        pd.DataFrame({"date": [pd.Timestamp(day_miss)], "ts_code": ["000001.SZ"]}),
    )

    class _FakeDatetime:
        @staticmethod
        def now(tz=None):
            from datetime import datetime

            return datetime(2027, 1, 5, 9, 26, 0, tzinfo=tz)

    monkeypatch.setattr(daily, "datetime", _FakeDatetime)
    monkeypatch.setattr(daily, "_milestone_buy_blocked_reason", lambda *a, **kw: None)
    monkeypatch.setattr(daily, "_load_daily_models", lambda *a, **kw: {"volume": object()})
    monkeypatch.setattr(daily, "load_prev_nav", lambda *a, **kw: 1_000_000.0)
    monkeypatch.setattr(daily, "_preload_auction_exchange_controls", lambda *a, **kw: (False, {}, {}))
    monkeypatch.setattr(daily, "_sleep_until", lambda *a, **kw: None)

    class _FakeStream:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def supplement_snapshot(self, *a, **kw):
            pass

    class _FakeCollector:
        stats = {"accepted_rows": 1, "pushes": 1, "raw_events": 1, "matched_symbols": 1}

        def __init__(self, *a, **kw):
            pass

        def snapshot_path_with_version(self):
            return 1, pd.DataFrame({"ts_code": ["000001.SZ"]})

        def snapshot_early_with_version(self):
            return 1, pd.DataFrame()

        def extract_freeze_bundle(self, **kw):
            return {
                "frozen": pd.DataFrame({"ts_code": ["000001.SZ"], "last57": [10.0], "md_time57": [92457000]}),
                "path_reused": True,
                "path_df": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "early_reused": False,
                "security_statuses": {},
                "stats": self.stats,
            }

    monkeypatch.setattr(daily, "WholeQuoteAuctionStream", _FakeStream)
    monkeypatch.setattr(daily, "StreamingAuctionCollector", _FakeCollector)
    monkeypatch.setattr(daily, "score_milestone_1_candidates", lambda *a, **kw: (pd.DataFrame(), pd.DataFrame()))
    monkeypatch.setattr(daily, "plan_auction_buy_orders", lambda *a, **kw: [])

    miss_args = daily.parse_args(
        ["auction", "--variant", "milestone-1", "--state-dir", str(fake_state), "--enable-orders"]
    )
    miss_args._post_lock_hooks = []
    fake_ledger = Mock(
        create_portfolio=Mock(),
        advance_day=Mock(),
        orders=Mock(return_value=[]),
        positions=Mock(return_value={}),
        available_cash=Mock(return_value=1_000_000.0),
    )
    # Pre-existing production picks/shortlist must survive a 09:26 missed-window run!
    (fake_state / "picks_20270105.csv").write_text("ts_code\n000001.SZ\n", encoding="utf-8")
    (fake_state / "shortlist_20270105.csv").write_text("ts_code\n000001.SZ\n", encoding="utf-8")
    code_miss, _ = daily._run_auction(
        miss_args, day_miss, run_miss, fake_ledger, Mock(account_id="99021736"), Mock(), Mock(), "2027-01-04"
    )
    assert code_miss == 5
    assert not (run_miss / "auction_frozen.json").exists()
    assert miss_args._post_lock_hooks == []
    assert "000001.SZ" in (fake_state / "shortlist_20270105.csv").read_text(encoding="utf-8")

    # In-window zero-tick / empty frozen snapshot MUST return 5 and NEVER write auction_frozen.json
    class _InWindowDatetime:
        @staticmethod
        def now(tz=None):
            from datetime import datetime

            return datetime(2027, 1, 5, 9, 24, 58, tzinfo=tz)

    class _EmptyCollector(_FakeCollector):
        stats = {"accepted_rows": 0, "pushes": 0, "raw_events": 0, "matched_symbols": 0}

        def extract_freeze_bundle(self, **kw):
            return {
                "frozen": pd.DataFrame(),
                "path_reused": False,
                "path_df": pd.DataFrame(),
                "early_reused": False,
                "security_statuses": {},
                "stats": self.stats,
            }

    monkeypatch.setattr(daily, "datetime", _InWindowDatetime)
    monkeypatch.setattr(daily, "StreamingAuctionCollector", _EmptyCollector)
    code_empty, _ = daily._run_auction(
        miss_args, day_miss, run_miss, fake_ledger, Mock(account_id="99021736"), Mock(), Mock(), "2027-01-04"
    )
    assert code_empty == 5
    assert not (run_miss / "auction_frozen.json").exists()
    assert miss_args._post_lock_hooks == []

    # Planned order with 0/1 accepted (exit code 5) MUST NOT write auction_frozen.json or queue shadow hook
    monkeypatch.setattr(daily, "StreamingAuctionCollector", _FakeCollector)
    monkeypatch.setattr(
        daily,
        "plan_auction_buy_orders",
        lambda *a, **kw: [live.PlannedBuyOrder("cid1", "000001.SZ", 1, False, 100, 10.15, 0.2, 1015.0, {})],
    )
    monkeypatch.setattr(daily, "live_quotes", lambda *a, **kw: {})
    monkeypatch.setattr(daily, "execute_auction_buy_orders", lambda *a, **kw: [{"status": "rejected"}])
    monkeypatch.setattr(
        daily, "cleanup_v5_unfilled_orders", lambda *a, **kw: {"cancel_errors": [], "remaining_unresolved": 0}
    )
    monkeypatch.setattr(daily, "sync_filled_lots", lambda *a, **kw: [])
    monkeypatch.setattr(daily, "_confirmed_count", lambda *a, **kw: 0)
    monkeypatch.setattr(
        daily,
        "export_v5_run_snapshot",
        lambda *a, **kw: {"reconciliation_ok": True, "unresolved_count": 0, "cash": 1e6, "equity": 1e6, "positions_count": 0},
    )
    code_rej, _ = daily._run_auction(
        miss_args, day_miss, run_miss, fake_ledger, Mock(account_id="99021736"), Mock(), Mock(), "2027-01-04"
    )
    assert code_rej == 5
    assert not (run_miss / "auction_frozen.json").exists()
    assert miss_args._post_lock_hooks == []

    # Already-frozen day (valid auction_frozen.json) re-run at 09:35 MUST return 0 idempotently and preserve shortlist!
    run_miss.mkdir(parents=True, exist_ok=True)
    (run_miss / "auction_frozen.json").write_text(
        json.dumps({"trade_date": day_miss, "status": "ok", "picks_count": 1, "planned_count": 1}), encoding="utf-8"
    )
    (fake_state / "shortlist_20270105.csv").write_text("ts_code\n000001.SZ\n", encoding="utf-8")
    monkeypatch.setattr(daily, "datetime", _FakeDatetime)
    code_dup, msg_dup = daily._run_auction(
        miss_args, day_miss, run_miss, fake_ledger, Mock(account_id="99021736"), Mock(), Mock(), "2027-01-04"
    )
    assert code_dup == 0 and "已成功冻结" in msg_dup
    assert "000001.SZ" in (fake_state / "shortlist_20270105.csv").read_text(encoding="utf-8")

    # paper.main() releases ROOT/.lock BEFORE running shadow hooks AND isolates hook exceptions (exit code remains 0!)
    p_root = tmp_path / "paper_root"
    p_root.mkdir()
    lock_held_in_hook = []
    notified = []

    def fake_run(stage, root, day, client):
        def _probe():
            lock_path = root / ".lock"
            fd = lock_path.open("a+")
            try:
                try:
                    fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_held_in_hook.append(False)
                    fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    lock_held_in_hook.append(True)
            finally:
                fd.close()
            raise RuntimeError("shadow hook boom")

        paper._dispatch_shadow_hook(_probe)
        return "ok"

    monkeypatch.setattr(paper, "ROOT", p_root)
    monkeypatch.setattr(paper, "run", fake_run)
    monkeypatch.setattr(paper, "resolve_tushare_token", lambda **_: "tok")
    monkeypatch.setattr(paper, "DataHubClient", lambda **_: Mock(close=Mock()))
    monkeypatch.setattr(paper, "_notify_stage", lambda phase, day, msg, rc: notified.append(rc))
    monkeypatch.setenv("SERVICE_LOG_DIR", str(tmp_path / "logs"))
    paper.main(["reconcile"])
    assert lock_held_in_hook == [False]  # main lock is RELEASED before shadow hook runs!
    assert notified == [0]  # shadow hook exception MUST NOT turn main exit into failure!

    with pytest.raises(SystemExit):
        shadow.main(["reconcile", "--enable-orders"])


def test_both_small_cap_and_attack_husky_profit_tabs_render_non_empty_cleanly(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest
    from src.frames import strategy_pages
    import src.utils.small_cap_live as sc_live

    # Non-empty Small Cap profit tab MUST render all 4 metrics (not empty fallback, zero NameError)
    sc_dir = tmp_path / "small_cap"
    sc_dir.mkdir()
    pd.DataFrame(
        {
            "trade_date": ["2026-12-24", "2026-12-25"],
            "account_id": "99021736",
            "strategy_id": "small_cap_v5_blend50",
            "equity": [1_001_000.0, 1_005_000.0],
            "cash": [200_000.0, 200_000.0],
            "nav": [1.001, 1.005],
            "unresolved_count": [0, 0],
            "reconciliation_ok": [True, True],
            "updated_at": ["2026-12-24T16:05:00+08:00", "2026-12-25T16:05:00+08:00"],
        }
    ).to_csv(sc_dir / "daily_nav_log.csv", index=False)

    non_empty_sc = sc_live.load_v5_daily_profit(sc_dir)
    assert len(non_empty_sc) == 2
    monkeypatch.setattr(strategy_pages, "load_v5_daily_profit", lambda *a, **kw: non_empty_sc.copy())

    def _sc_app():
        from src.frames.strategy_pages import _render_small_cap_profit

        _render_small_cap_profit()

    at_sc = AppTest.from_function(_sc_app).run()
    assert not at_sc.exception
    assert len(at_sc.metric) == 4  # Proves non-empty Small Cap path actually rendered!

    # Attack Husky profit tab: default milestone-1 + switch to v2_vol50_shadow
    shadow_root = tmp_path / "shadow"
    shadow_root.mkdir()
    dates = ["2027-01-04", "2027-01-05"]
    pd.DataFrame(
        {
            "trade_date": dates,
            "account_id": "shadow",
            "strategy_id": shadow.VERSION,
            "equity": [1_005_000.0, 1_012_000.0],
            "cash": [500_000.0, 500_000.0],
            "nav": [1.005, 1.012],
            "unresolved_count": [0, 0],
            "reconciliation_ok": [True, True],
            "updated_at": ["2027-01-04T16:05:00+08:00", "2027-01-05T16:05:00+08:00"],
            "missed_auction": [False, False],
        }
    ).to_csv(shadow_root / "daily_nav_log.csv", index=False)
    pd.DataFrame(
        {
            "trade_date": dates,
            "base_ret": [0.002, 0.004],
            "shadow_ret": [0.005, 0.007],
            "diff_bp": [30.0, 30.0],
            "rel_cum": [0.003, 0.006],
            "valid_pair": [True, True],
        }
    ).to_csv(shadow_root / "paired_nav_log.csv", index=False)
    (shadow_root / "paired_summary.json").write_text(
        json.dumps(
            {
                "version": shadow.VERSION,
                "base_version": live.PAPER_VERSION,
                "paired_days": 2,
                "valid_paired_days": 2,
                "longest_contiguous_valid_days": 2,
                "review_target_days": 60,
                "excess_return": 0.006,
                "mean_diff_bp": 30.0,
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(strategy_pages, "SHADOW_V2_VOL50_STATE_DIR", shadow_root)

    def _ah_app():
        from src.frames.strategy_pages import _render_attack_husky_profit

        _render_attack_husky_profit()

    at = AppTest.from_function(_ah_app).run()
    assert not at.exception
    box = at.selectbox(key="attack_husky_paper_version")
    assert box.value == live.PAPER_VERSION
    assert shadow.VERSION in box.options

    at = box.select(shadow.VERSION).run()
    assert not at.exception
    metric_labels = [m.label for m in at.metric]
    assert "连续有效配对" in metric_labels
    assert "连续段相对超额" in metric_labels
    assert "连续段日均超额" in metric_labels
