"""策略每日执行流程模型与 Streamlit 页面单元测试（使用合成日志与 tmp_path）。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from streamlit.testing.v1 import AppTest

from src.daily_workflow import (
    SHANGHAI,
    SystemdUnitStatus,
    available_workflow_dates,
    load_daily_workflows,
    parse_daily_log,
    workflow_for_strategy,
)


def _write_sample_repo(tmp_path: Path) -> None:
    (tmp_path / "logs" / "small_cap").mkdir(parents=True)
    (tmp_path / "logs" / "attack_husky").mkdir(parents=True)
    (tmp_path / "logs" / "market_data").mkdir(parents=True)

    (tmp_path / "logs" / "small_cap" / "2026-12-25.log").write_text(
        "\n".join(
            [
                "2026-12-25 08:30:01.000 | INFO     | small_cap[prepare] | 启动阶段 prepare | trade_date=2026-12-25 pid=101 account=99021736 strategy=small_cap_v5_blend50 state_dir=data/trading/small_cap_v5_blend50 enable_orders=False",
                "2026-12-25 08:31:05.000 | INFO     | small_cap[prepare] | 阶段结束 prepare | trade_date=2026-12-25 exit_code=0 outcome=当日目标权重已生成 elapsed=64.00s",
                "2026-12-25 09:31:01.000 | INFO     | small_cap[execute] | 启动阶段 execute | trade_date=2026-12-25 pid=102 account=99021736 enable_orders=True",
                "2026-12-25 09:41:08.000 | WARNING  | small_cap[execute] | 阶段结束 execute | trade_date=2026-12-25 exit_code=3 outcome=调仓仍有未决结果 elapsed=607.00s",
                "2026-12-25 10:00:01.000 | INFO     | small_cap[resume] | 启动阶段 resume | trade_date=2026-12-25 pid=103 account=99021736 enable_orders=True",
                "2026-12-25 10:05:10.000 | WARNING  | small_cap[resume] | 阶段结束 resume | trade_date=2026-12-25 exit_code=3 outcome=调仓仍有未决结果 elapsed=309.00s",
                "2026-12-25 13:30:01.000 | INFO     | small_cap[resume] | 启动阶段 resume | trade_date=2026-12-25 pid=104 account=99021736 enable_orders=True",
                "2026-12-25 13:31:05.000 | INFO     | small_cap[resume] | 阶段结束 resume | trade_date=2026-12-25 exit_code=0 outcome=调仓完成 elapsed=64.00s",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (tmp_path / "logs" / "attack_husky" / "2026-12-25.log").write_text(
        "\n".join(
            [
                "2026-12-25 08:35:01.000 | INFO     | attack_husky[prepare] | 启动阶段 prepare | trade_date=2026-12-25 pid=201 account=99021736 enable_orders=False",
                "2026-12-25 08:35:30.000 | INFO     | attack_husky[prepare] | 阶段结束 prepare | trade_date=2026-12-25 exit_code=0 outcome=盘前候选已生成(1891只) elapsed=29.00s",
                "2026-12-25 09:19:31.000 | INFO     | attack_husky[auction] | 启动阶段 auction | trade_date=2026-12-25 pid=202 account=99021736 enable_orders=True",
                "2026-12-25 09:24:58.000 | INFO     | attack_husky[auction] | 竞价报单结束 | trade_date=2026-12-25 planned=5 total_ms=1061.9",
                "2026-12-25 09:30:05.000 | INFO     | attack_husky[auction] | 阶段结束 auction | trade_date=2026-12-25 exit_code=0 outcome=竞价买入完成（受理 5 笔） elapsed=634.00s",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (tmp_path / "logs" / "market_data" / "2026-12-25.log").write_text(
        "\n".join(
            [
                "2026-12-25 09:14:01.000 | INFO     | market_data[open_auction] | 启动集合竞价全推录制 | trade_date=2026-12-25 pid=301 output_dir=/data3/stock_data/stk_open_auction end_time=09:26:00",
                "2026-12-25 09:26:01.000 | INFO     | market_data[open_auction] | 集合竞价全推录制结束 | trade_date=2026-12-25 status=published outcome=集合竞价已落盘 5585 只 elapsed=720.00s",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    small_state = tmp_path / "data" / "trading" / "small_cap_v5_blend50" / "runs" / "20261225"
    small_state.mkdir(parents=True)
    (tmp_path / "data" / "trading" / "small_cap_v5_blend50" / "signal_20261225.json").write_text("{}", encoding="utf-8")
    (small_state / "account.json").write_text("{}", encoding="utf-8")


def _fake_systemd(steps):
    return {
        step.timer_unit: SystemdUnitStatus(
            timer_unit=step.timer_unit,
            service_unit=step.service_unit or "",
            timer_enabled="enabled",
            timer_active="active",
            service_active="inactive",
            next_trigger="Fri 2026-12-25 14:50:00 CST",
            last_trigger="Fri 2026-12-25 08:30:00 CST",
            last_result="success",
        )
        for step in steps
        if step.timer_unit
    }


def test_parse_daily_log_and_slot_matching_and_redaction(tmp_path: Path):
    _write_sample_repo(tmp_path)
    runs = parse_daily_log(tmp_path / "logs" / "small_cap" / "2026-12-25.log", expected_prefix="small_cap")
    assert [r.stage for r in runs] == ["prepare", "execute", "resume", "resume"]
    assert runs[0].exit_code == 0
    assert runs[1].exit_code == 3
    assert runs[2].exit_code == 3
    assert runs[3].exit_code == 0

    now = datetime(2026, 12, 25, 14, 0, 0, tzinfo=SHANGHAI)
    views = load_daily_workflows(
        date(2026, 12, 25),
        repo_root=tmp_path,
        now=now,
        systemd_reader=_fake_systemd,
    )
    by_id = {v.spec.workflow_id: v for v in views}

    small = {s.spec.step_id: s for s in by_id["small_cap_v5_blend50"].steps}
    assert small["small_cap:prepare"].status == "completed"
    assert small["small_cap:execute"].status == "warning"
    assert small["small_cap:resume_am"].status == "warning"
    assert small["small_cap:resume_pm"].status == "completed"
    assert small["small_cap:cleanup"].status == "pending"
    assert small["small_cap:reconcile_1"].status == "pending"

    # 产物检查：signal 与 account.json 存在，其余为 False
    artifacts = {a.label: a.exists for a in by_id["small_cap_v5_blend50"].artifacts}
    assert artifacts["盘前信号"] is True
    assert artifacts["账户快照"] is True
    assert artifacts["目标权重"] is False

    husky = {s.spec.step_id: s for s in by_id["attack_husky_milestone_1"].steps}
    assert husky["husky:prepare"].status == "completed"
    assert husky["husky:auction"].status == "completed"
    assert husky["husky:auction"].matched_run is not None
    assert any("planned=5" in h for h in husky["husky:auction"].matched_run.highlights)
    assert husky["husky:sell"].status == "missed"
    assert husky["husky:cleanup"].status == "pending"

    market = {s.spec.step_id: s for s in by_id["market_data"].steps}
    assert market["market_data:open_auction"].status == "completed"
    assert market["market_data:minute_archive"].status == "pending"

    # 确保脱敏：日志中 99021736 与数据目录路径不会出现在任何解析结果中
    all_outcomes = " ".join(
        f"{r.outcome} {' '.join(r.highlights)}"
        for v in views
        for r in v.all_runs
    )
    assert "99021736" not in all_outcomes
    assert "/data3/stock_data" not in all_outcomes

    assert workflow_for_strategy("small_cap_v5_blend50") is not None
    assert workflow_for_strategy("attack_husky_milestone_1") is not None
    assert workflow_for_strategy("sector_rotation_dual") is not None
    assert workflow_for_strategy("unknown_strategy") is None
    assert available_workflow_dates(logs_root=tmp_path / "logs", today=date(2026, 12, 25)) == [date(2026, 12, 25)]


def test_daily_workflow_streamlit_page_renders_and_filters(tmp_path: Path):
    _write_sample_repo(tmp_path)
    fixed_now = datetime(2026, 12, 25, 14, 0, 0, tzinfo=SHANGHAI)

    def _run_page(repo_root_str: str, now_iso: str):
        from datetime import datetime
        from pathlib import Path
        from src.daily_workflow import SystemdUnitStatus
        from src.frames.daily_workflow import render_daily_workflow_page

        def _reader(steps):
            return {
                s.timer_unit: SystemdUnitStatus(
                    s.timer_unit, s.service_unit or "", "enabled", "active", "inactive", "14:50", "08:30", "success"
                )
                for s in steps
                if s.timer_unit
            }

        render_daily_workflow_page(
            repo_root=Path(repo_root_str),
            now=datetime.fromisoformat(now_iso),
            systemd_reader=_reader,
        )

    at = AppTest.from_function(
        _run_page,
        kwargs={"repo_root_str": str(tmp_path), "now_iso": fixed_now.isoformat()},
    ).run()
    assert not at.exception
    assert at.header[0].value == "策略每日执行流程"
    subheaders = [item.value for item in at.subheader]
    assert "小市值 V5 双引擎 (V5_Blend50_QE)" in subheaders
    assert "进击的哈士奇 (milestone-1)" in subheaders
    assert "共享行情数据采集与归档" in subheaders

    # 验证流程看板内渲染为纵向时间线（左侧时间、中轴圆点、右侧详情卡片），且零缩进无多余换行
    timeline_blocks = [item.value for item in at.markdown if 'class="stpl-timeline"' in item.value]
    assert len(timeline_blocks) == 4
    small_cap_tl = timeline_blocks[0]
    assert "\n" not in small_cap_tl
    assert '<div class="stpl-tl-time"><div class="stpl-tl-clock">08:30</div><div class="stpl-tl-subtime">实 08:30:01</div></div>' in small_cap_tl
    assert '<div class="stpl-tl-axis"><span class="stpl-tl-dot stpl-tl-dot-completed"></span></div>' in small_cap_tl
    assert '<span class="stpl-tl-card-title">盘前同步与信号生成</span>' in small_cap_tl
    assert '<div class="stpl-tl-card stpl-tl-card-warning">' in small_cap_tl
    assert '<div class="stpl-tl-clock">14:50</div><div class="stpl-tl-subtime">截止 14:51</div>' in small_cap_tl
    husky_tl = timeline_blocks[1]
    assert 'planned=5' in husky_tl
    assert "99021736" not in husky_tl

    # 切换分类过滤为「策略执行」，仅展示两个策略执行卡片
    at.segmented_control(key="daily_workflow_category").set_value("策略执行").run()
    assert not at.exception
    filtered_headers = [item.value for item in at.subheader]
    assert filtered_headers == ["小市值 V5 双引擎 (V5_Blend50_QE)", "进击的哈士奇 (milestone-1)"]
    filtered_timelines = [item.value for item in at.markdown if 'class="stpl-timeline"' in item.value]
    assert len(filtered_timelines) == 2


def test_strategy_workflow_section_renders_vertical_timeline(tmp_path: Path):
    _write_sample_repo(tmp_path)
    fixed_now = datetime(2026, 12, 25, 14, 0, 0, tzinfo=SHANGHAI)

    def _run_embedded(repo_root_str: str, now_iso: str):
        from datetime import datetime
        from pathlib import Path
        from src.frames.daily_workflow import render_strategy_workflow_section

        assert render_strategy_workflow_section(
            "small_cap_v5_blend50",
            repo_root=Path(repo_root_str),
            now=datetime.fromisoformat(now_iso),
            systemd_reader=None,
        )

    at = AppTest.from_function(
        _run_embedded,
        kwargs={"repo_root_str": str(tmp_path), "now_iso": fixed_now.isoformat()},
    ).run()
    assert not at.exception
    timelines = [item.value for item in at.markdown if 'class="stpl-timeline"' in item.value]
    assert len(timelines) == 1
    assert 'class="stpl-tl-time"' in timelines[0]
    assert 'class="stpl-tl-axis"' in timelines[0]
    assert 'class="stpl-tl-card stpl-tl-card-completed"' in timelines[0]
