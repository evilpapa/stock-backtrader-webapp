"""Explicit mixed-account ownership and unit accounting in the shared ledger."""
from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from src.broker_contracts import TERMINAL, BrokerEvent
from src.datahub.ticker import TickerMapper
from src.trading.models import Quote, positive

if TYPE_CHECKING:
    from src.trading.portfolio import PortfolioLedger

MANUAL = "@manual"
UNALLOCATED = "@unallocated"
_JOURNAL = "@allocation"
_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class Posting:
    reference: str
    operator: str
    at: datetime

    def __post_init__(self):
        if (not self.reference.strip() or self.reference.strip() != self.reference
                or not self.operator.strip() or self.at.utcoffset() is None):
            raise ValueError("reference, operator and aware timestamp required")
        object.__setattr__(self, "at", self.at.astimezone(_SHANGHAI))

    @property
    def day(self):
        return self.at.date().isoformat()


def _encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False)


def _cash(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid cash")
    return float(value)


def _quantity(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid share quantity")
    return value


def _symbol(value):
    if TickerMapper.normalize(value) != value:
        raise ValueError("canonical symbol required")
    return value


def protection(state, symbol):
    default = "full" if any(symbol in b["positions"] for b in state["passive"].values()) else "ordinary"
    return state.get("protection", {}).get(symbol, default)


def manual_key(event: BrokerEvent):
    if not event.broker_id or event.timestamp.utcoffset() is None:
        return None
    day = event.timestamp.astimezone(_SHANGHAI).date().isoformat()
    return f"{day}:{event.broker_id}"


def manual_match(state, event: BrokerEvent):
    row = state.get("manual_orders", {}).get(manual_key(event))
    if (row and event.kind in {"order", "trade"} and row["client_id"] == event.client_id
            and row["symbol"] == event.symbol and row["side"] == event.side):
        return row
    return None


def manual_pending(row):
    return row["status"] not in TERMINAL or row["reported"] != row["filled"]


class AllocationBook:
    """Administrative postings only. No broker access or implied ownership."""

    def __init__(self, ledger: PortfolioLedger, account: str):
        if not account.strip():
            raise ValueError("account required")
        self.ledger = ledger
        self.account = account
        self._db = ledger._db

    def state(self):
        row = self._db.execute(
            "SELECT detail FROM adjustments WHERE account=? AND strategy=? ORDER BY rowid DESC LIMIT 1",
            (self.account, _JOURNAL)).fetchone()
        return json.loads(row[0])["after"] if row else None

    def history(self):
        return [json.loads(row[0]) for row in self._db.execute(
            "SELECT detail FROM adjustments WHERE account=? AND strategy=? ORDER BY rowid",
            (self.account, _JOURNAL))]

    def capital(self, strategy):
        state = self.state()
        if state is None:
            return {"units": self.ledger.wallet(self.account, strategy)["initial_cash"], "net_flow": 0.}
        return state["strategies"][strategy]

    def _post(self, posting, kind, payload, apply):
        key = "allocation:" + _encode([self.account, posting.reference])
        request = dict(reference=posting.reference, operator=posting.operator, at=posting.at.isoformat(),
                       kind=kind, **payload)
        with self.ledger.transaction():
            row = self._db.execute("SELECT detail FROM adjustments WHERE id=?", (key,)).fetchone()
            if row:
                if _encode(json.loads(row[0])["request"]) != _encode(request):
                    raise ValueError("conflicting posting reference")
                return False
            state = self.state()
            if (kind == "baseline") != (state is None):
                raise ValueError("missing or duplicate allocation baseline")
            if state and posting.at < datetime.fromisoformat(state["at"]):
                raise ValueError("posting time cannot go backwards")
            wallets = {w["strategy"]: w for w in self.ledger.wallets() if w["account"] == self.account}
            if any(w["day"] != posting.day for w in wallets.values()):
                raise ValueError("align all wallet dates before posting")
            external = kind in {"manual_order", "cash_movement"}
            if not external and any(self.ledger.unresolved(self.account, s) for s in wallets):
                raise ValueError("pending orders prevent allocation")
            if state and not external and any(
                    manual_pending(r) for r in state.get("manual_orders", {}).values()):
                raise ValueError("pending manual orders prevent allocation")
            if state and wallets.keys() != state["strategies"].keys():
                raise ValueError("strategy ownership mismatch")
            if state is None:
                state = {"strategies": {}, "passive": {}}
            evidence = apply(state, wallets)
            state["at"] = request["at"]
            self._append(key, posting.day, request, evidence, state)
        return True

    def _append(self, key, day, request, evidence, state):
        detail = _encode(dict(request=request, evidence=evidence, after=state))
        self._db.execute("INSERT INTO adjustments VALUES(?,?,?,?,?)",
                         (key, self.account, _JOURNAL, day, detail))

    def baseline(self, posting: Posting, snapshot: dict, *, manual_cash=0., manual_positions=None):
        """Bind a reviewed, quiescent snapshot. Only the residual is unallocated."""
        if snapshot["account_id"] != self.account:
            raise ValueError("broker account mismatch")
        cash = _cash(snapshot["cash"])
        if _cash(snapshot["frozen_cash"]) or any(o["status"] not in TERMINAL for o in snapshot["orders"]):
            raise ValueError("open orders or frozen cash prevent baseline")
        actual = {}
        for row in snapshot["positions"]:
            symbol = _symbol(row["symbol"])
            quantity, sellable = _quantity(row["quantity"]), _quantity(row["sellable"])
            if symbol in actual or sellable > quantity:
                raise ValueError("invalid or duplicate broker position")
            actual[symbol] = dict(quantity=quantity, sellable=sellable)
        manual = {_symbol(s): _quantity(q) for s, q in (manual_positions or {}).items()}
        if 0 in manual.values():
            raise ValueError("manual holding must be positive")
        amount = _cash(manual_cash)

        def apply(state, wallets):
            residual = Counter({s: p["quantity"] for s, p in actual.items()})
            residual.subtract(manual)
            sellable = Counter({s: p["sellable"] for s, p in actual.items()})
            remaining = cash - amount
            opening = {}
            for strategy, wallet in wallets.items():
                if strategy.startswith("@") or not strategy.strip():
                    raise ValueError("reserved strategy name")
                remaining -= _cash(wallet["cash"])
                positions = self.ledger.positions(self.account, strategy)
                for symbol, p in positions.items():
                    if p["sellable"] > p["quantity"]:
                        raise ValueError("invalid wallet position")
                    residual[symbol] -= _quantity(p["quantity"])
                    sellable[symbol] -= _quantity(p["sellable"])
                units = positive(wallet["initial_cash"], "initial units")
                state["strategies"][strategy] = dict(units=units, net_flow=0.)
                opening[strategy] = dict(wallet=wallet, positions=positions)
            if remaining < -1e-7 or -residual or -sellable or any(
                    sellable[s] > residual[s] + manual.get(s, 0) for s in sellable):
                raise ValueError("broker baseline does not cover ownership or sellability")
            state["baseline_at"] = posting.at.isoformat()
            state["passive"] = {
                MANUAL: dict(cash=amount, positions=manual),
                UNALLOCATED: dict(cash=max(0., remaining), positions=dict(+residual)),
            }
            return opening

        return self._post(posting, "baseline", dict(cash=cash, positions=actual, manual_cash=amount,
                                                    manual_positions=manual), apply)

    def _move_cash(self, state, owner, delta):
        if owner in state["passive"]:
            bucket = state["passive"][owner]
            bucket["cash"] = _cash(bucket["cash"] + delta)
        else:
            cash = self.ledger.wallet(self.account, owner)["cash"]
            self._db.execute("UPDATE wallets SET cash=? WHERE account=? AND strategy=?",
                             (_cash(cash + delta), self.account, owner))

    def transfer(self, posting: Posting, source: str, target: str, amount: float, *,
                 quotes: dict[str, Quote] | None = None, open_wallet=False):
        """Subscribe or redeem cash at each affected strategy's own pre-flow NAV."""
        amount = positive(_cash(amount), "transfer")
        if (source == target or not target.strip() or target.strip() != target or type(open_wallet) is not bool
                or (target.startswith("@") and target not in (MANUAL, UNALLOCATED))):
            raise ValueError("invalid transfer endpoints")
        marks = {}
        for symbol, quote in (quotes or {}).items():
            stamp = quote.timestamp.astimezone(_SHANGHAI)
            if symbol != quote.symbol or stamp.date() != posting.at.date() or stamp > posting.at:
                raise ValueError("invalid transfer quote identity or time")
            marks[symbol] = dict(price=positive(quote.price, "mark"), at=stamp.isoformat(), source=quote.source)

        def apply(state, wallets):
            flows = {}
            if open_wallet and (source != UNALLOCATED or target.startswith("@") or target in wallets):
                raise ValueError("new wallet requires unallocated funding")
            for owner, delta in ((source, -amount), (target, amount)):
                if owner == target and open_wallet:
                    self._db.execute("INSERT INTO wallets VALUES(?,?,?,?,?)",
                                     (self.account, target, amount, amount, posting.day))
                    state["strategies"][owner] = dict(units=amount, net_flow=0.)
                    flows[owner] = dict(nav=1., unit_delta=amount)
                    continue
                if owner in wallets:
                    equity = wallets[owner]["cash"]
                    for symbol, p in self.ledger.positions(self.account, owner).items():
                        if symbol not in marks:
                            raise ValueError("missing transfer mark")
                        equity += p["quantity"] * marks[symbol]["price"]
                    capital = state["strategies"][owner]
                    nav = positive(equity / capital["units"], "pre-transfer NAV")
                    if equity + delta <= 0:
                        raise ValueError("full redemption requires closing the wallet")
                    capital["units"] = positive(capital["units"] + delta / nav, "remaining units")
                    capital["net_flow"] += delta
                    flows[owner] = dict(nav=nav, unit_delta=delta / nav)
                self._move_cash(state, owner, delta)
            return flows

        return self._post(posting, "transfer", dict(source=source, target=target, amount=amount,
                                                    marks=marks, open_wallet=open_wallet), apply)

    def adjust(self, posting: Posting, owner: str, kind: str, *, symbol="", amount=0., quantity=0):
        """Apply verified owner-specific cash or shares. New shares start unsettled."""
        amount, quantity = _cash(amount), _quantity(quantity)
        if kind not in ("fee", "dividend", "bonus", "rights"):
            raise ValueError("unsupported corporate action")
        if (kind in ("bonus", "rights")) != bool(quantity) or (kind != "bonus") != bool(amount):
            raise ValueError("invalid adjustment amount or quantity")
        if symbol or kind != "fee":
            _symbol(symbol)

        def apply(state, wallets):
            passive = state["passive"].get(owner)
            positions = passive["positions"] if passive else self.ledger.positions(self.account, owner)
            if symbol and symbol not in positions:
                raise ValueError("no verified holding for adjustment")
            previous = (positions[symbol] if passive else positions[symbol]["quantity"]) if symbol else None
            self._move_cash(state, owner, amount if kind == "dividend" else -amount)
            if quantity:
                if passive:
                    positions[symbol] += quantity
                else:
                    old = positions[symbol]
                    total = old["quantity"] + quantity
                    cost = (old["cost"] * old["quantity"] + amount) / total
                    self._db.execute("UPDATE positions SET quantity=?,cost=? WHERE account=? AND strategy=? AND symbol=?",
                                     (total, cost, self.account, owner, symbol))
            return {"previous_quantity": previous}

        return self._post(posting, kind, dict(owner=owner, symbol=symbol, amount=amount, quantity=quantity), apply)

    def protect(self, posting: Posting, symbol: str, mode: str):
        """Set an explicit per-symbol policy, even before the first holding."""
        _symbol(symbol)
        if mode not in {"full", "quantity", "ordinary"}:
            raise ValueError("invalid protection mode")

        def apply(state, wallets):
            previous = protection(state, symbol)
            state.setdefault("protection", {})[symbol] = mode
            return {"previous": previous}

        return self._post(posting, "protection", dict(symbol=symbol, mode=mode), apply)

    def cash_movement(self, posting: Posting, owner: str, delta: float):
        """Verified external deposit (+) or withdrawal (-), never a strategy flow."""
        if owner not in {MANUAL, UNALLOCATED} or type(delta) not in (int, float) or not delta:
            raise ValueError("nonzero external cash movement needs a passive owner")

        def apply(state, wallets):
            self._move_cash(state, owner, delta)
            return {"cash": state["passive"][owner]["cash"]}

        return self._post(posting, "cash_movement", dict(owner=owner, delta=delta), apply)

    def confirm_manual(self, posting: Posting, event: BrokerEvent, *, quantity: int, limit_price: float):
        """Operator evidence binds the original remark and exact counter contract."""
        key = manual_key(event)
        if (event.kind != "order" or event.account_id != self.account or not key
                or event.broker_id.strip() != event.broker_id or event.broker_id in {"0", "-1", event.client_id}
                or not key.startswith(posting.day + ":") or event.timestamp > posting.at
                or event.side not in {"buy", "sell"} or not _quantity(quantity)
                or not 0 <= _quantity(event.filled_quantity) <= quantity):
            raise ValueError("invalid manual order evidence")
        identity = dict(broker_id=event.broker_id, client_id=event.client_id, symbol=_symbol(event.symbol),
                        side=event.side, quantity=quantity, limit_price=positive(_cash(limit_price), "limit price"))

        def apply(state, wallets):
            orders = state.setdefault("manual_orders", {})
            if (key in orders or (event.client_id and self.ledger.order(event.client_id))
                    or self.ledger.contract_orders(self.account, posting.day, event.broker_id)):
                raise ValueError("contract or remark already bound")
            if any(not r["broker_id"] and r["symbol"] == event.symbol and r["side"] == event.side
                   for strategy in wallets for r in self.ledger.unresolved(self.account, strategy)):
                raise ValueError("cannot exclude a strategy order with a missing contract")
            if event.timestamp < datetime.fromisoformat(state.get("baseline_at", state["at"])):
                raise ValueError("manual order predates baseline")
            orders[key] = dict(identity, status="submitted", filled=0, reported=0, notional=0., fee=0., trades={})
            self._apply_manual(state, orders[key], event)
            return {"contract": key}

        return self._post(posting, "manual_order", dict(**identity, status=event.status,
                          reported=event.filled_quantity, order_time=event.timestamp.isoformat()), apply)

    def _observe_manual(self, state, row, event, event_id):
        """Called inside the ledger's event transaction. Multiple engines see the same poll."""
        if self._apply_manual(state, row, event):
            day = event.timestamp.astimezone(_SHANGHAI).date().isoformat()
            request = dict(kind="manual_report", contract=manual_key(event), event_id=event_id,
                           at=event.timestamp.isoformat())
            self._append(f"manual-report:{event_id}", day, request, dict(trade_id=event.trade_id), state)

    def _apply_manual(self, state, row, event):
        if event.kind == "order":
            reported = _quantity(event.filled_quantity)
            if (reported > row["quantity"] or (event.status == "filled" and reported != row["quantity"])
                    or (event.status == "rejected" and reported)):
                raise ValueError("inconsistent manual order volume")
            previous = row["status"], row["reported"]
            if event.status in TERMINAL:
                if row["status"] in TERMINAL and row["status"] != event.status:
                    raise ValueError("conflicting manual terminal reports")
                if reported < row["reported"]:
                    raise ValueError("manual terminal report missing fills")
                row["status"] = event.status
            row["reported"] = max(row["reported"], reported)
            return previous != (row["status"], row["reported"])

        qty, price = _quantity(event.quantity), positive(_cash(event.price), "trade price")
        if not event.trade_id.strip() or not qty:
            raise ValueError("manual fill requires a trade id and quantity")
        evidence = dict(quantity=qty, price=price)
        if event.trade_id in row["trades"]:
            if row["trades"][event.trade_id] != evidence:
                raise ValueError("conflicting manual trade")
            return False
        buy = row["side"] == "buy"
        ceiling = row["reported"] if row["status"] in TERMINAL else row["quantity"]
        if (row["filled"] + qty > ceiling or (buy and price > row["limit_price"])
                or (not buy and price < row["limit_price"])):
            raise ValueError("manual fill exceeds verified order")
        bucket = state["passive"][MANUAL]
        symbol = row["symbol"]
        held = bucket["positions"].get(symbol, 0)
        remaining = _quantity(held + (qty if buy else -qty))
        if remaining:
            bucket["positions"][symbol] = remaining
        else:
            bucket["positions"].pop(symbol, None)
        row["notional"] += qty * price
        fee = self.ledger.fee(row["notional"])
        bucket["cash"] = _cash(bucket["cash"] + (-qty if buy else qty) * price - (fee - row["fee"]))
        row["fee"] = fee
        row["filled"] += qty
        row["reported"] = max(row["reported"], row["filled"])
        row["trades"][event.trade_id] = evidence
        return True
