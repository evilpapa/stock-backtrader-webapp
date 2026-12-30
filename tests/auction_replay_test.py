"""Synthetic unit tests for Attack Husky call-auction simulation replay."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

pytest.importorskip("lightgbm")
from scripts import attack_husky_daily as daily
from scripts import attack_husky_milestone_2 as m2
from src.datahub.duckdb_frames import write_frame
from src.utils import auction_replay as replay


def _write_synthetic_auction_csv(path: Path, day: str = "2026-12-30") -> Path:
    md_date = int(day.replace("-", ""))
    rows = []
    symbols = [
        ("600000.SH", 10.0, 9.0, 11.0, 9.85),
        ("000001.SZ", 20.0, 18.0, 22.0, 19.70),
        ("688001.SH", 50.0, 40.0, 60.0, 49.00),
    ]
    for md_time, open_flag in (
        (92000000, False),
        (92350000, False),
        (92451000, False),
        (92454000, False),
        (92457000, False),
        (92500000, True),
    ):
        for sym, pc, lo, hi, px in symbols:
            rows.append(
                {
                    "security_id": sym,
                    "md_date": md_date,
                    "md_time": md_time,
                    "min": lo,
                    "max": hi,
                    "pre_close": pc,
                    "last": px,
                    "open": px if open_flag else 0.0,
                    "num_trades": 0,
                    "total_volume_trade": 0.0,
                    "total_value_trade": 0.0,
                    "bid1": px,
                    "bid2": round(px - 0.01, 2),
                    "bid_size1": 500.0,
                    "bid_size2": 100.0,
                    "ask1": px,
                    "ask2": round(px + 0.01, 2),
                    "ask_size1": 500.0,
                    "ask_size2": 100.0,
                }
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def test_load_auction_replay_feed_and_dual_variant_shared_cache_replay(tmp_path, monkeypatch):
    day = "2026-12-30"
    signal_day = "2026-12-29"
    csv_path = _write_synthetic_auction_csv(tmp_path / "stk_open_auction" / "202612" / "20261230.csv", day)

    feed = replay.load_auction_replay_feed(csv_path, day)
    assert feed.symbol_count == 3
    assert len(feed.push_batches) == 5  # 09:20..09:24:57
    assert feed.open_prices == {"600000.SH": 9.85, "000001.SZ": 19.70, "688001.SH": 49.00}
    assert feed.instrument_meta["600000.SH"]["IsTrading"] is False

    # Prepare synthetic premarket dirs for both M1 and M2
    pm = pd.DataFrame({"ts_code": ["600000.SH", "000001.SZ"], "pre_close": [10.0, 20.0]})
    m1_src = tmp_path / "src_m1"
    m2_src = tmp_path / "src_m2"
    for d in (m1_src, m2_src):
        d.mkdir()
        write_frame(d / "premarket_20261230.duckdb", pm)
        (d / "premarket_20261230.json").write_text(
            f'{{"snapshot_version": 22, "signal_date": "{signal_day}"}}', encoding="utf-8"
        )

    fake_ctx = SimpleNamespace(
        daily_symbols={"600000.SH", "000001.SZ", "688001.SH"},
        touch=pd.DataFrame({"ts_code": ["000001.SZ"]}),
    )
    fake_picks = pd.DataFrame(
        [
            {
                "ts_code": "600000.SH",
                "position": 1,
                "is_deep": False,
                "indicative": 9.85,
                "limit": 10.05,
                "budget_fraction": 0.20,
                "gap": -0.015,
                "volatility": 0.03,
                "payoff": 0.01,
                "loss": 0.05,
                "t0_log_matched": 12.0,
            }
        ]
    )
    fake_shortlist = pd.DataFrame([{"ts_code": "600000.SH", "slot": 1, "gap": -0.015, "indicative": 9.85}])

    monkeypatch.setattr(replay, "_source_state_dir_for_variant", lambda v: m2_src if v == "milestone-2" else m1_src)
    monkeypatch.setattr(m2, "prepare", lambda *a, **k: fake_ctx)
    monkeypatch.setattr(m2, "score", lambda *a, **k: (fake_picks.copy(), fake_shortlist.copy()))
    monkeypatch.setattr(daily, "_load_daily_models", lambda *a, **k: {"volume": object()})
    monkeypatch.setattr(daily, "prepare_early_cutoff_panel", lambda *a, **k: pd.DataFrame({"ts_code": ["600000.SH"]}))
    monkeypatch.setattr(daily, "score_milestone_1_candidates", lambda *a, **k: (fake_picks.copy(), fake_shortlist.copy()))

    report = replay.run_auction_replay(
        variants=("milestone-2", "milestone-1"),
        trade_date=day,
        csv_path=csv_path,
        raw_data_dir=tmp_path,
        cache_dir=tmp_path,
    )

    assert report["passed"] is True
    assert report["client_id_unique"] is True
    assert len(report["results"]) == 2
    r_m2, r_m1 = report["results"]

    # M2 only preloads buyable symbols (2), NOT full daily_symbols (3); M1 hits shared cache (0 RPCs)!
    assert r_m2["rpc_stats"]["preload_requested_symbols"] == 2
    assert r_m2["rpc_stats"]["instrument_detail_calls"] == 2
    assert r_m2["rpc_stats"]["full_tick_fallback_calls"] == 0
    assert r_m1["rpc_stats"]["preload_requested_symbols"] == 2
    assert r_m1["rpc_stats"]["instrument_detail_calls"] == 0
    assert r_m1["rpc_stats"]["full_tick_fallback_calls"] == 0

    # Both strategies filled at real 09:25 CSV open price (9.85), reconciled cleanly with distinct prefixes.
    for res, prefix in ((r_m2, "ah2"), (r_m1, "ah")):
        assert res["exit_code"] == 0
        assert res["execution"]["filled_orders"] == 1
        assert res["execution"]["lots_count"] == 1
        assert res["execution"]["reconciliation_ok"] is True
        assert res["execution"]["unresolved_count"] == 0
        order = res["execution"]["orders"][0]
        assert order["client_id"].startswith(prefix)
        assert order["fill_price"] == pytest.approx(9.85)


def test_replay_cancels_unfilled_order_above_limit_and_cli_json(tmp_path, monkeypatch, capsys):
    from scripts import replay_attack_husky_auction as cli

    day = "2026-12-30"
    signal_day = "2026-12-29"
    csv_path = _write_synthetic_auction_csv(tmp_path / "stk_open_auction" / "202612" / "20261230.csv", day)
    pm = pd.DataFrame({"ts_code": ["600000.SH"], "pre_close": [10.0]})
    m1_src = tmp_path / "src_m1"
    m1_src.mkdir()
    write_frame(m1_src / "premarket_20261230.duckdb", pm)
    (m1_src / "premarket_20261230.json").write_text(
        f'{{"snapshot_version": 22, "signal_date": "{signal_day}"}}', encoding="utf-8"
    )
    # Limit 9.80 < real open 9.85 -> must remain unfilled and be canceled cleanly at 09:25 cleanup
    low_limit_picks = pd.DataFrame(
        [
            {
                "ts_code": "600000.SH",
                "position": 1,
                "is_deep": False,
                "indicative": 9.80,
                "limit": 9.80,
                "budget_fraction": 0.20,
                "gap": -0.02,
                "volatility": 0.03,
                "payoff": 0.01,
                "loss": 0.05,
                "t0_log_matched": 12.0,
            }
        ]
    )
    shortlist = pd.DataFrame([{"ts_code": "600000.SH", "slot": 1, "gap": -0.02, "indicative": 9.80}])
    monkeypatch.setattr(replay, "_source_state_dir_for_variant", lambda _v: m1_src)
    monkeypatch.setattr(daily, "_load_daily_models", lambda *a, **k: {"volume": object()})
    monkeypatch.setattr(daily, "prepare_early_cutoff_panel", lambda *a, **k: pd.DataFrame({"ts_code": ["600000.SH"]}))
    monkeypatch.setattr(daily, "score_milestone_1_candidates", lambda *a, **k: (low_limit_picks, shortlist))

    rc = cli.main(
        [
            "--variant",
            "milestone-1",
            "--date",
            day,
            "--csv",
            str(csv_path),
            "--raw-data-dir",
            str(tmp_path),
            "--cache-dir",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc == 0
    import json

    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["passed"] is True
    item = payload["results"][0]
    assert item["execution"]["planned_orders"] == 1
    assert item["execution"]["filled_orders"] == 0
    assert item["execution"]["orders"][0]["status"] == "canceled"
    assert item["execution"]["reconciliation_ok"] is True
    assert item["execution"]["unresolved_count"] == 0
