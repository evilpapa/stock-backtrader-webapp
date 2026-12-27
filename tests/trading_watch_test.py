"""D16 watcher tests use synthetic summaries, tmp_path state and a fake local notifier only."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import trading_watch as watch

NOW = datetime.fromisoformat("2026-12-23T10:00:00+08:00")


def make_summary(**overrides) -> dict:
    payload = {
        "schema_version": 1,
        "environment": "sim",
        "account_alias": "paper-main",
        "collected_at": (NOW - timedelta(seconds=5)).isoformat(),
        "mode": "normal",
        "revision": 3,
        "policy_version": 2,
        "authorization_window": "current",
        "unresolved": 0,
        "unknown": 0,
        "instances": [{
            "instance_id": "small",
            "strategy_id": "small-cap",
            "release": "r1",
            "mode": "normal",
            "ledger_day": "2026-12-23",
            "positions": 1,
            "pending": 0,
        }],
        "events": [],
    }
    payload.update(overrides)
    return payload


def event(identifier: int, kind: str, rule: str = "max_orders", instance: str | None = "small") -> dict:
    return {
        "id": identifier,
        "at": (NOW - timedelta(seconds=1)).isoformat(),
        "kind": kind,
        "instance": instance,
        "rule": rule,
    }


def make_instance(instance_id: str, mode: str = "normal") -> dict:
    return {
        "instance_id": instance_id,
        "strategy_id": "small-cap",
        "release": "r1",
        "mode": mode,
        "ledger_day": "2026-12-23",
        "positions": 1,
        "pending": 0,
    }


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "_now", lambda: NOW)
    summary = tmp_path / "summary.json"
    state = tmp_path / "state.json"
    log = tmp_path / "notifications.jsonl"
    notifier = tmp_path / "fake notify.py"
    notifier.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys, time\n"
        f"log = pathlib.Path({json.dumps(str(log))})\n"
        "fail = log.with_name('fail')\n"
        "slow = log.with_name('slow')\n"
        "data = sys.stdin.read()\n"
        "print('FAKE-NOTIFIER-STDOUT-SECRET')\n"
        "print('FAKE-NOTIFIER-STDERR-SECRET', file=sys.stderr)\n"
        "if slow.exists():\n"
        "    time.sleep(3)\n"
        "if fail.exists():\n"
        "    sys.exit(7)\n"
        "payload = json.loads(data)\n"
        "with log.open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(payload, sort_keys=True) + '\\n')\n",
        encoding="utf-8",
    )
    notifier.chmod(0o755)

    def write(payload=None, **overrides):
        summary.write_text(json.dumps(make_summary(**overrides) if payload is None else payload),
                           encoding="utf-8")
        return summary

    def cli(*extra: str) -> list[str]:
        return [
            "--summary", str(summary),
            "--environment", "sim",
            "--account-alias", "paper-main",
            "--state", str(state),
            "--notifier", str(notifier),
            "--max-age-seconds", "60",
            "--timeout-seconds", "2",
            *extra,
        ]

    def notifications() -> list[dict]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]

    yield SimpleNamespace(
        tmp_path=tmp_path,
        summary=summary,
        state=state,
        notifier=notifier,
        log=log,
        write=write,
        cli=cli,
        notifications=notifications,
        fail=tmp_path / "fail",
        slow=tmp_path / "slow",
    )


def test_fresh_summary_does_not_notify_or_echo_notifier_output(case, capsys):
    case.write()
    assert watch.main(case.cli()) == 0
    assert case.notifications() == []
    captured = capsys.readouterr()
    assert "FAKE-NOTIFIER" not in captured.out
    assert "FAKE-NOTIFIER" not in captured.err
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert state["active"] == {}
    assert state["pending"] == {}


@pytest.mark.parametrize(
    ("scenario", "code"),
    [
        ("missing", "summary_missing"),
        ("corrupt", "summary_corrupt"),
        ("identity", "identity_mismatch"),
        ("future", "future_time"),
        ("stale", "stale"),
    ],
)
def test_availability_and_time_conditions_alert(case, scenario, code):
    if scenario == "missing":
        pass
    elif scenario == "corrupt":
        case.summary.write_text("{broken", encoding="utf-8")
    elif scenario == "identity":
        case.write(environment="live")
    elif scenario == "future":
        case.write(collected_at=(NOW + timedelta(seconds=5)).isoformat())
    else:
        case.write(collected_at=(NOW - timedelta(seconds=61)).isoformat())
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert [item["action"] for item in sent] == ["alert"]
    assert [item["code"] for item in sent] == [code]
    assert sent[0]["severity"] == "critical"
    assert sent[0]["source"] == "trading_watch"
    assert sent[0]["environment"] == "sim"
    assert sent[0]["account_alias"] == "paper-main"
    assert set(sent[0]) == {
        "schema_version", "source", "action", "code", "severity", "at",
        "watched_at", "environment", "account_alias", "event", "detail",
    }
    assert "instances" not in sent[0]


def test_stopped_unknown_and_risk_events_alert(case):
    case.write(
        mode="paused",
        unknown=2,
        events=[
            event(1, "denied"),
            event(2, "control_rejected", rule="policy"),
            event(3, "control"),
        ],
    )
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert sorted(item["code"] for item in sent) == [
        "control_rejected_event", "denied_event", "stopped_paused", "unknown_orders",
    ]
    by_code = {item["code"]: item for item in sent}
    assert by_code["unknown_orders"]["detail"] == {"unknown": 2}
    assert by_code["stopped_paused"]["detail"] == {"mode": "paused"}
    assert by_code["denied_event"]["detail"]["kind"] == "denied"
    assert by_code["denied_event"]["detail"]["rule"] == "max_orders"
    assert by_code["control_rejected_event"]["detail"]["rule"] == "policy"
    assert "control" not in {i["detail"].get("kind") for i in sent}

    case.write(
        mode="emergency_stop",
        events=[event(2, "control_rejected", rule="policy")],
    )
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    new = sent[4:]
    assert sorted((item["action"], item["code"]) for item in new) == [
        ("alert", "stopped_emergency_stop"),
        ("recovery", "stopped_paused"),
        ("recovery", "unknown_orders"),
    ]
    # Repeating the same summary must not send duplicates.
    assert watch.main(case.cli()) == 0
    assert len(case.notifications()) == len(sent)


def test_dedup_and_recovery_round_trip(case):
    case.write(collected_at=(NOW - timedelta(seconds=61)).isoformat())
    assert watch.main(case.cli()) == 0
    assert [(i["action"], i["code"]) for i in case.notifications()] == [("alert", "stale")]
    assert watch.main(case.cli()) == 0
    assert len(case.notifications()) == 1

    case.write()
    assert watch.main(case.cli()) == 0
    assert [(i["action"], i["code"]) for i in case.notifications()] == [
        ("alert", "stale"),
        ("recovery", "stale"),
    ]
    assert watch.main(case.cli()) == 0
    assert len(case.notifications()) == 2
    assert json.loads(case.state.read_text(encoding="utf-8"))["active"] == {}


def test_missing_summary_does_not_false_recover_content_conditions(case):
    case.write(mode="emergency_stop")
    assert watch.main(case.cli()) == 0
    assert [i["code"] for i in case.notifications()] == ["stopped_emergency_stop"]

    case.summary.unlink()
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert [(i["action"], i["code"]) for i in sent[1:]] == [("alert", "summary_missing")]
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert set(state["active"]) == {"stopped_emergency_stop", "summary_missing"}

    case.write()
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert sorted((i["action"], i["code"]) for i in sent[2:]) == [
        ("recovery", "stopped_emergency_stop"),
        ("recovery", "summary_missing"),
    ]


def test_delivery_failure_retries_without_losing_pending(case):
    case.write(collected_at=(NOW - timedelta(seconds=61)).isoformat())
    case.fail.write_text("fail", encoding="utf-8")
    assert watch.main(case.cli()) == 1
    assert case.notifications() == []
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert list(state["pending"]) == ["stale"]
    assert state["active"] == {}

    case.fail.unlink()
    assert watch.main(case.cli()) == 0
    assert [(i["action"], i["code"]) for i in case.notifications()] == [("alert", "stale")]
    assert watch.main(case.cli()) == 0
    assert len(case.notifications()) == 1


def test_notifier_timeout_returns_nonzero_and_keeps_pending(case):
    case.write(mode="paused")
    case.slow.write_text("slow", encoding="utf-8")
    assert watch.main(case.cli("--timeout-seconds", "0.2")) == 1
    assert case.notifications() == []
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert list(state["pending"]) == ["stopped_paused"]

    case.slow.unlink()
    assert watch.main(case.cli("--timeout-seconds", "0.2")) == 0
    assert [(i["action"], i["code"]) for i in case.notifications()] == [
        ("alert", "stopped_paused"),
    ]


def test_recovery_delivery_is_retried(case):
    case.write(mode="paused")
    assert watch.main(case.cli()) == 0
    case.write()
    case.fail.write_text("fail", encoding="utf-8")
    assert watch.main(case.cli()) == 1
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert state["active"].keys() == {"stopped_paused"}
    assert state["pending"]["stopped_paused"]["action"] == "recovery"

    case.fail.unlink()
    assert watch.main(case.cli()) == 0
    assert [(i["action"], i["code"]) for i in case.notifications()] == [
        ("alert", "stopped_paused"),
        ("recovery", "stopped_paused"),
    ]
    assert json.loads(case.state.read_text(encoding="utf-8"))["active"] == {}


def test_events_are_delivered_once_each(case):
    case.write(events=[event(1, "denied"), event(2, "control_rejected")])
    assert watch.main(case.cli()) == 0
    assert sorted(i["code"] for i in case.notifications()) == [
        "control_rejected_event", "denied_event",
    ]
    assert watch.main(case.cli()) == 0
    assert len(case.notifications()) == 2

    case.write(events=[event(1, "denied"), event(4, "denied", rule="limit")])
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert len(sent) == 3
    assert [(i["action"], i["code"]) for i in sent[2:]] == [("alert", "denied_event")]
    assert sent[2]["detail"]["rule"] == "limit"
    # Events leaving the summary window are not turned into recovery messages.
    case.write()
    assert watch.main(case.cli()) == 0
    assert len(case.notifications()) == 3


def test_invalid_notifier_and_corrupt_state_fail_without_sending(case, capsys):
    case.write()
    with pytest.raises(SystemExit) as excinfo:
        watch.main([
            "--summary", str(case.summary),
            "--environment", "sim",
            "--account-alias", "paper-main",
            "--state", str(case.state),
            "--notifier", "relative-notifier",
            "--max-age-seconds", "60",
        ])
    assert excinfo.value.code == 2

    nonexec = case.tmp_path / "not-executable"
    nonexec.write_text("#!/bin/sh\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        watch.main([
            "--summary", str(case.summary),
            "--environment", "sim",
            "--account-alias", "paper-main",
            "--state", str(case.state),
            "--notifier", str(nonexec),
            "--max-age-seconds", "60",
        ])

    case.state.write_text("not-json", encoding="utf-8")
    assert watch.main(case.cli()) == 1
    assert case.notifications() == []
    captured = capsys.readouterr()
    assert "invalid watcher state" in captured.err
    assert str(case.state) not in captured.err


def test_busy_state_lock_returns_nonzero(tmp_path, monkeypatch):
    import fcntl

    monkeypatch.setattr(watch, "_now", lambda: NOW)
    summary = tmp_path / "summary.json"
    summary.write_text(json.dumps(make_summary()), encoding="utf-8")
    state = tmp_path / "state.json"
    notifier = tmp_path / "notify"
    notifier.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    notifier.chmod(0o755)
    lock = state.with_name("state.json.lock")
    with lock.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert watch.main([
            "--summary", str(summary),
            "--environment", "sim",
            "--account-alias", "paper-main",
            "--state", str(state),
            "--notifier", str(notifier),
            "--max-age-seconds", "60",
        ]) == 1


@pytest.mark.parametrize("failed_first", [True, False])
def test_absent_instance_does_not_clear_stop_or_retry(case, failed_first):
    case.write(instances=[make_instance("husky", "emergency_stop")])
    fail = case.state.with_name("fail")
    if failed_first:
        fail.touch()
    assert watch.main(case.cli()) == int(failed_first)
    fail.unlink(missing_ok=True)
    case.write(instances=[make_instance("small")])
    assert watch.main(case.cli()) == 0
    assert [item["action"] for item in case.notifications()] == ["alert"]
    case.write(instances=[make_instance("husky")])
    assert watch.main(case.cli()) == 0
    assert [item["action"] for item in case.notifications()] == ["alert", "recovery"]


def test_capacity_error_preserves_readable_state(case, monkeypatch):
    case.write()
    assert watch.main(case.cli()) == 0
    before = case.state.read_bytes()
    monkeypatch.setattr(watch, "MAX_STATE_BYTES", len(before))
    case.write(unknown=1)
    assert watch.main(case.cli()) == 1
    assert case.state.read_bytes() == before
    assert not case.notifications()


def test_instance_stop_alerts_and_recovers(case):
    case.write(instances=[
        make_instance("small", "paused"),
        make_instance("husky", "emergency_stop"),
        make_instance("other", "sell_only"),
    ])
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert sorted(item["code"] for item in sent) == [
        "instance_stopped_emergency_stop", "instance_stopped_paused",
    ]
    by_code = {item["code"]: item for item in sent}
    assert by_code["instance_stopped_paused"]["detail"] == {
        "instance_id": "small", "mode": "paused",
    }
    assert by_code["instance_stopped_emergency_stop"]["detail"] == {
        "instance_id": "husky", "mode": "emergency_stop",
    }
    assert watch.main(case.cli()) == 0
    assert len(case.notifications()) == 2

    case.write(instances=[make_instance("small"), make_instance("husky")])
    assert watch.main(case.cli()) == 0
    assert sorted((i["action"], i["code"]) for i in case.notifications()[2:]) == [
        ("recovery", "instance_stopped_emergency_stop"),
        ("recovery", "instance_stopped_paused"),
    ]
    assert json.loads(case.state.read_text(encoding="utf-8"))["active"] == {}


def test_state_is_bound_to_environment_and_alias(case, capsys):
    case.write()
    assert watch.main(case.cli()) == 0
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert (state["environment"], state["account_alias"]) == ("sim", "paper-main")

    case.write(environment="live", account_alias="other-main")
    args = [
        "--summary", str(case.summary),
        "--environment", "live",
        "--account-alias", "other-main",
        "--state", str(case.state),
        "--notifier", str(case.notifier),
        "--max-age-seconds", "60",
    ]
    assert watch.main(args) == 1
    captured = capsys.readouterr()
    assert "state identity mismatch" in captured.err
    assert "'sim'" not in captured.err and "paper-main" not in captured.err
    assert case.notifications() == []
    assert json.loads(case.state.read_text(encoding="utf-8"))["account_alias"] == "paper-main"

    case.write(account_alias="other-main")
    assert watch.main([
        "--summary", str(case.summary),
        "--environment", "sim",
        "--account-alias", "other-main",
        "--state", str(case.state),
        "--notifier", str(case.notifier),
        "--max-age-seconds", "60",
    ]) == 1
    assert case.notifications() == []


def test_conflicting_paths_are_rejected(case):
    case.write()
    for override in (
        ["--state", str(case.summary)],
        ["--summary", str(case.notifier)],
        ["--state", str(case.notifier)],
        ["--summary", str(case.tmp_path / "state.json.lock")],
    ):
        with pytest.raises(SystemExit) as excinfo:
            watch.main(case.cli(*override))
        assert excinfo.value.code == 2
    assert case.notifications() == []


@pytest.mark.parametrize("value", ["inf", "-inf", "nan", "0", "-1"])
def test_timeout_must_be_finite_and_positive(case, value):
    case.write()
    with pytest.raises(SystemExit) as excinfo:
        watch.main(case.cli("--timeout-seconds", value))
    assert excinfo.value.code == 2
    assert case.notifications() == []


@pytest.mark.parametrize("unavailable", ["missing", "stale"])
def test_unusable_summary_keeps_pending_and_never_recovers(case, unavailable):
    case.write(mode="paused")
    case.fail.write_text("fail", encoding="utf-8")
    assert watch.main(case.cli()) == 1
    assert case.notifications() == []

    case.fail.unlink()
    if unavailable == "missing":
        case.summary.unlink()
        availability_code = "summary_missing"
    else:
        case.write(collected_at=(NOW - timedelta(seconds=61)).isoformat())
        availability_code = "stale"
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert sorted((item["action"], item["code"]) for item in sent) == sorted([
        ("alert", "stopped_paused"),
        ("alert", availability_code),
    ])
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert set(state["active"]) == {"stopped_paused", availability_code}
    assert state["pending"] == {}

    assert watch.main(case.cli()) == 0
    assert len(case.notifications()) == 2

    case.write()
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert sorted((item["action"], item["code"]) for item in sent[2:]) == sorted([
        ("recovery", "stopped_paused"),
        ("recovery", availability_code),
    ])
    assert json.loads(case.state.read_text(encoding="utf-8"))["active"] == {}


def test_pending_recovery_is_deferred_until_fresh_valid_summary(case):
    case.write(mode="paused")
    assert watch.main(case.cli()) == 0
    assert [(i["action"], i["code"]) for i in case.notifications()] == [
        ("alert", "stopped_paused"),
    ]

    case.write()
    case.fail.write_text("fail", encoding="utf-8")
    assert watch.main(case.cli()) == 1
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert state["pending"]["stopped_paused"]["action"] == "recovery"
    case.fail.unlink()

    case.write(collected_at=(NOW - timedelta(seconds=61)).isoformat())
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert [(i["action"], i["code"]) for i in sent[1:]] == [("alert", "stale")]
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert state["pending"]["stopped_paused"]["action"] == "recovery"
    assert "stopped_paused" in state["active"]

    case.summary.unlink()
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert [(i["action"], i["code"]) for i in sent[2:]] == [("alert", "summary_missing")]
    state = json.loads(case.state.read_text(encoding="utf-8"))
    assert state["pending"]["stopped_paused"]["action"] == "recovery"
    assert "stopped_paused" in state["active"]

    case.write()
    assert watch.main(case.cli()) == 0
    sent = case.notifications()
    assert sorted((i["action"], i["code"]) for i in sent[3:]) == [
        ("recovery", "stale"),
        ("recovery", "stopped_paused"),
        ("recovery", "summary_missing"),
    ]
    assert json.loads(case.state.read_text(encoding="utf-8"))["active"] == {}
