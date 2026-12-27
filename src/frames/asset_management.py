"""Streamlit 账户资产、净值和持仓视图。"""

import asyncio
import os
import re
import sqlite3

import pandas as pd
import streamlit as st

from src.asset_qmt_config import QmtAssetConfig
from src.datahub.account_assets import (
    SHANGHAI,
    AccountAssets,
    HoldingProtection,
    load_account_assets,
    load_holding_protections,
    save_account_assets,
)
from src.datahub.holding_risk import GRADE_ORDER, PRESETS, account_drawdown, evaluate_holding
from src.datahub.providers.qmt_trading import open_test_account
from src.datahub.providers.tonghuashun_ledger import fetch_live_accounts
from src.frames.ui_theme import (
    inject_workspace_theme,
    render_eyebrow,
    render_section_header,
    render_status_pill,
)
from src.trading.liquidation import liquidation_statuses, reconcile_qmt_liquidations
from src.utils.logs import logger

from .holding_actions import ACTION_KEY, FLASH_KEY, configure_stop, confirm_liquidation, select_holding_action

RISK_COLORS = {
    "已触发": "background-color: #fee2e2; color: #991b1b",
    "复核信号": "background-color: #ffedd5; color: #9a3412",
    "高风险": "background-color: #fce7f3; color: #9d174d",
    "预警": "background-color: #fef3c7; color: #92400e",
    "正常": "background-color: #dcfce7; color: #166534",
}

_GRADE_BADGE_TONE = {
    "已触发": "red",
    "复核信号": "amber",
    "高风险": "red",
    "预警": "amber",
    "正常": "green",
    "待数据": "neutral",
}


def _amount(value):
    return f"¥{value:,.2f}" if value is not None else "—"


def _safe_error(exc: Exception) -> str:
    return re.sub(r"://[^@\s]+@", "://***@", str(exc))


def _build_asset_history_chart(frame: pd.DataFrame, metric: str) -> dict:
    """构造与策略回测同风格的账户净值走势 ECharts 折线面积图。"""
    dates = [str(day) for day in frame["日期"]]
    values = [round(float(val), 4) for val in frame[metric]]
    last_value = values[-1] if values else None
    is_currency = "元" in metric
    unit_suffix = " 元" if is_currency else ""

    mark_line = None
    if last_value is not None:
        formatted = f"{last_value:,.2f}" if is_currency else f"{last_value:.2f}"
        mark_line = {
            "silent": True,
            "symbol": ["none", "none"],
            "animation": False,
            "lineStyle": {"type": "dashed", "color": "#ef4444", "width": 1.1, "opacity": 0.85},
            "label": {
                "show": True,
                "position": "end",
                "distance": 6,
                "formatter": formatted,
                "backgroundColor": "#ef4444",
                "color": "#ffffff",
                "fontSize": 11,
                "fontWeight": 600,
                "padding": [4, 8],
                "borderRadius": 4,
            },
            "data": [{"yAxis": last_value}],
        }

    return {
        "backgroundColor": "transparent",
        "animationDuration": 300,
        "tooltip": {
            "trigger": "axis",
            "backgroundColor": "rgba(15, 23, 42, 0.92)",
            "borderColor": "#334155",
            "borderWidth": 1,
            "textStyle": {"color": "#f8fafc", "fontSize": 12},
            "axisPointer": {"type": "cross", "lineStyle": {"color": "#94a3b8", "type": "dashed"}},
        },
        "grid": {"left": 18, "right": 76, "top": 22, "bottom": 34, "containLabel": True},
        "xAxis": {
            "type": "category",
            "boundaryGap": False,
            "data": dates,
            "axisLine": {"lineStyle": {"color": "#e2e8f0"}},
            "axisTick": {"show": False},
            "axisLabel": {"color": "#64748b", "fontSize": 11},
        },
        "yAxis": {
            "type": "value",
            "position": "right",
            "scale": True,
            "axisLine": {"show": False},
            "axisTick": {"show": False},
            "axisLabel": {"color": "#64748b", "fontSize": 11, "formatter": f"{{value}}{unit_suffix}"},
            "splitLine": {"lineStyle": {"color": "#eef2f7", "type": "dashed"}},
        },
        "series": [
            {
                "name": metric,
                "type": "line",
                "data": values,
                "showSymbol": len(values) <= 12,
                "symbolSize": 6,
                "smooth": False,
                "lineStyle": {"color": "#ef4444", "width": 2.1},
                "itemStyle": {"color": "#ef4444"},
                "areaStyle": {
                    "color": {
                        "type": "linear",
                        "x": 0,
                        "y": 0,
                        "x2": 0,
                        "y2": 1,
                        "colorStops": [
                            {"offset": 0, "color": "rgba(239, 68, 68, 0.16)"},
                            {"offset": 1, "color": "rgba(239, 68, 68, 0.01)"},
                        ],
                    }
                },
                "markLine": mark_line,
            }
        ],
    }


def _render_overview(account: AccountAssets):
    source_time = (
        account.source_as_of.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
        if account.source_as_of else "未知"
    )
    fetch_time = account.fetched_at.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    risk = account_drawdown(account.history)
    source_badge = ("实盘 · 同花顺 MCP", "blue") if account.source == "live" else ("测试盘 · QMT 仿真", "green")
    active_count = sum(1 for holding in account.holdings if holding.quantity > 0)

    with st.container(border=True, key="stpl_sec_asset_overview"):
        head_left, head_right = st.columns([3.4, 1.2], vertical_alignment="top")
        with head_left:
            render_section_header(
                "账户概览",
                account.name,
                badges=[source_badge, (f"持仓 {active_count} 只", "neutral")],
            )
            st.caption(f"来源数据时间 {source_time} · 获取时间 {fetch_time}（北京时间）")
        with head_right:
            if risk is not None:
                drawdown, label, _, basis = risk
                pill_tone = "green" if label == "正常" else ("amber" if label in {"预警", "复盘"} else "red")
                render_status_pill("账户回撤分级", f"{label} · {drawdown:.2%}", subtext=basis, tone=pill_tone)

        metrics = {
            "资产净值": account.net_asset,
            "总资产": account.total_asset,
            "可用资金": account.cash,
            "持仓市值": account.market_value,
            "负债" if account.source == "live" else "冻结资金": (
                account.liabilities if account.source == "live" else account.frozen_cash
            ),
        }
        for column, (label, value) in zip(st.columns(len(metrics)), metrics.items()):
            column.metric(label, _amount(value))

        if risk is None:
            st.caption("账户回撤分级需要至少两个有效历史净值点。")
        else:
            drawdown, label, guidance, basis = risk
            display = st.info if label == "正常" else st.warning
            display(f"账户回撤 {drawdown:.2%} · {label} · {guidance}。计算口径为已同步的{basis}。")

        if account.period_start and account.period_end:
            st.caption(f"收益统计区间 {account.period_start:%Y-%m-%d} 至 {account.period_end:%Y-%m-%d}")
            profit, returns = st.columns(2)
            profit.metric("区间盈亏", _amount(account.period_profit))
            returns.metric("区间收益率", f"{account.period_return:.2%}" if account.period_return is not None else "—")


def _render_history(account: AccountAssets):
    with st.container(border=True, key="stpl_sec_asset_history"):
        head_left, head_right = st.columns([3.0, 2.0], vertical_alignment="bottom")
        with head_left:
            render_section_header("净值曲线", "净值走势")
            if account.source == "test":
                st.caption("每日保留最近一次成功拉取的账户净值。")

        if not account.history:
            st.info("暂无净值记录。")
            return

        columns = {"资产净值（元）": "net_asset", "累计净值指数": "net_value_index"}
        available = [
            label for label, key in columns.items()
            if any(getattr(point, key) is not None for point in account.history)
        ]
        with head_right:
            metric = st.radio("净值指标", available, horizontal=True, label_visibility="collapsed")
        values = [
            {"日期": point.day, metric: float(value)}
            for point in account.history
            if (value := getattr(point, columns[metric])) is not None
        ]
        frame = pd.DataFrame(values)
        if len(frame) == 1:
            st.dataframe(frame, hide_index=True, width="stretch")
            return
        st.echarts_chart(_build_asset_history_chart(frame, metric), height=320, theme=None, alt="账户净值走势")


def _render_holdings(account: AccountAssets):
    holdings = [holding for holding in account.holdings if holding.quantity > 0]
    with st.container(border=True, key="stpl_sec_asset_holdings"):
        if not holdings:
            render_section_header("持仓风控", "持仓（0）")
            st.info("当前账户空仓。")
            return
        try:
            protections = load_holding_protections(account)
            liquidations = liquidation_statuses(account)
        except (sqlite3.Error, ValueError, OSError):
            render_section_header("持仓风控", f"持仓（{len(holdings)}）")
            st.error("无法读取持仓风控记录。")
            return

        fields = {
            "持仓数量": "quantity",
            "可卖数量": "sellable",
            "成本价": "cost_price",
            "现价": "price",
            "市值": "market_value",
            "持仓盈亏": "profit",
            "持仓收益率": "return_rate",
        }
        rows = []
        grade_counts: dict[str, int] = {}
        for holding in holdings:
            state = protections.get(holding.symbol, HoldingProtection())
            high = state.high if state.high is not None else holding.price
            risk = evaluate_holding(holding, account.total_asset, state.rule, high, state.stop_price)
            grade_counts[risk.grade] = grade_counts.get(risk.grade, 0) + 1
            row = {
                "证券代码": holding.symbol,
                "证券名称": holding.name,
                "风险等级": risk.grade,
                "设置止损": "设置止损",
                "清仓": "清仓",
                "风险说明": risk.reason,
                "品种": PRESETS[state.rule.holding_type].label if state.rule else None,
                "止损线": float(risk.stop_price) if risk.stop_price is not None else None,
                "观测高点回撤": float(risk.drawdown) if risk.drawdown is not None else None,
                "预计亏损占总资产": float(risk.loss_share) if risk.loss_share is not None else None,
                "最近清仓操作": liquidations.get(holding.symbol),
            }
            for label, field in fields.items():
                value = getattr(holding, field)
                row[label] = float(value) if value is not None else None
            if account.net_asset and holding.market_value is not None:
                row["占净值比例"] = float(holding.market_value / account.net_asset)
            rows.append(row)

        summary_badges = [
            (f"{grade} {grade_counts[grade]}", _GRADE_BADGE_TONE.get(grade, "neutral"))
            for grade in (*GRADE_ORDER, "待数据")
            if grade_counts.get(grade)
        ]
        render_section_header("持仓风控", f"持仓（{len(holdings)}）", badges=summary_badges)

        feedback = st.session_state.pop(FLASH_KEY, None)
        if feedback:
            level, message = feedback
            (st.success if level == "success" else st.info)(message)

        frame = pd.DataFrame(rows)
        priority = {grade: rank for rank, grade in enumerate(GRADE_ORDER)}
        frame = (frame.assign(priority=frame["风险等级"].map(priority))
                 .sort_values(["priority", "市值"], ascending=[True, False])
                 .drop(columns="priority"))
        ordered_holdings = tuple(holdings[index] for index in frame.index)
        frame = frame.reset_index(drop=True)
        scope = f"{account.source}:{account.account_key}"
        stop_key, close_key = f"holding_stop:{scope}", f"holding_close:{scope}"
        st.dataframe(
            frame.style.map(lambda grade: RISK_COLORS.get(grade, ""), subset=["风险等级"]),
            hide_index=True,
            width="stretch",
            alt="持仓风险分级及逐仓止损、清仓操作",
            column_order=(
                "风险等级", "证券代码", "证券名称", "设置止损", "清仓", "持仓数量", "现价", "止损线",
                "观测高点回撤", "预计亏损占总资产", "风险说明", "最近清仓操作", "品种",
                "可卖数量", "成本价", "市值", "持仓盈亏", "持仓收益率",
                *(["占净值比例"] if "占净值比例" in frame else []),
            ),
            column_config={
                "风险等级": st.column_config.TextColumn(pinned=True),
                "设置止损": st.column_config.ButtonColumn(
                    key=stop_key, on_click=select_holding_action, args=(stop_key, scope, ordered_holdings, "stop"),
                ),
                "清仓": st.column_config.ButtonColumn(
                    key=close_key, on_click=select_holding_action, args=(close_key, scope, ordered_holdings, "close"),
                ),
                "止损线": st.column_config.NumberColumn(format="%.6f"),
                "观测高点回撤": st.column_config.NumberColumn(format="percent"),
                "预计亏损占总资产": st.column_config.NumberColumn(format="percent"),
                "成本价": st.column_config.NumberColumn(format="%.4f"),
                "现价": st.column_config.NumberColumn(format="%.4f"),
                "市值": st.column_config.NumberColumn(format="%.2f"),
                "持仓盈亏": st.column_config.NumberColumn(format="%.2f"),
                "持仓收益率": st.column_config.NumberColumn(format="percent"),
                "占净值比例": st.column_config.NumberColumn(format="percent"),
            },
        )
        st.caption("高点来自已保存的持仓快照。止损等级随账户数据刷新更新，委托由清仓操作单独确认。")
        action = st.session_state.pop(ACTION_KEY, None)
        if action and action[0] == scope:
            holding = action[1]
            if holding not in holdings:
                st.info("持仓已更新，请重新选择。")
                return
            if action[2] == "stop":
                configure_stop(account, holding, protections.get(holding.symbol, HoldingProtection()))
            else:
                confirm_liquidation(account, holding)


def _refresh_test_assets(config: QmtAssetConfig) -> bool:
    with open_test_account(config.account_id, vk_url=config.vk_url) as provider:
        snapshot = provider.read_test_assets()
        save_account_assets([snapshot])
        try:
            reconcile_qmt_liquidations(snapshot, provider=provider)
        except Exception as exc:
            logger.warning("QMT 测试盘清仓委托状态核对失败（account={}）: {}", config.account_id, _safe_error(exc))
            return False
    return True


def render_asset_management():
    inject_workspace_theme()
    live_token = os.getenv("ASSET_THS_MCP_TOKEN")
    test_config = QmtAssetConfig.from_env()

    with st.container(border=True, key="stpl_hero_asset"):
        top_left, top_right = st.columns([3.0, 2.2], vertical_alignment="bottom")
        with top_left:
            render_eyebrow("资产总览 • PORTFOLIO & RISK", [("实时快照", "blue"), ("逐仓风控", "green")])
            st.title("资产管理")
        with top_right:
            selected = st.radio("账户类型", ("实盘", "测试盘"), horizontal=True)

        source = "live" if selected == "实盘" else "test"
        test_caption = (
            f"QMT 测试账户 · {test_config.account_id}" if test_config.account_id else "QMT 测试账户（未配置账户）"
        )

        ctrl_left, ctrl_right = st.columns([3.4, 1.4], vertical_alignment="center")
        with ctrl_left:
            st.caption("同花顺投资账本 MCP" if source == "live" else test_caption)
        with ctrl_right:
            refresh_clicked = st.button(
                "刷新资产与持仓",
                key=f"refresh_assets_{source}",
                icon=":material/refresh:",
                type="primary",
                width="stretch",
            )

        if refresh_clicked:
            if source == "live" and not live_token:
                st.info("页面可显示 ChatGPT 同花顺 MCP 导入的快照。页面直连刷新需要配置 ASSET_THS_MCP_TOKEN。")
            else:
                try:
                    with st.spinner("正在查询账户数据…"):
                        if source == "live":
                            snapshots = asyncio.run(fetch_live_accounts(live_token))
                            save_account_assets(snapshots)
                            updated, reconciled = bool(snapshots), True
                        else:
                            updated, reconciled = True, _refresh_test_assets(test_config)
                    if updated:
                        st.success("资产和持仓已更新。")
                        if not reconciled:
                            st.warning("QMT 清仓委托状态暂未更新，请在交易端核对。")
                    else:
                        st.info("同花顺投资账本未返回股票账户。")
                except TimeoutError as exc:
                    logger.warning(
                        "刷新{}账户资产超时（account={}）: {}",
                        source, test_config.account_id if source == "test" else "live", _safe_error(exc),
                    )
                    st.warning("账户查询超时。下方显示上次成功获取的数据（如有）。")
                except (sqlite3.Error, OSError) as exc:
                    logger.warning("刷新{}账户资产存储或连接失败: {}", source, _safe_error(exc))
                    st.warning("资产同步未完成，请检查数据源连接与本地存储。下方显示已保存的快照（如有）。")
                except Exception as exc:
                    logger.warning(
                        "刷新{}账户资产失败（account={}）: {}: {}",
                        source,
                        test_config.account_id if source == "test" else "live",
                        type(exc).__name__,
                        _safe_error(exc),
                    )
                    details = (
                        "请检查同花顺 MCP 授权和服务状态。"
                        if source == "live" else "请检查 QMT 测试账户及桥接服务配置。"
                    )
                    st.warning(f"刷新失败。{details} 下方显示上次成功获取的数据（如有）。")

        try:
            accounts = load_account_assets(source)
        except (sqlite3.Error, ValueError, OSError):
            st.error("无法读取本地资产快照。")
            return
        if source == "test":
            accounts = [account for account in accounts if account.account_key == test_config.account_id]
        if not accounts:
            st.info("当前没有已同步的账户数据。")
            return
        labels = {account.account_key: account.name for account in accounts}
        key = st.selectbox("账户", list(labels), format_func=labels.__getitem__, key=f"asset_account_{source}")
        account = next(item for item in accounts if item.account_key == key)

    _render_overview(account)
    _render_history(account)
    _render_holdings(account)
