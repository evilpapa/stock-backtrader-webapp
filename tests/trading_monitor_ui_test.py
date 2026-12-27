"""D16 只读交易监控页面 UI 单元测试（仅使用合成数据与 tmp_path）。"""

from __future__ import annotations

import ast
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from streamlit.testing.v1 import AppTest


REPO_ROOT = Path(__file__).resolve().parents[1]
MONITOR_MODULE = REPO_ROOT / "src" / "frames" / "trading_monitor.py"
BASE_NOW = datetime(2026, 12, 23, 13, 30, 0, tzinfo=timezone.utc)


def _monitor_page(now=None, max_age_seconds=120):
    from src.frames.trading_monitor import render_trading_monitor

    render_trading_monitor(max_age_seconds=max_age_seconds, now=now)


def _make_summary_payload(
    *,
    environment: str,
    account_alias: str,
    collected_at: datetime,
    mode: str = "normal",
    revision: int = 7,
    policy_version: int | None = 3,
    authorization_window: str = "current",
    unresolved: int = 1,
    unknown: int = 0,
    instances: list[dict[str, object]] | None = None,
    events: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "environment": environment,
        "account_alias": account_alias,
        "collected_at": collected_at.isoformat(),
        "mode": mode,
        "revision": revision,
        "policy_version": policy_version,
        "authorization_window": authorization_window,
        "unresolved": unresolved,
        "unknown": unknown,
        "instances": instances
        if instances is not None
        else [
            {
                "instance_id": f"{environment}_inst_1",
                "strategy_id": "alpha_core",
                "release": "rel-2026.12",
                "mode": mode,
                "ledger_day": "2026-12-23",
                "positions": 4,
                "pending": 1,
            }
        ],
        "events": events if events is not None else [],
    }


def _write_summary(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _all_rendered_text(at: AppTest) -> str:
    chunks: list[str] = []
    for attr in ("title", "header", "subheader", "markdown", "caption", "info", "warning", "error", "success"):
        chunks.extend(str(item.value) for item in getattr(at, attr))
    for metric in at.metric:
        chunks.append(str(metric.label))
        chunks.append(str(metric.value))
    for frame in at.dataframe:
        df = frame.value
        chunks.extend(str(col) for col in df.columns)
        for row in df.itertuples(index=False):
            chunks.extend(str(cell) for cell in row)
    return "\n".join(chunks)


def _clear_monitor_env(monkeypatch) -> None:
    for name in ("QUANT_MONITOR_DIR", "QUANT_MONITOR_SIM_ALIAS", "QUANT_MONITOR_LIVE_ALIAS"):
        monkeypatch.delenv(name, raising=False)


def test_unconfigured_environments_show_unconfigured(monkeypatch, tmp_path: Path):
    _clear_monitor_env(monkeypatch)

    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert len(at.info) == 2
    assert all("未配置" in item.value for item in at.info)
    assert not at.metric
    assert not at.dataframe

    # 页面标题与说明不含分号，且包含权限提示。
    title_and_notes = [item.value for attr in ("title", "header", "subheader", "caption") for item in getattr(at, attr)]
    assert any("正常仅表示未停发，不代表有委托权限" in text for text in title_and_notes)
    assert all("；" not in text and ";" not in text for text in title_and_notes)

    # 仅配置模拟环境时，模拟环境正常渲染，实盘环境仍显示未配置。
    _write_summary(
        tmp_path / "sim.json",
        _make_summary_payload(
            environment="sim",
            account_alias="sim_only",
            collected_at=BASE_NOW - timedelta(seconds=20),
        ),
    )
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(tmp_path))
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", "sim_only")

    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert any(m.label == "账户别名" and m.value == "sim_only" for m in at.metric)
    assert len(at.info) == 1
    assert "未配置" in at.info[0].value


def test_renders_fresh_and_stale_environments_and_is_strictly_read_only(monkeypatch, tmp_path: Path):
    _clear_monitor_env(monkeypatch)
    _write_summary(
        tmp_path / "sim.json",
        _make_summary_payload(
            environment="sim",
            account_alias="sim_main",
            collected_at=BASE_NOW - timedelta(seconds=30),
            mode="normal",
            revision=12,
            policy_version=5,
            authorization_window="current",
            unresolved=2,
            unknown=1,
            events=[
                {
                    "id": 101,
                    "at": (BASE_NOW - timedelta(seconds=15)).isoformat(),
                    "kind": "denied",
                    "instance": "sim_inst_1",
                    "rule": "max_order_notional",
                }
            ],
        ),
    )
    _write_summary(
        tmp_path / "live.json",
        _make_summary_payload(
            environment="live",
            account_alias="live_main",
            collected_at=BASE_NOW - timedelta(seconds=180),
            mode="sell_only",
            revision=9,
            policy_version=4,
            authorization_window="expired",
            unresolved=0,
            unknown=0,
            events=[],
        ),
    )
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(tmp_path))
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", "sim_main")
    monkeypatch.setenv("QUANT_MONITOR_LIVE_ALIAS", "live_main")

    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception

    metrics = [(m.label, m.value) for m in at.metric]
    assert ("账户别名", "sim_main") in metrics
    assert ("账户别名", "live_main") in metrics
    assert ("采集时间", "2026-12-23 21:29:30") in metrics
    assert ("采集时间", "2026-12-23 21:27:00") in metrics
    assert ("过期状态", "正常") in metrics
    assert ("过期状态", "已过期") in metrics
    assert ("账户状态", "正常") in metrics
    assert ("账户状态", "仅卖出") in metrics
    assert ("授权窗口", "有效") in metrics
    assert ("授权窗口", "已过期") in metrics
    assert ("未决数", "2") in metrics
    assert ("风控版本", "5") in metrics
    assert ("风控版本", "4") in metrics

    assert any("已过期" in item.value for item in at.warning)
    assert any("暂无风险事件" in item.value for item in at.caption)
    # 2 张实例表 + 1 张模拟环境风险事件表（实盘无风险事件）
    assert len(at.dataframe) == 3
    events_df = at.dataframe[1].value
    assert list(events_df["类型"]) == ["风控拦截"]
    assert list(events_df["规则"]) == ["max_order_notional"]

    # 严格只读：无委托或控制类交互控件
    for widget_attr in (
        "button",
        "checkbox",
        "toggle",
        "text_input",
        "number_input",
        "selectbox",
        "multiselect",
        "slider",
        "select_slider",
        "date_input",
        "time_input",
        "text_area",
        "chat_input",
        "radio",
    ):
        assert len(getattr(at, widget_attr)) == 0, widget_attr


def test_missing_values_never_display_zero(monkeypatch, tmp_path: Path):
    _clear_monitor_env(monkeypatch)
    _write_summary(
        tmp_path / "sim.json",
        _make_summary_payload(
            environment="sim",
            account_alias="sim_nullable",
            collected_at=BASE_NOW - timedelta(seconds=10),
            policy_version=None,
            unresolved=0,
            unknown=0,
            instances=[
                {
                    "instance_id": "inst_missing",
                    "strategy_id": "strat_a",
                    "release": "v1.0",
                    "mode": "paused",
                    "ledger_day": None,
                    "positions": None,
                    "pending": None,
                },
                {
                    "instance_id": "inst_zero",
                    "strategy_id": "strat_b",
                    "release": "v1.1",
                    "mode": "normal",
                    "ledger_day": "2026-12-23",
                    "positions": 0,
                    "pending": 0,
                },
            ],
            events=[
                {
                    "id": 7,
                    "at": (BASE_NOW - timedelta(seconds=5)).isoformat(),
                    "kind": "control_rejected",
                    "instance": None,
                    "rule": "window_closed",
                }
            ],
        ),
    )
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(tmp_path))
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", "sim_nullable")

    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception

    policy_metric = next(m for m in at.metric if m.label == "风控版本")
    assert policy_metric.value == "—"

    instances_df = at.dataframe[0].value.set_index("实例ID")
    assert instances_df.loc["inst_missing", "账本日期"] == "—"
    assert instances_df.loc["inst_missing", "持仓数"] == "—"
    assert instances_df.loc["inst_missing", "未决数"] == "—"
    assert instances_df.loc["inst_zero", "持仓数"] == "0"
    assert instances_df.loc["inst_zero", "未决数"] == "0"

    events_df = at.dataframe[1].value
    assert list(events_df["实例"]) == ["—"]


def test_corrupted_or_disconnected_falls_back_to_forced_stale_cache_without_leaks(monkeypatch, tmp_path: Path):
    _clear_monitor_env(monkeypatch)
    secret_dir = tmp_path / "secret_monitor_root_9f3a"
    secret_dir.mkdir()
    sim_file = secret_dir / "sim.json"
    _write_summary(
        sim_file,
        _make_summary_payload(
            environment="sim",
            account_alias="sim_cached",
            collected_at=BASE_NOW - timedelta(seconds=5),
            mode="normal",
            unresolved=3,
        ),
    )
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(secret_dir))
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", "sim_cached")

    # 首次读取新鲜副本并写入会话缓存。
    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert ("过期状态", "正常") in [(m.label, m.value) for m in at.metric]

    # 损坏 JSON：即使原副本仅 5 秒前采集，也必须回退展示上次有效副本并强制标过期。
    sim_file.write_text('{"corrupt": "LEAK_PAYLOAD_MARKER"', encoding="utf-8")
    at = at.run()
    assert not at.exception
    metrics = [(m.label, m.value) for m in at.metric]
    assert ("账户别名", "sim_cached") in metrics
    assert ("未决数", "3") in metrics
    assert ("过期状态", "已过期（上次有效副本）") in metrics
    assert any("上次有效副本" in w.value and "过期" in w.value for w in at.warning)
    rendered = _all_rendered_text(at)
    for forbidden in (
        str(secret_dir),
        "secret_monitor_root_9f3a",
        "sim.json",
        "LEAK_PAYLOAD_MARKER",
        "JSONDecodeError",
        "ValidationError",
        "summary unavailable",
    ):
        assert forbidden not in rendered

    # 断连（文件消失）：继续展示上次有效副本并保持强制过期，不泄漏路径。
    sim_file.unlink()
    at = at.run()
    assert not at.exception
    assert ("过期状态", "已过期（上次有效副本）") in [(m.label, m.value) for m in at.metric]
    assert "secret_monitor_root_9f3a" not in _all_rendered_text(at)

    # 替换为错误身份摘要：拒绝覆盖缓存且不泄漏外部别名或错误详情。
    _write_summary(
        sim_file,
        _make_summary_payload(
            environment="sim",
            account_alias="foreign_secret_alias",
            collected_at=BASE_NOW,
            unresolved=99,
        ),
    )
    at = at.run()
    assert not at.exception
    metrics = [(m.label, m.value) for m in at.metric]
    assert ("账户别名", "sim_cached") in metrics
    assert ("未决数", "3") in metrics
    assert ("过期状态", "已过期（上次有效副本）") in metrics
    rendered = _all_rendered_text(at)
    assert "foreign_secret_alias" not in rendered
    assert "wrong monitoring identity" not in rendered


def test_older_or_future_summary_does_not_pollute_newer_cached_summary(monkeypatch, tmp_path: Path):
    _clear_monitor_env(monkeypatch)
    sim_file = tmp_path / "sim.json"
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(tmp_path))
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", "sim_time_guard")

    # 1. 无缓存时收到未来时间摘要：标记过期，且不写入会话缓存。
    _write_summary(
        sim_file,
        _make_summary_payload(
            environment="sim",
            account_alias="sim_time_guard",
            collected_at=BASE_NOW + timedelta(seconds=300),
            revision=99,
            unresolved=88,
        ),
    )
    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert ("过期状态", "已过期") in [(m.label, m.value) for m in at.metric]
    assert not at.session_state["_trading_monitor_last_valid_summaries"]

    # 2. 随后收到正常有效副本：正常展示并缓存（未被之前未来时间副本阻塞）。
    _write_summary(
        sim_file,
        _make_summary_payload(
            environment="sim",
            account_alias="sim_time_guard",
            collected_at=BASE_NOW - timedelta(seconds=10),
            revision=10,
            unresolved=2,
        ),
    )
    at = at.run()
    assert not at.exception
    metrics = [(m.label, m.value) for m in at.metric]
    assert ("过期状态", "正常") in metrics
    assert ("修订号", "10") in metrics
    assert ("未决数", "2") in metrics

    # 3. 收到更早时间摘要（即便仍在 120 秒窗口内）：不得污染缓存，保持展示更新副本并强制标过期。
    _write_summary(
        sim_file,
        _make_summary_payload(
            environment="sim",
            account_alias="sim_time_guard",
            collected_at=BASE_NOW - timedelta(seconds=60),
            revision=11,
            unresolved=77,
        ),
    )
    at = at.run()
    assert not at.exception
    metrics = [(m.label, m.value) for m in at.metric]
    assert ("过期状态", "已过期（上次有效副本）") in metrics
    assert ("修订号", "10") in metrics
    assert ("未决数", "2") in metrics

    # 4. 收到未来时间摘要：同样不得污染已缓存的更新有效副本，保持强制标过期。
    _write_summary(
        sim_file,
        _make_summary_payload(
            environment="sim",
            account_alias="sim_time_guard",
            collected_at=BASE_NOW + timedelta(seconds=60),
            revision=50,
            unresolved=66,
        ),
    )
    at = at.run()
    assert not at.exception
    metrics = [(m.label, m.value) for m in at.metric]
    assert ("过期状态", "已过期（上次有效副本）") in metrics
    assert ("修订号", "10") in metrics
    assert ("未决数", "2") in metrics

    # 5. 断连后确认缓存里仍是更新的有效副本（修订号 10），未被更早或未来副本污染。
    sim_file.unlink()
    at = at.run()
    assert not at.exception
    metrics = [(m.label, m.value) for m in at.metric]
    assert ("过期状态", "已过期（上次有效副本）") in metrics
    assert ("修订号", "10") in metrics
    assert ("未决数", "2") in metrics


def test_cache_is_isolated_by_source_environment_and_account(monkeypatch, tmp_path: Path):
    _clear_monitor_env(monkeypatch)
    dir_a = tmp_path / "source_a"
    dir_b = tmp_path / "source_b"
    dir_a.mkdir()
    dir_b.mkdir()

    _write_summary(
        dir_a / "sim.json",
        _make_summary_payload(
            environment="sim",
            account_alias="shared_alias",
            collected_at=BASE_NOW - timedelta(seconds=10),
            unresolved=4,
        ),
    )
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(dir_a))
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", "shared_alias")
    monkeypatch.setenv("QUANT_MONITOR_LIVE_ALIAS", "shared_alias")

    # 环境隔离：sim 有效缓存不得泄漏到同名但缺失摘要的 live 环境。
    at = AppTest.from_function(_monitor_page, kwargs={"now": BASE_NOW}).run()
    assert not at.exception
    assert ("未决数", "4") in [(m.label, m.value) for m in at.metric]
    assert len(at.error) == 1
    assert "暂无上次有效副本" in at.error[0].value

    # 删除 dir_a/sim.json 后切换账户别名：账户隔离，不得复用 shared_alias 缓存。
    (dir_a / "sim.json").unlink()
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", "other_alias")
    monkeypatch.delenv("QUANT_MONITOR_LIVE_ALIAS")
    at = at.run()
    assert not at.exception
    assert not at.metric
    assert len(at.error) == 1
    assert "shared_alias" not in _all_rendered_text(at)

    # 切换来源目录 dir_b 且保持原账户别名：来源隔离，不得复用 dir_a 缓存。
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(dir_b))
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", "shared_alias")
    at = at.run()
    assert not at.exception
    assert not at.metric
    assert len(at.error) == 1
    assert "source_a" not in _all_rendered_text(at)
    assert "source_b" not in _all_rendered_text(at)

    # 切回原来源目录与原账户别名：对应隔离槽位中的上次有效副本仍可强制过期展示。
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(dir_a))
    at = at.run()
    assert not at.exception
    metrics = [(m.label, m.value) for m in at.metric]
    assert ("账户别名", "shared_alias") in metrics
    assert ("未决数", "4") in metrics
    assert ("过期状态", "已过期（上次有效副本）") in metrics


def test_periodic_refresh_transitions_unchanged_summary_to_stale(monkeypatch, tmp_path: Path):
    import src.frames.trading_monitor as trading_monitor

    _clear_monitor_env(monkeypatch)
    _write_summary(
        tmp_path / "sim.json",
        _make_summary_payload(
            environment="sim",
            account_alias="sim_refresh",
            collected_at=BASE_NOW - timedelta(seconds=10),
        ),
    )
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(tmp_path))
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", "sim_refresh")

    clock = [BASE_NOW]
    monkeypatch.setattr(trading_monitor, "_utc_now", lambda: clock[0])

    at = AppTest.from_function(_monitor_page).run()
    assert not at.exception
    assert ("过期状态", "正常") in [(m.label, m.value) for m in at.metric]

    # 摘要文件未变化，仅随时间推进（超过默认 120 秒）后刷新，应自动变为已过期。
    clock[0] = BASE_NOW + timedelta(seconds=125)
    at = at.run()
    assert not at.exception
    assert ("过期状态", "已过期") in [(m.label, m.value) for m in at.metric]
    assert any("已过期" in item.value for item in at.warning)


def test_trading_monitor_uses_fragment_periodic_refresh_and_no_trading_stack():
    tree = ast.parse(MONITOR_MODULE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                imported.add("." * node.level + (node.module or ""))
            elif node.module:
                imported.add(node.module)

    non_stdlib = {name for name in imported if name.split(".")[0] not in sys.stdlib_module_names}
    assert non_stdlib == {"streamlit", "src.monitor_summary"}

    deprecated_width = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword) and node.arg == "use_container_width"
    ]
    assert not deprecated_width

    fragment_decorators = [
        decorator
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and isinstance(decorator.func.value, ast.Name)
        and decorator.func.value.id == "st"
        and decorator.func.attr == "fragment"
        and any(kw.arg == "run_every" for kw in decorator.keywords)
    ]
    assert len(fragment_decorators) == 1
