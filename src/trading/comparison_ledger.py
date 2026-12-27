"""Read-only single-day execution and NAV adapter for a stable auto simulation.

The adapter reads one bound simulation instance through a read-only SQLite
snapshot and its archived daily NAV CSV. It never constructs a broker, writes
files, touches a real account, or exposes account identifiers in its result.
"""
from __future__ import annotations

import csv
import json
import math
import re
from collections import defaultdict
from pathlib import Path

from src.execution_targets import iso_day
from src.trading.allocation import manual_pending
from src.trading.deployment import Manifest
from src.trading.portfolio import PortfolioLedger

_NAV_COLUMNS = frozenset({
    "trade_date", "account_id", "strategy_id", "equity", "units", "nav",
    "reconciliation_ok", "unresolved_count",
})
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NAV_TOLERANCE = 1e-6


def _iso_date(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be ISO date text")
    return iso_day(value)


def _load_binding(manifest: Manifest, root: Path, instance_id: str):
    try:
        item = manifest.instance(instance_id)
    except ValueError:
        raise ValueError("unknown or invalid instance") from None
    if item.role != "stable" or item.mode != "auto" or item.environment != "sim":
        raise ValueError("instance must be a stable automatic simulation")
    layout = manifest.layout(root, instance_id)
    if layout.ledger is None:
        raise ValueError("instance has no ledger")
    ledger_path = layout.ledger
    registry = ledger_path.with_name("bindings.json")
    if registry.is_symlink() or not registry.is_file():
        raise ValueError("missing or invalid account bindings")
    try:
        data = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("invalid account bindings") from None
    if not isinstance(data, dict):
        raise ValueError("invalid account bindings")
    profile = data.get("profile")
    instances = data.get("instances")
    if not isinstance(profile, dict) or not isinstance(instances, dict):
        raise ValueError("invalid account bindings")
    expected_profile = {"environment": "sim", **manifest.sim.model_dump()}
    if set(profile) != set(expected_profile) | {"account_id"}:
        raise ValueError("account binding profile mismatch")
    account_id = profile["account_id"]
    if not isinstance(account_id, str) or not _ACCOUNT_RE.fullmatch(account_id):
        raise ValueError("invalid account binding profile")
    for key, expected in expected_profile.items():
        actual = profile[key]
        if type(actual) is not type(expected) or actual != expected:
            raise ValueError("account binding profile mismatch")
    if instance_id not in instances:
        raise ValueError("instance is not bound to this account")
    if instances[instance_id] != item.model_dump():
        raise ValueError("instance binding differs from manifest")
    if ledger_path.is_symlink() or not ledger_path.is_file():
        raise ValueError("missing instance ledger")
    return item, layout, account_id


def _nav_value(row: dict[str, str]) -> float:
    ok = (row.get("reconciliation_ok") or "").strip().lower()
    if ok not in {"true", "1"}:
        raise ValueError("archived reconciliation did not succeed")

    def number(field: str) -> float:
        text = row.get(field)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("invalid archived NAV field")
        try:
            value = float(text.strip())
        except ValueError:
            raise ValueError("invalid archived NAV field") from None
        if not math.isfinite(value):
            raise ValueError("invalid archived NAV field")
        return value

    if number("unresolved_count") != 0:
        raise ValueError("archived day has unresolved items")
    equity = number("equity")
    units = number("units")
    archived_nav = number("nav")
    if equity <= 0 or units <= 0 or archived_nav <= 0:
        raise ValueError("invalid archived equity, units or NAV")
    nav = equity / units
    if abs(nav - archived_nav) > _NAV_TOLERANCE:
        raise ValueError("archived NAV differs from equity per unit")
    return nav


def _read_nav_archive(path: Path, account_id: str, strategy_id: str,
                      trade_date: str, previous_trade_date: str | None) -> tuple[float, float | None]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing daily NAV archive")
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            fields = reader.fieldnames
            if (not fields or len(fields) != len(set(fields))
                    or not _NAV_COLUMNS <= set(fields)):
                raise ValueError("invalid daily NAV archive header")
            current: list[dict[str, str]] = []
            previous: list[dict[str, str]] = []
            for row in reader:
                if (row.get("account_id") or "").strip() != account_id:
                    continue
                if (row.get("strategy_id") or "").strip() != strategy_id:
                    continue
                day = (row.get("trade_date") or "").strip()
                if day == trade_date:
                    current.append(row)
                elif previous_trade_date is not None and day == previous_trade_date:
                    previous.append(row)
    except OSError:
        raise ValueError("unreadable daily NAV archive") from None
    if not current:
        raise ValueError("missing current daily NAV record")
    if len(current) > 1:
        raise ValueError("duplicate current daily NAV record")
    nav = _nav_value(current[0])
    previous_nav = None
    if previous_trade_date is not None and previous:
        if len(previous) > 1:
            raise ValueError("duplicate previous daily NAV record")
        previous_nav = _nav_value(previous[0])
    return nav, previous_nav


def _executions(ledger: PortfolioLedger, account_id: str, strategy_id: str, trade_date: str) -> list[dict]:
    groups: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"ordered_qty": 0, "filled_qty": 0, "notional": 0.0, "fees": 0.0})
    for order in ledger.orders(account_id, strategy_id):
        if order["trade_date"] != trade_date:
            continue
        if ledger.has_verified_non_dispatch(order):
            continue
        symbol, side = order["symbol"], order["side"]
        if not isinstance(symbol, str) or not symbol or side not in {"buy", "sell"}:
            raise ValueError("invalid order identity in ledger")
        quantity, filled = order["quantity"], order["filled"]
        if type(quantity) is not int or type(filled) is not int or quantity < 0 or filled < 0 or filled > quantity:
            raise ValueError("invalid order quantities in ledger")
        try:
            notional = float(order["notional"])
            fees = float(order["fee"])
        except (TypeError, ValueError):
            raise ValueError("invalid order amounts in ledger") from None
        if (not math.isfinite(notional) or notional < 0 or not math.isfinite(fees) or fees < 0
                or (filled > 0 and notional <= 0)):
            raise ValueError("invalid order amounts in ledger")
        group = groups[(symbol, side)]
        group["ordered_qty"] += quantity
        group["filled_qty"] += filled
        group["notional"] += notional
        group["fees"] += fees
    executions = []
    for symbol, side in sorted(groups):
        group = groups[(symbol, side)]
        avg_price = group["notional"] / group["filled_qty"] if group["filled_qty"] > 0 else None
        if avg_price is not None and (not math.isfinite(avg_price) or avg_price <= 0):
            raise ValueError("invalid execution price in ledger")
        executions.append({
            "symbol": symbol,
            "side": side,
            "ordered_qty": group["ordered_qty"],
            "filled_qty": group["filled_qty"],
            "avg_price": avg_price,
            "fees": group["fees"],
        })
    return executions


def ledger_results(manifest: Manifest, root: Path, instance_id: str, trade_date: str,
                   previous_trade_date: str | None) -> dict:
    """Return executions, nav and previous_nav for one bound stable auto day.

    Only a read-only ledger snapshot and the instance NAV archive are opened.
    Pending orders, unknown ownership, unresolved cancellations and failed or
    inconsistent NAV archives are rejected. No account identifiers are returned.
    """
    day = _iso_date(trade_date, "trade_date")
    previous_day = None if previous_trade_date is None else _iso_date(
        previous_trade_date, "previous_trade_date")
    if previous_day is not None and previous_day >= day:
        raise ValueError("previous_trade_date must precede trade_date")
    item, layout, account_id = _load_binding(manifest, Path(root), instance_id)
    if layout.ledger.is_symlink() or not layout.ledger.is_file():
        raise ValueError("missing instance ledger")
    with PortfolioLedger.query_snapshot(layout.ledger) as ledger:
        try:
            wallet = ledger.wallet(account_id, item.strategy_id)
        except ValueError:
            raise ValueError("missing bound wallet") from None
        if wallet["day"] != day:
            raise ValueError("wallet trade date differs from requested day")
        if wallet["initial_cash"] != item.capital_yuan:
            raise ValueError("wallet capital differs from manifest")
        if ledger.account_unresolved(account_id):
            raise ValueError("unresolved orders remain in account")
        if any(True for _ in ledger.unattributed_events(account_id)):
            raise ValueError("unattributed account reports remain")
        state = ledger.allocations(account_id).state()
        if state is not None:
            if item.strategy_id not in state.get("strategies", {}):
                raise ValueError("strategy ownership is not established")
            if any(manual_pending(row) for row in state.get("manual_orders", {}).values()):
                raise ValueError("unresolved manual orders remain")
        if ledger.has_unresolved_cancellation(account_id):
            raise ValueError("unresolved cancellation state remains")
        executions = _executions(ledger, account_id, item.strategy_id, day)
    nav, previous_nav = _read_nav_archive(
        layout.state / "daily_nav_log.csv", account_id, item.strategy_id, day, previous_day)
    return {"executions": executions, "nav": nav, "previous_nav": previous_nav}
