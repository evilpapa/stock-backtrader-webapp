"""只读解析各策略与共享行情任务的每日执行流程、日志记录、产物与 systemd 定时状态。"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
REPO_ROOT = Path(__file__).resolve().parents[1]

StepStatus = Literal["completed", "warning", "failed", "running", "pending", "missed", "manual"]

_LOG_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\s*\|\s*"
    r"(?P<level>[A-Z]+)\s*\|\s*"
    r"(?P<prefix>[a-z0-9_]+)\[(?P<stage>[a-z0-9_]+)\]\s*\|\s*"
    r"(?P<message>.*)$"
)
_EXIT_CODE_RE = re.compile(r"\bexit_code=(-?\d+)\b")
_ELAPSED_RE = re.compile(r"\belapsed=([0-9]+(?:\.[0-9]+)?)s\b")
_OUTCOME_RE = re.compile(r"\boutcome=(.+?)(?:\s+elapsed=[0-9.]+s|\s+status=\S+|\s*$)")
_STATUS_RE = re.compile(r"\bstatus=([a-z0-9_]+)\b")
_ACCOUNT_REDACT_RE = re.compile(r"\baccount=\S+")
_PATH_REDACT_RE = re.compile(r"\b(?:datadir|output_dir|state_dir)=\S+")
_LOG_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class ArtifactSpec:
    label: str
    pattern: str  # Relative to state_dir; supports {ymd} (YYYYMMDD) and {iso} (YYYY-MM-DD)


@dataclass(frozen=True)
class WorkflowStepSpec:
    step_id: str
    stage: str
    title: str
    scheduled_time: str  # HH:MM or HH:MM:SS (Asia/Shanghai), empty for manual steps
    cutoff_time: str  # Latest allowed start time (HH:MM or HH:MM:SS), empty if none
    timeout_label: str
    enable_orders: bool
    summary: str
    timer_unit: str | None = None
    service_unit: str | None = None
    schedule_rule: str = "交易日"


@dataclass(frozen=True)
class WorkflowSpec:
    workflow_id: str
    title: str
    category: Literal["策略执行", "数据底座", "周频信号"]
    cadence: str
    description: str
    log_subdir: str | None
    log_prefix: str | None
    state_subdir: str | None
    strategy_ids: tuple[str, ...]
    steps: tuple[WorkflowStepSpec, ...]
    artifacts: tuple[ArtifactSpec, ...] = ()


@dataclass(frozen=True)
class StageRunRecord:
    stage: str
    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None
    outcome: str
    elapsed_seconds: float | None
    level: str
    highlights: tuple[str, ...] = ()


@dataclass(frozen=True)
class SystemdUnitStatus:
    timer_unit: str
    service_unit: str
    timer_enabled: str
    timer_active: str
    service_active: str
    next_trigger: str
    last_trigger: str
    last_result: str


@dataclass(frozen=True)
class ArtifactStatus:
    label: str
    relative_path: str
    exists: bool
    updated_at: datetime | None
    size_bytes: int | None


@dataclass(frozen=True)
class StepExecutionView:
    workflow_id: str
    workflow_title: str
    category: str
    spec: WorkflowStepSpec
    status: StepStatus
    matched_run: StageRunRecord | None
    run_count: int
    unit_status: SystemdUnitStatus | None


@dataclass(frozen=True)
class WorkflowDayView:
    spec: WorkflowSpec
    target_date: date
    steps: tuple[StepExecutionView, ...]
    artifacts: tuple[ArtifactStatus, ...]
    all_runs: tuple[StageRunRecord, ...]
    log_exists: bool


_HUSKY_ARTIFACTS = (
    ArtifactSpec("盘前候选汇总", "premarket_{ymd}.json"),
    ArtifactSpec("竞价打分候选", "picks_{ymd}.csv"),
    ArtifactSpec("精选候选", "shortlist_{ymd}.csv"),
    ArtifactSpec("成交批次台账", "lots.json"),
    ArtifactSpec("账户快照", "runs/{ymd}/account.json"),
    ArtifactSpec("委托归档", "runs/{ymd}/orders.csv"),
)


WORKFLOW_SPECS: tuple[WorkflowSpec, ...] = (
    WorkflowSpec(
        workflow_id="attack_husky_milestone_1",
        title="进击的哈士奇 (milestone-1)",
        category="策略执行",
        cadence="每个交易日（模拟盘）",
        description="2027 年使用重新训练的 17 个年度模型。09:24:57 竞价评分并限时申报，盘中按涨停锁仓、炸板即卖规则分批卖出，盘后两次对账。",
        log_subdir="attack_husky",
        log_prefix="attack_husky",
        state_subdir="data/trading/attack_husky_milestone_1",
        strategy_ids=("attack_husky_milestone_1", "attack_husky_k5_ens20_pos345", "attack_husky"),
        steps=(
            WorkflowStepSpec(
                step_id="husky:prepare",
                stage="prepare",
                title="盘前同步与候选池生成",
                scheduled_time="08:35",
                cutoff_time="08:50",
                timeout_label="20 分钟",
                enable_orders=False,
                summary="校验交易日历，同步至上一交易日的日频数据，生成盘前候选池并核验对应交易年的模型。",
                timer_unit="attack-husky-prepare.timer",
                service_unit="attack-husky-prepare.service",
            ),
            WorkflowStepSpec(
                step_id="husky:auction",
                stage="auction",
                title="集合竞价采集与买单",
                scheduled_time="09:19:30",
                cutoff_time="09:20:00",
                timeout_label="15 分钟",
                enable_orders=True,
                summary="09:20–09:24:57 流式采集竞价路径，09:24:57 模型评分并限时申报，09:30:05 同步并落盘批次。",
                timer_unit="attack-husky-auction.timer",
                service_unit="attack-husky-auction.service",
            ),
            WorkflowStepSpec(
                step_id="husky:sell",
                stage="sell",
                title="盘中分批卖出监控",
                scheduled_time="09:30:30",
                cutoff_time="09:31:30",
                timeout_label="340 分钟",
                enable_orders=True,
                summary="09:31–10:00 采集分钟路径并运行卖出模型，按因果涨停锁仓/炸板即卖状态机逐分钟执行卖出。",
                timer_unit="attack-husky-sell.timer",
                service_unit="attack-husky-sell.service",
            ),
            WorkflowStepSpec(
                step_id="husky:cleanup",
                stage="cleanup",
                title="盘尾撤单清理",
                scheduled_time="14:53",
                cutoff_time="14:54",
                timeout_label="5 分钟",
                enable_orders=True,
                summary="撤销本策略未成交挂单并同步终态（120 秒）。",
                timer_unit="attack-husky-cleanup.timer",
                service_unit="attack-husky-cleanup.service",
            ),
            WorkflowStepSpec(
                step_id="husky:reconcile_1",
                stage="reconcile",
                title="盘后初核对账",
                scheduled_time="15:15",
                cutoff_time="15:30",
                timeout_label="5 分钟",
                enable_orders=False,
                summary="排在小市值对账之后执行，核对账户持仓、批次与净值日志。",
                timer_unit="attack-husky-reconcile.timer",
                service_unit="attack-husky-reconcile.service",
            ),
            WorkflowStepSpec(
                step_id="husky:reconcile_2",
                stage="reconcile",
                title="盘后终核归档",
                scheduled_time="16:05",
                cutoff_time="16:20",
                timeout_label="5 分钟",
                enable_orders=False,
                summary="盘后复核对账并刷新当日最终净值归档。",
                timer_unit="attack-husky-reconcile.timer",
                service_unit="attack-husky-reconcile.service",
            ),
        ),
        artifacts=_HUSKY_ARTIFACTS,
    ),
    WorkflowSpec(
        workflow_id="attack_husky_milestone_2",
        title="进击的哈士奇 (milestone-2)",
        category="策略执行",
        cadence="每个交易日（模拟盘）",
        description="2027 年使用重新训练的 17 个共用模型和 9 个扩展模型。竞价时按市场广度和可用预算筛选第五席，低开走弱时提前分批卖出，盘后两次对账。",
        log_subdir="attack_husky_milestone_2",
        log_prefix="attack_husky",
        state_subdir="data/trading/attack_husky_milestone_2",
        strategy_ids=("attack_husky_milestone_2",),
        steps=(
            WorkflowStepSpec(
                step_id="husky_m2:prepare",
                stage="prepare",
                title="盘前同步与双池准备",
                scheduled_time="08:42",
                cutoff_time="",
                timeout_label="20 分钟",
                enable_orders=False,
                summary="同步至上一交易日的日频数据，校验模型并准备主池和触板回落替补池。",
                timer_unit="attack-husky-m2-prepare.timer",
                service_unit="attack-husky-m2-prepare.service",
            ),
            WorkflowStepSpec(
                step_id="husky_m2:auction",
                stage="auction",
                title="集合竞价选股与买单",
                scheduled_time="09:18:30",
                cutoff_time="09:20:00",
                timeout_label="16 分钟",
                enable_orders=True,
                summary="09:20 开始采集，09:24:57 冻结快照，校验市场广度和第五席预算，09:25 前提交模拟买单。",
                timer_unit="attack-husky-m2-auction.timer",
                service_unit="attack-husky-m2-auction.service",
            ),
            WorkflowStepSpec(
                step_id="husky_m2:sell",
                stage="sell",
                title="盘中快卖与分批卖出",
                scheduled_time="09:30:35",
                cutoff_time="",
                timeout_label="340 分钟",
                enable_orders=True,
                summary="检查可卖旧仓的低开幅度和前五分钟走势，触发快卖时从第七分钟起分批卖出，其余按 10 点模型处理。",
                timer_unit="attack-husky-m2-sell.timer",
                service_unit="attack-husky-m2-sell.service",
            ),
            WorkflowStepSpec(
                step_id="husky_m2:cleanup",
                stage="cleanup",
                title="盘尾撤单清理",
                scheduled_time="14:55",
                cutoff_time="",
                timeout_label="5 分钟",
                enable_orders=True,
                summary="同步并撤销本策略的未成交挂单，每 5 秒核验一次，持续 80 秒。",
                timer_unit="attack-husky-m2-cleanup.timer",
                service_unit="attack-husky-m2-cleanup.service",
            ),
            WorkflowStepSpec(
                step_id="husky_m2:reconcile_1",
                stage="reconcile",
                title="盘后初核对账",
                scheduled_time="15:18",
                cutoff_time="",
                timeout_label="5 分钟",
                enable_orders=False,
                summary="核对模拟钱包、持仓与未决委托，记录当日净值。",
                timer_unit="attack-husky-m2-reconcile.timer",
                service_unit="attack-husky-m2-reconcile.service",
            ),
            WorkflowStepSpec(
                step_id="husky_m2:reconcile_2",
                stage="reconcile",
                title="盘后终核归档",
                scheduled_time="16:08",
                cutoff_time="",
                timeout_label="5 分钟",
                enable_orders=False,
                summary="复核盘后估值并刷新同一交易日的净值归档。",
                timer_unit="attack-husky-m2-reconcile.timer",
                service_unit="attack-husky-m2-reconcile.service",
            ),
        ),
        artifacts=_HUSKY_ARTIFACTS,
    ),
    WorkflowSpec(
        workflow_id="small_cap_v5_blend50",
        title="小市值 V5 双引擎 (V5_Blend50_QE)",
        category="策略执行",
        cadence="每个交易日（含 16:00 盘后归档）",
        description="50% V5_S1（V3 五道风控）+ 50% V5_S4（微盘择时）季调合并目标；盘前出权重、开盘先卖后买调仓、盘中两次幂等续跑、盘尾撤单与盘后双轮对账。",
        log_subdir="small_cap",
        log_prefix="small_cap",
        state_subdir="data/trading/small_cap_v5_blend50",
        strategy_ids=("small_cap_v5_blend50", "small_cap"),
        steps=(
            WorkflowStepSpec(
                step_id="small_cap:prepare",
                stage="prepare",
                title="盘前同步与信号生成",
                scheduled_time="08:30",
                cutoff_time="08:45",
                timeout_label="20 分钟",
                enable_orders=False,
                summary="增量同步全市场日频、指数与日经 ETF 数据，计算风控状态并生成当日目标权重。",
                timer_unit="small-cap-v5-prepare.timer",
                service_unit="small-cap-v5-prepare.service",
            ),
            WorkflowStepSpec(
                step_id="small_cap:execute",
                stage="execute",
                title="开盘调仓执行",
                scheduled_time="09:31",
                cutoff_time="09:32",
                timeout_label="15 分钟",
                enable_orders=True,
                summary="按当日目标权重执行先卖后买调仓，持续观察 600 秒并自动刷新报价推进买入。",
                timer_unit="small-cap-v5-execute.timer",
                service_unit="small-cap-v5-execute.service",
            ),
            WorkflowStepSpec(
                step_id="small_cap:resume_am",
                stage="resume",
                title="上午幂等续跑",
                scheduled_time="10:00",
                cutoff_time="10:01",
                timeout_label="10 分钟",
                enable_orders=True,
                summary="沿用当日批次幂等推进上午未完成调仓委托（300 秒观察窗口）。",
                timer_unit="small-cap-v5-resume.timer",
                service_unit="small-cap-v5-resume.service",
            ),
            WorkflowStepSpec(
                step_id="small_cap:resume_pm",
                stage="resume",
                title="午盘幂等续跑",
                scheduled_time="13:30",
                cutoff_time="13:31",
                timeout_label="10 分钟",
                enable_orders=True,
                summary="沿用当日批次幂等推进午盘未完成调仓委托（300 秒观察窗口）。",
                timer_unit="small-cap-v5-resume.timer",
                service_unit="small-cap-v5-resume.service",
            ),
            WorkflowStepSpec(
                step_id="small_cap:cleanup",
                stage="cleanup",
                title="盘尾撤单清理",
                scheduled_time="14:50",
                cutoff_time="14:51",
                timeout_label="5 分钟",
                enable_orders=True,
                summary="撤销本策略剩余未成交挂单并同步终态（180 秒），防止未决订单阻塞次日推进。",
                timer_unit="small-cap-v5-cleanup.timer",
                service_unit="small-cap-v5-cleanup.service",
            ),
            WorkflowStepSpec(
                step_id="small_cap:reconcile_1",
                stage="reconcile",
                title="盘后初核对账",
                scheduled_time="15:10",
                cutoff_time="15:25",
                timeout_label="5 分钟",
                enable_orders=False,
                summary="收盘后只读对账，校验现金、持仓与未决单并更新当日净值归档。",
                timer_unit="small-cap-v5-reconcile.timer",
                service_unit="small-cap-v5-reconcile.service",
            ),
            WorkflowStepSpec(
                step_id="small_cap:reconcile_2",
                stage="reconcile",
                title="盘后终核归档",
                scheduled_time="16:00",
                cutoff_time="16:15",
                timeout_label="5 分钟",
                enable_orders=False,
                summary="盘后刷新收盘估值与最终净值快照（每日 16:00 触发，休市自动跳过）。",
                timer_unit="small-cap-v5-reconcile.timer",
                service_unit="small-cap-v5-reconcile.service",
                schedule_rule="每日（休市跳过）",
            ),
        ),
        artifacts=(
            ArtifactSpec("盘前信号", "signal_{ymd}.json"),
            ArtifactSpec("目标权重", "targets_{ymd}.csv"),
            ArtifactSpec("账户快照", "runs/{ymd}/account.json"),
            ArtifactSpec("持仓快照", "runs/{ymd}/holdings.csv"),
            ArtifactSpec("委托归档", "runs/{ymd}/orders.csv"),
        ),
    ),
    WorkflowSpec(
        workflow_id="market_data",
        title="共享行情数据采集与归档",
        category="数据底座",
        cadence="每个交易日",
        description="为全策略提供早盘集合竞价全推录制与盘后 1 分钟 K 线批量解析归档，不触发任何交易委托。",
        log_subdir="market_data",
        log_prefix="market_data",
        state_subdir=None,
        strategy_ids=(),
        steps=(
            WorkflowStepSpec(
                step_id="market_data:open_auction",
                stage="open_auction",
                title="集合竞价全推录制",
                scheduled_time="09:14",
                cutoff_time="09:15",
                timeout_label="20 分钟",
                enable_orders=False,
                summary="09:14–09:26 实时订阅录制全市场集合竞价全推快照并原子发布 Parquet。",
                timer_unit="market-data-open-auction.timer",
                service_unit="market-data-open-auction.service",
            ),
            WorkflowStepSpec(
                step_id="market_data:minute_archive",
                stage="minute_archive",
                title="盘后 1m 分钟线归档",
                scheduled_time="18:45",
                cutoff_time="23:59",
                timeout_label="90 分钟",
                enable_orders=False,
                summary="盘后批量下载、解析并归档全市场 1 分钟 K 线（失败每 5 分钟自动重试）。",
                timer_unit="market-data-minute-archive.timer",
                service_unit="market-data-minute-archive.service",
            ),
        ),
    ),
    WorkflowSpec(
        workflow_id="sector_rotation_dual",
        title="双轮配置行业 ETF（周频信号）",
        category="周频信号",
        cadence="每周一盘前 08:30 后手动运行",
        description="周频手工信号脚本（scripts/sector_rotation_dual_weekly.py），仅输出目标权重与调仓差异，不连接柜台下单。",
        log_subdir=None,
        log_prefix=None,
        state_subdir="examples/sector_rotation_dual/live",
        strategy_ids=("sector_rotation_dual",),
        steps=(
            WorkflowStepSpec(
                step_id="sector_rotation_dual:weekly_signal",
                stage="weekly_signal",
                title="周频目标仓位试算与确认",
                scheduled_time="08:30",
                cutoff_time="09:25",
                timeout_label="手动执行",
                enable_orders=False,
                summary="周一 Tushare 份额入库后运行试算并按需 --commit 更新 live/state.json 与目标权重 CSV。",
                timer_unit=None,
                service_unit=None,
                schedule_rule="每周一手动",
            ),
        ),
        artifacts=(
            ArtifactSpec("ETF 标的池", "pool.csv"),
            ArtifactSpec("持仓状态", "state.json"),
        ),
    ),
)


def workflow_for_strategy(strategy_id: str) -> WorkflowSpec | None:
    """按策略 ID 查找对应的执行流程定义。"""
    for spec in WORKFLOW_SPECS:
        if strategy_id in spec.strategy_ids:
            return spec
    return None


def _parse_hhmmss(text: str) -> time | None:
    if not text:
        return None
    parts = [int(item) for item in text.split(":")]
    if len(parts) == 2:
        return time(parts[0], parts[1], 0)
    if len(parts) == 3:
        return time(parts[0], parts[1], parts[2])
    return None


def _redact_text(text: str) -> str:
    cleaned = _ACCOUNT_REDACT_RE.sub("account=***", text)
    cleaned = _PATH_REDACT_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def _parse_log_timestamp(raw: str) -> datetime | None:
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=SHANGHAI)
        except ValueError:
            continue
    return None


def parse_daily_log(log_path: Path, *, expected_prefix: str | None = None) -> tuple[StageRunRecord, ...]:
    """只读解析单日服务日志，提取各阶段的起止时间、退出码、耗时与脱敏摘要。"""
    if not log_path.is_file():
        return ()
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ()

    completed: list[StageRunRecord] = []
    active_by_stage: dict[str, dict[str, object]] = {}

    for line in lines:
        match = _LOG_LINE_RE.match(line)
        if not match:
            continue
        prefix = match.group("prefix")
        if expected_prefix and prefix != expected_prefix:
            continue
        stage = match.group("stage")
        level = match.group("level")
        message = match.group("message").strip()
        ts = _parse_log_timestamp(match.group("ts"))

        is_start = (
            message.startswith(f"启动阶段 {stage}")
            or message.startswith("启动集合竞价全推录制")
            or message.startswith("启动盘后 1m 归档")
        )
        is_end = (
            message.startswith(f"阶段结束 {stage}")
            or message.startswith("集合竞价全推录制结束")
            or message.startswith("盘后 1m 归档结束")
        )

        if is_start:
            # 若同一阶段前一次启动未记录结束，先归档为未闭合记录，避免覆盖丢弃。
            previous = active_by_stage.pop(stage, None)
            if previous is not None:
                completed.append(
                    StageRunRecord(
                        stage=stage,
                        started_at=previous["started_at"],  # type: ignore[arg-type]
                        finished_at=None,
                        exit_code=None,
                        outcome="前次运行未记录结束（可能被重试或中断）",
                        elapsed_seconds=None,
                        level="WARNING",
                        highlights=tuple(previous["highlights"]),  # type: ignore[arg-type]
                    )
                )
            active_by_stage[stage] = {
                "started_at": ts,
                "highlights": [],
            }
            continue

        if is_end:
            current = active_by_stage.pop(stage, None)
            started_at = current["started_at"] if current is not None else None
            highlights = tuple(current["highlights"]) if current is not None else ()
            exit_match = _EXIT_CODE_RE.search(message)
            exit_code = int(exit_match.group(1)) if exit_match else None
            elapsed_match = _ELAPSED_RE.search(message)
            elapsed = float(elapsed_match.group(1)) if elapsed_match else None
            outcome_match = _OUTCOME_RE.search(message)
            outcome = _redact_text(outcome_match.group(1)) if outcome_match else ""
            if exit_code is None:
                status_match = _STATUS_RE.search(message)
                status_token = status_match.group(1) if status_match else ""
                if level == "ERROR":
                    exit_code = 1
                elif status_token in {"published", "skipped", "completed"} or outcome in {"非交易日"}:
                    exit_code = 0
                elif level in {"INFO", "WARNING"}:
                    exit_code = 0
            if not outcome:
                outcome = "执行完成" if exit_code == 0 else "执行结束"
            completed.append(
                StageRunRecord(
                    stage=stage,
                    started_at=started_at,  # type: ignore[arg-type]
                    finished_at=ts,
                    exit_code=exit_code,
                    outcome=outcome,
                    elapsed_seconds=elapsed,
                    level=level,
                    highlights=highlights,  # type: ignore[arg-type]
                )
            )
            continue

        if stage in active_by_stage and (
            message.startswith("竞价报单结束")
            or message.startswith("竞价流式采集完成")
            or level in {"WARNING", "ERROR"}
        ):
            highlights_list = active_by_stage[stage]["highlights"]
            assert isinstance(highlights_list, list)
            if len(highlights_list) < 5:
                highlights_list.append(_redact_text(message))

    for stage, pending in active_by_stage.items():
        completed.append(
            StageRunRecord(
                stage=stage,
                started_at=pending["started_at"],  # type: ignore[arg-type]
                finished_at=None,
                exit_code=None,
                outcome="运行中或尚未记录结束",
                elapsed_seconds=None,
                level="INFO",
                highlights=tuple(pending["highlights"]),  # type: ignore[arg-type]
            )
        )

    completed.sort(key=lambda item: (item.started_at or item.finished_at or datetime.min.replace(tzinfo=SHANGHAI)))
    return tuple(completed)


def available_workflow_dates(
    *,
    logs_root: Path = REPO_ROOT / "logs",
    specs: Sequence[WorkflowSpec] = WORKFLOW_SPECS,
    today: date | None = None,
) -> list[date]:
    """收集已有服务日志的日期列表（降序），始终包含今天。"""
    current_day = today or datetime.now(SHANGHAI).date()
    dates: set[date] = {current_day}
    for spec in specs:
        if not spec.log_subdir:
            continue
        directory = logs_root / spec.log_subdir
        if not directory.is_dir():
            continue
        for entry in directory.glob("*.log"):
            if _LOG_DATE_RE.match(entry.stem):
                try:
                    dates.add(date.fromisoformat(entry.stem))
                except ValueError:
                    continue
    return sorted(dates, reverse=True)


def query_systemd_statuses(
    steps: Sequence[WorkflowStepSpec],
    *,
    timeout_seconds: float = 3.0,
) -> dict[str, SystemdUnitStatus]:
    """只读查询各步骤关联的 systemd 用户级 timer/service 状态。失败时返回空字典。"""
    pairs: dict[str, str] = {}
    for step in steps:
        if step.timer_unit and step.service_unit:
            pairs[step.timer_unit] = step.service_unit
    if not pairs:
        return {}

    units: list[str] = []
    for timer_unit, service_unit in pairs.items():
        units.extend((timer_unit, service_unit))

    props = (
        "Id",
        "UnitFileState",
        "ActiveState",
        "SubState",
        "NextElapseUSecRealtime",
        "LastTriggerUSec",
        "Result",
        "ExecMainStatus",
    )
    cmd = [
        "systemctl",
        "--user",
        "show",
        *units,
        f"--property={','.join(props)}",
        "--no-pager",
    ]
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode != 0 or not completed.stdout.strip():
        return {}

    parsed: dict[str, dict[str, str]] = {}
    for block in completed.stdout.strip().split("\n\n"):
        item: dict[str, str] = {}
        for raw_line in block.splitlines():
            if "=" in raw_line:
                key, value = raw_line.split("=", 1)
                item[key.strip()] = value.strip()
        unit_id = item.get("Id")
        if unit_id:
            parsed[unit_id] = item

    statuses: dict[str, SystemdUnitStatus] = {}
    for timer_unit, service_unit in pairs.items():
        timer_info = parsed.get(timer_unit, {})
        service_info = parsed.get(service_unit, {})
        if not timer_info and not service_info:
            continue
        statuses[timer_unit] = SystemdUnitStatus(
            timer_unit=timer_unit,
            service_unit=service_unit,
            timer_enabled=timer_info.get("UnitFileState", "unknown") or "unknown",
            timer_active=timer_info.get("ActiveState", "unknown") or "unknown",
            service_active=service_info.get("ActiveState", "unknown") or "unknown",
            next_trigger=timer_info.get("NextElapseUSecRealtime", "") or "—",
            last_trigger=timer_info.get("LastTriggerUSec", "") or "—",
            last_result=service_info.get("Result", "") or "—",
        )
    return statuses


def _match_runs_to_steps(
    steps: Sequence[WorkflowStepSpec],
    runs: Sequence[StageRunRecord],
    target_date: date,
) -> dict[str, list[StageRunRecord]]:
    """将同阶段可能多次运行的记录按最近计划时间分配到对应步骤槽位。"""
    by_stage: dict[str, list[WorkflowStepSpec]] = {}
    for step in steps:
        by_stage.setdefault(step.stage, []).append(step)

    assigned: dict[str, list[StageRunRecord]] = {step.step_id: [] for step in steps}
    for run in runs:
        candidates = by_stage.get(run.stage, [])
        if not candidates:
            continue
        if len(candidates) == 1:
            candidate = candidates[0]
            sched = _parse_hhmmss(candidate.scheduled_time)
            run_ts = run.started_at or run.finished_at
            # 隔夜凌晨（06:00 前）的重试日志不属于当日盘后（15:00 后）的计划槽位。
            if sched is not None and sched >= time(15, 0) and run_ts is not None and run_ts.time() < time(6, 0):
                continue
            assigned[candidate.step_id].append(run)
            continue

        run_ts = run.started_at or run.finished_at
        if run_ts is None:
            assigned[candidates[0].step_id].append(run)
            continue

        def _distance_seconds(candidate: WorkflowStepSpec) -> float:
            sched = _parse_hhmmss(candidate.scheduled_time)
            if sched is None:
                return float("inf")
            sched_dt = datetime.combine(target_date, sched, tzinfo=SHANGHAI)
            return abs((run_ts - sched_dt).total_seconds())

        best = min(candidates, key=_distance_seconds)
        assigned[best.step_id].append(run)
    return assigned


def _derive_step_status(
    step: WorkflowStepSpec,
    step_runs: Sequence[StageRunRecord],
    unit_status: SystemdUnitStatus | None,
    *,
    target_date: date,
    now: datetime,
) -> tuple[StepStatus, StageRunRecord | None]:
    if step.timer_unit is None:
        return "manual", None

    is_today = target_date == now.date()
    service_running_now = is_today and unit_status is not None and unit_status.service_active in {"activating", "active"}

    if step_runs:
        latest = step_runs[-1]
        if latest.finished_at is None:
            if is_today:
                return "running", latest
            return "failed", latest
        if latest.exit_code == 0:
            return "completed", latest
        if latest.exit_code == 3:
            return "warning", latest
        return "failed", latest

    if service_running_now:
        return "running", None

    sched = _parse_hhmmss(step.scheduled_time)
    if target_date > now.date():
        return "pending", None
    if is_today and sched is not None:
        sched_dt = datetime.combine(target_date, sched, tzinfo=SHANGHAI)
        if now < sched_dt:
            return "pending", None
    return "missed", None


def _inspect_artifacts(spec: WorkflowSpec, target_date: date, repo_root: Path) -> tuple[ArtifactStatus, ...]:
    if not spec.artifacts or not spec.state_subdir:
        return ()
    ymd = target_date.strftime("%Y%m%d")
    iso = target_date.isoformat()
    base = repo_root / spec.state_subdir
    results: list[ArtifactStatus] = []
    for item in spec.artifacts:
        rel = item.pattern.format(ymd=ymd, iso=iso)
        full = base / rel
        if full.is_file():
            try:
                st = full.stat()
                updated = datetime.fromtimestamp(st.st_mtime, SHANGHAI)
                size = st.st_size
            except OSError:
                updated, size = None, None
            results.append(ArtifactStatus(item.label, rel, True, updated, size))
        else:
            results.append(ArtifactStatus(item.label, rel, False, None, None))
    return tuple(results)


def load_daily_workflows(
    target_date: date,
    *,
    repo_root: Path = REPO_ROOT,
    now: datetime | None = None,
    specs: Sequence[WorkflowSpec] = WORKFLOW_SPECS,
    systemd_reader: Callable[[Sequence[WorkflowStepSpec]], dict[str, SystemdUnitStatus]] | None = query_systemd_statuses,
) -> tuple[WorkflowDayView, ...]:
    """加载指定日期全部策略与行情任务的每日执行流程快照（只读）。"""
    current_now = now.astimezone(SHANGHAI) if now is not None else datetime.now(SHANGHAI)
    all_steps = [step for spec in specs for step in spec.steps]
    unit_statuses = systemd_reader(all_steps) if systemd_reader is not None else {}

    views: list[WorkflowDayView] = []
    for spec in specs:
        log_path = (repo_root / "logs" / spec.log_subdir / f"{target_date.isoformat()}.log") if spec.log_subdir else None
        log_exists = bool(log_path and log_path.is_file())
        runs = parse_daily_log(log_path, expected_prefix=spec.log_prefix) if log_exists and log_path else ()
        assigned = _match_runs_to_steps(spec.steps, runs, target_date)

        step_views: list[StepExecutionView] = []
        for step in spec.steps:
            step_runs = assigned.get(step.step_id, [])
            unit_status = unit_statuses.get(step.timer_unit) if step.timer_unit else None
            status, matched = _derive_step_status(
                step,
                step_runs,
                unit_status,
                target_date=target_date,
                now=current_now,
            )
            step_views.append(
                StepExecutionView(
                    workflow_id=spec.workflow_id,
                    workflow_title=spec.title,
                    category=spec.category,
                    spec=step,
                    status=status,
                    matched_run=matched,
                    run_count=len(step_runs),
                    unit_status=unit_status,
                )
            )
        artifacts = _inspect_artifacts(spec, target_date, repo_root)
        views.append(
            WorkflowDayView(
                spec=spec,
                target_date=target_date,
                steps=tuple(step_views),
                artifacts=artifacts,
                all_runs=runs,
                log_exists=log_exists,
            )
        )
    return tuple(views)
