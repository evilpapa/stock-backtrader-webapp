"""D17 integration with synthetic day files, SQLite, NAV archive and command line."""
import json
from contextlib import closing
from pathlib import Path

import pytest

from scripts import trading_compare as cli
from src.broker_contracts import OrderRequest
from src.trading.comparison import Day, candidate_report, compare
from src.trading.deployment import SMALL, load_manifest
from src.trading.portfolio import PortfolioLedger

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs/trading/examples/d17"
CONFIG = ROOT / "deploy/trading/instances.example.toml"
MANIFEST = load_manifest(CONFIG)
DAY = "2026-12-23"


def raw(name):
    return json.loads((EXAMPLES / f"{name}.json").read_bytes())


def record(name, **changes):
    return Day.model_validate_json(json.dumps({**raw(name), **changes}))


def paired(stable=None, production=None):
    return compare(MANIFEST, stable or record("stable"), production or record("production"))


def test_budget_normalized_attribution_and_returns():
    report = paired()
    assert report["budget_delta"] == -500000
    assert report["filled_attribution"] == pytest.approx(dict(
        planned_bps=5, rounding_bps=-5, protected_bps=-40, other_gap_bps=-20, unfilled_bps=-40))
    diff = report["differences"]
    assert sum(report["filled_attribution"].values()) == pytest.approx(diff["filled_bps"])
    assert diff["filled_bps"] == pytest.approx(-100)
    assert diff["ordered_bps"] == pytest.approx(-60)
    assert diff["fill_rate"] == pytest.approx(-0.0625)
    assert diff["return_bps"] == pytest.approx(-10)
    assert diff["fees_bps"] == pytest.approx(0.04)
    assert diff["latency_ms"] == pytest.approx(67.5 - 260 / 7)
    assert diff["slippage_bps"] == pytest.approx(16 - 50 / 7)
    assert report["signals"][0]["changes"] == ["rank", "target_weight"]
    assert report["signals"][0]["weight_delta"] == pytest.approx(0.0005)


def test_equal_instants_and_permutation_invariant():
    data = raw("production")
    production = record("production", data_cutoff="2026-12-23T00:10:00Z",
                        signals=data["signals"][::-1], orders=data["orders"][::-1])
    assert paired(production=production) == paired()


def test_opposite_orders_do_not_offset_or_fill_in_missing_side():
    order = raw("production")["orders"][0]
    production = record("production", orders=[{**order, "side": "sell"}])
    buy, sell, _ = paired(production=production)["order_changes"]
    assert buy["ordered_bps"] == [500, None]
    assert sell["ordered_bps"] == [None, 480]
    assert sell["filled_delta_bps"] is None
    assert paired()["order_changes"][0]["filled_delta_bps"] == pytest.approx(-60)


def test_second_strategy_release_never_pairs_with_small_cap():
    def husky(name, instance):
        item = MANIFEST.instance(instance)
        return record(name, instance_id=instance, strategy_id=item.strategy_id, release=item.release)

    stable = husky("stable", "sim-husky")
    shadow = husky("production", "live-husky")
    assert paired(stable, shadow)["strategy_id"] == stable.strategy_id
    with pytest.raises(ValueError, match="strategy_id"):
        paired(production=shadow)


def test_signal_membership_is_not_zero_and_signal_change_is_distinct():
    signals = raw("production")["signals"]
    signals[0]["signal"] = "hold"
    signals[1]["symbol"] = "600001.SH"
    day = record("production", signals=signals, orders=[])
    first, left, right = paired(production=day)["signals"]
    assert "signal" in first["changes"]
    assert left["observations"][1] is None and right["observations"][0] is None
    assert left["weight_delta"] is None and right["changes"] == ["membership"]


@pytest.mark.parametrize("key,value", [
    ("model_sha256", "e" * 64), ("parameters_sha256", "f" * 64), ("data_sha256", "a" * 64),
    ("data_cutoff", "2026-12-23T08:11:00+08:00"), ("trade_date", "2026-12-24"),
    ("previous_trade_date", "2026-12-21"), ("release", "different"), ("instance_id", "sim-small"),
    ("strategy_id", "attack_husky_milestone_1"),
])
def test_refuse_unmatched_pair(key, value):
    with pytest.raises(ValueError):
        paired(production=record("production", **{key: value}))


def test_candidate_isolated_even_when_labels_match():
    candidate = record("candidate", source="shared")
    report = candidate_report(MANIFEST, candidate)
    assert report["shared_account"] is True
    assert report["differences"] is None and "filled_attribution" not in report
    assert len(report["sides"]) == 1 and report["sides"][0]["metrics"]["return_bps"] is None
    with pytest.raises(ValueError):
        paired(stable=record("candidate", release="small-v5-example", model_sha256="a" * 64))
    with pytest.raises(ValueError):
        paired(production=candidate)
    with pytest.raises(ValueError):
        candidate_report(MANIFEST, record("stable"))


@pytest.mark.parametrize("updates", [
    dict(budget=0), dict(budget=float("nan")), dict(nav=float("inf")), dict(account_id="secret"),
    dict(previous_trade_date=DAY), dict(previous_trade_date=None), dict(data_cutoff="2026-12-23T08:10:00"),
    dict(data_cutoff="2026-12-23T18:00:00Z"), dict(source="shared"), dict(signals=[]),
    dict(signals=raw("stable")["signals"] * 2), dict(orders=raw("stable")["orders"] * 2),
])
def test_reject_corrupt_day(updates):
    with pytest.raises(ValueError):
        record("stable", **updates)


@pytest.mark.parametrize("updates", [
    dict(filled_qty=6000), dict(filled_qty=0), dict(protected_qty=6000), dict(avg_price=None),
    dict(ordered_qty=True), dict(ordered_qty=0, filled_qty=0, avg_price=None), dict(latency_ms=-1),
])
def test_reject_inconsistent_orders(updates):
    order = raw("stable")["orders"][0]
    with pytest.raises(ValueError):
        record("stable", orders=[{**order, **updates}])


def test_missing_cost_latency_or_nav_is_not_zero():
    order = raw("production")["orders"][0]
    day = record("production", orders=[{**order, "fees": None, "latency_ms": None}], nav=None)
    diff = paired(production=day)["differences"]
    for key in ("fees_bps", "latency_ms", "return_bps", "nav"):
        assert diff[key] is None


def command(tmp_path, kind="compare", **options):
    args = [kind, "--manifest", str(CONFIG), "--output", str(tmp_path)]
    for key, value in options.items():
        args.extend(["--" + key, str(value)])
    return cli.main(args)


def test_replay_is_immutable_and_candidate_archive_separate(tmp_path, capsys):
    args = dict(stable=EXAMPLES / "stable.json", production=EXAMPLES / "production.json")
    assert command(tmp_path, **args) == 0
    folder = tmp_path / "comparison" / SMALL / "small-v5-example" / DAY
    report = folder / "report.json"
    before = report.stat().st_mtime_ns
    assert json.loads(report.read_text()) == paired()
    assert (report.stat().st_mode & 0o077) == 0
    text = (folder / "report.md").read_text()
    assert "000001.SZ" in text and "-100.00" in text and "影子" in text
    assert (EXAMPLES / "comparison.md").read_text().endswith(text)
    assert command(tmp_path, **args) == 0
    assert report.stat().st_mtime_ns == before
    changed = tmp_path / "revision.json"
    changed.write_text(record("production", budget=400000).model_dump_json())
    assert command(tmp_path, stable=args["stable"], production=changed) == 1
    assert "拒绝覆盖" in capsys.readouterr().err
    assert command(tmp_path, "candidate", candidate=EXAMPLES / "candidate.json") == 0
    other = tmp_path / "candidates/candidate-small/small-next-example" / DAY
    assert "live-small" not in (other / "report.md").read_text()
    assert (EXAMPLES / "candidates.md").read_text().endswith((other / "report.md").read_text())
    assert json.loads((other / "report.json").read_text())["differences"] is None
    assert report.stat().st_mtime_ns == before


@pytest.mark.parametrize("payload", ['{"role":"stable","role":"candidate"}', '{"account_id":"private-token"}',
                                     '{"secret":"private-token"}', 'not json'])
def test_malformed_input_leaves_no_output_or_private_values(tmp_path, payload, capsys):
    path = tmp_path / "private.json"
    path.write_text(payload)
    assert command(tmp_path, stable=path, production=EXAMPLES / "production.json") == 1
    assert "private" not in capsys.readouterr().err
    assert not (tmp_path / "comparison").exists()


def test_ledger_export_then_compare(tmp_path):
    root, output = tmp_path / "simulated", tmp_path / "reports"
    layout = MANIFEST.layout(root, "sim-small")
    account = "fake-account-001"
    item = MANIFEST.instance("sim-small")
    with closing(PortfolioLedger(layout.ledger)) as ledger:
        ledger.create_portfolio(account, SMALL, item.capital_yuan, DAY)
        ledger.reserve(OrderRequest("private-client", account, SMALL, "test", "000001.SZ", "buy", 5000, 10., DAY))
        ledger.update_status("private-client", "canceled")
    profile = dict(environment="sim", account_id=account, **MANIFEST.sim.model_dump())
    layout.ledger.with_name("bindings.json").write_text(json.dumps(dict(
        profile=profile, instances={item.instance_id: item.model_dump()})))
    layout.state.mkdir(parents=True)
    (layout.state / "daily_nav_log.csv").write_text(
        "trade_date,account_id,strategy_id,equity,units,nav,reconciliation_ok,unresolved_count\n"
        f"2026-12-22,{account},{SMALL},1000000,1000000,1,True,0\n"
        f"{DAY},{account},{SMALL},1500000,1500000,1,True,0\n")
    original = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    source = raw("decision")
    decision = tmp_path / "input.json"
    decision.write_text(json.dumps({**source, "orders": []}))
    assert command(output, "export", decision=decision, root=root) == 1
    assert not output.exists()
    decision.write_text(json.dumps(source))
    assert command(output, "export", decision=decision, root=root) == 0
    exported = output / "exports/sim-small" / DAY / "day.json"
    assert account not in exported.read_text() and "private-client" not in exported.read_text()
    assert command(output, stable=exported, production=EXAMPLES / "production.json") == 0
    report = json.loads(next(output.rglob("report.json")).read_bytes())
    metrics = report["sides"][0]["metrics"]
    assert metrics["ordered_bps"] == 500 and metrics["fill_rate"] == 0
    assert metrics["return_bps"] == 0 and metrics["slippage_bps"] is None
    assert original == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
