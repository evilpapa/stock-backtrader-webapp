"""策略档案、执行账本视图和收益估值。"""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from src.datahub import DataRequest, MarketDataService

from .portfolio import PortfolioLedger
from .strategies import STRATEGIES

TRADING_DIR = Path(__file__).resolve().parents[2] / "data" / "trading"
PROFILE_PATH = TRADING_DIR / "strategy_profiles.sqlite"
LEDGER_PATH = TRADING_DIR / "portfolios.sqlite"
SHANGHAI = ZoneInfo("Asia/Shanghai")
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

APP_KEYS = {
    "small_cap": "Small2",
    "sector_rotation_dual": "SectorRotationDual",
    "free_cash_flow": "FreeCashFlow",
    "micro_cap_timing_plus": "MicroCapTimingPlus",
    "intraday46": "IntradayAllFactor",
    "turnover_stability": "TurnoverStability",
    "index_timing": "IndexTiming",
}
DESCRIPTIONS = {
    "ma": "以价格与单条移动均线的关系生成买卖信号。",
    "macross": "以快慢均线交叉识别趋势变化。",
    "etf_momentum": "按动量强弱在 ETF 池内轮动。",
    "qb_etf_momentum": "按周评估 ETF 动量并更新组合。",
    "leading_rotation": "按动量在龙头标的之间轮动。",
    "sector_rotation": "比较行业 ETF 动量，配置相对强势的行业。",
    "small_cap": "从股票池筛选小市值股票并定期换仓。",
    "mysterious_spiral": "按相对强度筛选资产，形成月度轮动组合。",
    "turtle_trading": "通过价格通道突破判断趋势，以 ATR 管理仓位和退出。",
    "equal_weight": "对选定证券分配相同的初始权重并持有。",
    "just_buy_hold": "买入选定证券后持有，用于比较策略表现。",
    "sector_rotation_dual": "在行业 ETF 的趋势篮子与双冷门篮子之间动态配置。",
    "micro_cap_timing_plus": "结合微盘股组合与仓位择时信号管理敞口。",
    "free_cash_flow": "以自由现金流为核心信号构建股票组合。",
    "free_cash_flow_account": "在自由现金流选股基础上加入账户预算和交易约束。",
    "intraday46": "用价量、竞价等高频因子为中证 500 成分股打分并调整组合。",
    "turnover_stability": "使用换手率稳定性的 STR / SCR 指标筛选股票。",
    "index_timing": "用均线和 RSRS 方法判断指数仓位信号。",
}


@dataclass(frozen=True)
class StrategyProfile:
    name: str
    description: str
    weekdays: tuple[int, ...] = ()

    def next_run(self, today: date) -> date | None:
        if not self.weekdays:
            return None
        return today + timedelta(days=min((day - today.weekday()) % 7 for day in self.weekdays))


def default_profiles(app_labels: Mapping[str, str]) -> dict[str, StrategyProfile]:
    app_ids = {key: strategy_id for strategy_id, key in APP_KEYS.items()}
    app_ids.update({
        spec.class_name.removesuffix("Strategy"): spec.strategy_id
        for spec in STRATEGIES.values() if spec.class_name is not None
    })
    defaults = {}
    for key, label in app_labels.items():
        strategy_id = app_ids.get(key, key)
        defaults[strategy_id] = StrategyProfile(
            label.split(" · ", 1)[-1], DESCRIPTIONS.get(strategy_id, ""),
        )
    for strategy_id, spec in STRATEGIES.items():
        defaults.setdefault(strategy_id, StrategyProfile(spec.title, DESCRIPTIONS.get(strategy_id, "")))
    return defaults


def load_profiles(defaults: dict[str, StrategyProfile], path: Path = PROFILE_PATH) -> dict[str, StrategyProfile]:
    if not path.is_file():
        return defaults.copy()
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='strategy_profiles'"
        ).fetchone()
        if not exists:
            return defaults.copy()
        profiles = {
            key: StrategyProfile(name, description, tuple(int(day) for day in weekdays))
            for key, name, description, weekdays in connection.execute(
                "SELECT strategy, name, description, weekdays FROM strategy_profiles"
            ) if key in defaults
        }
    return defaults | profiles


def save_profile(
    strategy_id: str, name: str, description: str, weekdays: list[int], path: Path = PROFILE_PATH,
) -> StrategyProfile:
    profile = StrategyProfile(name.strip(), description.strip(), tuple(sorted(set(weekdays))))
    if not profile.name:
        raise ValueError("请输入策略名称。")
    if any(day not in range(7) for day in profile.weekdays):
        raise ValueError("请选择有效的执行星期。")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS strategy_profiles (
                strategy TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL, weekdays TEXT NOT NULL
            )
        """)
        connection.execute("""
            INSERT INTO strategy_profiles VALUES (?, ?, ?, ?)
            ON CONFLICT(strategy) DO UPDATE SET
                name=excluded.name, description=excluded.description, weekdays=excluded.weekdays
        """, (strategy_id, profile.name, profile.description, "".join(map(str, profile.weekdays))))
    return profile


def portfolio_accounts(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {}
    accounts = defaultdict(list)
    with closing(PortfolioLedger(path, read_only=True)) as ledger:
        for wallet in ledger.wallets():
            accounts[wallet["strategy"]].append(wallet["account"])
    return dict(accounts)


@dataclass(frozen=True)
class PriceMark:
    value: float
    day: date
    source: str
    data_version: str | None = None


@dataclass(frozen=True)
class StrategyPortfolio:
    day: date
    cash: float
    initial_cash: float
    positions: dict[str, dict]
    batches: list[dict]
    orders: list[dict]
    marks: dict[str, PriceMark]


def load_portfolio(path: Path, account: str, strategy_id: str) -> StrategyPortfolio:
    with closing(PortfolioLedger(path, read_only=True)) as ledger:
        ledger.db.execute("BEGIN")
        wallet = ledger.wallet(account, strategy_id)
        positions = ledger.positions(account, strategy_id)
        batches = ledger.rebalance_history(account, strategy_id)
        orders = ledger.orders(account, strategy_id)
        payload = ledger.latest_rebalance_payload(account, strategy_id)
    day = date.fromisoformat(wallet["day"])
    marks = {}
    for symbol, item in payload.get("price_sources", {}).items():
        if symbol in positions:
            stamp = datetime.fromisoformat(item["timestamp"])
            price = item["price"]
            if (stamp.tzinfo is not None and stamp.astimezone(SHANGHAI).date() == day
                    and math.isfinite(price) and price > 0):
                marks[symbol] = PriceMark(price, day, f"{item['source']} 调仓报价")
    return StrategyPortfolio(day, wallet["cash"], wallet["initial_cash"], positions, batches, orders, marks)


def daily_marks(service: MarketDataService, symbols: tuple[str, ...], end: date) -> dict[str, PriceMark]:
    request = DataRequest(symbols=symbols, start=end - timedelta(days=14), end=end,
                          frequency="1d", adjust="none", options={"download": False})
    bars = service.get_daily(request)
    marks = {}
    for row in bars.sort_values("datetime").itertuples():
        day = row.datetime.tz_convert(SHANGHAI).date()
        if row.symbol in symbols and day <= end and math.isfinite(row.close) and row.close > 0:
            marks[row.symbol] = PriceMark(row.close, day, f"{row.source} 日线", bars.attrs.get("data_version"))
    return marks


def value_portfolio(portfolio: StrategyPortfolio, daily: Mapping[str, PriceMark]) -> tuple[dict[str, PriceMark], float | None]:
    marks = dict(portfolio.marks)
    marks.update({symbol: mark for symbol, mark in daily.items()
                  if symbol in portfolio.positions and mark.day >= portfolio.day})
    if portfolio.positions.keys() - marks.keys():
        return marks, None
    equity = portfolio.cash + sum(position["quantity"] * marks[symbol].value
                                  for symbol, position in portfolio.positions.items())
    return marks, equity
