"""Offline mixed-account posting, reconciliation and daily archive tests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import Mock

import pandas as pd
import pytest

from scripts import attack_husky_daily, small_cap_v5_daily
from src.broker_contracts import OrderRequest
from src.trading.allocation import MANUAL, UNALLOCATED, Posting
from src.trading.execution import ExecutionEngine
from src.trading.models import Quote
from src.trading.nav import daily_profit, nav_fields
from src.trading.portfolio import PortfolioLedger
from src.trading.strategy_management import load_portfolio
from src.utils import attack_husky_live, small_cap_live

NOW = datetime.fromisoformat("2026-12-21T15:00:00+08:00")
DAY = NOW.date().isoformat()
SYMBOL = "600000.SH"


def post(ref, at=NOW):
    return Posting(ref, "operator", at)


def snapshot(cash=3000., quantity=0, sellable=None, account="sim"):
    positions = [] if not quantity else [dict(symbol=SYMBOL, quantity=quantity,
                                              sellable=quantity if sellable is None else sellable)]
    return dict(account_id=account, cash=cash, frozen_cash=0., positions=positions, orders=[])


@pytest.fixture
def ledger(tmp_path):
    with closing(PortfolioLedger(tmp_path / "book.sqlite")) as ledger:
        yield ledger


def order(side="buy"):
    return OrderRequest("client", "sim", "alpha", "batch", SYMBOL, side, 100, 5., DAY)


def test_baseline_existing_positions_and_protection(ledger):
    ledger.create_portfolio("sim", "alpha", 1000, DAY)
    ledger.seed_position("sim", "alpha", SYMBOL, 100, 60, 10.)
    broker = snapshot(3000, 350, 310)
    book = ledger.allocations("sim")
    assert book.baseline(post("base"), broker, manual_cash=500, manual_positions={SYMBOL: 200})
    assert book.state()["passive"] == {
        MANUAL: dict(cash=500, positions={SYMBOL: 200}),
        UNALLOCATED: dict(cash=1500, positions={SYMBOL: 50}),
    }
    assert book.history()[0]["evidence"]["alpha"]["positions"][SYMBOL]["sellable"] == 60
    assert ledger.available_cash("sim", "alpha") == 1000
    assert ledger.reconciliation("sim", broker)["ok"]
    assert ledger.non_strategy_holdings("sim", "alpha", broker)[0]["outside_quantity"] == 250
    for side in ("buy", "sell"):
        with pytest.raises(ValueError, match="protected"):
            ledger.reserve(order(side))
    for invalid in (snapshot(3100, 350, 310), snapshot(2999, 350, 310),
                    snapshot(3000, 349, 309), snapshot(3000, 351, 311)):
        report = ledger.reconciliation("sim", invalid)
        assert not report["ok"] and any(report["pending_review"].values())
    assert len(book.history()) == 1
    with pytest.raises(ValueError, match="duplicate"):
        book.baseline(post("again"), broker)
    ledger.create_portfolio("sim", "alpha", 1000, DAY)
    with pytest.raises(ValueError, match="posting"):
        ledger.create_portfolio("sim", "other", 1000, DAY)
    with pytest.raises(ValueError, match="posting"):
        ledger.seed_position("sim", "alpha", "000001.SZ", 10, 10, 5.)
    with pytest.raises(ValueError, match="posting"):
        ledger.corporate_action_proxy("sim", "alpha", DAY, {SYMBOL: (10., 5.)})


@pytest.mark.parametrize("change", [
    {"cash": 999}, {"cash": float("nan")}, {"account_id": "wrong"}, {"frozen_cash": 1},
    {"orders": [{"status": "sending"}]}, {"positions": []}, {"positions": snapshot(3000, 100, 99)["positions"]},
    {"positions": snapshot(3000, 100)["positions"] * 2}, {"positions": snapshot(3000, 100, 101)["positions"]},
])
def test_invalid_baseline_is_atomic(ledger, change):
    ledger.create_portfolio("sim", "alpha", 1000, DAY)
    ledger.seed_position("sim", "alpha", SYMBOL, 100, 100, 10.)
    book = ledger.allocations("sim")
    with pytest.raises(ValueError):
        book.baseline(post("base"), snapshot(3000, 100) | change)
    assert book.state() is None


def test_transfer_at_different_nav_restart_and_conflicting_retry(ledger, tmp_path):
    ledger.create_portfolio("sim", "alpha", 1000, DAY)
    ledger.seed_position("sim", "alpha", SYMBOL, 100, 100, 5.)
    book = ledger.allocations("sim")
    book.baseline(post("base"), snapshot(3000, 100))
    book.transfer(post("init"), UNALLOCATED, "beta", 1000, open_wallet=True)
    book.adjust(post("fee"), "beta", "fee", amount=100)
    quotes = {SYMBOL: Quote(SYMBOL, 5., NOW, "mock")}
    assert book.transfer(post("shift"), "alpha", "beta", 450, quotes=quotes)
    with closing(PortfolioLedger(tmp_path / "book.sqlite")) as other:
        reopened = other.allocations("sim")
        assert not reopened.transfer(post("shift"), "alpha", "beta", 450, quotes=quotes)
        with pytest.raises(ValueError, match="conflicting"):
            reopened.transfer(post("shift"), "alpha", "beta", 451, quotes=quotes)
        assert reopened.capital("alpha") == dict(units=700, net_flow=-450)
        assert reopened.capital("beta") == dict(units=1500, net_flow=450)
        assert reopened.history()[-1]["evidence"]["alpha"]["nav"] == 1.5
        assert other.wallet("sim", "beta")["cash"] == 1350
        assert other.reconciliation("sim", snapshot(2900, 100))["ok"]
    view = load_portfolio(tmp_path / "book.sqlite", "sim", "alpha")
    assert (view.initial_cash, view.units, view.net_flow, view.cash) == (1000, 700, -450, 550)
    assert (view.cash + 500) / view.units == 1.5


@pytest.mark.parametrize("stamp", [None, NOW - timedelta(days=1), NOW + timedelta(seconds=1)])
def test_failed_target_valuation_rolls_back_source(ledger, stamp):
    ledger.create_portfolio("sim", "alpha", 1000, DAY)
    ledger.seed_position("sim", "alpha", SYMBOL, 100, 100, 10.)
    book = ledger.allocations("sim")
    book.baseline(post("base"), snapshot(3000, 100))
    book.transfer(post("open"), UNALLOCATED, "beta", 1000, open_wallet=True)
    marks = {SYMBOL: Quote(SYMBOL, 5., stamp, "mock")} if stamp else {}
    with pytest.raises(ValueError):
        book.transfer(post("shift"), "beta", "alpha", 500, quotes=marks)
    assert ledger.wallet("sim", "beta")["cash"] == 1000
    assert book.capital("beta")["units"] == 1000
    assert len(book.history()) == 2


def test_adjustments_and_settlement(ledger):
    ledger.create_portfolio("sim", "alpha", 1000, DAY)
    ledger.seed_position("sim", "alpha", SYMBOL, 100, 100, 10.)
    book = ledger.allocations("sim")
    book.baseline(post("base"), snapshot(3000, 300), manual_positions={SYMBOL: 100})
    book.adjust(post("div"), "alpha", "dividend", symbol=SYMBOL, amount=40)
    book.adjust(post("tax"), "alpha", "fee", amount=4)
    book.adjust(post("split"), "alpha", "bonus", symbol=SYMBOL, quantity=100)
    book.adjust(post("sub"), "alpha", "rights", symbol=SYMBOL, quantity=20, amount=100)
    assert not book.adjust(post("sub"), "alpha", "rights", symbol=SYMBOL, quantity=20, amount=100)
    book.adjust(post("other"), MANUAL, "dividend", symbol=SYMBOL, amount=10)
    book.adjust(post("unknown"), UNALLOCATED, "bonus", symbol=SYMBOL, quantity=10)
    assert book.capital("alpha") == dict(units=1000, net_flow=0)
    assert ledger.wallet("sim", "alpha")["cash"] == 936
    pos = ledger.positions("sim", "alpha")[SYMBOL]
    assert (pos["quantity"], pos["sellable"], pos["cost"]) == (220, 100, 5.)
    assert ledger.reconciliation("sim", snapshot(2946, 430, 300))["ok"]
    assert book.state()["passive"][MANUAL]["cash"] == 10
    ledger.advance_day("sim", "alpha", "2026-12-22")
    assert ledger.available_shares("sim", "alpha", SYMBOL) == 220
    with pytest.raises(ValueError, match="dates"):
        book.adjust(post("backdate"), "alpha", "fee", amount=10)


@pytest.mark.parametrize("kwargs", [
    dict(kind="fee", amount=-1), dict(kind="fee", amount=1001), dict(kind="fee", amount=float("inf")),
    dict(kind="dividend", amount=1, symbol=SYMBOL), dict(kind="bonus", symbol=SYMBOL, quantity=0.5),
    dict(kind="rights", amount=0, symbol=SYMBOL, quantity=10), dict(kind="other", amount=100),
])
def test_invalid_adjustment(ledger, kwargs):
    book = ledger.allocations("sim")
    book.baseline(post("base"), snapshot())
    book.transfer(post("init"), UNALLOCATED, "alpha", 1000, open_wallet=True)
    with pytest.raises(ValueError):
        book.adjust(post("bad"), "alpha", **kwargs)
    assert ledger.wallet("sim", "alpha")["cash"] == 1000
    assert len(book.history()) == 2


def test_freeze_and_terminal_before_fill(ledger):
    book = ledger.allocations("sim")
    book.baseline(post("base"), snapshot())
    book.transfer(post("init"), UNALLOCATED, "alpha", 1000, open_wallet=True)
    ledger.reserve(order())
    for terminal in [False, True]:
        if terminal:
            ledger.update_status("client", "filled", "broker", reported=100)
        with pytest.raises(ValueError, match="pending"):
            book.transfer(post("out"), "alpha", MANUAL, 900)
        with pytest.raises(ValueError, match="pending"):
            book.adjust(post("fee"), "alpha", "fee", amount=1)
    assert ledger.available_cash("sim", "alpha") < 500


def test_explicit_funding_and_identity(ledger):
    book = ledger.allocations("sim")
    with pytest.raises(ValueError, match="baseline"):
        book.transfer(post("open"), UNALLOCATED, "alpha", 500, open_wallet=True)
    book.baseline(post("base"), snapshot(), manual_cash=1000)
    ledger.allocations("other").baseline(post("base"), snapshot(account="other"))
    with pytest.raises(ValueError):
        book.transfer(post("open"), MANUAL, "alpha", 500, open_wallet=True)
    book.transfer(post("open"), UNALLOCATED, "alpha", 2000, open_wallet=True)
    for source, target, amount in [(UNALLOCATED, "alpha", 1), ("alpha", MANUAL, 2000),
                                   ("alpha", "unknown", 1), (MANUAL, "alpha", 0), (MANUAL, MANUAL, 1)]:
        with pytest.raises(ValueError):
            book.transfer(post("bad"), source, target, amount)
    assert ledger.wallet("sim", "alpha")["cash"] == 2000
    assert ledger.allocations("other").state()["passive"][UNALLOCATED]["cash"] == 3000
    assert len(book.history()) == 2


def test_concurrent_allocations_cannot_overdraw(ledger, tmp_path):
    ledger.allocations("sim").baseline(post("base"), snapshot())

    def fund(name):
        with closing(PortfolioLedger(tmp_path / "book.sqlite")) as other:
            try:
                return other.allocations("sim").transfer(post(name), UNALLOCATED, name, 2000, open_wallet=True)
            except ValueError as error:
                assert "cash" in str(error)
                return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(fund, ["alpha", "beta"])) == [False, True]
    assert len(ledger.wallets()) == 1
    assert ledger.allocations("sim").state()["passive"][UNALLOCATED]["cash"] == 1000


@pytest.mark.parametrize("live,script,reader", [
    (small_cap_live, small_cap_v5_daily, small_cap_live.load_v5_daily_profit),
    (attack_husky_live, attack_husky_daily, attack_husky_live.load_attack_husky_daily_profit),
])
def test_daily_archive_across_legacy_subscriptions_and_fees(ledger, tmp_path, live, script, reader):
    account, strategy = live.DEFAULT_SIM_ACCOUNT_ID, live.STRATEGY_ID
    broker = Mock(account_id=account)
    engine = ExecutionEngine(ledger, broker, strategy)
    ledger.create_portfolio(account, strategy, 1_000_000, DAY)
    ledger.seed_position(account, strategy, SYMBOL, 1000, 1000, 10.)
    book = ledger.allocations(account)
    broker.snapshot.return_value = snapshot(1_500_000, 1000, account=account)
    book.baseline(post("base"), broker.snapshot())
    identity = dict(account_id=account, strategy_id=strategy, unresolved_count=0, reconciliation_ok=True)
    script._append_daily_nav_log(tmp_path, dict(identity, trade_date="2026-12-18", equity=1010000, nav=1.01))
    for i, (source, target) in enumerate([(UNALLOCATED, strategy), (strategy, MANUAL)]):
        at = NOW + timedelta(days=i)
        day = at.date().isoformat()
        ledger.advance_day(account, strategy, day)
        quotes = {SYMBOL: Quote(SYMBOL, 10., at, "mock")}
        book.transfer(post(str(i), at), source, target, 101000, quotes=quotes)
        summary = live.export_v5_run_snapshot(tmp_path / day, engine, quotes)
        assert summary["reconciliation_ok"]
        assert nav_fields(summary)["nav"] == 1.01
        script._append_daily_nav_log(tmp_path, dict(identity, trade_date=day, **nav_fields(summary)))
    assert reader(tmp_path)["profit"].tolist() == [10000., 0., 0.]
    assert reader(tmp_path)["return_pct"].tolist() == pytest.approx([1., 0., 0.])
    book.adjust(post("fee", at), strategy, "fee", amount=101)
    broker.snapshot.return_value["cash"] -= 101
    summary = live.export_v5_run_snapshot(tmp_path / day, engine, quotes)
    script._append_daily_nav_log(tmp_path, dict(identity, trade_date=day, **nav_fields(summary)))
    history = reader(tmp_path)
    assert history["profit"].tolist() == [10000., 0., -101.]
    assert history["total_profit"].tolist() == [10000., 10000., 9899.]
    assert history["return_pct"].iloc[-1] == pytest.approx(-.01)


@pytest.mark.parametrize("field,bad", [("units", 0), ("units", float("nan")), ("initial_cash", 1),
                                       ("net_flow", float("inf")), ("nav", 1.1)])
def test_invalid_archive(field, bad):
    row = dict(trade_date=DAY, equity=1200., nav=1., units=1200., net_flow=200., initial_cash=1000.)
    with pytest.raises(ValueError):
        daily_profit(pd.DataFrame([row | {field: bad}]), 1000.)


def test_unexplained_differences_are_archived_without_reallocation(ledger, tmp_path):
    import json

    ledger.create_portfolio("sim", "alpha", 1000, DAY)
    book = ledger.allocations("sim")
    book.baseline(post("base"), snapshot(3000, 350), manual_positions={SYMBOL: 200})
    broker = Mock(account_id="sim")
    broker.snapshot.return_value = snapshot(3100, 300)
    engine = ExecutionEngine(ledger, broker, "alpha")
    small_cap_live.export_v5_run_snapshot(tmp_path, engine, {})
    report = json.loads((tmp_path / "account.json").read_text())["reconciliation"]
    assert not report["ok"]
    assert report["unallocated_positions"] == {SYMBOL: 150}
    assert report["unallocated_cash"] == 2000
    assert report["pending_review"] == dict(cash=100, positions={SYMBOL: -50})
    assert len(book.history()) == 1


def test_no_cost_fallback_for_mixed_account(ledger, tmp_path):
    ledger.create_portfolio("sim", "alpha", 1000, DAY)
    ledger.seed_position("sim", "alpha", SYMBOL, 100, 100, 10.)
    book = ledger.allocations("sim")
    book.baseline(post("base"), snapshot(3000, 100))
    broker = Mock(account_id="sim")
    broker.snapshot.return_value = snapshot(3000, 100)
    engine = ExecutionEngine(ledger, broker, "alpha")
    with pytest.raises(ValueError, match="valuation"):
        small_cap_live.export_v5_run_snapshot(tmp_path, engine, {})
    assert not (tmp_path / "account.json").exists()


def test_legacy_rename_cannot_detach_strategy_from_journal(ledger, tmp_path):
    legacy = small_cap_live.LEGACY_STRATEGY_IDS[0]
    ledger.create_portfolio("sim", legacy, 1000, DAY)
    ledger.allocations("sim").baseline(post("base"), snapshot())
    with pytest.raises(RuntimeError, match="混合账户"):
        small_cap_live.migrate_legacy_strategy_identity(
            account_id="sim", ledger_path=tmp_path / "book.sqlite", state_dir=tmp_path)
    assert ledger.wallet("sim", legacy)["cash"] == 1000


def test_missing_units_after_upgrade_cannot_reset_cost_basis():
    legacy = dict(trade_date=DAY, equity=1000., nav=1.)
    upgraded = dict(legacy, units=1000, initial_cash=1000, net_flow=0.)
    with pytest.raises(ValueError, match="归档中断"):
        daily_profit(pd.DataFrame([upgraded, legacy | {"trade_date": "2026-12-22"}]), 1000.)


@pytest.mark.parametrize("reference,operator,at", [
    ("", "admin", NOW), (" r", "admin", NOW), ("r", "", NOW), ("r", "admin", NOW.replace(tzinfo=None))
])
def test_posting_requires_auditable_identity(reference, operator, at):
    with pytest.raises(ValueError):
        Posting(reference, operator, at)
