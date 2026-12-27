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
from src.strategy_catalog import STRATEGIES, STRATEGY_CATALOG, definition_for_app_key

from .portfolio import PortfolioLedger

TRADING_DIR = Path(__file__).resolve().parents[2] / "data" / "trading"
PROFILE_PATH = TRADING_DIR / "strategy_profiles.sqlite"
LEDGER_PATH = TRADING_DIR / "portfolios.sqlite"
SHANGHAI = ZoneInfo("Asia/Shanghai")
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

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
    defaults = {}
    for key, label in app_labels.items():
        definition = definition_for_app_key(key)
        strategy_id = definition.strategy_id if definition else key
        defaults[strategy_id] = StrategyProfile(
            label.split(" · ", 1)[-1], definition.description if definition else "",
        )
    for strategy_id, spec in STRATEGIES.items():
        defaults.setdefault(strategy_id, StrategyProfile(spec.title, STRATEGY_CATALOG[strategy_id].description))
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
    units: float
    net_flow: float


def load_portfolio(path: Path, account: str, strategy_id: str) -> StrategyPortfolio:
    with closing(PortfolioLedger(path, read_only=True)) as ledger:
        snapshot = ledger.read_snapshot(account, strategy_id)
    wallet = snapshot.wallet
    day = date.fromisoformat(wallet["day"])
    marks = {}
    for symbol, item in snapshot.latest_rebalance_payload.get("price_sources", {}).items():
        if symbol in snapshot.positions:
            stamp = datetime.fromisoformat(item["timestamp"])
            price = item["price"]
            if (stamp.tzinfo is not None and stamp.astimezone(SHANGHAI).date() == day
                    and math.isfinite(price) and price > 0):
                marks[symbol] = PriceMark(price, day, f"{item['source']} 调仓报价")
    return StrategyPortfolio(
        day, wallet["cash"], wallet["initial_cash"], snapshot.positions, snapshot.batches, snapshot.orders, marks,
        snapshot.capital["units"], snapshot.capital["net_flow"],
    )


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
