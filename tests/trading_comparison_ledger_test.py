"""Synthetic read-only adapter checks; no real accounts, services or data."""
from __future__ import annotations

import csv
import json
import math
import tomllib
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.broker_contracts import BrokerEvent, OrderRequest
from src.trading.allocation import Posting
from src.trading.comparison_ledger import ledger_results
from src.trading.deployment import HUSKY, SMALL, Manifest, load_manifest
from src.trading.portfolio import PortfolioLedger
from src.utils.commission import ChinaStockCommission

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy/trading/instances.example.toml"
ACCOUNT = "fake-009"
DAY = "2026-12-23"
PREV = "2026-12-22"
NOW = datetime.fromisoformat(f"{DAY}T10:00:00+08:00")
STRATEGY = SMALL
NAV_HEADER = [
    "trade_date", "account_id", "strategy_id", "equity", "units", "nav",
    "reconciliation_ok", "unresolved_count", "initial_cash", "net_flow",
]


def fee(amount: float) -> float:
    return ChinaStockCommission().getcommission(1, amount) if amount > 0 else 0.0


def nav_row(day=DAY, *, equity=1_010_000.0, units=1_000_000.0, nav=None,
            account=ACCOUNT, strategy=STRATEGY, reconciliation_ok="True",
            unresolved_count=0):
    if nav is None:
        nav = round(equity / units, 6) if units else 0.0
    return {
        "trade_date": day, "account_id": account, "strategy_id": strategy,
        "equity": equity, "units": units, "nav": nav,
        "reconciliation_ok": reconciliation_ok, "unresolved_count": unresolved_count,
        "initial_cash": 1_000_000.0, "net_flow": 0.0,
    }


def write_nav(path: Path, rows, header=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header or NAV_HEADER, extrasaction="ignore")
        writer.writeheader()
        for item in rows:
            writer.writerow(item)


def write_bindings(manifest, layout, *, account=ACCOUNT, instances=None, profile_overrides=None):
    profile = {"environment": "sim", "account_id": account, **manifest.sim.model_dump()}
    if profile_overrides:
        profile.update(profile_overrides)
    if instances is None:
        instances = {item.instance_id: item.model_dump() for item in manifest.instances if item.role == "stable"}
    registry = layout.ledger.with_name("bindings.json")
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"profile": profile, "instances": instances}), encoding="utf-8")
    return registry


def make_case(tmp_path, build=None, *, nav_rows=None, wallet_day=DAY,
              wallet_capital=1_000_000, write_binding=True, write_nav_file=True):
    manifest = load_manifest(EXAMPLE)
    layout = manifest.layout(tmp_path, "sim-small")
    layout.ledger.parent.mkdir(parents=True, exist_ok=True)
    with closing(PortfolioLedger(layout.ledger)) as ledger:
        ledger.create_portfolio(ACCOUNT, STRATEGY, wallet_capital, wallet_day)
        batch = ledger.create_batch(ACCOUNT, STRATEGY, PREV, DAY, {"targets": {}})
        if build is not None:
            build(ledger, batch)
    if write_binding:
        write_bindings(manifest, layout)
    if write_nav_file:
        write_nav(layout.state / "daily_nav_log.csv",
                  nav_rows if nav_rows is not None else [nav_row()])
    return SimpleNamespace(
        manifest=manifest, layout=layout, root=tmp_path, ledger=layout.ledger,
        state=layout.state, bindings=layout.ledger.with_name("bindings.json"),
        nav_path=layout.state / "daily_nav_log.csv",
    )


def fill(ledger, client, symbol, side, quantity, price, trade_id):
    event = BrokerEvent(
        kind="trade", account_id=ACCOUNT, timestamp=NOW, client_id=client,
        symbol=symbol, side=side, quantity=quantity, price=price, trade_id=trade_id,
    )
    ledger.apply_fill(event, client)


def build_mixed_orders(ledger, batch):
    ledger.reserve(OrderRequest("b1", ACCOUNT, STRATEGY, batch, "000002.SZ", "buy", 400, 10.5, DAY))
    fill(ledger, "b1", "000002.SZ", "buy", 150, 10.0, "t1")
    fill(ledger, "b1", "000002.SZ", "buy", 250, 10.2, "t2")
    ledger.reserve(OrderRequest("b2", ACCOUNT, STRATEGY, batch, "000002.SZ", "buy", 300, 10.0, DAY))
    fill(ledger, "b2", "000002.SZ", "buy", 300, 9.8, "t3")
    ledger.reserve(OrderRequest("b3", ACCOUNT, STRATEGY, batch, "000002.SZ", "buy", 200, 10.0, DAY))
    ledger.update_status("b3", "canceled")

    ledger.reserve(OrderRequest("vnd", ACCOUNT, STRATEGY, batch, "600000.SH", "buy", 500, 10.0, DAY))
    proof = BrokerEvent(
        kind="verified_non_dispatch", account_id=ACCOUNT, timestamp=NOW, client_id="vnd",
        broker_id="", symbol="600000.SH", side="buy", status="rejected",
        filled_quantity=0, detail="synthetic no dispatch",
    )
    ledger.reconcile_terminal_order(STRATEGY, proof, [])

    ledger.reserve(OrderRequest("rej", ACCOUNT, STRATEGY, batch, "600000.SH", "buy", 100, 10.0, DAY))
    ledger.update_status("rej", "rejected")

    ledger.seed_position(ACCOUNT, STRATEGY, "000001.SZ", 500, 500, 8.0)
    ledger.reserve(OrderRequest("s1", ACCOUNT, STRATEGY, batch, "000001.SZ", "sell", 200, 9.0, DAY))
    fill(ledger, "s1", "000001.SZ", "sell", 100, 9.5, "t4")
    ledger.update_status("s1", "canceled")
    ledger.reserve(OrderRequest("b4", ACCOUNT, STRATEGY, batch, "000001.SZ", "buy", 100, 9.0, DAY))
    fill(ledger, "b4", "000001.SZ", "buy", 100, 8.4, "t5")

    ledger.create_portfolio(ACCOUNT, HUSKY, 1_000_000, DAY)
    husky_batch = ledger.create_batch(ACCOUNT, HUSKY, PREV, DAY, {"other": True})
    ledger.reserve(OrderRequest("h1", ACCOUNT, HUSKY, husky_batch, "300750.SZ", "buy", 100, 200.0, DAY))
    fill(ledger, "h1", "300750.SZ", "buy", 100, 190.0, "t6")


def test_aggregates_orders_excludes_verified_non_dispatch_and_returns_unrounded_nav(tmp_path):
    rows = [
        nav_row(DAY, equity=1_000_000.0, units=3_000_000.0, nav=0.333333),
        nav_row(PREV, equity=2_000_000.0, units=7_000_000.0, nav=0.285714),
        nav_row(DAY, account="other-account", equity=-1.0, units=0.0, nav=math.nan,
                reconciliation_ok="False", unresolved_count=9),
        nav_row(DAY, strategy="other-strategy", equity=-1.0, units=0.0, nav=math.nan,
                reconciliation_ok="False", unresolved_count=9),
    ]
    case = make_case(tmp_path, build_mixed_orders, nav_rows=rows)
    result = ledger_results(case.manifest, tmp_path, "sim-small", DAY, PREV)

    assert set(result) == {"executions", "nav", "previous_nav"}
    assert result["executions"] == [
        {
            "symbol": "000001.SZ", "side": "buy", "ordered_qty": 100,
            "filled_qty": 100, "avg_price": pytest.approx(8.4), "fees": pytest.approx(fee(840)),
        },
        {
            "symbol": "000001.SZ", "side": "sell", "ordered_qty": 200,
            "filled_qty": 100, "avg_price": pytest.approx(9.5), "fees": pytest.approx(fee(950)),
        },
        {
            "symbol": "000002.SZ", "side": "buy", "ordered_qty": 900,
            "filled_qty": 700, "avg_price": pytest.approx(6990 / 700),
            "fees": pytest.approx(fee(4050) + fee(2940)),
        },
        {
            "symbol": "600000.SH", "side": "buy", "ordered_qty": 100,
            "filled_qty": 0, "avg_price": None, "fees": pytest.approx(0.0),
        },
    ]
    assert all(set(item) == {"symbol", "side", "ordered_qty", "filled_qty", "avg_price", "fees"}
               for item in result["executions"])
    assert result["nav"] == 1_000_000.0 / 3_000_000.0
    assert result["previous_nav"] == 2_000_000.0 / 7_000_000.0
    assert result["nav"] != 0.333333
    encoded = json.dumps(result, allow_nan=False)
    assert ACCOUNT not in encoded
    assert "other-account" not in encoded


def test_previous_nav_is_none_when_unspecified_or_absent(tmp_path):
    rows = [
        nav_row(DAY),
        nav_row("2026-12-19"),
    ]
    case = make_case(tmp_path, nav_rows=rows)
    assert ledger_results(case.manifest, tmp_path, "sim-small", DAY, None)["previous_nav"] is None
    assert ledger_results(case.manifest, tmp_path, "sim-small", DAY, "2026-12-18")["previous_nav"] is None
    assert ledger_results(case.manifest, tmp_path, "sim-small", DAY, "2026-12-19")["previous_nav"] == pytest.approx(
        rows[1]["equity"] / rows[1]["units"])


def test_unspecified_previous_day_does_not_validate_other_rows(tmp_path):
    rows = [
        nav_row(DAY),
        nav_row(PREV, reconciliation_ok="False", units=0.0, nav=0.0),
    ]
    case = make_case(tmp_path, nav_rows=rows)
    result = ledger_results(case.manifest, tmp_path, "sim-small", DAY, None)
    assert result["previous_nav"] is None


@pytest.mark.parametrize("fault", [
    "missing_current", "duplicate_current", "duplicate_previous", "reconciliation_false",
    "reconciliation_blank", "unresolved", "units_zero", "units_negative", "units_nan",
    "units_inf", "units_blank", "equity_zero", "equity_nan", "nav_mismatch",
    "nav_nan", "previous_invalid", "missing_units_column", "missing_nav_column",
    "missing_reconciliation_column", "missing_unresolved_column",
])
def test_nav_archive_validation(tmp_path, fault):
    current = nav_row(DAY)
    previous = nav_row(PREV)
    header = None
    rows = [current, previous]
    if fault == "missing_current":
        rows = [previous]
    elif fault == "duplicate_current":
        rows = [current, current, previous]
    elif fault == "duplicate_previous":
        rows = [current, previous, previous]
    elif fault == "reconciliation_false":
        current["reconciliation_ok"] = "False"
    elif fault == "reconciliation_blank":
        current["reconciliation_ok"] = ""
    elif fault == "unresolved":
        current["unresolved_count"] = 1
    elif fault == "units_zero":
        current.update(units=0.0, nav=1.0)
    elif fault == "units_negative":
        current.update(units=-1.0, nav=-1.0)
    elif fault == "units_nan":
        current.update(units=float("nan"), nav=1.0)
    elif fault == "units_inf":
        current.update(units=float("inf"), nav=1.0)
    elif fault == "units_blank":
        current["units"] = ""
    elif fault == "equity_zero":
        current.update(equity=0.0, nav=0.0)
    elif fault == "equity_nan":
        current.update(equity=float("nan"), nav=1.0)
    elif fault == "nav_mismatch":
        current["nav"] = current["nav"] + 0.00001
    elif fault == "nav_nan":
        current["nav"] = float("nan")
    elif fault == "previous_invalid":
        previous["reconciliation_ok"] = "False"
    elif fault == "missing_units_column":
        header = [name for name in NAV_HEADER if name != "units"]
    elif fault == "missing_nav_column":
        header = [name for name in NAV_HEADER if name != "nav"]
    elif fault == "missing_reconciliation_column":
        header = [name for name in NAV_HEADER if name != "reconciliation_ok"]
    elif fault == "missing_unresolved_column":
        header = [name for name in NAV_HEADER if name != "unresolved_count"]
    case = make_case(tmp_path, write_nav_file=False)
    write_nav(case.nav_path, rows, header)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, tmp_path, "sim-small", DAY, PREV)


def test_missing_or_empty_nav_archive_is_rejected(tmp_path):
    case = make_case(tmp_path, write_nav_file=False)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, tmp_path, "sim-small", DAY, None)
    case.nav_path.parent.mkdir(parents=True, exist_ok=True)
    case.nav_path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError):
        ledger_results(case.manifest, tmp_path, "sim-small", DAY, None)


def test_wallet_day_and_capital_guards(tmp_path):
    case = make_case(tmp_path, wallet_day=PREV)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, tmp_path, "sim-small", DAY, None)

    case = make_case(tmp_path / "capital", wallet_capital=900_000)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, case.root, "sim-small", DAY, None)


def test_missing_ledger_or_wallet_is_rejected(tmp_path):
    manifest = load_manifest(EXAMPLE)
    layout = manifest.layout(tmp_path, "sim-small")
    layout.ledger.parent.mkdir(parents=True)
    write_bindings(manifest, layout)
    write_nav(layout.state / "daily_nav_log.csv", [nav_row()])
    with pytest.raises(ValueError):
        ledger_results(manifest, tmp_path, "sim-small", DAY, None)

    with closing(PortfolioLedger(layout.ledger)) as ledger:
        ledger.create_portfolio(ACCOUNT, HUSKY, 1_000_000, DAY)
    with pytest.raises(ValueError):
        ledger_results(manifest, tmp_path, "sim-small", DAY, None)


def test_unresolved_order_is_rejected(tmp_path):
    def build(ledger, batch):
        ledger.reserve(OrderRequest("p1", ACCOUNT, STRATEGY, batch, "000002.SZ", "buy", 100, 10.0, DAY))
        ledger.update_status("p1", "submitted", "001")

    case = make_case(tmp_path, build)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, tmp_path, "sim-small", DAY, None)


def test_unknown_report_and_unknown_cancellation_are_rejected(tmp_path):
    def unknown_report(ledger, batch):
        event = BrokerEvent(
            kind="trade", account_id=ACCOUNT, timestamp=NOW, client_id="ghost",
            broker_id="b1", symbol="000002.SZ", side="buy", quantity=100, price=10.0,
            trade_id="ghost-trade",
        )
        ledger._record_event(event, unmatched=True)

    case = make_case(tmp_path / "report", unknown_report)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, case.root, "sim-small", DAY, None)

    def unknown_cancel(ledger, batch):
        ledger.reserve(OrderRequest("c1", ACCOUNT, STRATEGY, batch, "000002.SZ", "buy", 100, 10.0, DAY))
        ledger.update_status("c1", "canceled")
        ledger._db.execute(
            "INSERT INTO cancel_requests(client_id,state,detail) VALUES('c1','unknown','')")

    case = make_case(tmp_path / "cancel", unknown_cancel)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, case.root, "sim-small", DAY, None)


def test_pending_manual_order_is_rejected_while_clean_mixed_state_is_read(tmp_path):
    def clean_baseline(ledger, batch):
        snapshot = {"account_id": ACCOUNT, "cash": 1_000_000.0, "frozen_cash": 0.0,
                    "orders": [], "positions": []}
        ledger.allocations(ACCOUNT).baseline(Posting("base", "tester", NOW), snapshot)

    case = make_case(tmp_path / "clean", clean_baseline)
    assert ledger_results(case.manifest, case.root, "sim-small", DAY, None)["executions"] == []

    def pending_manual(ledger, batch):
        snapshot = {"account_id": ACCOUNT, "cash": 1_000_000.0, "frozen_cash": 0.0,
                    "orders": [], "positions": []}
        book = ledger.allocations(ACCOUNT)
        book.baseline(Posting("base", "tester", NOW), snapshot)
        event = BrokerEvent(
            kind="order", account_id=ACCOUNT, timestamp=NOW, client_id="manual-1",
            broker_id="M001", symbol="600000.SH", side="buy", status="submitted",
            filled_quantity=0,
        )
        book.confirm_manual(Posting("manual", "tester", NOW), event, quantity=100, limit_price=10.0)

    case = make_case(tmp_path / "manual", pending_manual)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, case.root, "sim-small", DAY, None)


def test_bindings_profile_and_instance_are_verified(tmp_path):
    case = make_case(tmp_path)

    case.bindings.unlink()
    with pytest.raises(ValueError):
        ledger_results(case.manifest, case.root, "sim-small", DAY, None)

    target = tmp_path / "real-bindings.json"
    target.write_text(case.bindings_text if hasattr(case, "bindings_text") else "{}", encoding="utf-8")
    write_bindings(case.manifest, case.layout)
    case.bindings.rename(target)
    case.bindings.symlink_to(target)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, case.root, "sim-small", DAY, None)
    case.bindings.unlink()
    write_bindings(case.manifest, case.layout)

    original = json.loads(case.bindings.read_text(encoding="utf-8"))
    for mutate in (
        lambda data: data["profile"].update(valkey_db=6),
        lambda data: data["profile"].update(account_id=""),
        lambda data: data["profile"].update(account_id=123),
        lambda data: data["profile"].update(extra="secret"),
        lambda data: data["profile"].pop("account_id"),
        lambda data: data["instances"].pop("sim-small"),
        lambda data: data["instances"]["sim-small"].update(capital_yuan=1),
        lambda data: data["instances"]["sim-small"].update(release="different"),
    ):
        data = json.loads(json.dumps(original))
        mutate(data)
        case.bindings.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(ValueError):
            ledger_results(case.manifest, case.root, "sim-small", DAY, None)
    case.bindings.write_text("{bad json", encoding="utf-8")
    with pytest.raises(ValueError):
        ledger_results(case.manifest, case.root, "sim-small", DAY, None)


def test_non_stable_auto_instances_are_rejected(tmp_path):
    raw = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    case = make_case(tmp_path)
    for instance in ("candidate-small", "live-small"):
        with pytest.raises(ValueError):
            ledger_results(case.manifest, case.root, instance, DAY, None)
    for mode in ("shadow", "observe", "sell_only", "disabled"):
        mutated = json.loads(json.dumps(raw))
        mutated["instances"][0]["mode"] = mode
        if mode in {"shadow"}:
            mutated["instances"][0]["capital_yuan"] = 1_000_000
        manifest = Manifest.model_validate(mutated)
        with pytest.raises(ValueError):
            ledger_results(manifest, case.root, "sim-small", DAY, None)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, case.root, "unknown", DAY, None)


@pytest.mark.parametrize("trade_date,previous", [
    ("2026-12-23", "2026-12-23"),
    ("2026-12-23", "2026-12-24"),
    ("2026/12/23", None),
    ("2026-12-23", "not-a-date"),
    (None, None),
    ("2026-12-23", 20261222),
])
def test_invalid_dates_are_rejected(tmp_path, trade_date, previous):
    case = make_case(tmp_path)
    with pytest.raises(ValueError):
        ledger_results(case.manifest, case.root, "sim-small", trade_date, previous)


def test_adapter_is_read_only(tmp_path):
    case = make_case(tmp_path, build_mixed_orders)
    paths = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    before = {p.relative_to(tmp_path): (p.stat().st_mtime_ns, p.read_bytes()) for p in paths}
    result = ledger_results(case.manifest, tmp_path, "sim-small", DAY, None)
    assert result["executions"]
    after_paths = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    after = {p.relative_to(tmp_path): (p.stat().st_mtime_ns, p.read_bytes()) for p in after_paths}
    assert after == before
