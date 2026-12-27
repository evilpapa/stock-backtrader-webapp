"""D16 host isolation. Synthetic registries, SQLite wallets and a local recording notifier."""
import hashlib
import json
import io
import subprocess
import sys
import tomllib
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts import trading_receive, trading_watch
from src.broker_contracts import OrderRequest
from src.monitor_summary import read_summary
from src.trading import operations as ops, risk
from src.trading.deployment import SMALL, load_manifest
from src.trading.portfolio import PortfolioLedger

NOW = datetime.fromisoformat("2026-12-23T10:00:00+08:00")
DAY = "2026-12-23"
CONFIG = Path(__file__).resolve().parents[1] / "deploy/trading"
ACCOUNT = "private-fake-10086"
TOKEN = "ab" * 32
ADMIN = "cd" * 32
REASON = "operator private message"


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture
def case(tmp_path, monkeypatch, request):
    env = getattr(request, "param", "sim")
    monkeypatch.setattr(ops, "_now", lambda: NOW)
    monkeypatch.setattr(risk, "_now", lambda: NOW)
    root = tmp_path / "execution"
    manifest = load_manifest(CONFIG / "instances.example.toml")
    alias = getattr(manifest, env).account_alias
    ledger = manifest.account_ledger(root, env)
    profile = dict(environment=env, account_id=ACCOUNT, **getattr(manifest, env).model_dump())
    instances = {item.instance_id: item.model_dump() for item in manifest.instances
                 if item.role == ("stable" if env == "sim" else "production")}
    operators = dict(duty=dict(token_sha256=digest(TOKEN), role="stop"),
                     supervisor=dict(token_sha256=digest(ADMIN), role="manage"))
    host = ops.ControlHost(root=str(root), environment=env, account_alias=alias, operators=operators)
    with closing(PortfolioLedger(ledger)) as db:
        registry = ledger.with_name("bindings.json")
        registry.write_text(json.dumps(dict(profile=profile, instances=instances)))
        book = risk.RiskBook(db, ACCOUNT)
        if env == "sim":
            for item in instances.values():
                db.create_portfolio(ACCOUNT, item["strategy_id"], item["capital_yuan"], DAY)
            policy = tomllib.loads((CONFIG / "risk.example.toml").read_text())
            policy["account"]["buy"] = policy["instances"]["sim-small"]["buy"] = True
            book.change(policy=risk.Policy.model_validate(policy), operator="duty", reason=REASON, revision=0)
        yield SimpleNamespace(db=db, book=book, host=host, registry=registry, export=tmp_path / "export",
                              ledger=ledger, tmp=tmp_path, alias=alias, env=env)


def message(case, **updates):
    raw = dict(environment=case.env, account_alias=case.alias, operator="duty", token=TOKEN,
               action="emergency_stop", reason=REASON, request_id=uuid4().hex, issued_at=NOW.isoformat())
    return json.dumps({**raw, **updates}).encode()


def reserve(c):
    order = OrderRequest("privateIntent", ACCOUNT, SMALL, "mock", "000001.SZ", "buy", 100, 10., DAY)
    c.db.reserve(order, dispatch=True, snapshot=dict(account_id=ACCOUNT, cash=2e6, frozen_cash=0.,
                                                    orders=[], positions=[]))


@pytest.mark.parametrize("case", ["sim", "live"], indirect=True)
def test_no_web_needed_for_stop_and_monitor(case, monkeypatch):
    c = case
    assert not (c.tmp / "web").exists()
    with c.db.account_command(ACCOUNT):
        result = ops.control(c.host, message(c))
    assert result["accepted"]
    with closing(PortfolioLedger(c.ledger, existing_only=True)) as another:
        assert risk.RiskBook(another, ACCOUNT).state()["mode"] == "emergency_stop"
    if c.env == "sim":
        with pytest.raises(risk.RiskDenied, match="emergency_stop"):
            reserve(c)
    else:
        # Accepting a synthetic live stop cannot expand the D14 dispatch allowlist.
        with pytest.raises(ValueError, match="simulation"):
            risk.bindings(c.ledger)
    summary = ops.publish(c.host, c.export)
    path = c.export / f"{c.env}.json"
    assert summary == read_summary(path, environment=c.env, account_alias=c.alias)
    assert summary.mode == "emergency_stop" and summary.revision == result["revision"]
    assert all(i.mode == "emergency_stop" for i in summary.instances)
    assert all((i.positions is None) == (c.env == "live") for i in summary.instances)
    assert summary.authorization_window == ("current" if c.env == "sim" else "missing")
    for private in (ACCOUNT, TOKEN, REASON, "duty", "privateIntent", "000001.SZ", "broker_id"):
        assert private not in path.read_text()
    assert any(event.rule == "emergency_stop" for event in summary.events)
    assert c.book.state()["reason"] == REASON
    assert TOKEN not in json.dumps(c.book.status())
    assert path.stat().st_mode & 0o077 == 0
    receiver = c.tmp / "recorder"
    receiver.write_text("#!/bin/sh\ncat >> " + str(c.tmp / "received") + "\n")
    receiver.chmod(0o700)
    monkeypatch.setattr(trading_watch, "_now", lambda: NOW)
    cmd = ["--summary", str(path), "--state", str(c.tmp / "observer/state.json"),
           "--account-alias", c.alias, "--environment", c.env, "--max-age-seconds", "120",
           "--notifier", str(receiver)]
    assert trading_watch.main(cmd) == 0
    assert "stopped_emergency_stop" in (c.tmp / "received").read_text()
    monkeypatch.setattr(trading_watch, "_now", lambda: NOW + timedelta(seconds=121))
    assert trading_watch.main(cmd) == 0
    assert "stale" in (c.tmp / "received").read_text()
    assert "recovery" not in (c.tmp / "received").read_text()


@pytest.mark.parametrize("updates,rule", [
    (dict(token="ef"*32), "unauthenticated"), (dict(operator="other"), "unauthenticated"),
    (dict(account_alias="different"), "wrong_target"), (dict(environment="live"), "wrong_target"),
    (dict(instance="unknown"), "unknown_instance"), (dict(reason="   "), "bad_request"),
    (dict(issued_at=(NOW - timedelta(seconds=121)).isoformat()), "expired_request"),
    (dict(issued_at=(NOW + timedelta(seconds=1)).isoformat()), "expired_request"),
    (dict(action="normal", revision=1), "insufficient_role"),
    (dict(action="paused"), "stale_revision"), (dict(action="paused", revision=0), "stale_revision"),
    (dict(action="buy"), "bad_request"), (dict(action="install"), "bad_request"),
    (dict(action="cancel"), "bad_request"), (dict(action="liquidate"), "bad_request"),
    (dict(allow_buy=True), "bad_request"), (dict(issued_at=DAY), "bad_request"),
])
def test_denied_attempt_is_audited_without_changing_state(case, updates, rule):
    before = case.book.state()
    assert ops.control(case.host, message(case, **updates)) == dict(accepted=False, rule=rule)
    assert case.book.state() == before
    audit = case.book.status()["recent"][0]
    assert audit["kind"] == "control_rejected" and audit["detail"]["rule"] == rule
    assert TOKEN not in json.dumps(audit)
    assert ops.collect(case.host).events[0].rule == rule


@pytest.mark.parametrize("payload", [b"", b"not-json", b"X"*4097, b'{"token":"bad"}'])
def test_malformed_request(case, payload):
    assert not ops.control(case.host, payload)["accepted"]
    assert ops.collect(case.host).events[0].rule == "bad_request"


def test_replay_downgrade_and_explicit_recovery(case):
    request = message(case, instance="sim-small")
    revision = ops.control(case.host, request)["revision"]
    assert ops.control(case.host, request)["rule"] == "replay"
    summary = ops.collect(case.host)
    assert summary.mode == "normal"
    assert {i.instance_id: i.mode for i in summary.instances} == {
        "sim-husky": "normal", "sim-small": "emergency_stop"}
    downgrade = dict(action="paused", instance="sim-small", revision=revision)
    assert ops.control(case.host, message(case, **downgrade))["rule"] == "insufficient_role"
    restore = dict(action="normal", instance="sim-small", revision=revision, operator="supervisor", token=ADMIN)
    assert ops.control(case.host, message(case, **restore))["accepted"]
    assert ops.control(case.host, message(case, **restore))["rule"] == "stale_revision"
    assert case.book.state()["overrides"]["sim-small"] == "normal"
    assert ops.control(case.host, request)["rule"] == "replay"


def test_control_does_not_clear_unresolved_or_allow_early_recovery(case):
    reserve(case)
    free = case.db.available_cash(ACCOUNT, SMALL)
    revision = ops.control(case.host, message(case))["revision"]
    assert ops.collect(case.host).unknown == 1
    assert ops.collect(case.host).unresolved == 1
    result = ops.control(case.host, message(case, action="normal", operator="supervisor", token=ADMIN, revision=revision))
    assert result["rule"] == "pending_review"
    assert case.db.available_cash(ACCOUNT, SMALL) == free
    assert case.db.order("privateIntent")["status"] == "sending"
    assert not case.db.cancellation("privateIntent")


def test_snapshot_retained_and_no_write_on_bad_binding(case):
    before = case.db._db.total_changes
    ops.publish(case.host, case.export)
    assert case.db._db.total_changes == before
    path = case.export / "sim.json"
    original = path.read_bytes()
    data = json.loads(case.registry.read_text())
    data["profile"]["account_id"] = "different"
    case.registry.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="foreign"):
        ops.publish(case.host, case.export)
    assert original == path.read_bytes()


@pytest.mark.parametrize("failure", ["fsync", "replace"])
def test_mount_publish_failure_keeps_private_previous_file(case, monkeypatch, failure):
    import os
    from src.monitor_summary import store_summary

    previous = ops.publish(case.host, case.export)
    target = case.export / "sim.json"
    original = target.read_bytes()
    update = previous.model_copy(update={"collected_at": NOW + timedelta(seconds=1)})

    def interrupt(*args):
        assert all(p.is_file() for p in case.export.iterdir())
        raise OSError("interrupted publication")

    with monkeypatch.context() as fault:
        fault.setattr(os, failure, interrupt)
        with pytest.raises(OSError, match="interrupted publication"):
            store_summary(case.export, update)
    assert list(case.export.iterdir()) == [target]
    assert target.read_bytes() == original
    store_summary(case.export, update)
    assert target.stat().st_mode & 0o777 == 0o600
    assert read_summary(target, environment=case.env, account_alias=case.alias) == update


def test_missing_ledger_never_reinitialized(case):
    missing = case.host.model_copy(update={"account_alias": "missing"})
    for action in (lambda: ops.control(missing, message(case)), lambda: ops.collect(missing)):
        with pytest.raises(ValueError):
            action()
    assert not (case.ledger.parent.parent / "missing").exists()


def test_unknown_private_detail_never_published(case):
    with case.db.transaction():
        for i in range(25):
            case.book._append("denied", dict(instance="secret", rule="internal", intents=[ACCOUNT]), NOW)
        for i in range(30):
            case.book._append("order", dict(intent=ACCOUNT), NOW)
    summary = ops.collect(case.host)
    assert len(summary.events) == 20
    assert all(e.instance is None and e.rule == "other" for e in summary.events)
    assert ACCOUNT not in summary.model_dump_json()


def test_private_cli_separation(case):
    config = case.tmp / "private.toml"
    config.write_text(f'root="{case.host.root}"\nenvironment="sim"\naccount_alias="{case.alias}"\n'
                      f'[operators.duty]\nrole="stop"\ntoken_sha256="{digest(TOKEN)}"\n')
    cmd = [sys.executable, "-m", "scripts.trading_monitor", "control", "--config", str(config)]
    payload = message(case, issued_at=datetime.now().astimezone().isoformat())
    config.chmod(0o644)
    assert subprocess.run(cmd, input=payload, capture_output=True, timeout=20).returncode == 1
    config.chmod(0o600)
    result = subprocess.run(cmd, input=payload, capture_output=True, timeout=20)
    assert result.returncode == 0 and json.loads(result.stdout)["accepted"]
    assert TOKEN.encode() not in result.stdout + result.stderr
    assert case.book.state()["mode"] == "emergency_stop"


def test_receiver_preserves_last_identity_and_original_timestamp(case, monkeypatch):
    summary = ops.collect(case.host)
    destination = case.tmp / "independent"
    path = destination / "sim.json"
    args = ["--environment", "sim", "--account-alias", case.alias, "--output", str(destination)]
    at = datetime.now().astimezone() - timedelta(seconds=200)
    valid = summary.model_copy(update={"collected_at": at})

    def receive(raw):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
        return trading_receive.main(args)

    assert receive(valid.model_dump_json().encode()) == 0
    assert read_summary(path, environment="sim", account_alias=case.alias) == valid
    assert valid.is_stale(datetime.now().astimezone(), 120)
    old = path.read_bytes()
    for change in [dict(account_alias="other"), dict(environment="live"),
                   dict(collected_at=at - timedelta(seconds=1)),
                   dict(collected_at=at + timedelta(seconds=1), revision=0),
                   dict(collected_at=at + timedelta(days=1)), dict(account_id=ACCOUNT)]:
        assert receive(json.dumps({**valid.model_dump(mode="json"), **change}, default=datetime.isoformat).encode()) == 1
        assert path.read_bytes() == old
    assert receive(b"x"*131073) == 1
    assert path.read_bytes() == old


def test_monitor_route_shows_published_data_without_other_page_io(case, monkeypatch):
    from streamlit.testing.v1 import AppTest

    ops.publish(case.host, case.export)
    monkeypatch.setenv("QUANT_MONITOR_DIR", str(case.export))
    monkeypatch.setenv("QUANT_MONITOR_SIM_ALIAS", case.alias)
    monkeypatch.delenv("QUANT_MONITOR_LIVE_ALIAS", raising=False)
    page = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=20)
    page.session_state["app_page"] = "交易监控"
    page.run()
    assert not page.exception
    assert page.segmented_control(key="app_page").value == "交易监控"
    assert any(m.value == case.alias for m in page.metric)
    assert not page.button and not page.text_input
