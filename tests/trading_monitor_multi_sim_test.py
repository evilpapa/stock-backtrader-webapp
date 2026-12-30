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
    drill_dir = tmp_path / "drill"
    local_dir.mkdir()
    drill_dir.mkdir()

    _write_sim_summary(
        local_dir / "sim.json",
        alias="linux-sim-main",
        collected_at=BASE_NOW - timedelta(seconds=15),
        mode="normal",
        unresolved=2,
    )
    _write_sim_summary(
        drill_dir / "sim.json",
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
                {"title": "模拟环境 · 隔离演练", "dir": str(drill_dir), "alias": "paper-main"},
            ],
            ensure_ascii=False,
        ),
    )

    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception

    subheaders = [item.value for item in at.subheader]
    assert subheaders == ["模拟环境 · 本机模拟盘", "模拟环境 · 隔离演练", "实盘环境"]

    metrics = [(m.label, m.value) for m in at.metric]
    assert ("账户别名", "linux-sim-main") in metrics
    assert ("账户别名", "paper-main") in metrics
    assert ("账户状态", "正常") in metrics
    assert ("账户状态", "紧急停止") in metrics
    assert ("未决数", "2") in metrics
    assert len(at.info) == 1
    assert "未配置" in at.info[0].value

    # 仅移除隔离演练摘要，本机模拟盘保持正常，另一源独立回退为上次有效副本并标过期。
    (drill_dir / "sim.json").unlink()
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


def _write_env_file(path: Path, monitor_dir: Path, sim_sources_raw: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.write_text(
        f'export QUANT_MONITOR_DIR="{monitor_dir}"\n'
        f"export QUANT_MONITOR_SIM_SOURCES='{sim_sources_raw}'\n",
        encoding="utf-8",
    )
    path.chmod(0o600)


def test_matching_monitor_env_file_replaces_stale_process_list_and_prunes_removed_cache(
    monkeypatch, tmp_path: Path
):
    import src.frames.trading_monitor as trading_monitor

    for name in (
        "QUANT_MONITOR_DIR",
        "QUANT_MONITOR_SIM_ALIAS",
        "QUANT_MONITOR_LIVE_ALIAS",
        "QUANT_MONITOR_SIM_SOURCES",
        "QUANT_NODE_MONITOR_DIR",
    ):
        monkeypatch.delenv(name, raising=False)

    inbox = tmp_path / "inbox"
    local_dir = inbox / "local-sim"
    retired_dir = inbox / "retired-drill"
    node_dir = tmp_path / "sbw-node"
    for folder in (local_dir, retired_dir, node_dir):
        folder.mkdir(parents=True)

    _write_sim_summary(
        local_dir / "sim.json",
        alias="linux-sim-main",
        collected_at=BASE_NOW - timedelta(seconds=10),
        mode="normal",
        unresolved=1,
    )
    _write_sim_summary(
        retired_dir / "sim.json",
        alias="paper-main",
        collected_at=BASE_NOW - timedelta(seconds=12),
        mode="emergency_stop",
        unresolved=2,
    )
    (node_dir / "acer.json").write_text(
        json.dumps(
            {
                "host": "acer",
                "issued": (BASE_NOW - timedelta(seconds=5)).isoformat(),
                "release": "a" * 64,
                "session": 1,
                "phase": "idle",
                "stopped": False,
                "dispatch": False,
                "workers": [
                    {"strategy": "M1", "mode": "shadow", "stage": "ready", "plans": 0, "protected": 0}
                ],
                "account": "ok",
                "checked": (BASE_NOW - timedelta(seconds=5)).isoformat(),
                "unknown": 0,
                "frozen": False,
                "watch": True,
                "review": False,
                "backup": True,
            }
        ),
        encoding="utf-8",
    )

    initial_list = [
        {"title": "模拟环境 · 本机模拟盘", "dir": str(local_dir), "alias": "linux-sim-main"},
        {"title": "模拟环境 · 退役演练", "dir": str(retired_dir), "alias": "paper-main"},
    ]
    updated_list = [initial_list[0]]

    env_file = tmp_path / "cfg" / "monitor-web.env"
    _write_env_file(env_file, inbox, json.dumps(initial_list, ensure_ascii=False))
    monkeypatch.setattr(trading_monitor, "_monitor_env_path", lambda: env_file)
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(inbox))
    monkeypatch.setenv("QUANT_MONITOR_SIM_SOURCES", json.dumps(initial_list, ensure_ascii=False))
    monkeypatch.setenv("QUANT_NODE_MONITOR_DIR", str(node_dir))

    # 1. 启动时两项均在清单内，均正常渲染并进入缓存。
    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert [item.value for item in at.subheader] == ["模拟环境 · 本机模拟盘", "模拟环境 · 退役演练", "实盘环境"]
    cache_before = at.session_state[trading_monitor._CACHE_STATE_KEY]
    assert (str(local_dir.resolve()), "sim", "linux-sim-main") in cache_before
    assert (str(retired_dir.resolve()), "sim", "paper-main") in cache_before

    # 2. 不改旧进程环境变量，仅更新 monitor-web.env 删去第二项并移除其磁盘文件；刷新后应生效并仅清该项缓存。
    _write_env_file(env_file, inbox, json.dumps(updated_list, ensure_ascii=False))
    (retired_dir / "sim.json").unlink()
    at = at.run()
    assert not at.exception
    assert [item.value for item in at.subheader] == ["模拟环境 · 本机模拟盘", "实盘环境"]
    metrics = [(m.label, m.value) for m in at.metric]
    assert ("账户别名", "linux-sim-main") in metrics
    assert ("账户别名", "paper-main") not in metrics
    cache_after = at.session_state[trading_monitor._CACHE_STATE_KEY]
    assert (str(local_dir.resolve()), "sim", "linux-sim-main") in cache_after
    assert (str(retired_dir.resolve()), "sim", "paper-main") not in cache_after
    assert any("Acer · 正式" in str(t.value) for t in at.table)

    # 3. 若之后重新加回已删项且文件仍缺失，不得复活旧缓存，应显示不可用。
    _write_env_file(env_file, inbox, json.dumps(initial_list, ensure_ascii=False))
    at = at.run()
    assert not at.exception
    assert any("暂无上次有效副本" in err.value for err in at.error)


def test_monitor_env_file_dir_mismatch_and_security_guards(monkeypatch, tmp_path: Path):
    import src.frames.trading_monitor as trading_monitor

    for name in (
        "QUANT_MONITOR_DIR",
        "QUANT_MONITOR_SIM_ALIAS",
        "QUANT_MONITOR_LIVE_ALIAS",
        "QUANT_MONITOR_SIM_SOURCES",
        "QUANT_NODE_MONITOR_DIR",
    ):
        monkeypatch.delenv(name, raising=False)

    inbox_a = tmp_path / "inbox_a"
    inbox_b = tmp_path / "inbox_b"
    sim_a = inbox_a / "local-sim"
    sim_b = inbox_b / "other-sim"
    sim_a.mkdir(parents=True)
    sim_b.mkdir(parents=True)
    _write_sim_summary(
        sim_a / "sim.json", alias="alias-a", collected_at=BASE_NOW - timedelta(seconds=10), mode="normal", unresolved=0
    )
    _write_sim_summary(
        sim_b / "sim.json", alias="alias-b", collected_at=BASE_NOW - timedelta(seconds=10), mode="normal", unresolved=0
    )

    env_sources_a = json.dumps([{"title": "模拟环境 A", "dir": str(sim_a), "alias": "alias-a"}], ensure_ascii=False)
    env_sources_b = json.dumps([{"title": "模拟环境 B", "dir": str(sim_b), "alias": "alias-b"}], ensure_ascii=False)
    env_file = tmp_path / "cfg" / "monitor-web.env"
    monkeypatch.setattr(trading_monitor, "_monitor_env_path", lambda: env_file)
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(inbox_a))
    monkeypatch.setenv("QUANT_MONITOR_SIM_SOURCES", env_sources_a)

    # 1. 目录不匹配：保留现行进程 env，不采纳文件覆盖。
    _write_env_file(env_file, inbox_b, env_sources_b)
    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert [item.value for item in at.subheader] == ["模拟环境 A", "实盘环境"]

    # 2. 不安全权限（0666）：忽略文件，保留进程 env。
    _write_env_file(env_file, inbox_a, env_sources_b)
    env_file.chmod(0o666)
    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert [item.value for item in at.subheader] == ["模拟环境 A", "实盘环境"]

    # 3. 符号链接配置：拒绝读取，保留进程 env。
    real_target = tmp_path / "real.env"
    _write_env_file(real_target, inbox_a, env_sources_b)
    env_file.unlink()
    env_file.symlink_to(real_target)
    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert [item.value for item in at.subheader] == ["模拟环境 A", "实盘环境"]
    env_file.unlink()

    # 4. 含插值或命令注入：拒绝解析，保留进程 env。
    for unsafe_text in (
        f'export QUANT_MONITOR_DIR="$HOME/inbox"\nexport QUANT_MONITOR_SIM_SOURCES=\'{env_sources_b}\'\n',
        f'export QUANT_MONITOR_DIR="{inbox_a}"\nexport QUANT_MONITOR_SIM_SOURCES=\'$(id)\'\n',
        f'export QUANT_MONITOR_DIR="{inbox_a}"; echo pwn\nexport QUANT_MONITOR_SIM_SOURCES=\'{env_sources_b}\'\n',
    ):
        env_file.write_text(unsafe_text, encoding="utf-8")
        env_file.chmod(0o600)
        at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
        assert not at.exception
        assert [item.value for item in at.subheader] == ["模拟环境 A", "实盘环境"]

    # 5. 目录匹配但文件中 JSON 损坏：失败关闭且不泄露文件内容。
    _write_env_file(env_file, inbox_a, "{SECRET_FILE_LEAK_TOKEN")
    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert len(at.info) == 2
    assert all("未配置" in item.value for item in at.info)
    all_text = "\n".join(str(item.value) for attr in ("subheader", "info", "warning", "error") for item in getattr(at, attr))
    assert "SECRET_FILE_LEAK_TOKEN" not in all_text
    assert "monitor-web.env" not in all_text
