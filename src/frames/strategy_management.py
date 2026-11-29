"""Streamlit 策略档案与执行记录。"""

import os
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from contextlib import closing
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path

import pandas as pd
import streamlit as st

from src.datahub import create_service
from src.datahub.exceptions import DataHubError
from src.trading.strategy_management import (
    LEDGER_PATH,
    PROFILE_PATH,
    SHANGHAI,
    WEEKDAYS,
    PriceMark,
    StrategyPortfolio,
    StrategyProfile,
    daily_marks,
    default_profiles,
    load_portfolio,
    load_profiles,
    portfolio_accounts,
    save_profile,
    value_portfolio,
)

ORDER_STATUS = {
    "sending": "发送中", "submitted": "已报", "partial": "部分成交",
    "filled": "全部成交", "canceled": "已撤销", "rejected": "已拒绝",
    "unknown": "待核对", "cancel_pending": "待撤销",
}


def _date_text(day: date | None) -> str:
    return f"{day:%Y-%m-%d} {WEEKDAYS[day.weekday()]}" if day else "未设置"


def _account_label(account: str) -> str:
    if account == "backtest":
        return "历史回放"
    return "策略账本 · " + (f"尾号 {account[-4:]}" if account.isdigit() else account)


def _render_profile(strategy_id: str, profile: StrategyProfile, path: Path):
    key = f"strategy_profile:{strategy_id}"
    if st.session_state.pop(f"{key}:saved", False):
        st.success("策略资料已保存。")
    with st.expander("编辑策略资料"):
        with st.form(key, enter_to_submit=False):
            name = st.text_input("策略名称", value=profile.name, max_chars=80, key=f"{key}:name")
            description = st.text_area("简介", value=profile.description, max_chars=1000, key=f"{key}:description")
            days = st.multiselect("每周计划执行日", list(range(7)), default=list(profile.weekdays),
                                  format_func=WEEKDAYS.__getitem__, key=f"{key}:days")
            st.caption("按北京时间和自然周排期，周末可用于产出信号。交易由现有执行流程发起。")
            submitted = st.form_submit_button("保存策略资料", type="primary", key=f"{key}:save")
        if submitted:
            try:
                save_profile(strategy_id, name, description, days, path)
            except ValueError as exc:
                st.error(str(exc))
            except (OSError, sqlite3.Error):
                st.error("策略资料保存失败。")
            else:
                st.session_state[f"{key}:saved"] = True
                st.rerun()


@st.cache_data(ttl="5m", show_spinner=False)
def _load_daily_marks(symbols: tuple[str, ...], pricing_day: date) -> dict[str, PriceMark]:
    with closing(create_service()) as service:
        return daily_marks(service, symbols, pricing_day)


def _render_holdings(portfolio: StrategyPortfolio, account: str, scope: str, now: datetime):
    symbols = tuple(sorted(portfolio.positions))
    mark_key = f"strategy_marks:{scope}"
    daily = st.session_state.get(mark_key, {})
    if symbols and st.button("更新日线估值", key=f"strategy_valuation:{scope}", icon=":material/refresh:"):
        pricing_day = now.date() - timedelta(days=int(now.time() < time(16)))
        if account == "backtest":
            pricing_day = min(pricing_day, portfolio.day)
        try:
            with st.spinner("正在读取不复权日线…"):
                latest = _load_daily_marks(symbols, pricing_day)
        except (DataHubError, OSError, ValueError):
            st.warning("日线估值更新失败，页面保留上次可用的估值数据。")
        else:
            if latest:
                daily = daily | {symbol: mark for symbol, mark in latest.items()
                                 if symbol not in daily or mark.day >= daily[symbol].day}
                st.session_state[mark_key] = daily
            else:
                st.info("行情源未返回可用日线。")
    marks, equity = value_portfolio(portfolio, daily)
    profit = equity - portfolio.initial_cash if equity is not None else None
    columns = st.columns(4)
    columns[0].metric("初始资金", f"¥{portfolio.initial_cash:,.2f}", border=True)
    columns[1].metric("策略现金", f"¥{portfolio.cash:,.2f}", border=True)
    columns[2].metric("策略净资产", f"¥{equity:,.2f}" if equity is not None else "待估值", border=True)
    columns[3].metric("累计收益率", f"{profit / portfolio.initial_cash:+.2%}" if profit is not None else "待估值",
                      delta=f"{profit:+,.2f} 元" if profit is not None else None, border=True)

    if marks:
        first_day = min(mark.day for mark in marks.values())
        last_day = max(mark.day for mark in marks.values())
        dates = first_day.isoformat() if first_day == last_day else f"{first_day:%Y-%m-%d} 至 {last_day:%Y-%m-%d}"
        sources = "、".join(sorted({mark.source for mark in marks.values()}))
        st.caption(f"估值行情 {dates} · {sources}。收益按策略净资产相对初始资金计算。")
    if equity is None:
        st.caption("部分持仓缺少可用行情，补齐估值后显示策略总收益。")

    st.subheader(f"策略持仓（{len(symbols)}）")
    if not symbols:
        st.info("账本当前记录为空仓。")
        return
    rows = []
    for symbol in symbols:
        position = portfolio.positions[symbol]
        mark = marks.get(symbol)
        market_value = position["quantity"] * mark.value if mark else None
        rows.append({
            "证券代码": symbol,
            "持仓数量": position["quantity"],
            "持仓成本价": position["cost"],
            "估值价": mark.value if mark else None,
            "持仓市值": market_value,
            "持仓浮盈亏": market_value - position["quantity"] * position["cost"] if market_value is not None else None,
            "占策略净值": market_value / equity if market_value is not None and equity else None,
            "估值日期": mark.day.isoformat() if mark else None,
            "行情来源": mark.source if mark else None,
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, alt="策略账本持仓与估值明细", column_config={
        "持仓成本价": st.column_config.NumberColumn(format="%.4f"),
        "估值价": st.column_config.NumberColumn(format="%.4f"),
        "持仓市值": st.column_config.NumberColumn(format="%.2f"),
        "持仓浮盈亏": st.column_config.NumberColumn(format="%.2f"),
        "占策略净值": st.column_config.NumberColumn(format="percent"),
    })


def _render_history(portfolio: StrategyPortfolio, scope: str):
    by_batch = defaultdict(list)
    for order in portfolio.orders:
        by_batch[order["batch_id"]].append(order)
    if portfolio.batches:
        rows = []
        for batch in portfolio.batches:
            orders = by_batch[batch["id"]]
            rows.append({
                "信号日": batch["signal_date"],
                "调仓日": batch["trade_date"],
                "委托数": len(orders),
                "有成交委托": sum(order["filled"] > 0 for order in orders),
                "买入成交额": sum(order["notional"] for order in orders if order["side"] == "buy"),
                "卖出成交额": sum(order["notional"] for order in orders if order["side"] == "sell"),
                "手续费": sum(order["fee"] for order in orders),
            })
        st.dataframe(pd.DataFrame(rows), hide_index=True, alt="策略调仓批次汇总", column_config={
            label: st.column_config.NumberColumn(format="%.2f")
            for label in ("买入成交额", "卖出成交额", "手续费")
        })
    else:
        st.info("暂无调仓批次。")

    if not portfolio.orders:
        return
    batch_days = {batch["id"]: batch["trade_date"] for batch in portfolio.batches}
    selected = st.selectbox("委托与成交明细", [None, *batch_days], key=f"strategy_batch:{scope}",
                            format_func=lambda batch: batch_days[batch] if batch is not None else "全部日期")
    orders = by_batch[selected] if selected is not None else portfolio.orders
    if not orders:
        st.info("此调仓批次暂无委托。")
        return
    rows = [{
        "委托日": order["trade_date"],
        "证券代码": order["symbol"],
        "方向": "买入" if order["side"] == "buy" else "卖出",
        "委托数量": order["quantity"],
        "成交数量": order["filled"],
        "成交均价": order["notional"] / order["filled"] if order["filled"] else None,
        "状态": ORDER_STATUS.get(order["status"], order["status"]),
    } for order in reversed(orders)]
    st.dataframe(pd.DataFrame(rows), hide_index=True, alt="策略历史委托及实际成交",
                 column_config={"成交均价": st.column_config.NumberColumn(format="%.4f")})


def render_strategy_management(app_labels: Mapping[str, str], *, profile_path: Path = PROFILE_PATH):
    st.title("策略管理")
    ledger_path = Path(os.environ.get("STRATEGY_LEDGER_PATH", str(LEDGER_PATH)))
    defaults = default_profiles(app_labels)
    try:
        profiles = load_profiles(defaults, profile_path)
    except (OSError, sqlite3.Error, ValueError):
        st.warning("无法读取已保存的策略资料，当前展示默认资料。")
        profiles = defaults
    try:
        accounts = portfolio_accounts(ledger_path)
    except (OSError, sqlite3.Error):
        st.warning("策略执行账本暂不可读。")
        accounts = {}
    strategies = sorted(profiles, key=lambda strategy: strategy not in accounts)
    strategy_id = st.selectbox("选择策略", strategies, format_func=lambda key: f"{profiles[key].name} · {key}",
                               key="managed_strategy")
    profile = profiles[strategy_id]
    st.subheader(profile.name)
    if profile.description:
        st.text(profile.description)
    now = datetime.now(SHANGHAI)
    schedule, next_run = st.columns(2)
    schedule.metric("每周计划执行日", "、".join(WEEKDAYS[day] for day in profile.weekdays) or "未设置", border=True)
    next_run.metric("下一次计划运行日", _date_text(profile.next_run(now.date())), border=True,
                    help="北京时间，包含当天的最近计划日期。")
    _render_profile(strategy_id, profile, profile_path)

    available = accounts.get(strategy_id, [])
    if not available:
        st.info("该策略暂无执行账本记录。建账后可查看策略持仓、调仓历史和收益。")
        return
    account = st.selectbox("策略账户", available, format_func=_account_label, key=f"strategy_account:{strategy_id}")
    try:
        portfolio = load_portfolio(ledger_path, account, strategy_id)
    except (OSError, sqlite3.Error, ValueError, KeyError):
        st.error("暂时无法读取该策略的账本记录。")
        return
    st.caption(f"策略账本日期 {portfolio.day:%Y-%m-%d}")
    scope = f"{strategy_id}:{sha256(account.encode()).hexdigest()[:16]}"
    holdings, history = st.tabs(("持仓与收益", "调仓历史"))
    with holdings:
        _render_holdings(portfolio, account, scope, now)
    with history:
        _render_history(portfolio, scope)
