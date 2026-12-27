"""D06 and D18 use temporary synthetic ledgers, no host services or QMT credentials."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import pytest
import valkey

from deploy.trading.docker import bridge_drill, kiri_service as service, strategy_drill as strategy
from deploy.trading.docker import recovery_drill
from src.trading.deployment import HUSKY, SMALL
from src.trading.portfolio import PortfolioLedger


@pytest.fixture(scope="module")
def reference(tmp_path_factory):
    app = tmp_path_factory.mktemp("release")
    service.reference(app)
    return app


@pytest.fixture
def seeded(reference, tmp_path):
    state = service.seed(tmp_path, reference)
    return tmp_path, state


def test_two_strategies_restart_is_read_only(reference, seeded, monkeypatch):
    root, state = seeded
    assert {k: row["filled"] for k, row in state["balances"].items()} == {HUSKY: 5, SMALL: 14}
    monkeypatch.setattr(strategy, "replay", lambda *_: pytest.fail("replay on restart"))
    for _ in range(2):
        summary = service.check(root, reference)
        assert summary.mode == "emergency_stop"
        assert {i.instance_id: i.positions for i in summary.instances} == {"sim-small": 14, "sim-husky": 5}
        assert not summary.unknown and not summary.unresolved
        assert summary.authorization_window == "missing"
    with pytest.raises(ValueError, match="empty"):
        service.seed(root, reference)


@pytest.mark.parametrize("fault", [None, "reference", "trade", "missing"])
def test_offline_recovery_cannot_resubmit(tmp_path, reference, fault):
    root, public = tmp_path / "state", tmp_path / "public"
    root.mkdir()
    observations = []

    def observe(action):
        info = json.loads((public / "sim.json").read_bytes())
        observations.append((action, info["unknown"]))

    def run():
        return recovery_drill.run(root, public, reference, observe, sys.exit)

    with pytest.raises(SystemExit) as exc:
        run()
    assert exc.value.code == 75
    path = root / "counter.json"
    if fault:
        if fault == "missing":
            path.unlink()
        elif fault == "reference":
            (root / "start.json").write_text(json.dumps({"reference": "changed"}))
        else:
            data = json.loads(path.read_bytes())
            data["events"].append(data["events"][0])
            path.write_text(json.dumps(data))
        with pytest.raises((RuntimeError, FileNotFoundError)):
            run()
        assert not (root / "close.json").exists()
        return
    result = run()
    assert observations == [("alert", 1), ("recovery", 0)]
    assert result["accepted"] == 19 and result["skipped_late"] == 5
    assert result["pending_after"] == 0 and result["mode"] == "emergency_stop"
    assert result["balances"][SMALL]["nav"] == 0.999929
    assert result["balances"][HUSKY]["nav"] == 0.999959
    with pytest.raises(FileExistsError):
        run()
    assert json.loads((root / "close.json").read_bytes()) == result


@pytest.mark.parametrize("damage", ["partial", "binding", "journal", "ledger", "reference"])
def test_cannot_reset_or_publish_damaged_state(reference, seeded, damage, tmp_path):
    root, _ = seeded
    path = root / "sim/paper-main/portfolios.sqlite"
    app = reference
    if damage == "partial":
        (root / "ready.json").unlink()
    elif damage == "binding":
        path.with_name("bindings.json").write_text("{}")
    elif damage == "journal":
        Path(str(path) + "-wal").touch()
    elif damage == "ledger":
        with path.open("ab") as stream:
            stream.write(b"changed")
    else:
        app = tmp_path / "changed"
        app.mkdir()
        (app / "x86.json").write_text("{}")
    with pytest.raises((ValueError, FileNotFoundError)):
        service.check(root, app)
    with pytest.raises(ValueError):
        service.seed(root, reference)


@pytest.mark.parametrize("change", ["quantity", "ranking", "weight", "score", "deadline", "model"])
def test_decision_mismatch(reference, change):
    expected = json.loads((reference / "x86.json").read_bytes())["decisions"]
    actual = deepcopy(expected)
    if change == "quantity":
        actual[SMALL]["orders"][0]["quantity"] += 100
    elif change == "ranking":
        actual[HUSKY]["ranking"].reverse()
    elif change == "weight":
        weights = actual[SMALL]["weights"]
        weights[next(iter(weights))] += 1e-8
    elif change == "score":
        actual[HUSKY]["scores"][0] = float("nan")
    elif change == "deadline":
        actual[HUSKY]["skipped_deadline"] = 4
    else:
        actual["model_sha256"] = "wrong"
    with pytest.raises(ValueError):
        strategy.compare(expected, actual)


def test_ledger_cannot_be_reused_for_replay(tmp_path):
    with closing(PortfolioLedger(tmp_path / "old.sqlite")) as db:
        db.create_portfolio("synthetic", SMALL, 1000, strategy.DAY)
        with pytest.raises(ValueError, match="new ledger"):
            strategy.replay(db, strategy.fixture_model())


def test_archived_kiri_run(tmp_path):
    evidence = Path(__file__).resolve().parents[1] / "docs/trading/examples/d18/kiri"

    def read(name):
        return json.loads((evidence / name).read_bytes())

    x86, arm = read("x86.json"), read("arm64.json")
    assert len(x86["timings"]) == len(arm["timings"]) == 5
    assert arm["platform"] == read("deps.json")["checks"]
    assert all(arm["platform"][k] for k in ("arm64", "debian_13", "python_312"))
    strategy.compare(x86["decisions"], arm["decisions"])
    replayed = service.seed(tmp_path, evidence)
    recorded = read("seed.json")
    for key in ("reference_sha256", "balances"):
        assert replayed[key] == recorded[key]
    report = service.check(tmp_path, evidence)
    assert report.mode == read("sim.json")["mode"] == "emergency_stop"
    assert (evidence / "restart.txt").read_text().count(recorded["ledger_sha256"]) == 2
    events = [json.loads(row) for row in (evidence / "alerts.jsonl").read_text().splitlines()]
    assert [(e["action"], e["code"]) for e in events] == [
        ("alert", "instance_stopped_emergency_stop"), ("alert", "instance_stopped_emergency_stop"),
        ("alert", "stopped_emergency_stop"), ("alert", "stale"), ("recovery", "stale")]
    terminals = read("bridge.json")["terminals"]
    assert terminals["sim"]["orders"] == terminals["live"]["orders"] == 0
    recovery = read("recovery.json")
    executor, watcher = recovery["processes"]
    assert executor["network"] == watcher["network"] == "none"
    assert executor["restart_count"] == 1 and executor["exit"] == 0 and executor["status"] == "exited"
    assert watcher["restart_count"] == 0 and watcher["status"] == "running"
    close = recovery["close"]
    assert close["reference"] == recorded["reference_sha256"]
    assert close["mode"] == "emergency_stop" and close["pending_after"] == 0
    assert close["accepted"] == sum(w["filled"] for w in replayed["balances"].values())
    for key, balance in replayed["balances"].items():
        assert balance.items() <= close["balances"][key].items()
    for source, code in [("alerts", "unknown_orders"), ("linux_watch", "stale")]:
        assert [e["action"] for e in recovery[source] if e["code"] == code] == ["alert", "recovery"]


@pytest.mark.parametrize("env,host", [("sim", "192.168.0.200"), ("live", "192.168.0.100"),
                                      ("sim", "192.168.2.200"), ("live", "192.168.2.200")])
def test_no_crossed_or_management_endpoint(env, host):
    config = service.load_manifest(service.MANIFEST)
    raw = config.model_dump()
    raw[env]["qmt_host"] = host
    with pytest.raises(ValueError, match="qmt_host"):
        type(config).model_validate(raw)


@pytest.mark.skipif(not shutil.which("valkey-server"), reason="local Valkey executable unavailable")
def test_two_synthetic_acl_queues():
    # No TCP listener. Keep the socket name below the Unix socket path limit.
    with TemporaryDirectory() as directory, subprocess.Popen(
        ["valkey-server", "--port", "0", "--unixsocket", "vk.sock", "--dir", directory,
         "--save", "", "--appendonly", "no"], cwd=directory, stdout=subprocess.DEVNULL,
    ) as server:
        try:
            path = Path(directory) / "vk.sock"
            for _ in range(100):
                if path.is_socket():
                    break
                time.sleep(.02)

            def client(username=None, password=None):
                return valkey.Valkey(unix_socket_path=str(path), username=username, password=password,
                                     protocol=2, socket_timeout=8)

            with client() as admin:
                result = bridge_drill.exercise(admin, client)
                assert result["skew"] == "blocked_then_recovered"
                assert {env: row["orders"] for env, row in result["terminals"].items()} == {"sim": 0, "live": 0}
                assert len(result["ping_ms"]) == 10
                assert admin.dbsize() == 0 and admin.acl_users() == ["default"]
        finally:
            server.terminate()
