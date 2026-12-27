"""Simulation permissions, persistent operator controls and transactional dispatch limits."""
from __future__ import annotations

import json
import math
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from typing import Literal, Self
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .allocation import manual_pending
from .deployment import Instance, Name, ORDER_STAGES
from .ownership import account_buying_power

SHANGHAI = ZoneInfo("Asia/Shanghai")
MODES = ("normal", "sell_only", "paused", "emergency_stop")


def _now():
    return datetime.now(SHANGHAI)


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False, hide_input_in_errors=True)


class Limits(_Record):
    buy: bool = False
    sell: bool = False
    cancel: bool = False
    cancel_when_stopped: bool = False
    max_order_yuan: float = Field(gt=0)
    max_daily_yuan: float = Field(gt=0)
    orders_per_minute: int = Field(gt=0)
    cancels_per_minute: int = Field(gt=0)
    min_cash_yuan: float = Field(ge=0)
    max_symbol_yuan: float = Field(gt=0)
    max_exposure_yuan: float = Field(gt=0)
    reference_equity_yuan: float = Field(gt=0)
    peak_equity_yuan: float = Field(gt=0)
    max_loss_yuan: float = Field(gt=0)
    max_drawdown: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        if self.cancel_when_stopped and not self.cancel:
            raise ValueError("stopped cancellation requires cancel permission")
        if self.peak_equity_yuan < self.reference_equity_yuan:
            raise ValueError("peak below reference equity")
        return self


class Grant(Limits):
    strategy_id: Name
    release: str = Field(min_length=1)
    capital_yuan: int = Field(gt=0)


class Policy(_Record):
    environment: Literal["sim"]
    account_alias: Name
    version: int = Field(gt=0)
    valid_from: AwareDatetime
    valid_until: AwareDatetime
    account: Limits
    instances: dict[Name, Grant] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_policy(self) -> Self:
        if self.valid_until <= self.valid_from:
            raise ValueError("empty risk authorization window")
        return self


def bindings(path):
    registry = path.with_name("bindings.json")
    if registry.is_symlink() or not registry.is_file():
        raise ValueError("missing risk bindings")
    data = json.loads(registry.read_text())
    profile = data["profile"]
    if (path.parent.parent.name != "sim" or profile["environment"] != "sim"
            or profile["qmt_host"] != "192.168.0.100" or profile["account_alias"] != path.parent.name
            or path.name != "portfolios.sqlite" or not profile["account_id"]):
        raise ValueError("invalid simulation account binding")
    instances = {}
    for key, raw in data["instances"].items():
        item = Instance.model_validate(raw)
        if (item.instance_id != key or item.role != "stable" or item.mode != "auto"
                or item.strategy_id not in ORDER_STAGES or item.strategy_id in instances):
            raise ValueError("invalid risk instance binding")
        instances[item.strategy_id] = item
    return profile, instances


def _matches(grant, item):
    return grant and (grant.strategy_id, grant.release, grant.capital_yuan) == (
        item.strategy_id, item.release, item.capital_yuan)


class RiskDenied(RuntimeError):
    def __init__(self, detail):
        self.detail = detail
        super().__init__(f"risk denied {detail['layer']}/{detail['rule']} for {detail['instance']}")


class RiskBook:
    """Use the same SQLite transaction as the order or cancellation reservation."""

    def __init__(self, ledger, account):
        self.ledger, self.account = ledger, account
        self.db = ledger._db
        self.path = ledger._path

    def exists(self):
        return bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_events'").fetchone())

    def _append(self, kind, detail, now, strategy=""):
        if not self.exists():
            self.db.execute("""CREATE TABLE risk_events(
                id INTEGER PRIMARY KEY, account TEXT NOT NULL, strategy TEXT NOT NULL,
                at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL)""")
            self.db.execute("CREATE INDEX risk_history ON risk_events(account,kind,at)")
        return self.db.execute("INSERT INTO risk_events(account,strategy,at,kind,detail) VALUES(?,?,?,?,?)",
                               (self.account, strategy, now.timestamp(), kind,
                                json.dumps(detail, allow_nan=False))).lastrowid

    def state(self):
        if self.exists():
            row = self.db.execute("SELECT id,detail FROM risk_events WHERE account=? AND kind='control' "
                                  "ORDER BY id DESC LIMIT 1", (self.account,)).fetchone()
            if row:
                return dict(json.loads(row["detail"]), revision=row["id"])
        return dict(revision=0, policy=None, mode="normal", overrides={})

    def status(self):
        state = self.state()
        state["pending_buys"] = [r["client_id"] for r in self.ledger.account_unresolved(self.account)
                                 if r["side"] == "buy"]
        allocation = self.ledger.allocations(self.account).state() or {}
        state["manual_buys"] = sum(r["side"] == "buy" and manual_pending(r)
                                   for r in allocation.get("manual_orders", {}).values())
        state["authorization_window"] = "missing"
        if state["policy"]:
            policy = Policy.model_validate_json(json.dumps(state["policy"]))
            now = _now()
            state["authorization_window"] = ("future" if now < policy.valid_from else
                                             "expired" if now >= policy.valid_until else "current")
        state["recent"] = []
        if self.exists():
            rows = self.db.execute("SELECT * FROM risk_events WHERE account=? ORDER BY id DESC LIMIT 20",
                                   (self.account,))
            for row in rows:
                detail = json.loads(row["detail"])
                if row["kind"] == "control":
                    detail["version"] = (detail.pop("policy") or {}).get("version")
                state["recent"].append(dict(id=row["id"], at=datetime.fromtimestamp(row["at"], SHANGHAI).isoformat(),
                                            kind=row["kind"], detail=detail))
        return state

    def change(self, *, operator, reason, revision=None, mode=None, instance=None, policy: Policy | None = None):
        """Stop can interrupt an active batch. All other edits require the current control revision."""
        if not operator.strip() or not reason.strip():
            raise ValueError("operator and reason required")
        if (policy is None and mode not in MODES) or (policy is not None and (mode or instance is not None)):
            raise ValueError("choose one risk control action")
        with self.ledger.transaction():
            profile, items = bindings(self.path)
            if profile["account_id"] != self.account:
                raise ValueError("account mismatch")
            state = self.state()
            if mode != "emergency_stop" and revision != state["revision"]:
                raise ValueError("missing or stale risk revision")
            known = {item.instance_id: item for item in items.values()}
            if policy is not None:
                if (policy.account_alias != profile["account_alias"]
                        or policy.version <= (state["policy"] or {}).get("version", 0)):
                    raise ValueError("wrong account or non-increasing policy version")
                for key, grant in policy.instances.items():
                    if key not in known or not _matches(grant, known[key]):
                        raise ValueError("risk grant differs from wallet binding")
                    wallet = self.ledger.wallet(self.account, grant.strategy_id)
                    if wallet["initial_cash"] != grant.capital_yuan:
                        raise ValueError("wallet budget changed")
                state["policy"] = policy.model_dump(mode="json")
            elif instance is None:
                state["mode"] = mode
            elif instance in known:
                state["overrides"][instance] = mode
            else:
                raise ValueError("unknown risk instance")
            return self.record_control(state, _now(), operator=operator, reason=reason,
                                       target=instance, action=mode or "install")

    def record_control(self, state, now, **audit):
        """Persist the new state and only this request's audit fields in the caller's transaction."""
        current = {key: state[key] for key in ("policy", "mode", "overrides")}
        return self._append("control", {**audit, **current}, now)

    def check(self, orders, snapshot, *, cancel=False, preflight=False):
        if not orders:
            return
        first = orders[0]
        strategy = first.strategy_id
        state = self.state()
        now = _now()
        action = "cancel" if cancel else "order"
        detail = dict(strategy=strategy, action=action, instance=None, revision=state["revision"],
                      version=(state["policy"] or {}).get("version"), preflight=preflight,
                      intents=[dict(client_id=o.client_id, symbol=o.symbol, side=o.side, quantity=o.quantity,
                                    limit_price=o.limit_price, trade_date=o.trade_date) for o in orders])

        def deny(layer, rule):
            raise RiskDenied(dict(detail, layer=layer, rule=rule, result="denied"))

        try:
            profile, items = bindings(self.path)
            item = items[strategy]
        except (OSError, KeyError, TypeError, ValueError):
            deny("account", "invalid_binding")
        detail["instance"] = item.instance_id
        if self.account != profile["account_id"]:
            deny("account", "account_mismatch")
        if not state["policy"]:
            deny("account", "missing_policy")
        policy = Policy.model_validate_json(json.dumps(state["policy"]))
        if policy.account_alias != profile["account_alias"]:
            deny("account", "account_mismatch")
        grant = policy.instances.get(item.instance_id)
        if not _matches(grant, item) or self.ledger.wallet(self.account, strategy)["initial_cash"] != item.capital_yuan:
            deny("instance", "missing_or_changed_grant")
        if not policy.valid_from <= now < policy.valid_until:
            deny("account", "authorization_window")
        if any(o.trade_date != now.date().isoformat() for o in orders):
            deny("account", "trade_date")
        modes = {"account": state["mode"], "instance": state["overrides"].get(item.instance_id, "normal")}
        self._check_limits(orders, policy, grant, modes, action, now, deny)
        if not isinstance(snapshot, dict) or snapshot.get("account_id") != self.account:
            deny("account", "missing_snapshot")
        buys = [o for o in orders if o.side == "buy" and not cancel]
        if buys:
            self._check_buys(buys, snapshot, policy.account, grant, deny)
        if not preflight:
            self._append(action, dict(detail, result="reserved"), now, strategy)

    def _check_limits(self, orders, policy, grant, modes, action, now, deny):
        cancel = action == "cancel"
        stopped = any(m in ("paused", "emergency_stop") for m in modes.values())
        for layer, limits in (("account", policy.account), ("instance", grant)):
            mode = modes[layer]
            if mode not in MODES:
                deny(layer, "invalid_mode")
            if cancel:
                if not limits.cancel or (stopped and not limits.cancel_when_stopped):
                    deny(layer, "cancel_when_stopped" if stopped else "cancel")
            else:
                if mode in ("paused", "emergency_stop"):
                    deny(layer, mode)
                for order in orders:
                    if order.side == "buy" and mode == "sell_only":
                        deny(layer, mode)
                    if not getattr(limits, order.side):
                        deny(layer, order.side)
                    if order.quantity * order.limit_price > limits.max_order_yuan:
                        deny(layer, "max_order_yuan")
            scope = "" if layer == "account" else grant.strategy_id
            count = self.db.execute("SELECT count(*) FROM risk_events WHERE account=? AND kind=? AND at>? "
                                    "AND (?='' OR strategy=?)",
                                    (self.account, action, now.timestamp() - 60, scope, scope)).fetchone()[0]
            rate = "cancels_per_minute" if cancel else "orders_per_minute"
            if count + len(orders) > getattr(limits, rate):
                deny(layer, rate)
            if not cancel:
                used = self.db.execute("SELECT coalesce(sum(quantity*limit_price),0) FROM orders "
                                       "WHERE account=? AND trade_date=? AND (?='' OR strategy=?)",
                                       (self.account, orders[0].trade_date, scope, scope)).fetchone()[0]
                if used + sum(o.quantity * o.limit_price for o in orders) > limits.max_daily_yuan:
                    deny(layer, "max_daily_yuan")

    def _check_buys(self, orders, snapshot, account_limits, grant, deny):
        book = self.ledger
        account, strategy = self.account, grant.strategy_id
        pending = book.account_unresolved(account)
        allocation = book.allocations(account).state()
        manual = (allocation or {}).get("manual_orders", {}).values()
        prices = {}
        physical = {}
        for p in snapshot["positions"]:
            qty = p["quantity"]
            if not qty:
                continue
            symbol = p["symbol"]
            value = p.get("market_value")
            price = value / qty if value is not None and value > 0 else p.get("price")
            if not price or not math.isfinite(price) or price <= 0 or symbol in prices:
                deny("account", "missing_valuation")
            prices[symbol] = price
            physical[symbol] = qty
        amounts = [o.quantity * o.limit_price for o in orders]
        fees = sum(book.fee(x) for x in amounts)
        for layer, limits in (("account", account_limits), ("instance", grant)):
            if layer == "account":
                free = account_buying_power(book, allocation, snapshot, pending)
                cash = snapshot["cash"] + snapshot.get("frozen_cash", 0.)
                positions = physical
                outstanding = pending + [r for r in manual if manual_pending(r)]
            else:
                free = book.available_cash(account, strategy)
                cash = book.wallet(account, strategy)["cash"]
                positions = {s: p["quantity"] for s, p in book.positions(account, strategy).items() if p["quantity"]}
                outstanding = [r for r in pending if r["strategy"] == strategy]
            if not math.isfinite(free) or free - sum(amounts) - fees < limits.min_cash_yuan - 1e-7:
                deny(layer, "min_cash_yuan")
            if positions.keys() - prices.keys():
                deny(layer, "missing_valuation")
            exposure = Counter({s: q * prices[s] for s, q in positions.items()})
            equity = cash + sum(exposure.values()) - fees
            if not math.isfinite(equity) or limits.reference_equity_yuan - equity >= limits.max_loss_yuan:
                deny(layer, "max_loss_yuan")
            if equity <= limits.peak_equity_yuan * (1 - limits.max_drawdown):
                deny(layer, "max_drawdown")
            for r in outstanding:
                if r["side"] == "buy":
                    exposure[r["symbol"]] += book.pending(r) * r["limit_price"]
            for order, amount in zip(orders, amounts):
                exposure[order.symbol] += amount
            if any(exposure[o.symbol] > limits.max_symbol_yuan for o in orders):
                deny(layer, "max_symbol_yuan")
            if sum(exposure.values()) > limits.max_exposure_yuan:
                deny(layer, "max_exposure_yuan")


@contextmanager
def risk_transaction(ledger, account, *, write=True):
    """Roll back a refused reservation, then durably journal the refusal separately."""
    risk = RiskBook(ledger, account)
    try:
        with ledger.transaction(write=write):
            yield risk if ledger.risk_required or risk.exists() else None
    except RiskDenied as exc:
        with ledger.transaction():
            risk._append("denied", exc.detail, _now(), exc.detail["strategy"])
        raise
