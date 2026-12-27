"""Mixed-account checks using reviewed ownership, local reservations and a broker snapshot."""
from __future__ import annotations

from collections import Counter
from datetime import datetime

from src.broker_contracts import BrokerEvent, TERMINAL
from src.trading.allocation import MANUAL, manual_key, manual_match, manual_pending, protection


class AccountReconciliationBlocked(RuntimeError):
    def __init__(self, reconciliation: dict):
        super().__init__(f"account reconciliation blocked execution: {reconciliation}")
        self.reconciliation = reconciliation


class SymbolBlocked(AccountReconciliationBlocked):
    """A verified, local conflict permits independent batch siblings to be checked."""


def classify(ledger, account, state, event):
    """Never fall back from a conflicting remark to an otherwise matching contract."""
    if (not isinstance(event, BrokerEvent) or event.account_id != account or event.timestamp.utcoffset() is None
            or event.kind not in {"order", "trade"} or not event.symbol or event.side not in {"buy", "sell"}):
        return "unknown"
    try:
        strategy = ledger.resolve_event(event)
    except ValueError:
        return "unknown"
    if strategy:
        return "strategy"
    return "manual" if manual_match(state, event) else "unknown"


def needs_review(state, event):
    """Ignore historical fills already included in the opening balances."""
    if event.kind == "order" and event.status not in TERMINAL:
        return True
    if event.kind == "order" and not event.filled_quantity and event.status != "filled":
        return False
    return (event.timestamp.utcoffset() is None or
            event.timestamp >= datetime.fromisoformat(state.get("baseline_at", state["at"])))


def order_report(ledger, account, state, snapshot):
    counts = Counter()
    blocked = set()
    contracts = set()
    unmatched = 0
    for item in snapshot["orders"]:
        event = item.get("event")
        owner = classify(ledger, account, state, event)
        if not isinstance(event, BrokerEvent) or event.kind != "order" or event.status != item["status"]:
            owner = "unknown"
        elif event.status in TERMINAL:
            if owner == "unknown" and needs_review(state, event):
                unmatched += 1
            continue
        elif event.broker_id:
            if event.broker_id in contracts:
                owner = "unknown"
            contracts.add(event.broker_id)
        counts[owner] += 1
        if owner == "manual":
            blocked.add(event.symbol)
    reserved = 0.
    sales = Counter()
    for row in state.get("manual_orders", {}).values():
        if not manual_pending(row):
            continue
        blocked.add(row["symbol"])
        remaining = ledger.pending(row)
        if row["side"] == "sell":
            sales[row["symbol"]] += remaining
        elif remaining:
            reserved += ledger.reserved_cash(row)
    manual = state["passive"][MANUAL]
    unmatched += sum(1 for _ in ledger.unattributed_events(account))
    return {
        "open_orders": {k: counts[k] for k in ("strategy", "manual", "unknown")},
        "unmanaged_open_orders": counts["unknown"], "unattributed_reports": unmatched,
        "manual_blocked_symbols": sorted(blocked), "manual_reserved_cash": reserved,
        "manual_reserved_shares": dict(sales),
        "manual_cash_shortage": max(0., reserved - manual["cash"]),
        "manual_share_shortages": dict(sales - Counter(manual["positions"])),
    }


def account_buying_power(ledger, state, snapshot, pending):
    """Credit only freezes attributable to orders visible in this snapshot."""
    local = {row["client_id"]: ledger.reserved_cash(row) for row in pending if row["side"] == "buy"}
    manual = {key: ledger.reserved_cash(row) for key, row in (state or {}).get("manual_orders", {}).items()
              if manual_pending(row) and row["side"] == "buy"}
    reserved = sum(local.values()) + sum(manual.values())
    covered = 0.
    for item in snapshot.get("orders", []):
        event = item.get("event")
        if (item["status"] in TERMINAL or not event or event.side != "buy" or not event.broker_id
                or event.status not in {"submitted", "partial", "cancel_pending"}):
            continue
        row = ledger.resolve_event(event)
        if row and row["broker_id"] == event.broker_id:
            covered += local.pop(row["client_id"], 0.)
        elif state and manual_match(state, event):
            covered += manual.pop(manual_key(event), 0.)
    return snapshot["cash"] - reserved + min(covered, snapshot.get("frozen_cash", 0.))


def _free_shares(ledger, symbol, snapshot, pending):
    """Deduct unreflected local sells, but not sells already frozen by the broker."""
    available = next((p["sellable"] for p in snapshot["positions"] if p["symbol"] == symbol), 0)
    local = {row["client_id"]: ledger.pending(row) for row in pending
             if row["symbol"] == symbol and row["side"] == "sell"}
    for item in snapshot.get("orders", []):
        event = item.get("event")
        if (item["status"] in TERMINAL or not event or event.side != "sell" or event.symbol != symbol
                or not event.broker_id or event.status not in {"submitted", "partial", "cancel_pending"}):
            continue
        row = ledger.resolve_event(event)
        if row and row["broker_id"] == event.broker_id:
            local.pop(row["client_id"], None)
    return available - sum(local.values())


def check_dispatch(ledger, order, state, snapshot, pending):
    """Check the proposed side against the latest broker data under the reservation transaction."""
    account, symbol = order.account_id, order.symbol
    report = ledger.reconciliation(account, snapshot)
    review = report.get("pending_review", {})
    reason = ""
    for item in snapshot.get("orders", []):
        event = item.get("event")
        if (item["status"] not in TERMINAL and event and event.symbol == symbol
                and event.side != order.side and ledger.resolve_event(event)):
            raise AccountReconciliationBlocked({**report, "blocked": "opposing broker order", "symbol": symbol})
    if report["unmanaged_open_orders"] or report.get("unattributed_reports"):
        reason = "unknown order ownership"
    elif (report["position_shortages"] or review.get("positions")
          or report["sellable_shortages"] or report.get("manual_share_shortages")):
        reason = "position or sellable shortage"
    elif state and protection(state, symbol) == "full":
        raise SymbolBlocked({**report, "blocked": "protected holding", "symbol": symbol})
    elif symbol in report.get("manual_blocked_symbols", ()):
        raise SymbolBlocked({**report, "blocked": "conflicting manual order", "symbol": symbol})
    elif order.side == "buy":
        amount = order.quantity * order.limit_price
        free = account_buying_power(ledger, state, snapshot, pending)
        if not report["ok"] or amount + ledger.fee(amount) > free + 1e-7:
            reason = "insufficient or unreconciled account cash"
    else:
        sellable = _free_shares(ledger, symbol, snapshot, pending)
        if state and protection(state, symbol) == "quantity":
            protected = sum(b["positions"].get(symbol, 0) for b in state["passive"].values())
            protected += sum(ledger.available_shares(account, s, symbol)
                             for s in state["strategies"] if s != order.strategy_id)
            if order.quantity > sellable - protected:
                raise SymbolBlocked({**report, "blocked": "insufficient sellable shares after quantity protection",
                                     "symbol": symbol})
        if order.quantity > sellable:
            reason = "insufficient account sellable shares"
    if reason:
        raise AccountReconciliationBlocked({**report, "blocked": reason, "symbol": symbol})


def check_cancel(ledger, row, state, snapshot):
    """A local claim alone cannot authorize cancellation of a reused broker id."""
    if snapshot.get("account_id") != row["account"]:
        raise ValueError("broker account mismatch")
    if not isinstance(snapshot.get("orders"), list):
        raise ValueError("cannot verify cancellation ownership without an order snapshot")
    matches = [item for item in snapshot["orders"]
               if getattr(item.get("event"), "broker_id", None) == row["broker_id"]]
    if len(matches) == 1:
        item = matches[0]
        event = item["event"]
        if (event.kind == "order" and event.status == item["status"]
                and event.status in {"submitted", "partial"}
                and classify(ledger, row["account"], state, event) == "strategy"
                and ledger.resolve_event(event)["client_id"] == row["client_id"]):
            return
    raise ValueError("cannot verify cancellation ownership")
