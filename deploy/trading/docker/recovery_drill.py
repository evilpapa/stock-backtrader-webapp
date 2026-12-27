"""Crash a disposable paper broker after acceptance and reconcile on a second boot."""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy.trading.docker import kiri_service as service, strategy_drill as drill
from src.broker_contracts import BrokerEvent
from src.datahub.clock_sync import ClockGuard, ClockSkewError
from src.trading import ExecutionEngine, PaperBroker, PortfolioLedger, Quote
from src.trading.deployment import SMALL, HUSKY, load_manifest
from src.trading.nav import nav_fields
from src.trading.operations import Host, publish
from src.trading.ownership import AccountReconciliationBlocked
from src.trading.risk import RiskBook

ACCOUNT = drill.ACCOUNT
NOW = datetime.fromisoformat(drill.DAY + "T10:00:00+08:00")


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def write_once(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, allow_nan=False, default=datetime.isoformat)
        stream.flush()
        os.fsync(stream.fileno())


def interrupt(root, app, ledger, expected, crash):
    """Keep counterparty fills outside SQLite. Do not let the last acknowledgement return."""
    require(not any(root.iterdir()), "fresh drill state required")
    model = (app / "fixture.txt").read_text()
    require(service.digest(app / "fixture.txt") == expected["model_sha256"], "model changed")
    write_once(root / "start.json", dict(reference=service.digest(app / "x86.json")))
    orders = expected[HUSKY]["orders"] + expected[SMALL]["orders"]
    accepted = []
    events = []

    class Counter(PaperBroker):
        def poll(self):
            received = super().poll()
            events.extend(asdict(e) for e in received)
            return received

        def submit(self, order):
            require(vars(order) == orders[len(accepted)], "different strategy decision")
            ticket = super().submit(order)
            accepted.append(order.client_id)
            if len(accepted) == len(orders):
                self.poll()
                write_once(root / "counter.json", dict(accepted=accepted, events=events))
                crash(75)
                raise RuntimeError("interruption required")
            return ticket

    with closing(PortfolioLedger(ledger)) as db, patch.object(drill, "PaperBroker", Counter):
        drill.replay(db, model)
    raise RuntimeError("missing interruption")


def counter_snapshot(payload, expected, fee):
    orders = expected[HUSKY]["orders"] + expected[SMALL]["orders"]
    ids = [o["client_id"] for o in orders]
    require(payload["accepted"] == ids and len(set(ids)) == len(ids), "acceptance mismatch")
    events = [BrokerEvent(**dict(row, timestamp=datetime.fromisoformat(row["timestamp"])))
              for row in payload["events"]]
    fills = [e for e in events if e.kind == "trade"]
    require([e.client_id for e in fills] == ids, "missing or duplicate trade")
    cash = 2 * drill.CAPITAL
    positions = {}
    for order, fill in zip(orders, fills, strict=True):
        require(fill.account_id == ACCOUNT and fill.symbol == order["symbol"] and fill.side == "buy"
                and fill.quantity == order["quantity"] and 0 < fill.price <= order["limit_price"], "bad fill")
        amount = fill.quantity * fill.price
        cash -= amount + fee(amount)
        row = positions.setdefault(fill.symbol, dict(symbol=fill.symbol, quantity=0, sellable=0, price=fill.price))
        row["quantity"] += fill.quantity
    snapshot = dict(account_id=ACCOUNT, cash=cash, frozen_cash=0., positions=list(positions.values()), orders=[])
    return snapshot, events


class RecoveringCounter(PaperBroker):
    requires_fresh_quotes = True
    disconnected = True

    def submit(self, order):
        raise AssertionError("unexpected submission on recovery")

    def poll(self):
        if self.disconnected:
            raise ConnectionError("drill link down")
        return super().poll()

    def snapshot(self):
        return self.balances


def must_block(engine, error, message):
    symbol = "000001.SZ"
    try:
        engine.submit_order(client_id="blocked", symbol=symbol, side="buy", quantity=100, limit_price=10.,
                            quote=Quote(symbol, 10., NOW, "xtquant", upper_limit=11., lower_limit=9.), now=NOW)
    except error as exc:
        require(message in str(exc), "unexpected refusal")
    else:
        raise RuntimeError("new order allowed before reconciliation")
    require(engine.ledger.order("blocked") is None, "unexpected reservation")


def recover(root, public, ledger, manifest, expected, app, observe):
    start = json.loads((root / "start.json").read_bytes())
    require(start["reference"] == service.digest(app / "x86.json"), "reference changed")
    counter = json.loads((root / "counter.json").read_bytes())
    host = Host(root=str(root), environment="sim", account_alias=service.ALIAS)
    write_once(root / "recovering.json", {"trade_date": drill.DAY})
    with closing(PortfolioLedger(ledger, existing_only=True)) as db:
        snapshot, events = counter_snapshot(counter, expected, db.fee)
        pending = db.account_unresolved(ACCOUNT)
        require(pending and pending[-1]["status"] == "sending", "missing in-flight order")
        frozen = db.wallet(ACCOUNT, SMALL)["cash"] - db.available_cash(ACCOUNT, SMALL)
        require(frozen > 0, "reservation missing")
        write_once(ledger.with_name("bindings.json"), service.registration(manifest))
        before = publish(host, public)
        require(before.unknown == 1, "unknown count")
        observe("alert")
        broker = RecoveringCounter(ACCOUNT)
        broker.balances = snapshot
        with closing(ExecutionEngine(db, broker, SMALL)) as engine:
            must_block(engine, ConnectionError, "drill link down")
            broker.disconnected = False
            must_block(engine, RuntimeError, "unresolved")
            skew = -60
            guard = ClockGuard(lambda: {"server_time": NOW.timestamp() + skew}, clock=NOW.timestamp,
                               samples=1, tolerance=2)
            try:
                guard.check(correct=False)
            except ClockSkewError:
                pass
            else:
                raise RuntimeError("clock skew accepted")
            skew = 0
            require(guard.check(correct=False) is not None, "clock still unavailable")
            ids = {o["client_id"] for o in expected[SMALL]["orders"]}
            reports = [e for e in events if e.client_id in ids]
            broker.events.extend(list(reversed(reports)) + reports)
            engine.sync()
            require(not db.account_unresolved(ACCOUNT), "incomplete recovery")
            broker.balances = dict(snapshot, cash=snapshot["cash"] - 100)
            must_block(engine, AccountReconciliationBlocked, "")
            broker.balances = snapshot
        with closing(ExecutionEngine(db, broker, HUSKY)) as auction, patch.object(drill.husky, "datetime") as clock:
            clock.now.return_value = NOW
            plan = [SimpleNamespace(**o) for o in expected[HUSKY]["orders"]]
            late = drill.husky.execute_auction_buy_orders(auction, plan, {}, now=NOW)
            require(len(late) == 5 and all(o["status"] == "skipped_deadline" for o in late), "late dispatch")
        report = db.reconciliation(ACCOUNT, snapshot)
        require(report["ok"] and not report["unallocated_positions"] and
                abs(report["allocated_cash"] - report["broker_cash_and_frozen"]) < 1e-6, "assets differ")
        balances = service.reconcile(db, expected)
        marks = {row["symbol"]: Quote(row["symbol"], row["price"], NOW.replace(hour=15), "mock")
                 for row in snapshot["positions"]}
        for strategy in (SMALL, HUSKY):
            with closing(ExecutionEngine(db, PaperBroker(ACCOUNT), strategy)) as engine:
                wallet = db.wallet(ACCOUNT, strategy)
                row = dict(engine.snapshot(marks), initial_cash=wallet["initial_cash"],
                           **db.allocations(ACCOUNT).capital(strategy))
                balances[strategy].update(nav_fields(row))
        RiskBook(db, ACCOUNT).change(mode="emergency_stop", operator="drill", reason="post-close")
    after = publish(host, public)
    require(after.mode == "emergency_stop" and not after.unknown and not after.unresolved, "unsafe final state")
    observe("recovery")
    result = dict(trade_date=drill.DAY, accepted=len(counter["accepted"]), unknown_before=before.unknown,
                  pending_before=len(pending), frozen_before=round(frozen, 6), pending_after=after.unresolved,
                  blocked=["offline", "unresolved", "clock_skew", "cash_shortage"], skipped_late=len(late),
                  mode=after.mode, balances=balances, cash=round(snapshot["cash"], 6), reference=start["reference"])
    write_once(root / "close.json", result)
    return result


def run(root, public, app, observe, crash):
    manifest = load_manifest(service.MANIFEST)
    ledger = manifest.account_ledger(root, "sim")
    expected = json.loads((app / "x86.json").read_bytes())["decisions"]
    if not (root / "start.json").exists():
        interrupt(root, app, ledger, expected, crash)
    return recover(root, public, ledger, manifest, expected, app, observe)


if __name__ == "__main__":
    import time

    def observe(action):
        # Wait for the independent watcher to consume each public image.
        for _ in range(100):
            path = Path("/observed/alerts.jsonl")
            if path.exists():
                for line in path.read_text().splitlines():
                    event = json.loads(line)
                    if event["code"] == "unknown_orders" and event["action"] == action:
                        return
            time.sleep(.2)
        raise TimeoutError(action)

    print(json.dumps(run(Path("/drill"), Path("/public"), Path("/app"), observe, os._exit)))
