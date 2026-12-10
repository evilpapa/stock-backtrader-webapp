"""策略管理使用独立账本和模拟行情。"""

from contextlib import closing
from datetime import date, datetime

import pandas as pd
import pytest

from src.datahub import MarketDataService
from src.datahub.mock import MockProvider
from src.datahub.router import DataRouter
from src.trading import ExecutionEngine, PaperBroker, PortfolioLedger, Quote
from src.trading.strategy_management import (
    SHANGHAI,
    PriceMark,
    daily_marks,
    default_profiles,
    load_portfolio,
    load_profiles,
    portfolio_accounts,
    save_profile,
    value_portfolio,
)


def test_strategy_profile_persists_without_changing_execution_identity(tmp_path):
    path = tmp_path / "profiles.sqlite"
    defaults = default_profiles({
        "MaCross": "MaCross · 双均线",
        "SmallCap": "SmallCap · 小市值",
        "IntradayAllFactor": "IntradayAllFactor · 高频46因子",
        "IndexTiming": "IndexTiming · 指数择时",
    })
    assert defaults["macross"].name == "双均线"
    assert defaults["small_cap"].name == "小市值"
    assert defaults["intraday46"].description
    assert defaults["index_timing"].description
    assert defaults["sector_rotation_dual"].weekdays == ()
    assert load_profiles(defaults, path) == defaults
    assert not path.exists()

    save_profile("intraday46", "  高频选股  ", "  盘前更新  ", [6, 0, 6], path)
    profiles = load_profiles(defaults, path)
    profile = profiles["intraday46"]
    assert (profile.name, profile.description, profile.weekdays) == ("高频选股", "盘前更新", (0, 6))
    assert profile.next_run(date(2026, 11, 28)) == date(2026, 11, 29)
    assert profile.next_run(date(2026, 11, 30)) == date(2026, 11, 30)
    assert profiles["macross"] == defaults["macross"]
    with pytest.raises(ValueError, match="策略名称"):
        save_profile("intraday46", " ", "", [], path)
    assert load_profiles(defaults, path)["intraday46"] == profile


def test_report_uses_only_the_selected_wallet_and_prices(tmp_path):
    path = tmp_path / "portfolios.sqlite"
    day = date(2026, 11, 25)
    symbol = "600000.SH"
    now = datetime(2026, 11, 25, 9, 30, tzinfo=SHANGHAI)
    with closing(PortfolioLedger(path)) as ledger:
        ledger.create_portfolio("paper-a", "intraday46", 10_000, day.isoformat())
        ledger.create_portfolio("paper-a", "ma", 100_000, day.isoformat())
        ledger.create_portfolio("paper-b", "intraday46", 100_000, day.isoformat())
        ledger.seed_position("paper-a", "ma", symbol, 200, 200, 11)
        ledger.seed_position("paper-b", "intraday46", symbol, 300, 300, 11)
        with closing(ExecutionEngine(ledger, PaperBroker("paper-a"), "intraday46")) as engine:
            result = engine.rebalance({symbol: .1}, {symbol: Quote(symbol, 10, now, "mock")},
                                      signal_date="2026-11-24", trade_date=day.isoformat(), now=now)
        assert result["status"] == "completed"
    assert portfolio_accounts(path)["intraday46"] == ["paper-a", "paper-b"]

    portfolio = load_portfolio(path, "paper-a", "intraday46")
    assert portfolio.positions[symbol]["quantity"] == 100
    assert [batch["id"] for batch in portfolio.batches] == [result["batch_id"]]
    assert [order["filled"] for order in portfolio.orders] == [100]
    marks, equity = value_portfolio(portfolio, {symbol: PriceMark(999, date(2026, 11, 24), "旧行情")})
    assert marks[symbol].value == 10
    assert equity == pytest.approx(portfolio.cash + 1000)
    _, equity = value_portfolio(portfolio, {symbol: PriceMark(11, day, "日线")})
    assert equity == pytest.approx(portfolio.cash + 1100)
    other_portfolio = load_portfolio(path, "paper-b", "intraday46")
    assert other_portfolio.orders == []
    assert value_portfolio(other_portfolio, {}) == ({}, None)


def test_ledger_snapshot_retains_one_view_during_another_connection_write(tmp_path, monkeypatch):
    path = tmp_path / "portfolios.sqlite"
    with closing(PortfolioLedger(path)) as writer, closing(PortfolioLedger(path, read_only=True)) as reader:
        writer.create_portfolio("paper", "ma", 10_000, "2026-11-25")
        read_positions = reader.positions

        def positions_after_concurrent_write(account, strategy):
            writer.seed_position(account, strategy, "600000.SH", 100, 100, 10)
            return read_positions(account, strategy)

        with monkeypatch.context() as patch:
            patch.setattr(reader, "positions", positions_after_concurrent_write)
            snapshot = reader.read_snapshot("paper", "ma")
        assert snapshot.positions == {}
        next_snapshot = reader.read_snapshot("paper", "ma")
        assert next_snapshot.positions["600000.SH"]["quantity"] == 100


def test_daily_marks_use_latest_available_raw_price_before_valuation_date():
    symbol = "600000.SH"
    provider = MockProvider(frames={"daily": pd.DataFrame({
        "trade_date": ["20261126", "20261124", "20261125"],
        "ts_code": [symbol] * 3,
        "open": [12, 10, 11],
        "high": [12, 10, 11],
        "low": [12, 10, 11],
        "close": [12, 10, 11],
        "volume": [100] * 3,
    })})
    router = DataRouter({"mock": provider}, {"daily": {"providers": ("mock",)}})
    with closing(MarketDataService(router)) as service:
        marks = daily_marks(service, (symbol,), date(2026, 11, 25))
    assert marks[symbol].value == 11
    assert marks[symbol].day == date(2026, 11, 25)
    assert marks[symbol].source == "mock 日线"
    assert marks[symbol].data_version
