"""Mixed-account tests. All quotes, callbacks and full broker snapshots are synthetic."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from src.broker_contracts import BrokerEvent
from src.datahub.providers.qmt_trading import QmtTradingProvider
from src.trading.allocation import MANUAL, UNALLOCATED, Posting
from src.trading.execution import AccountReconciliationBlocked, ExecutionEngine
from src.trading.models import Quote
from src.trading.portfolio import PortfolioLedger

AT = datetime.fromisoformat("2026-12-23T10:00:00+08:00")
DAY = AT.date().isoformat()
A, B = "600000.SH", "000001.SZ"


def post(ref):
    return Posting(ref, "reviewer", AT)


def event(**changes):
    return replace(BrokerEvent("order", "sim", AT, "", "000123", A, "buy", "submitted"), **changes)


def orders(*events):
    return [dict(status=e.status, event=e) for e in events]


def position(qty=6000, sellable=6000):
    return dict(symbol=A, quantity=qty, sellable=sellable)


def quote(symbol):
    return Quote(symbol, 5., AT, "xtquant", upper_limit=6., lower_limit=4.)


def submit(engine, symbol=A, side="buy", qty=100, cid="own"):
    return engine.submit_order(client_id=cid, symbol=symbol, side=side, quantity=qty,
                               limit_price=5., quote=quote(symbol), now=AT)


@pytest.fixture
def setup(tmp_path):
    broker = Mock(account_id="sim", requires_fresh_quotes=True)
    broker.poll.return_value = []
    broker.submit.return_value = "S1"
    snapshot = dict(account_id="sim", cash=20000., frozen_cash=0., positions=[], orders=[])
    broker.snapshot.return_value = snapshot
    with closing(PortfolioLedger(tmp_path / "book.sqlite")) as ledger:
        ledger.create_portfolio("sim", "alpha", 10000., DAY)
        engine = ExecutionEngine(ledger, broker, "alpha")
        yield engine, ledger.allocations("sim"), snapshot


def mixed(setup, *, strategy_qty=1000, own_sellable=1000):
    engine, book, snapshot = setup
    engine.ledger.seed_position("sim", "alpha", A, strategy_qty, own_sellable, 5.)
    snapshot["positions"] = [position(strategy_qty + 5000, own_sellable + 5000)]
    book.baseline(post("base"), snapshot, manual_cash=6000, manual_positions={A: 5000})
    return engine, book, snapshot


def test_manual_order_is_never_inferred_from_remark_or_missing_remark(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    for remark in ("", "manual", "人工委托"):
        snap["orders"] = orders(event(client_id=remark))
        report = engine.ledger.reconciliation("sim", snap)
        assert not report["ok"] and report["open_orders"]["unknown"] == 1
        with pytest.raises(AccountReconciliationBlocked):
            submit(engine, B)
    engine.broker.submit.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("account_id", "other"), ("broker_id", ""), ("broker_id", "0"), ("broker_id", "-1"),
    ("broker_id", " 000123"), ("timestamp", AT - timedelta(days=1)),
    ("timestamp", AT + timedelta(seconds=1)), ("side", ""), ("symbol", ""), ("kind", "trade"),
])
def test_untrusted_manual_contract(setup, field, value):
    _, book, snap = setup
    book.baseline(post("base"), snap)
    with pytest.raises(ValueError):
        book.confirm_manual(post("verify"), event(**{field: value}), quantity=100, limit_price=5)
    assert len(book.history()) == 1


def test_manual_open_freezes_one_symbol_and_cannot_be_canceled(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    manual = event(client_id="desk")
    assert book.confirm_manual(post("verify"), manual, quantity=1000, limit_price=5)
    assert not book.confirm_manual(post("verify"), manual, quantity=1000, limit_price=5)
    snap.update(cash=14995., frozen_cash=5005., orders=orders(manual))
    report = engine.ledger.reconciliation("sim", snap)
    assert report["ok"] and report["manual_reserved_cash"] == 5005
    assert report["open_orders"] == dict(manual=1, strategy=0, unknown=0)
    with pytest.raises(ValueError, match="not owned"):
        engine.cancel("desk")
    engine.broker.cancel.assert_not_called()
    with pytest.raises(AccountReconciliationBlocked, match="conflicting manual"):
        submit(engine)
    with pytest.raises(ValueError, match="remark"):
        submit(engine, B, cid="desk")
    with pytest.raises(ValueError, match="pending manual"):
        book.transfer(post("move"), MANUAL, "alpha", 5000.)
    assert submit(engine, B, qty=1900)["accepted"]
    assert engine.broker.submit.call_count == 1
    assert engine.ledger.available_cash("sim", "alpha") == 495.


def test_manual_cancel_requires_confirmed_terminal_even_if_snapshot_disappears(setup, tmp_path):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    book.confirm_manual(post("verify"), event(), quantity=100, limit_price=5)
    engine.broker.poll.return_value = [event(status="cancel_pending")]
    with pytest.raises(AccountReconciliationBlocked):
        submit(engine)
    with closing(PortfolioLedger(tmp_path / "book.sqlite")) as reopened:
        other = ExecutionEngine(reopened, engine.broker, "alpha")
        other.broker.poll.return_value = [event(status="canceled"), event(status="submitted")]
        assert submit(other)["accepted"]
        assert not reopened.reconciliation("sim", snap)["manual_blocked_symbols"]


def test_manual_buy_terminal_before_fill_is_booked_once_across_engines(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    book.confirm_manual(post("verify"), event(), quantity=1000, limit_price=5)
    terminal = event(status="canceled", filled_quantity=300)
    engine.broker.poll.return_value = [terminal]
    engine.sync()
    report = engine.ledger.reconciliation("sim", snap)
    assert report["manual_reserved_cash"] == 1505
    assert report["manual_blocked_symbols"] == [A]
    fill = event(kind="trade", trade_id="T1", quantity=300, price=4.9)
    engine.broker.poll.return_value = [fill, terminal, fill]
    engine.sync()
    ExecutionEngine(engine.ledger, engine.broker, "second").sync()
    snap.update(cash=18525., positions=[position(300, 0)])
    report = engine.ledger.reconciliation("sim", snap)
    assert report["ok"] and not report["manual_blocked_symbols"]
    assert report["passive"][MANUAL] == dict(cash=4525, positions={A: 300})
    assert engine.ledger.positions("sim", "alpha") == {}
    assert engine.ledger.wallet("sim", "alpha")["cash"] == 10000
    assert len(book.history()) == 4
    engine.broker.poll.return_value = [replace(fill, price=4.8)]
    with pytest.raises(ValueError, match="conflicting manual trade"):
        engine.sync()
    assert book.state()["passive"][MANUAL]["cash"] == 4525


def test_manual_sell_reservation_and_fill_do_not_touch_strategy(setup):
    engine, book, snap = mixed(setup)
    book.protect(post("policy"), A, "quantity")
    sell = event(side="sell")
    book.confirm_manual(post("verify"), sell, quantity=500, limit_price=5)
    snap.update(orders=orders(sell), positions=[position(6000, 5500)])
    report = engine.ledger.reconciliation("sim", snap)
    assert report["ok"] and report["manual_reserved_shares"] == {A: 500}
    with pytest.raises(AccountReconciliationBlocked):
        submit(engine, A, "sell")
    fill = replace(sell, kind="trade", trade_id="T", quantity=500, price=5.)
    engine.broker.poll.return_value = [fill, replace(sell, status="filled", filled_quantity=500)]
    snap.update(cash=22495, orders=[], positions=[position(5500, 5500)])
    assert submit(engine, A, "sell", 1000)["accepted"]
    assert book.state()["passive"][MANUAL] == dict(cash=8495, positions={A: 4500})
    assert engine.ledger.positions("sim", "alpha")[A]["quantity"] == 1000


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_full_protection_by_default_and_explicit_long_term_policy(setup, side):
    engine, book, snap = mixed(setup)
    book.protect(post("policy"), B, "full")
    for symbol in (A, B):
        with pytest.raises(AccountReconciliationBlocked, match="protected"):
            submit(engine, symbol, side)
    engine.broker.submit.assert_not_called()


@pytest.mark.parametrize("mode", ["ordinary", "quantity"])
def test_long_holding_cannot_fund_strategy_sale(setup, mode):
    engine, book, snap = mixed(setup)
    book.protect(post("policy"), A, mode)
    with pytest.raises((ValueError, AccountReconciliationBlocked)):
        submit(engine, A, "sell", 1100)
    assert submit(engine, A, "sell", 1000)["accepted"]
    engine.broker.submit.assert_called_once()
    assert engine.broker.submit.call_args.args[0].quantity == 1000


def test_quantity_floor_excludes_other_protected_shares(setup):
    engine, book, snap = mixed(setup)
    book.protect(post("policy"), A, "quantity")
    snap["positions"] = [position(6000, 5900)]
    with pytest.raises(AccountReconciliationBlocked, match="quantity protection"):
        submit(engine, A, "sell", 1000)
    assert submit(engine, A, "sell", 900)["accepted"]


def test_strategy_t_plus_one_cannot_be_replaced_by_manual_shares(setup):
    engine, book, _ = mixed(setup, own_sellable=0)
    book.protect(post("policy"), A, "ordinary")
    with pytest.raises(ValueError, match="settled strategy"):
        submit(engine, A, "sell")
    engine.broker.submit.assert_not_called()


@pytest.mark.parametrize("actual", [position(4900, 4900), position(6000, 800)])
def test_external_sale_or_short_sellable_is_blocked(setup, actual):
    engine, book, snap = mixed(setup)
    book.protect(post("policy"), A, "ordinary")
    snap["positions"] = [actual]
    with pytest.raises(AccountReconciliationBlocked):
        submit(engine, A, "sell", 1000)
    engine.broker.submit.assert_not_called()


@pytest.mark.parametrize("owner", [MANUAL, UNALLOCATED])
def test_verified_cash_flow_excludes_strategy_and_recovers_buying(setup, owner):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    snap["cash"] -= 3000
    with pytest.raises(AccountReconciliationBlocked):
        submit(engine)
    assert book.cash_movement(post("withdraw"), owner, -3000)
    assert not book.cash_movement(post("withdraw"), owner, -3000)
    book.cash_movement(post("deposit"), owner, 500)
    snap["cash"] += 500
    assert engine.ledger.reconciliation("sim", snap)["ok"]
    assert book.capital("alpha") == dict(units=10000, net_flow=0.)
    assert submit(engine, B)["accepted"]


def test_cash_shortage_stops_buys_but_does_not_force_liquidation(setup):
    engine, book, snap = mixed(setup)
    book.protect(post("policy"), A, "quantity")
    snap["cash"] = 9000
    for owner in (MANUAL, UNALLOCATED, "alpha"):
        with pytest.raises(ValueError):
            book.cash_movement(post("overdraw"), owner, -11000)
    with pytest.raises(AccountReconciliationBlocked, match="cash"):
        submit(engine, B)
    engine.broker.submit.assert_not_called()
    assert submit(engine, A, "sell", 100)["accepted"]
    assert engine.ledger.wallet("sim", "alpha")["cash"] == 10000


def test_uncovered_manual_buy_stops_other_buys(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=500)
    book.confirm_manual(post("verify"), event(), quantity=100, limit_price=5)
    snap.update(orders=orders(event()), cash=19495, frozen_cash=505)
    assert engine.ledger.reconciliation("sim", snap)["manual_cash_shortage"] == 5
    with pytest.raises(AccountReconciliationBlocked):
        submit(engine, B)


def test_physical_cash_cap_includes_fees(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap)
    snap.update(cash=500, frozen_cash=19500)
    with pytest.raises(AccountReconciliationBlocked):
        submit(engine)


def test_unknown_callback_survives_restart_until_reviewed(setup, tmp_path):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    engine.queue.put(event())
    engine.sync()
    with closing(PortfolioLedger(tmp_path / "book.sqlite")) as reopened:
        other = ExecutionEngine(reopened, engine.broker, "alpha")
        with pytest.raises(AccountReconciliationBlocked):
            submit(other, B)
        assert reopened.reconciliation("sim", snap)["unattributed_reports"] == 1
        reopened.allocations("sim").confirm_manual(post("verify"), event(), quantity=100, limit_price=5.)
        assert submit(other, B)["accepted"]


@pytest.mark.parametrize("change", [
    dict(client_id="forged"), dict(side="sell"), dict(symbol=B), dict(broker_id="000124"),
    dict(timestamp=AT + timedelta(days=1)), dict(account_id="foreign")
])
def test_conflicting_manual_identity_blocks_account(setup, change):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    book.confirm_manual(post("verify"), event(), quantity=100, limit_price=5)
    snap.update(orders=orders(event(**change)))
    with pytest.raises(AccountReconciliationBlocked):
        submit(engine, B)
    engine.broker.submit.assert_not_called()


def test_no_relabeling_or_cancel_on_contract_collision(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap)
    submit(engine)
    strategy = event(client_id="own", broker_id="S1")
    snap["orders"] = orders(strategy)
    assert engine.ledger.reconciliation("sim", snap)["open_orders"]["strategy"] == 1
    for rows in ([], orders(replace(strategy, client_id="desk")), orders(strategy, event(broker_id="S1"))):
        snap["orders"] = rows
        with pytest.raises(ValueError, match="ownership"):
            engine.cancel("own")
    engine.broker.cancel.assert_not_called()
    assert engine.ledger.cancellation("own") is None
    snap["orders"] = orders(strategy)
    engine.cancel("own")
    engine.cancel("own")
    engine.broker.cancel.assert_called_once()
    engine.ledger.update_status("own", "canceled", "S1")
    with pytest.raises(ValueError, match="already bound"):
        book.confirm_manual(post("bad"), event(broker_id="S1"), quantity=100, limit_price=5)


def test_external_cancel_keeps_strategy_reservation_until_fills_arrive(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap)
    submit(engine)
    terminal = event(broker_id="S1", client_id="own", status="canceled", filled_quantity=50)
    engine.broker.poll.return_value = [terminal]
    assert submit(engine)["outcome"] == "awaiting_trades"
    assert engine.ledger.available_cash("sim", "alpha") == 9745
    engine.broker.poll.return_value = [replace(terminal, kind="trade", trade_id="T", quantity=50, price=5.)]
    assert submit(engine)["outcome"] == "partially_filled_canceled"
    engine.broker.submit.assert_called_once()
    engine.broker.cancel.assert_not_called()


def test_batch_rechecks_snapshot_between_siblings(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap)
    engine.broker.snapshot.side_effect = [snap, snap | {"orders": orders(event(client_id="unknown"))}]
    items = [dict(client_id=cid, symbol=symbol, side="buy", quantity=100, limit_price=5)
             for cid, symbol in (("first", A), ("second", B))]
    results = engine.submit_order_batch(items, {s: quote(s) for s in (A, B)}, now=AT)
    assert [r["status"] for r in results] == ["submitted", "error"]
    assert engine.ledger.order("second") is None
    engine.broker.submit.assert_called_once()


def test_mock_qmt_normalization_does_not_infer_manual_from_missing_id(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    trader = Mock()
    trader.client.account_id = "sim"
    adapter = QmtTradingProvider("sim", trader=trader, clock=lambda: AT)
    raw = dict(account_id="sim", order_type=23, order_volume=100, order_status=50,
               stock_code=A, order_id="fake", order_time=AT.isoformat())
    unmatched = adapter.normalize("order", raw)
    assert not unmatched.broker_id
    with pytest.raises(ValueError):
        book.confirm_manual(post("verify"), unmatched, quantity=100, limit_price=5)
    manual = adapter.normalize("order", raw | {"order_sysid": "000123"})
    book.confirm_manual(post("verify"), manual, quantity=100, limit_price=5)
    snap["orders"] = orders(manual)
    assert engine.ledger.reconciliation("sim", snap)["open_orders"]["manual"] == 1


def test_missing_strategy_contract_cannot_be_disguised_as_manual(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    engine.broker.submit.side_effect = TimeoutError("lost ack")
    assert submit(engine)["status"] == "unknown"
    with pytest.raises(ValueError, match="missing contract"):
        book.confirm_manual(post("bad"), event(), quantity=100, limit_price=5)
    assert engine.ledger.available_cash("sim", "alpha") == 9495
    assert book.cash_movement(post("external"), MANUAL, -1000)
    assert engine.ledger.available_cash("sim", "alpha") == 9495


@pytest.mark.parametrize("change", [
    {"orders": None}, {"orders": [dict(status="submitted")]},
    {"orders": orders(event(status="filled", filled_quantity=100))},
    {"orders": orders(event(), event())},
    {"positions": [position(6000, -1)]}, {"cash": float("nan")},
])
def test_incomplete_or_conflicting_snapshot_cannot_dispatch(setup, change):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    if change.get("orders") and len(change["orders"]) == 2:
        book.confirm_manual(post("verify"), event(), quantity=100, limit_price=5)
    snap.update(change)
    with pytest.raises((ValueError, AccountReconciliationBlocked)):
        submit(engine, B)
    engine.broker.submit.assert_not_called()


def test_same_contract_different_day_and_manual_policy_persist(setup, tmp_path):
    engine, book, snap = mixed(setup)
    book.protect(post("policy"), A, "quantity")
    manual = event(side="sell", status="canceled")
    book.confirm_manual(post("verify"), manual, quantity=100, limit_price=5)
    tomorrow = AT + timedelta(days=1)
    engine.ledger.advance_day("sim", "alpha", tomorrow.date().isoformat())
    with closing(PortfolioLedger(tmp_path / "book.sqlite")) as reopened:
        later = ExecutionEngine(reopened, engine.broker, "alpha")
        snap["orders"] = orders(event(timestamp=tomorrow, side="sell"))
        with pytest.raises(AccountReconciliationBlocked):
            later.submit_order(client_id="later", symbol=A, side="sell", quantity=100, limit_price=5,
                               quote=replace(quote(A), timestamp=tomorrow), now=tomorrow)
        snap["orders"] = []
        assert later.submit_order(client_id="later", symbol=A, side="sell", quantity=100, limit_price=5,
                                  quote=replace(quote(A), timestamp=tomorrow), now=tomorrow)["accepted"]


def test_rebalance_liquidates_only_strategy_quantity(setup):
    engine, book, _ = mixed(setup)
    book.protect(post("qty"), A, "quantity")
    result = engine.rebalance({}, {A: quote(A)}, signal_date="2026-12-22", trade_date=DAY, now=AT)
    assert result["status"] == "waiting_sells"
    assert engine.broker.submit.call_args.args[0].quantity == 1000


def test_partial_manual_fill_charge_is_cumulative(setup):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    book.confirm_manual(post("verify"), event(), quantity=300, limit_price=5)
    first = event(kind="trade", quantity=100, price=5., trade_id="f1")
    engine.broker.poll.return_value = [first, event(status="partial", filled_quantity=100)]
    engine.sync()
    snap.update(cash=18495., frozen_cash=1000., positions=[position(100, 0)])
    report = engine.ledger.reconciliation("sim", snap)
    assert report["ok"] and report["manual_reserved_cash"] == 1000
    engine.broker.poll.return_value = [event(status="filled", filled_quantity=300),
                                       replace(first, trade_id="f2", quantity=200)]
    engine.sync()
    assert book.state()["passive"][MANUAL]["cash"] == 4495


@pytest.mark.parametrize("blocked_by", ["policy", "manual", "unknown"])
def test_batch_skips_only_verified_local_conflicts(setup, blocked_by):
    engine, book, snap = setup
    book.baseline(post("base"), snap, manual_cash=6000)
    if blocked_by == "policy":
        book.protect(post("protect"), A, "full")
    else:
        snap["orders"] = orders(event())
        if blocked_by == "manual":
            book.confirm_manual(post("confirm"), event(), quantity=100, limit_price=5)
    items = [dict(client_id=cid, symbol=symbol, side="buy", quantity=100, limit_price=5)
             for cid, symbol in (("first", A), ("second", B))]
    results = engine.submit_order_batch(items, {s: quote(s) for s in (A, B)}, now=AT)
    if blocked_by == "unknown":
        assert [r["status"] for r in results] == ["error", "skipped_unresolved"]
        engine.broker.submit.assert_not_called()
    else:
        assert [r["status"] for r in results] == ["skipped_protected", "submitted"]
        engine.broker.submit.assert_called_once()
        assert engine.broker.submit.call_args.args[0].symbol == B
    assert not engine.ledger.order("first")
