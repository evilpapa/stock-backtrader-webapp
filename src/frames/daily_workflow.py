"""Streamlit 策略每日执行流程展示页与策略管理内嵌流程组件（严格只读）。"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Sequence
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from src.daily_workflow import (
    REPO_ROOT,
    SHANGHAI,
    WORKFLOW_SPECS,
    StepExecutionView,
    StepStatus,
    SystemdUnitStatus,
    WorkflowDayView,
    WorkflowSpec,
    WorkflowStepSpec,
    available_workflow_dates,
    load_daily_workflows,
    query_systemd_statuses,
    workflow_for_strategy,
)
from src.frames.ui_theme import (
    badges_html,
    inject_workspace_theme,
    render_eyebrow,
    render_section_header,
    render_status_pill,
)

_HUSKY_TABS = {
    "attack_husky_milestone_2": "milestone-2",
    "attack_husky_milestone_1": "milestone-1",
}

STATUS_META: dict[StepStatus, tuple[str, str]] = {
    "completed": ("已完成", ":green-badge[:material/check_circle: 已完成]"),
    "warning": ("待续跑/未决", ":orange-badge[:material/warning: 待续跑/未决]"),
    "failed": ("失败", ":red-badge[:material/error: 失败]"),
    "running": ("执行中", ":blue-badge[:material/sync: 执行中]"),
    "pending": ("待执行", ":gray-badge[:material/schedule: 待执行]"),
    "missed": ("未触发/跳过", ":gray-badge[:material/remove_circle_outline: 未触发/跳过]"),
    "manual": ("手动触发", ":violet-badge[:material/pan_tool: 手动触发]"),
}

STATUS_TONE: dict[StepStatus, str] = {
    "completed": "green",
    "warning": "amber",
    "failed": "red",
    "running": "blue",
    "pending": "neutral",
    "missed": "neutral",
    "manual": "purple",
}

STATUS_PLAIN: dict[StepStatus, str] = {
    "completed": "✅ 已完成",
    "warning": "⚠️ 待续跑/未决",
    "failed": "❌ 失败",
    "running": "🔄 执行中",
    "pending": "⏳ 待执行",
    "missed": "⚪ 未触发/跳过",
    "manual": "🧭 手动触发",
}


def _safe_key(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", raw)


def _fmt_clock(value: datetime | None) -> str:
    return value.astimezone(SHANGHAI).strftime("%H:%M:%S") if value is not None else "—"


def _fmt_elapsed(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rem = divmod(seconds, 60)
    return f"{int(minutes)}m {rem:.0f}s"


def _fmt_size(size_bytes: int | None) -> str:
    if size_bytes is None:
        return "—"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _timeline_subtime(step_view: StepExecutionView) -> str:
    run = step_view.matched_run
    if run is not None and run.started_at is not None:
        return f"实 {_fmt_clock(run.started_at)}"
    if step_view.spec.cutoff_time:
        return f"截止 {step_view.spec.cutoff_time}"
    if step_view.status == "manual":
        return step_view.spec.schedule_rule
    return ""


def _timeline_meta_html(step_view: StepExecutionView) -> str:
    run = step_view.matched_run
    if run is not None:
        start_text = _fmt_clock(run.started_at)
        end_text = _fmt_clock(run.finished_at)
        elapsed_text = _fmt_elapsed(run.elapsed_seconds)
        time_line = f"{start_text} → {end_text}（{elapsed_text}）" if run.finished_at else f"开始于 {start_text}"
        parts = [
            f'<span class="stpl-tl-card-runtime">{html.escape(time_line)}</span>',
            f'<span class="stpl-tl-card-outcome">{html.escape(run.outcome)}</span>',
        ]
        return "".join(parts)
    cutoff = f"（截止 {step_view.spec.cutoff_time}）" if step_view.spec.cutoff_time else ""
    if step_view.status == "pending":
        next_hint = step_view.unit_status.next_trigger if step_view.unit_status else step_view.spec.scheduled_time
        plan_text = f"计划 {step_view.spec.scheduled_time}{cutoff} · 超时 {step_view.spec.timeout_label}"
        return (
            f'<span class="stpl-tl-card-muted">{html.escape(plan_text)}</span>'
            f'<span class="stpl-tl-card-outcome">下次触发：{html.escape(next_hint)}</span>'
        )
    if step_view.status == "running":
        running_text = f"服务运行中 · 计划 {step_view.spec.scheduled_time} · 超时 {step_view.spec.timeout_label}"
        return f'<span class="stpl-tl-card-runtime">{html.escape(running_text)}</span>'
    if step_view.status == "manual":
        manual_text = (
            f"{step_view.spec.schedule_rule} · {step_view.spec.scheduled_time} 后"
            f"{cutoff} · {step_view.spec.timeout_label}"
        )
        return f'<span class="stpl-tl-card-muted">{html.escape(manual_text)}</span>'
    missed_text = f"计划 {step_view.spec.scheduled_time}{cutoff} · 当日无执行记录"
    return f'<span class="stpl-tl-card-muted">{html.escape(missed_text)}</span>'


def _build_step_timeline_html(steps: Sequence[StepExecutionView]) -> str:
    """将策略各执行阶段渲染为零缩进纵向时间线 HTML（左侧时间，右侧详情卡片）。"""
    items_html: list[str] = []
    for item in steps:
        status_key = item.status if item.status in STATUS_META else "missed"
        status_label, _ = STATUS_META[status_key]
        status_tone = STATUS_TONE[status_key]
        perm_badge = ("可下单", "amber") if item.spec.enable_orders else ("只读", "neutral")
        badges: list[tuple[str, str]] = [(status_label, status_tone), perm_badge]
        if item.run_count > 1:
            badges.append((f"执行 {item.run_count} 次", "neutral"))

        clock_text = item.spec.scheduled_time or "手动"
        subtime_text = _timeline_subtime(item)
        subtime_html = f'<div class="stpl-tl-subtime">{html.escape(subtime_text)}</div>' if subtime_text else ""

        highlights_html = ""
        if item.matched_run is not None and item.matched_run.highlights:
            snippets = "".join(
                f'<div class="stpl-tl-card-highlight">{html.escape(text)}</div>'
                for text in item.matched_run.highlights[:3]
            )
            highlights_html = f'<div class="stpl-tl-card-highlights">{snippets}</div>'

        items_html.append(
            f'<div class="stpl-tl-item stpl-tl-item-{status_key}">'
            f'<div class="stpl-tl-time">'
            f'<div class="stpl-tl-clock">{html.escape(clock_text)}</div>'
            f"{subtime_html}"
            f"</div>"
            f'<div class="stpl-tl-axis"><span class="stpl-tl-dot stpl-tl-dot-{status_key}"></span></div>'
            f'<div class="stpl-tl-card-wrap">'
            f'<div class="stpl-tl-card stpl-tl-card-{status_key}">'
            f'<div class="stpl-tl-card-head">'
            f'<div class="stpl-tl-card-title-group">'
            f'<span class="stpl-tl-card-title">{html.escape(item.spec.title)}</span>'
            f'<span class="stpl-tl-card-stage">{html.escape(item.spec.stage)}</span>'
            f"</div>"
            f"{badges_html(badges)}"
            f"</div>"
            f'<div class="stpl-tl-card-summary">{html.escape(item.spec.summary)}</div>'
            f'<div class="stpl-tl-card-meta">{_timeline_meta_html(item)}</div>'
            f"{highlights_html}"
            f"</div>"
            f"</div>"
            f"</div>"
        )
    return f'<div class="stpl-timeline">{"".join(items_html)}</div>'


def _render_step_timeline(steps: Sequence[StepExecutionView]) -> None:
    if not steps:
        return
    st.markdown(_build_step_timeline_html(steps), unsafe_allow_html=True)


def _steps_table_rows(steps: Sequence[StepExecutionView]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for item in steps:
        run = item.matched_run
        unit = item.unit_status
        timer_text = "手动"
        next_trigger = "—"
        if item.spec.timer_unit:
            if unit is not None:
                timer_text = f"{unit.timer_enabled} / {unit.timer_active}"
                next_trigger = unit.next_trigger
            else:
                timer_text = item.spec.timer_unit
        rows.append(
            {
                "计划时间": item.spec.scheduled_time or "手动",
                "截止窗口": item.spec.cutoff_time or "—",
                "策略/任务": item.workflow_title,
                "阶段": f"{item.spec.title} ({item.spec.stage})",
                "状态": STATUS_PLAIN[item.status],
                "权限": "可下单" if item.spec.enable_orders else "只读",
                "开始时间": _fmt_clock(run.started_at) if run else "—",
                "结束时间": _fmt_clock(run.finished_at) if run else "—",
                "耗时": _fmt_elapsed(run.elapsed_seconds) if run else "—",
                "执行结果": run.outcome if run else ("等待触发" if item.status == "pending" else "—"),
                "执行次数": str(item.run_count),
                "超时限制": item.spec.timeout_label,
                "定时器状态": timer_text,
                "下次触发": next_trigger,
                "职责说明": item.spec.summary,
            }
        )
    return rows


def render_workflow_card(
    view: WorkflowDayView, *, show_header: bool = True, key_prefix: str = "page", in_tabs: bool = False
) -> None:
    """渲染单个策略/任务在选定日期的完整每日执行流程卡片。"""
    spec = view.spec
    auto_steps = [step for step in view.steps if step.spec.timer_unit is not None]
    done_count = sum(step.status in {"completed", "warning"} for step in auto_steps)
    failed_count = sum(step.status == "failed" for step in auto_steps)
    warning_count = sum(step.status == "warning" for step in auto_steps)

    card_key = f"stpl_wf_{key_prefix}_{_safe_key(spec.workflow_id)}"
    with st.container(border=not in_tabs, key=card_key):
        if show_header:
            top_left, top_right = st.columns([3.2, 1.1], vertical_alignment="top")
            with top_left:
                card_badges: list[tuple[str, str]] = [(spec.category, "blue"), (spec.cadence, "neutral")]
                if failed_count:
                    card_badges.append((f"失败 {failed_count}", "red"))
                elif warning_count:
                    card_badges.append((f"未决 {warning_count}", "amber"))
                elif auto_steps and done_count == len(auto_steps):
                    card_badges.append(("当日完成", "green"))
                render_eyebrow("流程看板", card_badges)
                if not in_tabs:
                    st.subheader(spec.title)
                st.caption(spec.description)
            with top_right:
                if auto_steps:
                    pill_tone = "red" if failed_count else ("amber" if warning_count else "green")
                    render_status_pill(
                        "当日进度",
                        f"{done_count} / {len(auto_steps)}",
                        subtext=f"日志 {len(view.all_runs)} 条",
                        tone=pill_tone,
                    )
                else:
                    render_status_pill("执行模式", "手动信号", subtext=spec.cadence, tone="green")

        if auto_steps:
            done_ratio = done_count / len(auto_steps)
            st.progress(done_ratio)

        _render_step_timeline(view.steps)

        if view.artifacts:
            chips_html = "".join(
                (
                    f'<span class="stpl-ui-chip stpl-ui-chip-ok">'
                    f'<span class="stpl-ui-chip-label">{html.escape(artifact.label)}</span>'
                    f'<span class="stpl-ui-chip-meta">'
                    f'{html.escape(artifact.updated_at.astimezone(SHANGHAI).strftime("%H:%M") if artifact.updated_at else "已生成")}'
                    f"</span></span>"
                    if artifact.exists
                    else f'<span class="stpl-ui-chip stpl-ui-chip-muted">'
                    f'<span class="stpl-ui-chip-label">{html.escape(artifact.label)}</span>'
                    f'<span class="stpl-ui-chip-meta">未生成</span></span>'
                )
                for artifact in view.artifacts
            )
            st.markdown(
                f'<div class="stpl-ui-eyebrow" style="margin-top:8px;"><span>当日产物</span></div>'
                f'<div class="stpl-ui-chip-row">{chips_html}</div>',
                unsafe_allow_html=True,
            )

        with st.expander(f"查看阶段明细、定时配置与执行记录（{len(view.all_runs)} 条日志记录）", expanded=False):
            table = pd.DataFrame(_steps_table_rows(view.steps)).drop(columns=["策略/任务"])
            st.dataframe(table, width="stretch", hide_index=True, alt=f"{spec.title} 阶段明细与定时配置")

            if view.artifacts:
                artifact_df = pd.DataFrame(
                    [
                        {
                            "产物": item.label,
                            "相对路径": item.relative_path,
                            "状态": "已生成" if item.exists else "未生成",
                            "更新时间": _fmt_clock(item.updated_at),
                            "大小": _fmt_size(item.size_bytes),
                        }
                        for item in view.artifacts
                    ]
                )
                render_eyebrow("产物清单")
                st.dataframe(artifact_df, width="stretch", hide_index=True, alt=f"{spec.title} 产物清单")

            if view.all_runs:
                run_rows = [
                    {
                        "阶段": run.stage,
                        "级别": run.level,
                        "开始时间": _fmt_clock(run.started_at),
                        "结束时间": _fmt_clock(run.finished_at),
                        "耗时": _fmt_elapsed(run.elapsed_seconds),
                        "退出码": "—" if run.exit_code is None else str(run.exit_code),
                        "结果摘要": run.outcome,
                        "关键明细": " / ".join(run.highlights) if run.highlights else "—",
                    }
                    for run in view.all_runs
                ]
                render_eyebrow("当日日志执行流水（已脱敏）")
                st.dataframe(pd.DataFrame(run_rows), width="stretch", hide_index=True, alt=f"{spec.title} 执行记录")
            else:
                st.caption("选定日期暂无该任务的服务执行日志。")


def render_strategy_workflow_section(
    strategy_id: str,
    *,
    repo_root: Path = REPO_ROOT,
    now: datetime | None = None,
    systemd_reader: Callable[[Sequence[WorkflowStepSpec]], dict[str, SystemdUnitStatus]] | None = query_systemd_statuses,
) -> bool:
    """在策略管理页中内嵌展示单个策略的每日执行流程。返回是否存在流程定义。"""
    inject_workspace_theme()
    spec = workflow_for_strategy(strategy_id)
    if spec is None:
        return False
    current_now = now.astimezone(SHANGHAI) if now is not None else datetime.now(SHANGHAI)
    dates = available_workflow_dates(logs_root=repo_root / "logs", specs=(spec,), today=current_now.date())
    selected_date = st.selectbox(
        "执行日期",
        options=dates,
        format_func=lambda item: f"{item:%Y-%m-%d}" + ("（今天）" if item == current_now.date() else ""),
        key=f"strategy_workflow_date:{strategy_id}",
    )
    views = load_daily_workflows(
        selected_date,
        repo_root=repo_root,
        now=current_now,
        specs=(spec,),
        systemd_reader=systemd_reader,
    )
    render_workflow_card(views[0], show_header=True, key_prefix="embedded")
    return True


def _render_workflow_cards(views: Sequence[WorkflowDayView]) -> None:
    by_id = {view.spec.workflow_id: view for view in views}
    husky = {label: by_id[key] for key, label in _HUSKY_TABS.items() if key in by_id}
    if len(husky) > 1:
        with st.container(border=True, key="stpl_wf_page_attack_husky"):
            st.subheader("进击的哈士奇")
            tabs = st.tabs(list(husky), key="daily_workflow_husky_milestone")
            for tab, view in zip(tabs, husky.values(), strict=True):
                with tab:
                    render_workflow_card(view, in_tabs=True)

    for view in views:
        if len(husky) > 1 and view.spec.workflow_id in _HUSKY_TABS:
            continue
        render_workflow_card(view)


def _next_pending_label(all_steps: Sequence[StepExecutionView]) -> tuple[str, str]:
    def describe(step: StepExecutionView) -> str:
        name = step.workflow_title if step.workflow_id in _HUSKY_TABS else step.workflow_title.split(" ")[0]
        return f"{name} · {step.spec.title}"

    pending = [
        item
        for item in all_steps
        if item.status == "pending" and item.spec.scheduled_time
    ]
    if pending:
        soonest = min(pending, key=lambda item: item.spec.scheduled_time)
        return soonest.spec.scheduled_time, describe(soonest)
    running = [item for item in all_steps if item.status == "running"]
    if running:
        return "执行中", describe(running[0])
    return "当日已结束", "无剩余定时步骤"


def render_daily_workflow_page(
    *,
    repo_root: Path = REPO_ROOT,
    now: datetime | None = None,
    specs: Sequence[WorkflowSpec] = WORKFLOW_SPECS,
    systemd_reader: Callable[[Sequence[WorkflowStepSpec]], dict[str, SystemdUnitStatus]] | None = query_systemd_statuses,
) -> None:
    """渲染顶层「每日流程」页面，展示各策略与共享行情任务的每日执行流程与实跑状态。"""
    inject_workspace_theme()
    current_now = now.astimezone(SHANGHAI) if now is not None else datetime.now(SHANGHAI)
    dates = available_workflow_dates(logs_root=repo_root / "logs", specs=specs, today=current_now.date())

    with st.container(border=True, key="stpl_hero_workflow"):
        render_eyebrow("每日调度 • DAILY EXECUTION WORKFLOW", [("只读视图", "neutral"), ("北京时间 UTC+8", "blue")])
        st.header("策略每日执行流程")
        st.caption(
            "只读展示各策略与行情底座的每日定时编排、当前阶段进度、执行日志摘要与当日产物，所有时间均为北京时间（UTC+8）。"
        )

        col_date, col_cat, col_refresh = st.columns([2.0, 3.0, 1.1], vertical_alignment="bottom")
        with col_date:
            selected_date: date = st.selectbox(
                "查看日期",
                options=dates,
                format_func=lambda item: f"{item:%Y-%m-%d}" + ("（今天）" if item == current_now.date() else ""),
                key="daily_workflow_date",
            )
        with col_cat:
            category = st.segmented_control(
                "任务分类",
                options=["全部", "策略执行", "数据底座", "周频信号"],
                default="全部",
                key="daily_workflow_category",
            ) or "全部"
        with col_refresh:
            if st.button("刷新状态", icon=":material/refresh:", type="primary", width="stretch", key="daily_workflow_refresh"):
                st.rerun()

        filtered_specs = tuple(spec for spec in specs if category == "全部" or spec.category == category)
        views = load_daily_workflows(
            selected_date,
            repo_root=repo_root,
            now=current_now,
            specs=filtered_specs,
            systemd_reader=systemd_reader,
        )

        all_steps = [step for view in views for step in view.steps]
        auto_steps = [step for step in all_steps if step.spec.timer_unit is not None]
        completed_count = sum(step.status == "completed" for step in auto_steps)
        warning_count = sum(step.status == "warning" for step in auto_steps)
        failed_count = sum(step.status == "failed" for step in auto_steps)

        unique_timers = {
            step.spec.timer_unit: step.unit_status
            for step in auto_steps
            if step.spec.timer_unit
        }
        active_timers = sum(
            1 for unit in unique_timers.values() if unit is not None and unit.timer_active == "active"
        )
        next_time, next_desc = _next_pending_label(auto_steps)

        kpi1, kpi2, kpi3, kpi4 = st.columns(4)
        kpi1.metric(
            "当日完成进度",
            f"{completed_count + warning_count} / {len(auto_steps)}",
            delta=f"完全通过 {completed_count} 步" if auto_steps else None,
            border=True,
        )
        kpi2.metric(
            "异常与未决",
            f"失败 {failed_count} · 未决 {warning_count}",
            border=True,
        )
        kpi3.metric(
            "定时单元在线",
            f"{active_timers} / {len(unique_timers)}" if unique_timers else "0 / 0",
            border=True,
        )
        kpi4.metric(
            "下一触发节点",
            next_time,
            delta=next_desc,
            border=True,
        )

    with st.container(border=True, key="stpl_sec_workflow_tabs"):
        render_section_header("执行视图", "分策略流程看板与全天时间轴", badges=[(f"共 {len(views)} 项任务", "neutral")])
        tab_cards, tab_timeline = st.tabs(("分策略流程看板", "全天跨策略时间轴"))
        with tab_cards:
            _render_workflow_cards(views)

        with tab_timeline:
            ordered_steps = sorted(
                all_steps,
                key=lambda item: (item.spec.scheduled_time or "99:99", item.workflow_title),
            )
            timeline_df = pd.DataFrame(_steps_table_rows(ordered_steps))
            st.dataframe(timeline_df, width="stretch", hide_index=True, alt="全天跨策略执行时间轴")
