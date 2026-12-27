"""多模拟环境只读交易监控 UI 单元测试（仅使用合成数据与 tmp_path）。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from streamlit.testing.v1 import AppTest

BASE_NOW = datetime(2026, 12, 25, 3, 30, 0, tzinfo=timezone.utc)


def _monitor_page(now=None, max_age_seconds=120):
    from src.frames.trading_monitor import render_trading_monitor

    render_trading_monitor(max_age_seconds=max_age_seconds, now=now)


def _write_sim_summary(path: Path, *, alias: str, collected_at: datetime, mode: str, unresolved: int) -> None:
    payload = {
        "schema_version": 1,
        "environment": "sim",
        "account_alias": alias,
        "collected_at": collected_at.isoformat(),
        "mode": mode,
        "revision": 1,
        "policy_version": None,
        "authorization_window": "missing",
        "unresolved": unresolved,
        "unknown": 0,
        "instances": [
            {
                "instance_id": "sim-small",
                "strategy_id": "small_cap_v5_blend50",
                "release": "small-v5",
                "mode": mode,
                "ledger_day": "2026-12-25",
                "positions": 38,
                "pending": unresolved,
            }
        ],
        "events": [],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_multi_sim_sources_render_independently_with_isolated_cache(monkeypatch, tmp_path: Path):
    for name in ("QUANT_MONITOR_DIR", "QUANT_MONITOR_SIM_ALIAS", "QUANT_MONITOR_LIVE_ALIAS", "QUANT_MONITOR_SIM_SOURCES"):
        monkeypatch.delenv(name, raising=False)

    local_dir = tmp_path / "local-sim"
    mac_dir = tmp_path / "mac-drill"
    local_dir.mkdir()
    mac_dir.mkdir()

    _write_sim_summary(
        local_dir / "sim.json",
        alias="linux-sim-main",
        collected_at=BASE_NOW - timedelta(seconds=15),
        mode="normal",
        unresolved=2,
    )
    _write_sim_summary(
        mac_dir / "sim.json",
        alias="paper-main",
        collected_at=BASE_NOW - timedelta(seconds=10),
        mode="emergency_stop",
        unresolved=0,
    )

    monkeypatch.setenv(
        "QUANT_MONITOR_SIM_SOURCES",
        json.dumps(
            [
                {"title": "模拟环境 · 本机模拟盘", "dir": str(local_dir), "alias": "linux-sim-main"},
                {"title": "模拟环境 · Mac Kiri 演练", "dir": str(mac_dir), "alias": "paper-main"},
            ],
            ensure_ascii=False,
        ),
    )

    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception

    subheaders = [item.value for item in at.subheader]
    assert subheaders == ["模拟环境 · 本机模拟盘", "模拟环境 · Mac Kiri 演练", "实盘环境"]

    metrics = [(m.label, m.value) for m in at.metric]
    assert ("账户别名", "linux-sim-main") in metrics
    assert ("账户别名", "paper-main") in metrics
    assert ("账户状态", "正常") in metrics
    assert ("账户状态", "紧急停止") in metrics
    assert ("未决数", "2") in metrics
    assert len(at.info) == 1
    assert "未配置" in at.info[0].value

    # 仅移除 Mac 摘要，本机模拟盘保持正常，Mac 独立回退为上次有效副本并标过期。
    (mac_dir / "sim.json").unlink()
    at = at.run()
    assert not at.exception
    freshness_values = [m.value for m in at.metric if m.label == "过期状态"]
    assert freshness_values == ["正常", "已过期（上次有效副本）"]


def test_malformed_sim_sources_fails_closed_without_leaking_env(monkeypatch):
    for name in ("QUANT_MONITOR_DIR", "QUANT_MONITOR_SIM_ALIAS", "QUANT_MONITOR_LIVE_ALIAS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("QUANT_MONITOR_SIM_SOURCES", "{SECRET_LEAK_TOKEN")

    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert len(at.info) == 2
    assert all("未配置" in item.value for item in at.info)
    all_text = "\n".join(str(item.value) for attr in ("subheader", "info", "warning", "error") for item in getattr(at, attr))
    assert "SECRET_LEAK_TOKEN" not in all_text
