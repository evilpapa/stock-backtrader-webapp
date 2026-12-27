"""Budget-normalized execution metrics for one validated side/day.

Standard-library only. All reference values are computed from the row's
reference price; ratios without a denominator are reported as ``None`` so
missing information is never shown as zero.
"""
from __future__ import annotations

import math

_KEYS = frozenset({
    "symbol", "side", "reference_price", "desired_qty", "rounded_qty",
    "protected_qty", "ordered_qty", "filled_qty", "avg_price", "fees",
    "latency_ms",
})
_OUTPUT_KEYS = (
    "ordered_bps", "filled_bps", "rounding_bps", "protected_bps",
    "other_gap_bps", "unfilled_bps", "fill_rate", "slippage_bps",
    "fees_bps", "latency_ms",
)


def _finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def _positive(value: object, name: str) -> float:
    number = _finite_number(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be positive")
    return number


def _non_negative(value: object, name: str) -> float:
    number = _finite_number(value, name)
    if number < 0:
        raise ValueError(f"{name} must be non-negative")
    return number


def _non_negative_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _optional_non_negative(value: object, name: str) -> float | None:
    if value is None:
        return None
    return _non_negative(value, name)


def _validate_row(row: object) -> dict:
    if not isinstance(row, dict):
        raise ValueError("each row must be a dict")
    if set(row) != _KEYS:
        raise ValueError("row keys do not match the fixed schema")
    symbol = row["symbol"]
    if not isinstance(symbol, str) or not symbol:
        raise ValueError("symbol must be a non-empty string")
    side = row["side"]
    if side not in ("buy", "sell"):
        raise ValueError("side must be 'buy' or 'sell'")
    reference_price = _positive(row["reference_price"], "reference_price")
    desired_qty = _non_negative(row["desired_qty"], "desired_qty")
    rounded_qty = _non_negative_int(row["rounded_qty"], "rounded_qty")
    protected_qty = _non_negative_int(row["protected_qty"], "protected_qty")
    ordered_qty = _non_negative_int(row["ordered_qty"], "ordered_qty")
    filled_qty = _non_negative_int(row["filled_qty"], "filled_qty")
    avg_price = row["avg_price"]
    if avg_price is not None:
        avg_price = _positive(avg_price, "avg_price")
    elif filled_qty > 0:
        raise ValueError("avg_price is required when filled_qty is positive")
    fees = _optional_non_negative(row["fees"], "fees")
    latency_ms = _optional_non_negative(row["latency_ms"], "latency_ms")
    return {
        "symbol": symbol,
        "side": side,
        "reference_price": reference_price,
        "desired_qty": desired_qty,
        "rounded_qty": rounded_qty,
        "protected_qty": protected_qty,
        "ordered_qty": ordered_qty,
        "filled_qty": filled_qty,
        "avg_price": avg_price,
        "fees": fees,
        "latency_ms": latency_ms,
    }


def execution_metrics(rows: list[dict], budget: float) -> dict:
    """Summarize one validated side/day of execution rows against ``budget``.

    The first six metrics are reference values divided by ``budget`` and
    multiplied by 10000. ``rounding_bps`` may be negative when rounding up.
    Rows without orders do not require fees or latency; when no row has an
    order, missing fees sum to zero and latency has no denominator.
    """
    budget_value = _positive(budget, "budget")
    if not isinstance(rows, (list, tuple)):
        raise ValueError("rows must be a list of dicts")
    checked = [_validate_row(row) for row in rows]

    ref_desired = 0.0
    ref_rounded = 0.0
    ref_protected = 0.0
    ref_ordered = 0.0
    ref_filled = 0.0
    execution_loss = 0.0
    weighted_latency = 0.0
    total_fees = 0.0
    has_orders = False
    missing_fees = False
    missing_latency = False

    for row in checked:
        price = row["reference_price"]
        ordered_qty = row["ordered_qty"]
        filled_qty = row["filled_qty"]
        ref_desired += price * row["desired_qty"]
        ref_rounded += price * row["rounded_qty"]
        ref_protected += price * row["protected_qty"]
        ordered_notional = price * ordered_qty
        ref_ordered += ordered_notional
        ref_filled += price * filled_qty
        if filled_qty > 0:
            avg_price = row["avg_price"]
            if row["side"] == "buy":
                execution_loss += (avg_price - price) * filled_qty
            else:
                execution_loss += (price - avg_price) * filled_qty
        if row["fees"] is not None:
            total_fees += row["fees"]
        if ordered_qty > 0:
            has_orders = True
            if row["fees"] is None:
                missing_fees = True
            if row["latency_ms"] is None:
                missing_latency = True
            else:
                weighted_latency += row["latency_ms"] * ordered_notional

    def bps(amount: float) -> float:
        return amount / budget_value * 10000.0

    fill_rate = ref_filled / ref_ordered if ref_ordered > 0 else None
    slippage_bps = execution_loss / ref_filled * 10000.0 if ref_filled > 0 else None
    if has_orders and missing_fees:
        fees_bps = None
    else:
        fees_bps = bps(total_fees)
    if has_orders and missing_latency:
        latency_ms = None
    elif ref_ordered > 0:
        latency_ms = weighted_latency / ref_ordered
    else:
        latency_ms = None

    result = {
        "ordered_bps": bps(ref_ordered),
        "filled_bps": bps(ref_filled),
        "rounding_bps": bps(ref_desired - ref_rounded),
        "protected_bps": bps(ref_protected),
        "other_gap_bps": bps(ref_rounded - ref_protected - ref_ordered),
        "unfilled_bps": bps(ref_ordered - ref_filled),
        "fill_rate": fill_rate,
        "slippage_bps": slippage_bps,
        "fees_bps": fees_bps,
        "latency_ms": latency_ms,
    }
    assert tuple(result) == _OUTPUT_KEYS
    return result
