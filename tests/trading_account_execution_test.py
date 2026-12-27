"""Two strategies, independent SQLite connections, synthetic broker and crash probes."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from src.broker_contracts import BrokerEvent, OrderRequest
from src.trading.allocation import Posting
from src.trading.execution import AccountReconciliationBlocked, ExecutionEngine
from src.trading.models import Quote
from src.trading.portfolio import AccountExecutionBusy, PortfolioLedger, UnresolvedRollover

NOW = datetime.fromisoformat("2026-12-23T10:00:00+08:00")
DAY = NOW.date().isoformat()
NEXT = "2026-12-24"
A, B = "600000.SH", "000001.SZ"


def request(cid="a", strategy="alpha", side="buy", symbol=A, quantity=100):
    return OrderRequest(cid, "sim", strategy, "explicit", symbol, side, quantity, 10., DAY)


def report(**changes):
    return replace(BrokerEvent("order", "sim", NOW, "a", "001", A, "buy", "submitted"), **changes)


def fill(**changes):
    return replace(report(kind="trade", quantity=100, price=10., trade_id="fill"), **changes)


def quote(symbol):
    return Quote(symbol, 10., NOW, "xtquant", upper_limit=11., lower_limit=9.)


def submit(engine, req=None):
    req = req or request()
    return engine.submit_order(client_id=req.client_id, symbol=req.symbol, side=req.side, quantity=req.quantity,
                               limit_price=req.limit_price, quote=quote(req.symbol), now=NOW)


def broker(snapshot):
    stub = Mock(account_id="sim", requires_fresh_quotes=True)
    stub.snapshot.return_value = snapshot
    stub.poll.return_value = []
    stub.submit.return_value = "001"
    return stub


@pytest.fixture
def account(tmp_path):
    path = tmp_path / "account.sqlite"
    snapshot = dict(account_id="sim", cash=4000., frozen_cash=0., orders=[],
                    positions=[dict(symbol=A, quantity=200, sellable=200)])
    with closing(PortfolioLedger(path)) as ledger:
        for strategy in ("alpha", "beta"):
            ledger.create_portfolio("sim", strategy, 2000., DAY)
            ledger.seed_position("sim", strategy, A, 100, 100, 10.)
        yield ledger, snapshot, path


def activate(ledger, snap):
    ledger.allocations("sim").baseline(Posting("baseline", "operator", NOW), snap)


def race(path, operation):
    barrier = Barrier(2)

    def run(index):
        with closing(PortfolioLedger(path)) as db:
            barrier.wait(timeout=5)
            return operation(db, index)
    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(run, (0, 1)))


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("case", ["same_id", "same_wallet", "opposite", "physical_cash", "sellable"])
def test_atomic_account_reservations(account, case, mixed):
    ledger, snap, path = account
    if mixed:
        activate(ledger, snap)
    first, second = request(), request("b", "beta", symbol=B)
    if case == "same_id":
        second = first
    elif case == "same_wallet":
        second = replace(second, strategy_id="alpha")
    elif case == "opposite":
        second = replace(second, symbol=A, side="sell")
    elif case == "physical_cash":
        snap.update(cash=2009., frozen_cash=1991.)
    else:
        first = replace(first, side="sell")
        second = replace(first, client_id="b")

    def reserve(db, i):
        try:
            return db.reserve([first, second][i], snapshot=snap)
        except (ValueError, AccountReconciliationBlocked) as exc:
            return str(exc)

    outcomes = race(path, reserve)
    assert outcomes.count(True) == 1
    assert len(ledger.account_unresolved("sim")) == 1
    if case == "same_id":
        assert False in outcomes
    else:
        expected = {"same_wallet": "cash", "opposite": "opposing", "physical_cash": "cash",
                    "sellable": "shares"}[case]
        assert any(expected in str(result) for result in outcomes)


@pytest.mark.parametrize("mixed", [False, True])
def test_covered_freeze_not_counted_twice_and_unseen_order_not_credited(account, mixed):
    ledger, snap, _ = account
    if mixed:
        activate(ledger, snap)
    ledger.reserve(request())
    ledger.update_status("a", "submitted", "001")
    snap.update(cash=1005., frozen_cash=2995.)
    beta = ExecutionEngine(ledger, broker(snap), "beta")
    beta.broker.submit.return_value = "002"
    with pytest.raises(AccountReconciliationBlocked):
        submit(beta, request("b", "beta", symbol=B))
    snap.update(orders=[dict(status="submitted", event=report())])
    assert submit(beta, request("b", "beta", symbol=B))["accepted"]
    beta.broker.submit.assert_called_once()


@pytest.mark.parametrize("mixed", [False, True])
def test_opposite_blocked_through_cancel_and_late_trade(account, mixed):
    ledger, snap, _ = account
    if mixed:
        activate(ledger, snap)
    submit(ExecutionEngine(ledger, broker(snap), "alpha"))
    beta = ExecutionEngine(ledger, broker(snap), "beta")
    beta.broker.submit.return_value = "002"
    opposite = request("b", "beta", side="sell")
    for status in ("submitted", "cancel_pending", "canceled"):
        ledger.update_status("a", status, "001", reported=50)
        with pytest.raises(AccountReconciliationBlocked, match="opposing"):
            submit(beta, opposite)
    beta.broker.submit.assert_not_called()
    ledger.ingest_event(fill(quantity=50), "alpha")
    snap.update(cash=3495., positions=[dict(symbol=A, quantity=250, sellable=200)])
    assert submit(beta, opposite)["accepted"]


def test_timeout_freezes_other_strategy_until_identity_recovered(account):
    ledger, snap, path = account
    activate(ledger, snap)
    alpha = ExecutionEngine(ledger, broker(snap), "alpha")
    alpha.broker.submit.side_effect = TimeoutError("lost ack")
    assert submit(alpha)["outcome"] == "unknown"
    with closing(PortfolioLedger(path)) as db:
        beta = ExecutionEngine(db, broker(snap), "beta")
        beta.broker.submit.return_value = "002"
        with pytest.raises(AccountReconciliationBlocked, match="unresolved"):
            submit(beta, request("b", "beta", symbol=B))
        assert not db.order("b")
        beta.broker.poll.return_value = [report()]
        assert submit(beta, request("b", "beta", symbol=B))["accepted"]
        assert db.order("a")["broker_id"] == "001"
    assert submit(alpha)["accepted"]
    alpha.broker.submit.assert_called_once()


def test_account_command_serializes_rpc_without_blocking_event_commit(account):
    ledger, snap, path = account
    activate(ledger, snap)
    started, release = Event(), Event()

    def delayed(req):
        started.set()
        assert release.wait(timeout=5)
        return "001"

    alpha = ExecutionEngine(ledger, broker(snap), "alpha")
    alpha.broker.submit.side_effect = delayed
    with closing(PortfolioLedger(path)) as db, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(submit, alpha)
        assert started.wait(timeout=5)
        try:
            beta = ExecutionEngine(db, broker(snap), "beta")
            with pytest.raises(AccountExecutionBusy):
                submit(beta, request("b", "beta", symbol=B))
            with pytest.raises(AccountExecutionBusy):
                alpha.cancel("a")
            beta.broker.submit.assert_not_called()
            assert db.order("a")["status"] == "sending"
            beta.broker.poll.return_value = [fill()]
            beta.sync()
            assert db.order("a")["status"] == "filled"
            with db.account_command("other"):
                assert db.order("b") is None
        finally:
            release.set()
        assert future.result(timeout=5)["success"]
    assert ledger.wallet("sim", "alpha")["cash"] == 995


@pytest.mark.parametrize("trade_first", [True, False])
def test_duplicate_reports_from_both_engines_are_atomic(account, trade_first):
    ledger, snap, path = account
    activate(ledger, snap)
    ledger.reserve(request())
    terminal = report(status="filled", filled_quantity=100)
    events = [fill(), terminal] if trade_first else [terminal, fill()]

    def sync(db, index):
        engine = ExecutionEngine(db, broker(snap), ("alpha", "beta")[index])
        engine.broker.poll.return_value = events + [report(), fill()]
        engine.queue.put(fill())
        return engine.sync()

    assert race(path, sync) == [5, 5]
    assert len(ledger.read_activity()[0].rows) == 1
    assert ledger.wallet("sim", "alpha")["cash"] == 995
    assert ledger.wallet("sim", "beta")["cash"] == 2000
    assert ledger.positions("sim", "alpha")[A]["quantity"] == 200
    assert ledger.positions("sim", "alpha")[A]["sellable"] == 100
    assert not ledger.account_unresolved("sim")


def test_early_contract_only_trade_survives_restart_until_late_ack(account):
    ledger, snap, path = account
    activate(ledger, snap)
    ledger.reserve(request())
    early = fill(client_id="")
    ledger.ingest_event(early, "beta")
    assert len(list(ledger.unattributed_events("sim"))) == 1
    assert ledger.order("a")["filled"] == 0
    with closing(PortfolioLedger(path)) as db:
        beta = ExecutionEngine(db, broker(snap), "beta")
        beta.broker.poll.return_value = [report(status="filled")]
        beta.sync()
        assert db.order("a")["filled"] == 100
        assert list(db.unattributed_events("sim")) == []
        beta.broker.poll.return_value = [early]
        beta.sync()
    assert ledger.wallet("sim", "alpha")["cash"] == 995


def test_inconsistent_trade_cannot_partially_bind_contract(account):
    ledger, snap, _ = account
    activate(ledger, snap)
    ledger.reserve(request())
    with pytest.raises(ValueError, match="limit"):
        ledger.ingest_event(fill(price=10.5), "beta")
    assert ledger.order("a")["broker_id"] == ""
    assert ledger.available_cash("sim", "alpha") == 995
    ledger.ingest_event(fill(), "beta")
    for bad in [fill(client_id="other"), fill(broker_id="foreign"), fill(side="sell")]:
        with pytest.raises(ValueError, match="identity"):
            ledger.apply_fill(bad, "a")
    assert len(ledger.read_activity()[0].rows) == 1


@pytest.mark.parametrize("mixed", [False, True])
def test_contract_unique_within_account_and_date(account, mixed):
    ledger, snap, _ = account
    if mixed:
        activate(ledger, snap)
    ledger.reserve(request())
    ledger.update_status("a", "submitted", "001")
    ledger.reserve(request("b", "beta", symbol=B))
    with pytest.raises(ValueError, match="already bound"):
        ledger.update_status("b", "submitted", "001")
    assert not ledger.order("b")["broker_id"]
    with pytest.raises(ValueError, match="owned"):
        ledger.claim_cancel("a", "sim", "beta")


def test_missing_or_foreign_contract_never_claimed_or_canceled(account):
    ledger, snap, _ = account
    engine = ExecutionEngine(ledger, broker(snap), "alpha")
    submit(engine)
    for active in ([], [report(client_id="foreign")], [report(), report()]):
        snap["orders"] = [dict(status="submitted", event=e) for e in active]
        with pytest.raises(ValueError, match="ownership"):
            engine.cancel("a")
    assert not ledger.cancellation("a")
    engine.broker.cancel.assert_not_called()


def test_cancel_timeout_replayed_once_and_does_not_release_or_resubmit(account):
    ledger, snap, path = account
    activate(ledger, snap)
    engine = ExecutionEngine(ledger, broker(snap), "alpha")
    submit(engine)
    snap["orders"] = [dict(status="submitted", event=report())]
    engine.broker.cancel.side_effect = TimeoutError("lost cancel ack")
    with pytest.raises(TimeoutError):
        engine.cancel("a")
    with closing(PortfolioLedger(path)) as db:
        restored = ExecutionEngine(db, broker(snap), "alpha")
        restored.broker.poll.return_value = [report(status="partial", filled_quantity=50), fill(quantity=50)]
        assert restored.cancel("a")["status"] == "cancel_pending"
        assert db.cancellation("a")["state"] == "unknown"
        assert db.available_cash("sim", "alpha") == 995
        restored.broker.cancel.assert_not_called()
        beta = ExecutionEngine(db, broker(snap), "beta")
        with pytest.raises(AccountReconciliationBlocked):
            submit(beta, request("b", "beta", symbol=B))
        beta.broker.poll.return_value = [report(status="canceled", filled_quantity=50)]
        beta.sync()
        assert db.available_cash("sim", "alpha") == 1495
        assert not db.account_unresolved("sim")
    engine.broker.cancel.assert_called_once()


@pytest.mark.parametrize("status,reported", [("sending", 0), ("unknown", 0), ("filled", 0), ("canceled", 50)])
def test_other_wallet_cannot_roll_past_pending_reports(account, status, reported):
    ledger, snap, _ = account
    ledger.reserve(request())
    ledger.update_status("a", status, reported=reported)
    with pytest.raises(UnresolvedRollover) as blocked:
        ledger.advance_day("sim", "beta", NEXT)
    assert blocked.value.orders[0]["strategy"] == "alpha"
    assert ledger.wallet("sim", "beta")["day"] == DAY
    if status == "filled":
        assert ledger.available_cash("sim", "alpha") == 995
    ledger.ingest_event(fill(quantity=reported or 100), "alpha")
    ledger.advance_day("sim", "beta", NEXT)
    with pytest.raises(ValueError, match="backwards"):
        ledger.reserve(request("stale"))


@pytest.mark.parametrize("manual", [False, True])
def test_unknown_or_unfinished_manual_order_blocks_account_rollover(account, manual):
    ledger, snap, _ = account
    activate(ledger, snap)
    external = report(client_id="desk")
    if manual:
        ledger.allocations("sim").confirm_manual(Posting("manual", "reviewer", NOW), external,
                                                 quantity=100, limit_price=10)
    else:
        ledger.ingest_event(external, "alpha")
    with pytest.raises(UnresolvedRollover):
        ledger.advance_day("sim", "beta", NEXT)


def test_async_peers_exception_ends_at_batch_boundary(account):
    ledger, snap, _ = account
    activate(ledger, snap)
    alpha = ExecutionEngine(ledger, broker(snap), "alpha")
    alpha.broker.submit.return_value = ""
    third = "600001.SH"
    items = [dict(client_id=cid, quantity=100, side="buy", symbol=s, limit_price=9.)
             for cid, s in (("a", A), ("c", third))]
    rows = alpha.submit_order_batch(items, {s: quote(s) for s in (A, third)}, now=NOW, wait_settlement=False)
    assert [r["status"] for r in rows] == ["sending", "sending"]
    beta = ExecutionEngine(ledger, broker(snap), "beta")
    with pytest.raises(AccountReconciliationBlocked, match="unresolved"):
        submit(beta, request("b", "beta", symbol=B))
    assert len(ledger.account_unresolved("sim")) == 2
    assert ledger.available_cash("sim", "alpha") == 190


def _crash_probe(path, action):
    with closing(PortfolioLedger(path)) as db:
        stub = broker(dict(account_id="sim", cash=4000., frozen_cash=0., positions=[dict(
            symbol=A, quantity=200, sellable=200)], orders=[]))
        engine = ExecutionEngine(db, stub, "alpha")
        try:
            if action == "submit":
                stub.submit.side_effect = lambda req: os._exit(71)
                submit(engine)
            else:
                stub.snapshot.return_value["orders"] = [dict(status="submitted", event=report())]
                stub.cancel.side_effect = lambda *args: os._exit(72)
                engine.cancel("a")
        except AccountExecutionBusy:
            os._exit(73)
    raise AssertionError("probe should have exited during mock RPC")


@pytest.mark.parametrize("action,code", [("submit", 71), ("cancel", 72)])
def test_process_crash_during_rpc_releases_lock_but_retains_claim(account, action, code):
    ledger, snap, path = account
    activate(ledger, snap)
    if action == "cancel":
        submit(ExecutionEngine(ledger, broker(snap), "alpha"))
    command = [sys.executable, "-c", "from tests.trading_account_execution_test import _crash_probe;"
               " import sys; _crash_probe(*sys.argv[1:])", str(path), action]
    with ledger.account_command("sim"):
        assert subprocess.run(command, timeout=30).returncode == 73
    assert subprocess.run(command, timeout=30).returncode == code
    engine = ExecutionEngine(ledger, broker(snap), "alpha")
    if action == "submit":
        assert submit(engine)["status"] == "sending"
        engine.broker.submit.assert_not_called()
    else:
        assert engine.cancel("a")["cancellation"]["state"] == "sending"
        engine.broker.cancel.assert_not_called()
    assert ledger.available_cash("sim", "alpha") == 995


@pytest.mark.parametrize("case", ["budget", "internal", "external", "sellable"])
def test_batch_rejects_known_invalid_tail_before_first_submit(account, case):
    ledger, snap, _ = account
    activate(ledger, snap)
    engine = ExecutionEngine(ledger, broker(snap), "alpha")
    batch = [dict(client_id=cid, symbol=symbol, side="buy", quantity=100, limit_price=10.)
             for cid, symbol in (("first", B), ("last", A))]
    if case == "internal":
        batch[1].update(symbol=B, side="sell")
    elif case == "external":
        ledger.reserve(request("b", "beta", side="sell"))
        ledger.update_status("b", "submitted", "002")
    elif case == "sellable":
        batch[1].update(side="sell", quantity=200)
    with pytest.raises((ValueError, AccountReconciliationBlocked), match="cash|opposing|shares"):
        engine.submit_order_batch(batch, {A: quote(A), B: quote(B)}, now=NOW)
    engine.broker.submit.assert_not_called()
    assert ledger.orders("sim", "alpha") == []


@pytest.mark.parametrize("mixed", [False, True])
def test_pending_sell_deducted_only_until_broker_freeze_visible(account, mixed):
    ledger, snap, _ = account
    if mixed:
        activate(ledger, snap)
    ledger.reserve(request(side="sell"))
    ledger.update_status("a", "submitted", "001")
    snap["positions"][0]["sellable"] = 100
    beta = ExecutionEngine(ledger, broker(snap), "beta")
    beta.broker.submit.return_value = "002"
    other = request("b", "beta", side="sell")
    with pytest.raises(AccountReconciliationBlocked, match="sellable"):
        submit(beta, other)
    snap["orders"] = [dict(status="submitted", event=report(side="sell"))]
    assert submit(beta, other)["accepted"]


def test_verified_non_dispatch_cannot_race_inflight_rpc(account):
    ledger, _, _ = account
    ledger.reserve(request())
    proof = report(kind="verified_non_dispatch", status="rejected", broker_id="", detail="mock proof")
    with ledger.account_command("sim"), pytest.raises(AccountExecutionBusy):
        ledger.reconcile_terminal_order("alpha", proof, [])
    assert ledger.available_cash("sim", "alpha") == 995


@pytest.mark.parametrize("mixed", [False, True])
def test_total_batch_cost_must_fit_physical_cash_before_dispatch(account, mixed):
    ledger, snap, _ = account
    if mixed:
        activate(ledger, snap)
    snap.update(cash=1809., frozen_cash=2191.)
    engine = ExecutionEngine(ledger, broker(snap), "alpha")
    batch = [dict(client_id=cid, symbol=symbol, side="buy", quantity=100, limit_price=9.)
             for cid, symbol in (("first", A), ("last", B))]
    with pytest.raises(AccountReconciliationBlocked, match="account cash for batch"):
        engine.submit_order_batch(batch, {A: quote(A), B: quote(B)}, now=NOW)
    engine.broker.submit.assert_not_called()
    assert ledger.account_unresolved("sim") == []
