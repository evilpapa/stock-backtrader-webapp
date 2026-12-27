"""D17. Compare matched, reconciled day records without accessing either trading host."""
from __future__ import annotations

from datetime import date, timezone
from pathlib import Path
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from src.trading.comparison_metrics import execution_metrics
from src.trading.deployment import Manifest, Name

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Symbol = Annotated[str, Field(pattern=r"^[0-9]{6}\.(SH|SZ|BJ)$")]
Quantity = Annotated[int, Field(ge=0, le=10**13)]
Price = Annotated[float, Field(gt=0, le=10**9)]
NAV = Annotated[float, Field(ge=0, le=10**9)]
SHANGHAI = ZoneInfo("Asia/Shanghai")


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", allow_inf_nan=False,
                              hide_input_in_errors=True)


class Signal(_Record):
    symbol: Symbol
    rank: int | None = Field(gt=0, le=100000)
    signal: Literal["buy", "sell", "hold", "none"]
    target_weight: float = Field(ge=0, le=1)


class Plan(_Record):
    symbol: Symbol
    side: Literal["buy", "sell"]
    reference_price: Price
    desired_qty: float = Field(ge=0, le=10**13)
    rounded_qty: Quantity
    protected_qty: Quantity
    latency_ms: float | None = Field(ge=0, le=86400000)

    @property
    def key(self):
        return self.symbol, self.side

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        if self.protected_qty > self.rounded_qty:
            raise ValueError("protected quantity exceeds rounded quantity")
        return self


class Execution(Plan):
    ordered_qty: Quantity
    filled_qty: Quantity
    avg_price: Price | None
    fees: float | None = Field(ge=0, le=10**13)

    @model_validator(mode="after")
    def validate_fill(self) -> Self:
        if self.filled_qty > self.ordered_qty or bool(self.filled_qty) != (self.avg_price is not None):
            raise ValueError("inconsistent fill quantity or average price")
        if not self.ordered_qty and (self.fees or self.latency_ms is not None):
            raise ValueError("unexpected cost or latency without an order")
        return self


class Decision(_Record):
    schema_version: Literal[1]
    instance_id: Name
    role: Literal["stable", "production", "candidate"]
    source: Literal["simulation", "shadow", "paper", "shared"]
    strategy_id: Name
    release: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
    model_sha256: Digest
    parameters_sha256: Digest
    data_sha256: Digest
    data_cutoff: AwareDatetime
    trade_date: date
    previous_trade_date: date | None
    budget: float = Field(ge=0.01, le=10**15)
    signals: list[Signal] = Field(max_length=10000)
    orders: list[Plan] = Field(max_length=20000)

    @model_validator(mode="after")
    def validate_day(self) -> Self:
        if self.source not in {"stable": {"simulation"}, "production": {"shadow"},
                               "candidate": {"shadow", "paper", "shared"}}[self.role]:
            raise ValueError("source does not match role")
        if self.data_cutoff.astimezone(SHANGHAI).date() > self.trade_date:
            raise ValueError("data cutoff after trading day")
        if self.previous_trade_date is not None and self.previous_trade_date >= self.trade_date:
            raise ValueError("invalid previous trading date")
        symbols = {s.symbol for s in self.signals}
        ranks = [s.rank for s in self.signals if s.rank is not None]
        if len(symbols) != len(self.signals) or len(ranks) != len(set(ranks)):
            raise ValueError("duplicate signal or rank")
        if sum(s.target_weight for s in self.signals) > 1.000001:
            raise ValueError("overallocated targets")
        if len({row.key for row in self.orders}) != len(self.orders):
            raise ValueError("duplicate symbol and side")
        if any(row.symbol not in symbols for row in self.orders):
            raise ValueError("missing signal for plan")
        return self

    def check_binding(self, manifest: Manifest, role: str) -> None:
        item = manifest.instance(self.instance_id)
        if (self.role != role or item.role != role or item.strategy_id != self.strategy_id
                or item.release != self.release):
            raise ValueError("instance, role, strategy or release mismatch")


class Day(Decision):
    orders: list[Execution] = Field(max_length=20000)
    nav: NAV | None
    previous_nav: Price | None

    @model_validator(mode="after")
    def check_nav(self) -> Self:
        if self.previous_nav is not None and (self.previous_trade_date is None or self.previous_nav < 1e-12):
            raise ValueError("invalid NAV baseline")
        return self

    def side(self) -> dict:
        rows = [r.model_dump() for r in sorted(self.orders, key=lambda row: row.key)]
        metrics = execution_metrics(rows, self.budget)
        change = None
        if self.nav is not None and self.previous_nav is not None:
            change = (self.nav / self.previous_nav - 1) * 10000
        metrics.update(nav=self.nav, return_bps=change)
        info = self.model_dump(mode="json", exclude={"signals", "orders", "nav", "previous_nav"})
        info["data_cutoff"] = self.data_cutoff.astimezone(SHANGHAI).isoformat()
        return dict(**info, metrics=metrics, orders=rows, previous_nav=self.previous_nav)


def from_ledger(manifest: Manifest, root: Path, decision: Decision) -> Day:
    """Merge local strategy intent with reconciled totals. Never drop an unplanned execution."""
    from src.trading.comparison_ledger import ledger_results

    decision.check_binding(manifest, "stable")
    previous = decision.previous_trade_date
    evidence = ledger_results(manifest, root, decision.instance_id, decision.trade_date.isoformat(),
                              previous.isoformat() if previous else None)
    trades = {(row["symbol"], row["side"]): row for row in evidence["executions"]}
    orders = []
    for plan in decision.orders:
        actual = trades.pop(plan.key, dict(ordered_qty=0, filled_qty=0, avg_price=None, fees=0.0))
        orders.append({**plan.model_dump(), **actual})
    if trades:
        raise ValueError("ledger execution missing from decision record")
    return Day(**decision.model_dump(exclude={"orders"}), orders=orders,
               nav=evidence["nav"], previous_nav=evidence["previous_nav"])


def _delta(left, right):
    return right - left if left is not None and right is not None else None


def _signals(days):
    observations = [{s.symbol: s.model_dump(exclude={"symbol"}) for s in day.signals} for day in days]
    result = []
    for symbol in sorted(set().union(*observations)):
        values = [obs.get(symbol) for obs in observations]
        row = dict(symbol=symbol, observations=values)
        if len(values) == 2:
            a, b = values
            row["changes"] = (["membership"] if a is None or b is None else
                              [key for key in a if a[key] != b[key]])
            row["weight_delta"] = _delta(a["target_weight"], b["target_weight"]) if a and b else None
        result.append(row)
    return result


def _attribution(sides: list[dict], differences: dict) -> dict:
    """Additive bridge in budget bps, independent of execution-price slippage and NAV."""
    def planned(side):
        return sum(r["reference_price"] * r["desired_qty"] for r in side["orders"]) / side["budget"] * 10000

    impacts = {"planned_bps": planned(sides[1]) - planned(sides[0])}
    for key in ("rounding_bps", "protected_bps", "other_gap_bps", "unfilled_bps"):
        impacts[key] = -differences[key]
    return impacts


def _order_changes(days):
    """Preserve one-sided plans, including opposite directions for the same symbol."""
    indexed = [{r.key: r for r in side.orders} for side in days]
    results = []
    for key in sorted(set(indexed[0]) | set(indexed[1])):
        row = dict(symbol=key[0], side=key[1])
        for name in ("ordered", "filled"):
            values = []
            for day, orders in zip(days, indexed, strict=True):
                order = orders.get(key)
                amount = getattr(order, name + "_qty") * order.reference_price if order else None
                values.append(None if amount is None else amount / day.budget * 10000)
            row[name + "_bps"] = values
            row[name + "_delta_bps"] = _delta(*values)
        results.append(row)
    return results


def _report(*days: Day) -> dict:
    first = days[0]
    comparison = len(days) == 2
    sides = [day.side() for day in days]
    differences = None
    if comparison:
        left, right = (side["metrics"] for side in sides)
        differences = {k: _delta(left[k], right[k]) for k in left}
    result = dict(schema_version=1, kind="comparison" if comparison else "candidate",
                  strategy_id=first.strategy_id, trade_date=first.trade_date.isoformat(),
                  sides=sides, signals=_signals(days), differences=differences,
                  shared_account=first.source == "shared")
    if comparison:
        result["budget_delta"] = days[1].budget - first.budget
        result["filled_attribution"] = _attribution(sides, differences)
        result["order_changes"] = _order_changes(days)
    return result


def compare(manifest: Manifest, stable: Day, production: Day) -> dict:
    stable.check_binding(manifest, "stable")
    production.check_binding(manifest, "production")
    keys = ("strategy_id", "release", "trade_date", "previous_trade_date",
            "model_sha256", "parameters_sha256", "data_sha256")
    mismatches = [key for key in keys if getattr(stable, key) != getattr(production, key)]
    if stable.data_cutoff.astimezone(timezone.utc) != production.data_cutoff.astimezone(timezone.utc):
        mismatches.append("data_cutoff")
    if mismatches:
        raise ValueError("incomparable inputs: " + ", ".join(mismatches))
    return _report(stable, production)


def candidate_report(manifest: Manifest, candidate: Day) -> dict:
    candidate.check_binding(manifest, "candidate")
    return _report(candidate)
