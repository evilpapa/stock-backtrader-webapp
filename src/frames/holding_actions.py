"""资产管理持仓表的止损设置与清仓确认。"""

import sqlite3
from decimal import Decimal

import streamlit as st

from src.datahub.account_assets import AccountAssets, Holding, HoldingProtection, save_stop_rule
from src.datahub.holding_risk import PRESETS, HoldingType, StopMethod, StopRule
from src.trading.liquidation import (
    qmt_liquidation_enabled,
    record_manual_liquidation,
    submit_qmt_liquidation,
)

METHOD_LABELS: dict[StopMethod, str] = {"cost": "成本下方比例", "trailing": "高点回撤比例", "price": "指定价格"}
FLASH_KEY = "asset_holding_action_feedback"
ACTION_KEY = "asset_holding_action"


def select_holding_action(key: str, scope: str, holdings: tuple[Holding, ...], action: str):
    click = st.session_state.get(key)
    if click and 0 <= click["row"] < len(holdings):
        st.session_state[ACTION_KEY] = (scope, holdings[click["row"]], action)


@st.dialog("设置止损")
def configure_stop(account: AccountAssets, holding: Holding, state: HoldingProtection):
    st.write(f"{account.name} · {holding.name} {holding.symbol}")
    saved = state.rule
    key = f"asset_stop:{account.source}:{account.account_key}:{holding.symbol}"
    types = list(PRESETS)
    holding_type: HoldingType = st.selectbox(
        "品种", types, index=types.index(saved.holding_type) if saved else 0,
        format_func=lambda item: PRESETS[item].label, key=f"{key}:type",
    )
    preset = PRESETS[holding_type]
    st.caption(preset.guidance)
    methods = list(METHOD_LABELS)
    method: StopMethod = st.selectbox(
        "止损方式", methods,
        index=methods.index(saved.method if saved and holding_type == saved.holding_type else preset.method),
        format_func=METHOD_LABELS.__getitem__, key=f"{key}:{holding_type}:method",
    )
    saved_value = saved.value if saved and saved.holding_type == holding_type and saved.method == method else None
    high = state.high if state.high is not None else holding.price
    with st.form(f"{key}:{holding_type}:{method}", enter_to_submit=False):
        if method == "price":
            label = "止损价（持仓报价口径）"
            default = saved_value or state.stop_price or holding.price
            value = st.number_input(label, min_value=0.000001, value=float(default) if default and default > 0 else None,
                                    step=0.0001, format="%.6f")
        else:
            default = preset.percent
            if holding_type in {"theme_etf", "long_stock"} and method == "cost":
                default = 15
            value = st.number_input("止损幅度（%）", min_value=0.01, max_value=99.99,
                                    value=float(saved_value * 100) if saved_value else float(default), step=0.5)
        if state.stop_price is not None:
            st.caption(f"生效止损线 {state.stop_price:.6f}，更新时只能上移。")
        if method == "trailing":
            observed = f"{high:.6f}" if high is not None and high > 0 else "暂无"
            st.caption(f"资产快照观测高点 {observed}，刷新快照时更新。")
        submitted = st.form_submit_button("保存止损", type="primary")
    if submitted:
        try:
            if value is None:
                raise ValueError("请输入止损价")
            threshold = Decimal(str(value))
            rule = StopRule(holding_type=holding_type, method=method,
                            value=threshold if method == "price" else threshold / 100)
            result = save_stop_rule(account, holding.symbol, rule)
        except (ValueError, sqlite3.Error) as exc:
            st.error(str(exc))
        else:
            st.session_state[FLASH_KEY] = ("success", f"{holding.symbol} 止损线已保存为 {result.stop_price:.6f}")
            st.rerun()


@st.dialog("确认清仓")
def confirm_liquidation(account: AccountAssets, holding: Holding):
    st.write(f"{account.name} · {holding.name} {holding.symbol}")
    st.write(f"当前持仓 {holding.quantity:,.0f}" + (
        f" · 可卖 {holding.sellable:,.0f}" if holding.sellable is not None else ""
    ))
    direct = qmt_liquidation_enabled(account)
    if direct and holding.sellable != holding.quantity:
        st.warning("当前可卖数量不足以全部清仓。")
        return
    if direct:
        st.caption("提交 QMT 仿真限价卖单，成交状态随后通过刷新核对。")
    else:
        destination = "券商交易端" if account.source == "live" else "QMT 仿真交易端"
        st.caption(f"记录清仓计划后，请在{destination}核对可卖数量并执行。")
    key = f"asset_liquidation:{account.source}:{account.account_key}:{holding.symbol}"
    with st.form(key, enter_to_submit=False):
        price = None
        if direct:
            price = st.number_input("卖出限价", min_value=0.000001, step=0.001, format="%.6f",
                                    value=float(holding.price) if holding.price and holding.price > 0 else None)
        submitted = st.form_submit_button("确认仿真卖出" if direct else "记录清仓计划", type="primary")
    if submitted:
        try:
            if direct:
                if price is None:
                    raise ValueError("请输入卖出限价")
                message = submit_qmt_liquidation(account, holding, Decimal(str(price)))
            else:
                record_manual_liquidation(account, holding)
                message = "清仓计划已记录，等待手动执行"
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("清仓操作未确认，请先核对交易端及委托记录。")
        else:
            st.session_state[FLASH_KEY] = ("info", f"{holding.symbol} · {message}")
            st.rerun()
