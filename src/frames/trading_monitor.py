"""只读交易监控页面，从本地脱敏摘要副本渲染模拟与实盘状态，不引入交易执行栈。"""

from __future__ import annotations

import html
import json
import os
import shlex
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import streamlit as st

from src.monitor_summary import Summary, autonomous_snapshot, read_summary

ENV_MONITOR_DIR = "QUANT_MONITOR_DIR"
ENV_SIM_ALIAS = "QUANT_MONITOR_SIM_ALIAS"
ENV_LIVE_ALIAS = "QUANT_MONITOR_LIVE_ALIAS"
ENV_SIM_SOURCES = "QUANT_MONITOR_SIM_SOURCES"
MAX_SIM_SOURCES = 16
DEFAULT_MAX_AGE_SECONDS = 120
DEFAULT_REFRESH_SECONDS = 15
MISSING_TEXT = "—"
SHANGHAI = ZoneInfo("Asia/Shanghai")
_CACHE_STATE_KEY = "_trading_monitor_last_valid_summaries"
_SIM_SOURCE_KEYS_STATE_KEY = "_trading_monitor_sim_source_keys"
_MAX_ENV_FILE_BYTES = 65536
_ALLOWED_ENV_FILE_KEYS = frozenset({ENV_MONITOR_DIR, ENV_SIM_SOURCES})
_UNSAFE_UNQUOTED_CHARS = frozenset("$`;|&<>()*?\\")

_MONITOR_THEME_CSS = """
<style>
[class*="st-key-stpl_mon_"] {
	background: #ffffff;
	border-color: #e2e8f0;
	border-radius: 16px;
	box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
}
[class*="st-key-stpl_mon_hero"] h1,
[class*="st-key-stpl_mon_hero"] h2 {
	color: #0f172a;
	font-size: 1.95rem;
	font-weight: 800;
	line-height: 1.18;
	letter-spacing: -0.02em;
	padding-top: 0;
	padding-bottom: 4px;
	margin: 0;
}
[class*="st-key-stpl_mon_env_"] h3 {
	color: #0f172a;
	font-size: 1.28rem;
	font-weight: 750;
	line-height: 1.25;
	padding-top: 0;
	padding-bottom: 4px;
	margin: 0;
}
[class*="st-key-stpl_mon_"] [data-testid="stMetric"] {
	background: #f8fafc;
	border: 1px solid #eef0f4;
	border-radius: 12px;
	padding: 13px 15px 12px 15px;
}
[class*="st-key-stpl_mon_"] [data-testid="stMetricLabel"] p {
	color: #475569;
	font-size: 0.82rem;
	font-weight: 500;
}
[class*="st-key-stpl_mon_"] [data-testid="stMetricValue"] {
	color: #0f172a;
	font-size: 1.38rem;
	font-weight: 750;
	letter-spacing: -0.02em;
	font-variant-numeric: tabular-nums;
}
.stpl-mon-eyebrow {
	color: #64748b;
	font-size: 0.80rem;
	font-weight: 600;
	letter-spacing: 0.04em;
	margin-bottom: 4px;
	display: flex;
	align-items: center;
	flex-wrap: wrap;
	gap: 8px;
}
.stpl-mon-sec-title {
	color: #0f172a;
	font-size: 1.04rem;
	font-weight: 700;
	margin: 10px 0 6px 0;
}
.stpl-mon-badge {
	display: inline-flex;
	align-items: center;
	font-size: 0.76rem;
	font-weight: 600;
	padding: 2px 10px;
	border-radius: 6px;
	line-height: 1.45;
}
.stpl-mon-badge-neutral { background: #f8fafc; border: 1px solid #e2e8f0; color: #475569; }
.stpl-mon-badge-green { background: #ecfdf5; border: 1px solid #a7f3d0; color: #059669; }
.stpl-mon-badge-amber { background: #fffbeb; border: 1px solid #fde68a; color: #b45309; }
.stpl-mon-badge-red { background: #fef2f2; border: 1px solid #fecaca; color: #dc2626; }
.stpl-mon-badge-blue { background: #eff6ff; border: 1px solid #bfdbfe; color: #2563eb; }
.stpl-mon-pill {
	display: flex;
	flex-direction: column;
	align-items: flex-end;
	gap: 3px;
	padding: 9px 14px;
	border-radius: 12px;
	border: 1px solid #e2e8f0;
	background: #f8fafc;
}
.stpl-mon-pill-green {
	border-color: #bbf7d0;
	background: linear-gradient(135deg, #f0fdf4 0%, #dcfce7 100%);
	color: #166534;
}
.stpl-mon-pill-amber {
	border-color: #fed7aa;
	background: linear-gradient(135deg, #fffbeb 0%, #ffedd5 100%);
	color: #9a3412;
}
.stpl-mon-pill-red {
	border-color: #fecaca;
	background: linear-gradient(135deg, #fff5f5 0%, #ffe4e6 100%);
	color: #991b1b;
}
.stpl-mon-pill-neutral {
	border-color: #e2e8f0;
	background: #f8fafc;
	color: #475569;
}
.stpl-mon-pill-label { font-size: 0.72rem; font-weight: 600; letter-spacing: 0.06em; opacity: 0.78; }
.stpl-mon-pill-value { font-size: 1.18rem; font-weight: 800; line-height: 1.15; }
</style>
"""

_ENVIRONMENTS: tuple[tuple[Literal["sim", "live"], str, str, str], ...] = (
    ("sim", "模拟环境", ENV_SIM_ALIAS, "sim.json"),
    ("live", "实盘环境", ENV_LIVE_ALIAS, "live.json"),
)

MODE_LABELS: dict[str, str] = {
    "normal": "正常",
    "sell_only": "仅卖出",
    "paused": "已暂停",
    "emergency_stop": "紧急停止",
}

AUTH_WINDOW_LABELS: dict[str, str] = {
    "missing": "缺失",
    "future": "未生效",
    "current": "有效",
    "expired": "已过期",
}

EVENT_KIND_LABELS: dict[str, str] = {
    "denied": "风控拦截",
    "control": "控制变更",
    "control_rejected": "控制拒绝",
}


@dataclass(frozen=True)
class _EnvironmentView:
    environment: Literal["sim", "live"]
    title: str
    account_alias: str | None
    status: Literal["unconfigured", "fresh", "stale", "cached_stale", "unavailable"]
    summary: Summary | None
    stale: bool


def _env_value(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _fmt_count(value: int | None) -> str:
    return MISSING_TEXT if value is None else str(value)


def _fmt_text(value: str | None) -> str:
    return MISSING_TEXT if value is None else value


def _fmt_time(value: datetime) -> str:
    return value.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _badge_html(text: str, tone: str) -> str:
    return f'<span class="stpl-mon-badge stpl-mon-badge-{tone}">{html.escape(text)}</span>'


def _pill_html(label: str, value: str, tone: str) -> str:
    return (
        f'<div class="stpl-mon-pill stpl-mon-pill-{tone}">'
        f'<div class="stpl-mon-pill-label">{html.escape(label)}</div>'
        f'<div class="stpl-mon-pill-value">{html.escape(value)}</div>'
        f"</div>"
    )


def _summary_cache() -> dict[tuple[str, str, str], Summary]:
    cache = st.session_state.get(_CACHE_STATE_KEY)
    if not isinstance(cache, dict):
        cache = {}
        st.session_state[_CACHE_STATE_KEY] = cache
    return cache


def _valid_cached_summary(
    cache: dict[tuple[str, str, str], Summary],
    cache_key: tuple[str, str, str],
    environment: Literal["sim", "live"],
    account_alias: str,
) -> Summary | None:
    cached = cache.get(cache_key)
    if isinstance(cached, Summary) and (cached.environment, cached.account_alias) == (environment, account_alias):
        return cached
    return None


def _is_future_summary(summary: Summary, now: datetime) -> bool:
    return summary.collected_at.timestamp() > now.timestamp()


def _is_older_summary(candidate: Summary, cached: Summary) -> bool:
    return (candidate.collected_at.timestamp(), candidate.revision) < (
        cached.collected_at.timestamp(),
        cached.revision,
    )


def _monitor_env_path() -> Path:
    return Path.home() / ".config" / "quant" / "monitor-web.env"


def _normalize_dir_path(path: str) -> str:
    return os.path.abspath(os.path.normpath(os.path.expanduser(path)))


def _parse_literal_rhs(raw_rhs: str) -> str | None:
    rhs = raw_rhs.strip()
    if not rhs or "\x00" in rhs or "$" in rhs or "`" in rhs:
        return None
    if rhs[0] not in ("'", '"') and any(c in _UNSAFE_UNQUOTED_CHARS for c in rhs.split("#", 1)[0]):
        return None
    try:
        lexer = shlex.shlex(rhs, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    return tokens[0] if len(tokens) == 1 else None


def _parse_monitor_env_text(text: str) -> dict[str, str] | None:
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export") and len(line) > 6 and line[6].isspace():
            line = line[6:].lstrip()
        if "=" not in line:
            return None
        key, raw_rhs = line.split("=", 1)
        key = key.strip()
        if not key.isidentifier() or key in parsed:
            return None
        if key not in _ALLOWED_ENV_FILE_KEYS:
            try:
                if len(shlex.split(raw_rhs, comments=True, posix=True)) > 1:
                    return None
            except ValueError:
                return None
            continue
        value = _parse_literal_rhs(raw_rhs)
        if value is None:
            return None
        parsed[key] = value
    return parsed


def _read_safe_monitor_env_file() -> dict[str, str] | None:
    path = _monitor_env_path()
    try:
        parent_st = os.lstat(path.parent)
        if not stat.S_ISDIR(parent_st.st_mode):
            return None
        if hasattr(os, "getuid") and (parent_st.st_uid != os.getuid() or (parent_st.st_mode & 0o022) != 0):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            st_info = os.fstat(fd)
            if not stat.S_ISREG(st_info.st_mode) or st_info.st_size > _MAX_ENV_FILE_BYTES:
                return None
            if hasattr(os, "getuid") and (st_info.st_uid != os.getuid() or (st_info.st_mode & 0o022) != 0):
                return None
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(_MAX_ENV_FILE_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        return None
    if len(raw) > _MAX_ENV_FILE_BYTES:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return _parse_monitor_env_text(text)


def _parse_sim_sources_raw(raw: str | None) -> list[tuple[str, str | None, str | None]] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return [("模拟环境", None, None)]
    if not isinstance(parsed, list) or not parsed or len(parsed) > MAX_SIM_SOURCES:
        return [("模拟环境", None, None)]
    sources: list[tuple[str, str | None, str | None]] = []
    for index, item in enumerate(parsed, start=1):
        if not isinstance(item, dict):
            return [("模拟环境", None, None)]
        raw_title = item.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else f"模拟环境 {index}"
        title = title.replace(";", " ").replace("；", " ")
        raw_dir = item.get("dir")
        source_dir = raw_dir.strip() if isinstance(raw_dir, str) and raw_dir.strip() else None
        raw_alias = item.get("alias")
        account_alias = raw_alias.strip() if isinstance(raw_alias, str) and raw_alias.strip() else None
        sources.append((title, source_dir, account_alias))
    return sources


def _resolve_sim_sources(
    monitor_dir: str | None,
) -> tuple[
    list[tuple[str, str | None, str | None]] | None,
    list[tuple[str, str | None, str | None]] | None,
]:
    env_raw = _env_value(ENV_SIM_SOURCES)
    if monitor_dir is not None:
        file_env = _read_safe_monitor_env_file()
        if file_env is not None:
            file_dir = file_env.get(ENV_MONITOR_DIR, "").strip()
            if file_dir and _normalize_dir_path(monitor_dir) == _normalize_dir_path(file_dir):
                if ENV_SIM_SOURCES in file_env:
                    override_raw = file_env[ENV_SIM_SOURCES].strip()
                    overridden_env = _parse_sim_sources_raw(env_raw) if env_raw is not None else None
                    return _parse_sim_sources_raw(override_raw), overridden_env
    return _parse_sim_sources_raw(env_raw), None


def _sim_source_cache_keys(
    sources: list[tuple[str, str | None, str | None]] | None,
) -> set[tuple[str, str, str]]:
    if not sources:
        return set()
    return {
        (os.path.abspath(os.path.normpath(source_dir)), "sim", account_alias)
        for _, source_dir, account_alias in sources
        if source_dir is not None and account_alias is not None
    }


def _prune_removed_sim_cache(
    sim_sources: list[tuple[str, str | None, str | None]] | None,
    overridden_env_sources: list[tuple[str, str | None, str | None]] | None,
) -> None:
    if sim_sources is None:
        return
    current_keys = _sim_source_cache_keys(sim_sources)
    previous = st.session_state.get(_SIM_SOURCE_KEYS_STATE_KEY)
    prior_keys = set(previous) if isinstance(previous, (set, frozenset)) else set()
    prior_keys |= _sim_source_cache_keys(overridden_env_sources)
    removed_keys = prior_keys - current_keys
    if removed_keys:
        cache = st.session_state.get(_CACHE_STATE_KEY)
        if isinstance(cache, dict):
            for key in removed_keys:
                cache.pop(key, None)
    st.session_state[_SIM_SOURCE_KEYS_STATE_KEY] = current_keys


def _configured_panels(
    monitor_dir: str | None,
    *,
    sim_sources: list[tuple[str, str | None, str | None]] | None = None,
) -> list[tuple[Literal["sim", "live"], str, str | None, str | None, str]]:
    panels: list[tuple[Literal["sim", "live"], str, str | None, str | None, str]] = []
    if sim_sources is None:
        for environment, title, alias_env, filename in _ENVIRONMENTS:
            panels.append((environment, title, monitor_dir, _env_value(alias_env), filename))
        return panels
    for title, source_dir, account_alias in sim_sources:
        panels.append(("sim", title, source_dir, account_alias, "sim.json"))
    panels.append(("live", "实盘环境", monitor_dir, _env_value(ENV_LIVE_ALIAS), "live.json"))
    return panels


def _load_environment_view(
    *,
    monitor_dir: str | None,
    environment: Literal["sim", "live"],
    title: str,
    account_alias: str | None,
    filename: str,
    now: datetime,
    max_age_seconds: int,
) -> _EnvironmentView:
    if monitor_dir is None or account_alias is None:
        return _EnvironmentView(
            environment=environment,
            title=title,
            account_alias=account_alias,
            status="unconfigured",
            summary=None,
            stale=False,
        )

    source_key = os.path.abspath(os.path.normpath(monitor_dir))
    cache_key = (source_key, environment, account_alias)
    cache = _summary_cache()
    cached = _valid_cached_summary(cache, cache_key, environment, account_alias)

    try:
        summary = read_summary(
            Path(monitor_dir) / filename,
            environment=environment,
            account_alias=account_alias,
        )
    except (ValueError, OSError):
        if cached is not None:
            return _EnvironmentView(
                environment=environment,
                title=title,
                account_alias=account_alias,
                status="cached_stale",
                summary=cached,
                stale=True,
            )
        return _EnvironmentView(
            environment=environment,
            title=title,
            account_alias=account_alias,
            status="unavailable",
            summary=None,
            stale=True,
        )

    is_future = _is_future_summary(summary, now)
    is_older = cached is not None and _is_older_summary(summary, cached)
    if is_future or is_older:
        if cached is not None:
            return _EnvironmentView(
                environment=environment,
                title=title,
                account_alias=account_alias,
                status="cached_stale",
                summary=cached,
                stale=True,
            )
        return _EnvironmentView(
            environment=environment,
            title=title,
            account_alias=account_alias,
            status="stale",
            summary=summary,
            stale=summary.is_stale(now, max_age_seconds),
        )

    cache[cache_key] = summary
    stale = summary.is_stale(now, max_age_seconds)
    return _EnvironmentView(
        environment=environment,
        title=title,
        account_alias=account_alias,
        status="stale" if stale else "fresh",
        summary=summary,
        stale=stale,
    )


def _render_environment_panel(view: _EnvironmentView, *, max_age_seconds: int, panel_index: int) -> None:
    env_label = "SIMULATION" if view.environment == "sim" else "PRODUCTION"
    env_badge = _badge_html("模拟" if view.environment == "sim" else "实盘", "blue" if view.environment == "sim" else "amber")

    with st.container(border=True, key=f"stpl_mon_env_{panel_index}"):
        head_left, head_right = st.columns([3.3, 1.1], vertical_alignment="top")
        with head_left:
            if view.status == "fresh" and view.summary is not None:
                state_badge = _badge_html("快照正常", "green")
            elif view.status in {"stale", "cached_stale"}:
                state_badge = _badge_html("快照已过期", "amber")
            elif view.status == "unavailable":
                state_badge = _badge_html("不可用", "red")
            else:
                state_badge = _badge_html("未配置", "neutral")
            st.markdown(
                f'<div class="stpl-mon-eyebrow"><span>{env_label}</span>{env_badge}{state_badge}</div>',
                unsafe_allow_html=True,
            )
            st.subheader(view.title)
        with head_right:
            if view.summary is not None:
                mode_text = MODE_LABELS[view.summary.mode]
                pill_tone = "green" if (not view.stale and view.summary.mode == "normal") else (
                    "red" if view.summary.mode == "emergency_stop" else "amber"
                )
                st.markdown(_pill_html("运行状态", mode_text, pill_tone), unsafe_allow_html=True)
            elif view.status == "unavailable":
                st.markdown(_pill_html("监控状态", "不可用", "red"), unsafe_allow_html=True)
            else:
                st.markdown(_pill_html("监控状态", "未配置", "neutral"), unsafe_allow_html=True)

        if view.status == "unconfigured":
            st.info("未配置，缺少监控摘要目录或该环境账户别名配置。")
            return
        if view.status == "unavailable" or view.summary is None:
            st.caption(f"账户别名：{view.account_alias}")
            st.error("当前无法读取有效监控摘要（断连、缺失或文件损坏），暂无上次有效副本。")
            return

        summary = view.summary
        if view.status == "cached_stale":
            freshness = "已过期（上次有效副本）"
            st.warning("当前摘要不可用或时间异常，已回退展示上次有效副本并强制标记为过期。")
        elif view.stale:
            freshness = "已过期"
            st.warning(f"摘要已过期，超过 {max_age_seconds} 秒或采集时间异常。")
        else:
            freshness = "正常"

        row1 = st.columns(4)
        row1[0].metric("账户别名", summary.account_alias)
        row1[1].metric("采集时间", _fmt_time(summary.collected_at))
        row1[2].metric("过期状态", freshness)
        row1[3].metric("账户状态", MODE_LABELS[summary.mode])

        row2 = st.columns(5)
        row2[0].metric("授权窗口", AUTH_WINDOW_LABELS[summary.authorization_window])
        row2[1].metric("未决数", str(summary.unresolved))
        row2[2].metric("未知数", str(summary.unknown))
        row2[3].metric("修订号", str(summary.revision))
        row2[4].metric("风控版本", _fmt_count(summary.policy_version))

        st.markdown(
            f'<div class="stpl-mon-eyebrow" style="margin-top:8px;"><span>实例摘要</span>'
            f'{_badge_html(f"共 {len(summary.instances)} 个实例", "neutral")}</div>'
            f'<div class="stpl-mon-sec-title">实例状态</div>',
            unsafe_allow_html=True,
        )
        instance_rows = [
            {
                "实例ID": instance.instance_id,
                "策略ID": instance.strategy_id,
                "版本": instance.release,
                "状态": MODE_LABELS[instance.mode],
                "账本日期": _fmt_text(instance.ledger_day),
                "持仓数": _fmt_count(instance.positions),
                "未决数": _fmt_count(instance.pending),
            }
            for instance in summary.instances
        ]
        st.dataframe(instance_rows, width="stretch", hide_index=True)

        st.markdown(
            f'<div class="stpl-mon-eyebrow" style="margin-top:8px;"><span>风控审计</span>'
            f'{_badge_html(f"共 {len(summary.events)} 条事件", "amber" if summary.events else "neutral")}</div>'
            f'<div class="stpl-mon-sec-title">风险事件</div>',
            unsafe_allow_html=True,
        )
        if summary.events:
            event_rows = [
                {
                    "事件ID": str(event.id),
                    "时间": _fmt_time(event.at),
                    "类型": EVENT_KIND_LABELS[event.kind],
                    "实例": _fmt_text(event.instance),
                    "规则": event.rule,
                }
                for event in summary.events
            ]
            st.dataframe(event_rows, width="stretch", hide_index=True)
        else:
            st.caption("暂无风险事件")


def _render_sync(root: Path, now: datetime) -> None:
    try:
        with (root / 'sync-progress.json').open('rb') as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError
        data = json.loads(raw)
        if data['host'] != 'acer' or data['schema_version'] != 'node-sync-progress.v1':
            raise ValueError
        checked = datetime.fromisoformat(data['checked_at'])
        age = (now - checked).total_seconds()
        state = {'ok': '已同步', 'partial': '补传中', 'offline': '连接中断', 'error': '校验失败'}[data['status']]
        day = data['latest_day']
        if day is not None:
            day = datetime.strptime(day, '%Y-%m-%d').date().isoformat()
        pending = data['backlog']
        if pending is not None and (type(pending) is not int or pending < 0):
            raise ValueError
        if not 0 <= age <= 180:
            state = '进度已过期'
        if state in ('连接中断', '进度已过期', '校验失败'):
            pending = None
        st.caption(f'回传{state} · 最近检查 {_fmt_time(checked)} · 日终已收至 {day or MISSING_TEXT} · '
                   f'待接收事件 {_fmt_count(pending)}')
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        st.caption('暂无有效回传进度')


def _render_autonomous_nodes(now: datetime, age_limit: int) -> None:
    configured = _env_value('QUANT_NODE_MONITOR_DIR')
    root = Path(configured).expanduser() if configured else Path.home() / '.local/share/sbw-node'
    if not configured and not root.is_dir():
        return
    phases = {'idle': '待命', 'running': '计算中', 'stopped': '停发', 'shutdown': '服务已退出', 'blocked': '已阻断'}
    modes = {'disabled': '停用', 'shadow': '影子', 'observe': '只读'}
    stages = {'missing': '缺少盘前包', 'ready': '盘前包已到', 'closed': '当日不开仓', 'calendar': '日历缺失',
              'missed': '已错过窗口', 'offline': '账户不可用', 'worker': '计算失败', 'push': '推送异常',
              'clock': '时钟异常', 'input': '输入校验失败', 'done': '计划已记录', 'interrupted': '中断未补跑',
              'memory': '内存不足', 'timeout': '超时', 'unverified': '推送完整性未证实', **phases, **modes}
    rows, strategies = [], []
    with st.container(border=True, key='stpl_mon_autonomous'):
        st.markdown('### Windows 自治节点')
        st.caption('本机共享内存只读查询。影子计划使用独立参考资金，禁止委托和撤单。')
        _render_sync(root, now)
        for host, label in [('acer', 'Acer · 正式')]:
            try:
                with (root / f'{host}.json').open('rb') as f:
                    item = autonomous_snapshot(f.read(8193), host, now, min(60, age_limit))
            except (ValueError, OSError):
                st.warning(f'{label} 暂无有效心跳，请检查节点和采集任务。')
                continue
            if item.review or item.unknown:
                st.warning(f'{label} 存在待复核委托，请在对应 QMT 核对状态和归属。')
            prep = {'waiting': '等待窗口', 'running': '准备中', 'seed': '缺初始历史', 'source': '缺日频源',
                    'daily': '日频更新失败', 'auction': '竞价历史不完整', 'model': '缺核准模型',
                    'candidate': '待对照', 'ready': '本地已准备', 'matched': '候选与模型一致',
                    'mismatch': '对照不一致', 'closed': '当日不开仓', 'error': '准备失败'}
            rows.append({'节点': label, '状态': phases[item.phase], '心跳': _fmt_time(item.issued),
                         '系统校时': {True: '通过', False: '异常', None: '待核验'}[item.clock_ok],
                         '心跳距今': f'{int((now - item.issued).total_seconds())} 秒',
                         '账户查询': {'idle': '休市', 'offline': '失败', 'ok': '成功'}[item.account],
                         '查询时间': _fmt_time(item.checked) if item.checked else MISSING_TEXT,
                         '未知委托': _fmt_count(item.unknown), '冻结资金': {None: '—', True: '有', False: '无'}[item.frozen],
                         '观察线程': '运行中' if item.watch else '停止', '当日备份': '已生成' if item.backup else '未生成',
                         '版本': item.release[:10]})
            for worker in item.workers:
                strategies.append({'节点': label, '策略': worker.strategy, '模式': modes[worker.mode],
                                   '当日状态': stages[worker.stage], '计划笔数': worker.plans,
                                   '输入来源': '本地' if item.source == 'local' else '盘前发布',
                                   '滚动准备': prep[item.preparation], '日频截至': item.data_day or MISSING_TEXT,
                                   '同股保护': worker.protected})
        if rows:
            st.table(rows)
            st.table(strategies)


@st.fragment(run_every=DEFAULT_REFRESH_SECONDS)
def _render_monitor_body(
    *,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    now: datetime | None = None,
) -> None:
    current_time = now if now is not None else _utc_now()
    monitor_dir = _env_value(ENV_MONITOR_DIR)
    sim_sources, overridden_env_sources = _resolve_sim_sources(monitor_dir)
    _prune_removed_sim_cache(sim_sources, overridden_env_sources)

    for index, (environment, title, source_dir, account_alias, filename) in enumerate(
        _configured_panels(monitor_dir, sim_sources=sim_sources),
    ):
        view = _load_environment_view(
            monitor_dir=source_dir,
            environment=environment,
            title=title,
            account_alias=account_alias,
            filename=filename,
            now=current_time,
            max_age_seconds=max_age_seconds,
        )
        _render_environment_panel(view, max_age_seconds=max_age_seconds, panel_index=index)
    _render_autonomous_nodes(current_time, max_age_seconds)


def render_trading_monitor(
    *,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    now: datetime | None = None,
) -> None:
    """渲染只读交易监控页，按环境展示脱敏后的账户、实例与风险事件摘要。"""
    st.markdown(_MONITOR_THEME_CSS, unsafe_allow_html=True)
    with st.container(border=True, key="stpl_mon_hero"):
        st.markdown(
            f'<div class="stpl-mon-eyebrow"><span>只读监控 • READ-ONLY TRADING MONITOR</span>'
            f'{_badge_html("STRICT READ-ONLY", "neutral")}'
            f'{_badge_html(f"每 {DEFAULT_REFRESH_SECONDS} 秒刷新", "blue")}</div>',
            unsafe_allow_html=True,
        )
        st.header("交易监控（只读）")
        st.caption(
            f"仅展示本地脱敏摘要副本，无委托或控制操作。"
            f"正常仅表示未停发，不代表有委托权限。"
            f"时间按北京时间（UTC+8）展示，页面每 {DEFAULT_REFRESH_SECONDS} 秒自动刷新，默认超过 {max_age_seconds} 秒标记为过期。"
        )
    _render_monitor_body(max_age_seconds=max_age_seconds, now=now)
