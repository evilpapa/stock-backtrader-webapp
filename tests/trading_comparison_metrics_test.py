"""Synthetic-only checks for budget-normalized execution comparison metrics."""
from __future__ import annotations

import copy
import json
import math

import pytest

from src.trading.comparison_metrics import execution_metrics

OUTPUT_KEYS = {
    "ordered_bps", "filled_bps", "rounding_bps", "protected_bps",
    "other_gap_bps", "unfilled_bps", "fill_rate", "slippage_bps",
    "fees_bps", "latency_ms",
}


def row(**overrides):
    base = {
        "symbol": "AAA",
        "side": "buy",
        "reference_price": 10.0,
        "desired_qty": 1000.0,
        "rounded_qty": 1000,
        "protected_qty": 0,
        "ordered_qty": 1000,
        "filled_qty": 1000,
        "avg_price": 10.0,
        "fees": 0.0,
        "latency_ms": 0.0,
    }
    base.update(overrides)
    return base


def test_mixed_sides_and_full_budget_decomposition():
    rows = [
        row(
            symbol="AAA", side="buy", reference_price=10.0,
            desired_qty=1500.5, rounded_qty=1500, protected_qty=200,
            ordered_qty=1300, filled_qty=1000, avg_price=10.1,
            fees=5.0, latency_ms=100.0,
        ),
        row(
            symbol="BBB", side="sell", reference_price=20.0,
            desired_qty=300.0, rounded_qty=300, protected_qty=0,
            ordered_qty=300, filled_qty=300, avg_price=19.8,
            fees=3.0, latency_ms=50.0,
        ),
    ]
    snapshot = copy.deepcopy(rows)
    result = execution_metrics(rows, 100_000.0)

    assert set(result) == OUTPUT_KEYS
    assert result == {
        "ordered_bps": pytest.approx(1900.0),
        "filled_bps": pytest.approx(1600.0),
        "rounding_bps": pytest.approx(0.5),
        "protected_bps": pytest.approx(200.0),
        "other_gap_bps": pytest.approx(0.0),
        "unfilled_bps": pytest.approx(300.0),
        "fill_rate": pytest.approx(16000 / 19000),
        "slippage_bps": pytest.approx(100.0),
        "fees_bps": pytest.approx(0.8),
        "latency_ms": pytest.approx(1_600_000 / 19000),
    }
    # desired = ordered + rounding + protected + other_gap, in budget units.
    desired_bps = 21005 / 100_000 * 10_000
    assert (result["ordered_bps"] + result["rounding_bps"]
            + result["protected_bps"] + result["other_gap_bps"]
            == pytest.approx(desired_bps))
    assert rows == snapshot


def test_rounding_up_is_negative_and_other_gap_carries_residual():
    rows = [row(
        desired_qty=100.0, rounded_qty=200, protected_qty=50, ordered_qty=120,
        filled_qty=120, avg_price=10.0,
    )]
    result = execution_metrics(rows, 10_000.0)
    # Reference notional is 10 yuan per share: budget = 1000 shares.
    assert result["rounding_bps"] == pytest.approx(-1000.0)
    assert result["protected_bps"] == pytest.approx(500.0)
    assert result["ordered_bps"] == pytest.approx(1200.0)
    assert result["other_gap_bps"] == pytest.approx(300.0)
    assert result["unfilled_bps"] == pytest.approx(0.0)
    assert result["fill_rate"] == pytest.approx(1.0)


def test_slippage_is_positive_for_buy_above_and_sell_below_reference():
    rows = [
        row(symbol="AAA", side="buy", reference_price=10.0, desired_qty=100.0,
            rounded_qty=100, ordered_qty=100, filled_qty=100, avg_price=10.05),
        row(symbol="BBB", side="sell", reference_price=10.0, desired_qty=100.0,
            rounded_qty=100, ordered_qty=100, filled_qty=100, avg_price=9.95),
    ]
    result = execution_metrics(rows, 10_000.0)
    # Loss = 5 + 5 = 10 on reference filled notional 2000.
    assert result["slippage_bps"] == pytest.approx(50.0)

    improved = [
        row(symbol="AAA", side="buy", reference_price=10.0, desired_qty=100.0,
            rounded_qty=100, ordered_qty=100, filled_qty=100, avg_price=9.9),
        row(symbol="BBB", side="sell", reference_price=10.0, desired_qty=100.0,
            rounded_qty=100, ordered_qty=100, filled_qty=100, avg_price=10.1),
    ]
    assert execution_metrics(improved, 10_000.0)["slippage_bps"] == pytest.approx(-100.0)


def test_partial_fill_and_zero_fill_denominators():
    partial = execution_metrics([row(
        ordered_qty=1000, filled_qty=250, avg_price=10.02,
        fees=1.25, latency_ms=40.0,
    )], 10_000.0)
    assert partial["fill_rate"] == pytest.approx(0.25)
    assert partial["ordered_bps"] == pytest.approx(10_000.0)
    assert partial["unfilled_bps"] == pytest.approx(7500.0)
    assert partial["filled_bps"] == pytest.approx(2500.0)
    assert partial["slippage_bps"] == pytest.approx(20.0)
    assert partial["fees_bps"] == pytest.approx(1.25)
    assert partial["latency_ms"] == pytest.approx(40.0)

    unfilled = execution_metrics([row(
        ordered_qty=1000, filled_qty=0, avg_price=None,
        fees=1.0, latency_ms=40.0,
    )], 10_000.0)
    assert unfilled["fill_rate"] == pytest.approx(0.0)
    assert unfilled["filled_bps"] == pytest.approx(0.0)
    assert unfilled["unfilled_bps"] == pytest.approx(10_000.0)
    assert unfilled["slippage_bps"] is None
    assert unfilled["latency_ms"] == pytest.approx(40.0)


def test_empty_rows_and_no_orders_avoid_false_zero_for_ratios():
    empty = execution_metrics([], 50_000.0)
    assert set(empty) == OUTPUT_KEYS
    assert empty == {
        "ordered_bps": 0.0, "filled_bps": 0.0, "rounding_bps": 0.0,
        "protected_bps": 0.0, "other_gap_bps": 0.0, "unfilled_bps": 0.0,
        "fill_rate": None, "slippage_bps": None, "fees_bps": 0.0,
        "latency_ms": None,
    }

    no_orders = execution_metrics([row(
        desired_qty=0.0, rounded_qty=0, protected_qty=0, ordered_qty=0,
        filled_qty=0, avg_price=None, fees=None, latency_ms=None,
    )], 50_000.0)
    assert no_orders["ordered_bps"] == 0.0
    assert no_orders["fill_rate"] is None
    assert no_orders["fees_bps"] == 0.0
    assert no_orders["latency_ms"] is None
    assert no_orders["slippage_bps"] is None


def test_missing_fees_or_latency_only_invalidates_when_an_order_exists():
    rows = [
        row(symbol="AAA", ordered_qty=0, fees=None, latency_ms=None,
            desired_qty=0.0, rounded_qty=0, filled_qty=0, avg_price=None),
        row(symbol="BBB", ordered_qty=100, fees=None, latency_ms=10.0),
    ]
    result = execution_metrics(rows, 10_000.0)
    assert result["fees_bps"] is None
    assert result["latency_ms"] == pytest.approx(10.0)

    result = execution_metrics([
        row(symbol="AAA", ordered_qty=0, fees=None, latency_ms=None,
            desired_qty=0.0, rounded_qty=0, filled_qty=0, avg_price=None),
        row(symbol="BBB", ordered_qty=100, fees=2.0, latency_ms=None),
    ], 10_000.0)
    assert result["fees_bps"] == pytest.approx(2.0)
    assert result["latency_ms"] is None


def test_latency_is_weighted_by_reference_ordered_notional():
    rows = [
        row(symbol="AAA", reference_price=10.0, desired_qty=300.0,
            rounded_qty=300, ordered_qty=300, filled_qty=300,
            avg_price=10.0, latency_ms=100.0),
        row(symbol="BBB", reference_price=50.0, desired_qty=100.0,
            rounded_qty=100, ordered_qty=100, filled_qty=100,
            avg_price=50.0, latency_ms=10.0),
    ]
    # Notional weights are 3000 and 5000, so weighted latency is 43.75.
    result = execution_metrics(rows, 100_000.0)
    assert result["latency_ms"] == pytest.approx(43.75)


def test_fees_on_no_order_rows_only_sum_when_present():
    rows = [row(
        desired_qty=0.0, rounded_qty=0, protected_qty=0, ordered_qty=0,
        filled_qty=0, avg_price=None, fees=0.5, latency_ms=None,
    )]
    result = execution_metrics(rows, 10_000.0)
    assert result["fees_bps"] == pytest.approx(0.5)


def test_output_is_json_serializable_and_keeps_raw_precision():
    result = execution_metrics([row(
        reference_price=1.0, desired_qty=1.0, rounded_qty=1, ordered_qty=1,
        filled_qty=1, avg_price=1.0, fees=1.0, latency_ms=1.0,
    )], 3.0)
    assert result["ordered_bps"] == 1.0 / 3.0 * 10_000.0
    assert result["fees_bps"] == 1.0 / 3.0 * 10_000.0
    assert result["fill_rate"] == 1.0
    encoded = json.dumps(result, allow_nan=False)
    assert json.loads(encoded) == result


@pytest.mark.parametrize("budget", [0, -1, math.nan, math.inf, -math.inf, True, "10"])
def test_invalid_budget_is_rejected(budget):
    with pytest.raises(ValueError):
        execution_metrics([row()], budget)


@pytest.mark.parametrize("overrides", [
    {"reference_price": 0.0},
    {"reference_price": -10.0},
    {"reference_price": math.nan},
    {"reference_price": math.inf},
    {"reference_price": True},
    {"desired_qty": -0.1},
    {"desired_qty": math.nan},
    {"desired_qty": math.inf},
    {"desired_qty": False},
    {"rounded_qty": -1},
    {"rounded_qty": 100.0},
    {"rounded_qty": True},
    {"protected_qty": -1},
    {"protected_qty": 1.5},
    {"ordered_qty": -1},
    {"ordered_qty": "100"},
    {"filled_qty": -1},
    {"avg_price": 0.0},
    {"avg_price": -1.0},
    {"avg_price": math.nan},
    {"avg_price": None},
    {"fees": -0.01},
    {"fees": math.nan},
    {"fees": math.inf},
    {"fees": True},
    {"latency_ms": -1.0},
    {"latency_ms": math.nan},
    {"latency_ms": False},
    {"side": "hold"},
    {"side": None},
    {"symbol": ""},
    {"symbol": 123},
])
def test_invalid_rows_are_rejected(overrides):
    with pytest.raises(ValueError):
        execution_metrics([row(**overrides)], 10_000.0)


def test_row_schema_is_exact_and_rows_container_is_checked():
    missing = row()
    del missing["fees"]
    with pytest.raises(ValueError):
        execution_metrics([missing], 10_000.0)
    with pytest.raises(ValueError):
        execution_metrics([{**row(), "extra": 1}], 10_000.0)
    with pytest.raises(ValueError):
        execution_metrics([None], 10_000.0)
    with pytest.raises(ValueError):
        execution_metrics({"rows": [row()]}, 10_000.0)


def test_avg_price_is_ignored_for_unfilled_rows_but_required_for_fills():
    result = execution_metrics([row(filled_qty=0, avg_price=None)], 10_000.0)
    assert result["fill_rate"] == 0.0
    assert result["slippage_bps"] is None
    with pytest.raises(ValueError):
        execution_metrics([row(filled_qty=100, avg_price=None)], 10_000.0)
