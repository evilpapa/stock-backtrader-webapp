"""Offline drill. Only 'seed' can create a paper ledger. Daemons cannot submit orders."""
from contextlib import closing
import hashlib
import json
import os
import platform
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

from scripts.trading_preflight import platform_checks
from src.trading.deployment import HUSKY, SMALL, load_manifest
from src.trading.operations import Host, collect
from src.trading.portfolio import PortfolioLedger
from src.trading.risk import RiskBook
from src.monitor_summary import store_summary

APP = Path(__file__).resolve().parents[3]
MANIFEST = APP / "deploy/trading/instances.example.toml"
ALIAS = "paper-main"
ACCOUNT = "synthetic"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def benchmark(model, expected=None, rounds=5):
    from .strategy_drill import compare, replay

    timings = []
    for _ in range(rounds):
        with TemporaryDirectory() as tmp, closing(PortfolioLedger(Path(tmp) / "paper.sqlite")) as db:
            actual = replay(db, model, timings)
            if expected is None:
                expected = actual
            compare(expected, actual)
    return dict(decisions=actual, timings=timings, platform=platform_checks())


def reference(directory):
    from .strategy_drill import fixture_model

    model = fixture_model()
    result = benchmark(model)
    (directory / "fixture.txt").write_text(model)
    (directory / "x86.json").write_text(json.dumps(result, allow_nan=False) + "\n")


def registration(manifest):
    instances = {i.instance_id: i.model_dump() for i in manifest.instances if i.role == "stable"}
    if (manifest.sim.account_alias != ALIAS or {v["strategy_id"] for v in instances.values()} != {SMALL, HUSKY}
            or any(v["capital_yuan"] != 1_000_000 for v in instances.values())
            or any(i.mode != "disabled" for i in manifest.instances if i.role == "production")):
        raise ValueError("unexpected drill configuration")
    return dict(profile=dict(environment="sim", account_id=ACCOUNT, **manifest.sim.model_dump()),
                instances=instances)


def reconcile(db, expected):
    if db.account_unresolved(ACCOUNT) or db.has_unresolved_cancellation(ACCOUNT):
        raise ValueError("outstanding orders")
    balances = {}
    for strategy in (HUSKY, SMALL):
        rows = db.orders(ACCOUNT, strategy)
        requests = expected[strategy]["orders"]
        cash = 1_000_000.
        positions = {}
        if not rows or len(rows) != len(requests):
            raise ValueError("unexpected order count")
        for row, order in zip(rows, requests, strict=True):
            if (row["status"] != "filled" or row["filled"] != order["quantity"]
                    or row["side"] != "buy" or row["notional"] <= 0
                    or any(row[key] != order[key] for key in
                           ("client_id", "symbol", "side", "quantity", "limit_price", "trade_date", "batch_id"))):
                raise ValueError("paper order mismatch")
            positions[row["symbol"]] = positions.get(row["symbol"], 0) + row["filled"]
            cash -= row["notional"] + db.fee(row["notional"])
        actual = db.positions(ACCOUNT, strategy)
        wallet = db.wallet(ACCOUNT, strategy)
        if (wallet["day"] != expected["trade_date"] or not abs(wallet["cash"] - cash) < 1e-6
                or positions != {key: value["quantity"] for key, value in actual.items()}
                or any(p["sellable"] for p in actual.values())):
            raise ValueError("paper assets mismatch")
        balances[strategy] = dict(filled=len(rows), positions=len(positions), cash=round(cash, 6))
    return balances


def seed(root, app=APP):
    from .strategy_drill import compare, replay

    manifest = load_manifest(MANIFEST)
    registry = registration(manifest)
    model = (app / "fixture.txt").read_text()
    expected = json.loads((app / "x86.json").read_bytes())["decisions"]
    if any(root.iterdir()):
        raise ValueError("seed needs an empty dedicated directory")
    (root / "initializing").touch(exist_ok=False)
    path = manifest.account_ledger(root, "sim")
    with closing(PortfolioLedger(path)) as db:
        actual = replay(db, model)
        compare(expected, actual)
        balances = reconcile(db, expected)
        path.with_name("bindings.json").write_text(json.dumps(registry))
        RiskBook(db, ACCOUNT).change(mode="emergency_stop", operator="drill", reason="replay complete")
    result = dict(ledger_sha256=digest(path), reference_sha256=digest(app / "x86.json"), balances=balances)
    (root / "initializing").write_text(json.dumps(result))
    (root / "initializing").rename(root / "ready.json")
    return result


def check(root, app=APP):
    ready = json.loads((root / "ready.json").read_bytes())
    host = Host(root=str(root), environment="sim", account_alias=ALIAS)
    path = host.ledger
    if (digest(path) != ready["ledger_sha256"] or digest(app / "x86.json") != ready["reference_sha256"]
            or any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
            or json.loads(path.with_name("bindings.json").read_bytes()) != registration(load_manifest(MANIFEST))):
        raise ValueError("drill state changed")
    with PortfolioLedger.query_snapshot(path) as db:
        if reconcile(db, json.loads((app / "x86.json").read_bytes())["decisions"]) != ready["balances"]:
            raise ValueError("asset mismatch")
    summary = collect(host)
    if (summary.mode != "emergency_stop" or summary.unresolved or summary.unknown
            or len(summary.instances) != 2 or summary.authorization_window != "missing"):
        raise ValueError("unexpected drill status")
    return summary


def main(role):
    checks = platform_checks()
    arch = os.environ.get("SBW_DRILL_ARCH", "arm64")
    matched = {"arm64": checks["arm64"], "amd64": platform.machine() == "x86_64"}
    if not (matched.get(arch) and checks["debian_13"] and checks["python_312"]):
        raise RuntimeError("unexpected drill architecture, Debian or Python version")
    root = Path("/ledger")
    if role == "seed":
        print(json.dumps(seed(root)))
    elif role == "benchmark":
        expected = json.loads((APP / "x86.json").read_bytes())["decisions"]
        print(json.dumps(benchmark((APP / "fixture.txt").read_text(), expected), allow_nan=False))
    elif role == "executor":
        while True:
            store_summary(Path("/public"), check(root))
            Path("/tmp/heartbeat").touch()
            time.sleep(10)
    else:
        raise ValueError("invalid drill role")


if __name__ == "__main__":
    main(sys.argv[1])
