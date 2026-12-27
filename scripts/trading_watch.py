"""Single-shot independent watcher for a local desensitized trading summary.

Runs from an independent host timer. Reads only a local summary copy and a
local watcher state file, evaluates alerts and recoveries, and delivers them
to an explicitly configured absolute-path local notifier without a shell.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.monitor_summary import Summary, read_summary

STATE_VERSION = 2
MAX_STATE_BYTES = 262144
MAX_EVENT_MEMORY = 512
ALIAS_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

AVAILABILITY_CODES = ("summary_missing", "summary_corrupt", "identity_mismatch")
STOPPED_MODES = {"paused": "warning", "emergency_stop": "critical"}
EVENT_KINDS = {
    "denied": ("denied_event", "warning"),
    "control_rejected": ("control_rejected_event", "critical"),
}
PERSISTENT_CODES = frozenset({
    *AVAILABILITY_CODES,
    "future_time",
    "stale",
    "stopped_paused",
    "stopped_emergency_stop",
    "unknown_orders",
})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _condition(code: str, severity: str, observed: dict) -> dict:
    return {"code": code, "severity": severity, "observed": observed}


def _event_key(event) -> str:
    instance = event.instance if event.instance is not None else "-"
    return f"event:{event.kind}:{event.id}:{event.at.isoformat()}:{instance}:{event.rule}"


def evaluate(
    summary_path: Path,
    *,
    state: dict,
    environment: str,
    account_alias: str,
    max_age_seconds: int,
    now: datetime,
) -> tuple[dict, dict, bool]:
    """Return persistent conditions, event conditions and summary usability."""
    try:
        summary: Summary = read_summary(
            summary_path, environment=environment, account_alias=account_alias
        )
    except (OSError, ValueError) as exc:
        message = str(exc)
        if isinstance(exc, OSError) or message == "summary unavailable":
            code = "summary_missing"
        elif message == "wrong monitoring identity":
            code = "identity_mismatch"
        else:
            code = "summary_corrupt"
        return {code: _condition(code, "critical", {})}, {}, False

    persistent: dict[str, dict] = {}
    if summary.collected_at > now:
        persistent["future_time"] = _condition(
            "future_time", "critical", {"collected_at": summary.collected_at.isoformat()}
        )
        return persistent, {}, False
    if summary.is_stale(now, max_age_seconds):
        age = max(0, int(now.timestamp() - summary.collected_at.timestamp()))
        persistent["stale"] = _condition(
            "stale",
            "critical",
            {"age_seconds": age, "max_age_seconds": max_age_seconds},
        )
        return persistent, {}, False

    events: dict[str, dict] = {}
    if summary.mode in STOPPED_MODES:
        code = f"stopped_{summary.mode}"
        persistent[code] = _condition(
            code, STOPPED_MODES[summary.mode], {"mode": summary.mode}
        )
    for instance in summary.instances:
        if instance.mode in STOPPED_MODES:
            code = f"instance_stopped_{instance.mode}"
            key = f"{code}:{instance.instance_id}"
            persistent[key] = _condition(
                code,
                STOPPED_MODES[instance.mode],
                {"instance_id": instance.instance_id, "mode": instance.mode},
            )
    # An omitted instance gives no evidence that a previous stop was lifted.
    present = {instance.instance_id for instance in summary.instances}
    for records in (state["active"], state["pending"]):
        for key, item in records.items():
            if key.startswith("instance_stopped_") and item["observed"].get("instance_id") not in present:
                persistent[key] = _condition(item["code"], item["severity"], item["observed"])
    if summary.unknown > 0:
        persistent["unknown_orders"] = _condition(
            "unknown_orders", "warning", {"unknown": summary.unknown}
        )
    for event in summary.events:
        if event.kind not in EVENT_KINDS:
            continue
        code, severity = EVENT_KINDS[event.kind]
        events[_event_key(event)] = _condition(
            code,
            severity,
            {
                "event_id": event.id,
                "kind": event.kind,
                "rule": event.rule,
                "instance": event.instance,
                "event_at": event.at.isoformat(),
            },
        )
    return persistent, events, True


def _empty_state(environment: str, account_alias: str) -> dict:
    return {
        "version": STATE_VERSION,
        "environment": environment,
        "account_alias": account_alias,
        "active": {},
        "pending": {},
        "events_seen": [],
    }


def _valid_timestamp(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _valid_active(entry) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("code"), str)
        and isinstance(entry.get("severity"), str)
        and isinstance(entry.get("observed"), dict)
        and _valid_timestamp(entry.get("at"))
    )


def _valid_pending(item) -> bool:
    return (
        _valid_active(item)
        and item.get("action") in {"alert", "recovery"}
        and isinstance(item.get("event"), bool)
    )


def load_state(path: Path, environment: str, account_alias: str) -> dict:
    try:
        if path.is_symlink():
            raise ValueError("invalid watcher state")
        if not path.exists():
            return _empty_state(environment, account_alias)
        if not path.is_file():
            raise ValueError("invalid watcher state")
        payload = path.read_bytes()
    except ValueError:
        raise
    except OSError:
        raise RuntimeError("state unavailable") from None
    if len(payload) > MAX_STATE_BYTES:
        raise ValueError("invalid watcher state")
    try:
        data = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("invalid watcher state") from None
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        raise ValueError("invalid watcher state")
    if (data.get("environment"), data.get("account_alias")) != (environment, account_alias):
        raise ValueError("state identity mismatch")
    active = data.get("active")
    pending = data.get("pending")
    seen = data.get("events_seen")
    if (
        not isinstance(active, dict)
        or not isinstance(pending, dict)
        or not isinstance(seen, list)
        or not all(isinstance(k, str) for k in active)
        or not all(isinstance(k, str) for k in pending)
        or not all(_valid_active(v) for v in active.values())
        or not all(_valid_pending(v) for v in pending.values())
        or not all(isinstance(v, str) for v in seen)
    ):
        raise ValueError("invalid watcher state")
    if len(seen) > MAX_EVENT_MEMORY:
        seen = seen[-MAX_EVENT_MEMORY:]
    return {
        "version": STATE_VERSION,
        "environment": environment,
        "account_alias": account_alias,
        "active": active,
        "pending": pending,
        "events_seen": seen,
    }


def save_state(path: Path, state: dict) -> None:
    try:
        parent = path.parent
        parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.is_dir():
            raise ValueError("invalid watcher state")
        descriptor, temporary = tempfile.mkstemp(
            dir=parent, prefix=f".{path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                if os.fstat(stream.fileno()).st_size > MAX_STATE_BYTES:
                    raise ValueError("watcher state capacity exceeded")
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
    except ValueError:
        raise
    except OSError:
        raise RuntimeError("state unavailable") from None


@contextmanager
def _lock(path: Path):
    lock_path = path.with_name(f"{path.name}.lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+", encoding="utf-8")
    except OSError:
        raise RuntimeError("state unavailable") from None
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("watcher busy") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def plan_pending(
    state: dict,
    persistent: dict[str, dict],
    events: dict[str, dict],
    usable: bool,
    now_iso: str,
) -> dict[str, dict]:
    active = state["active"]
    if not usable:
        # Unusable summaries cannot resolve risk conditions or discard retries.
        pending = {key: dict(item) for key, item in state["pending"].items()}
        for key, condition in persistent.items():
            if key in active or key in pending:
                continue
            pending[key] = {
                "action": "alert",
                "code": condition["code"],
                "severity": condition["severity"],
                "observed": condition["observed"],
                "at": now_iso,
                "event": False,
            }
        return pending
    pending: dict[str, dict] = {}
    for key, item in state["pending"].items():
        if item.get("event"):
            pending[key] = dict(item)
        elif item["action"] == "alert":
            if key in persistent:
                condition = persistent[key]
                pending[key] = {
                    **item,
                    "code": condition["code"],
                    "severity": condition["severity"],
                    "observed": condition["observed"],
                }
        elif item["action"] == "recovery":
            if key not in persistent:
                pending[key] = dict(item)
    for key, condition in persistent.items():
        if key in active or key in pending:
            continue
        pending[key] = {
            "action": "alert",
            "code": condition["code"],
            "severity": condition["severity"],
            "observed": condition["observed"],
            "at": now_iso,
            "event": False,
        }
    for key, item in active.items():
        if key in persistent or key in pending:
            continue
        pending[key] = {
            "action": "recovery",
            "code": item["code"],
            "severity": item["severity"],
            "observed": item["observed"],
            "at": now_iso,
            "event": False,
        }
    seen = set(state["events_seen"])
    for key, condition in events.items():
        if key in seen or key in pending:
            continue
        pending[key] = {
            "action": "alert",
            "code": condition["code"],
            "severity": condition["severity"],
            "observed": condition["observed"],
            "at": now_iso,
            "event": True,
        }
    return pending


def notification_payload(
    item: dict, *, environment: str, account_alias: str, watched_at: str
) -> dict:
    return {
        "schema_version": 1,
        "source": "trading_watch",
        "action": item["action"],
        "code": item["code"],
        "severity": item["severity"],
        "at": item["at"],
        "watched_at": watched_at,
        "environment": environment,
        "account_alias": account_alias,
        "event": item["event"],
        "detail": item["observed"],
    }


def deliver(notifier: Path, timeout: float, payload: dict) -> bool:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    try:
        completed = subprocess.run(
            [str(notifier)],
            input=data,
            text=True,
            encoding="utf-8",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _validate_notifier(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("notifier must be an executable absolute path")
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--summary", type=Path, required=True, help="本地脱敏摘要副本路径")
    parser.add_argument("--environment", choices=("sim", "live"), required=True, help="期望环境标识")
    parser.add_argument("--account-alias", required=True, help="期望账户别名")
    parser.add_argument("--state", type=Path, required=True, help="独立本地告警状态文件")
    parser.add_argument("--notifier", required=True, help="本机绝对路径可执行通知程序")
    parser.add_argument("--max-age-seconds", type=int, required=True, help="摘要最大允许时龄秒数")
    parser.add_argument("--timeout-seconds", type=float, default=10.0, help="单次通知超时秒数")
    args = parser.parse_args(argv)
    if not ALIAS_PATTERN.fullmatch(args.account_alias):
        parser.error("invalid account alias")
    if args.max_age_seconds <= 0:
        parser.error("max age seconds must be positive")
    if not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= 0:
        parser.error("timeout seconds must be finite and positive")
    try:
        notifier = _validate_notifier(args.notifier)
        paths = {
            "summary": args.summary.resolve(),
            "state": args.state.resolve(),
            "notifier": notifier.resolve(),
        }
        lock_path = args.state.with_name(f"{args.state.name}.lock").resolve()
        if len(set(paths.values())) != 3 or lock_path in {paths["summary"], paths["notifier"]}:
            parser.error("summary, state and notifier paths must be distinct")
    except OSError:
        parser.error("paths must be resolvable")
    except ValueError as exc:
        parser.error(str(exc))

    try:
        with _lock(args.state):
            state = load_state(args.state, args.environment, args.account_alias)
            now = _now()
            if now.utcoffset() is None:
                raise ValueError("invalid watcher clock")
            now_iso = now.isoformat()
            persistent, events, usable = evaluate(
                args.summary,
                state=state,
                environment=args.environment,
                account_alias=args.account_alias,
                max_age_seconds=args.max_age_seconds,
                now=now,
            )
            pending = plan_pending(state, persistent, events, usable, now_iso)
            state["pending"] = pending
            save_state(args.state, state)
            alerts = sorted({
                item["code"] for item in pending.values() if item["action"] == "alert"
            })
            recoveries = sorted({
                item["code"] for item in pending.values()
                if item["action"] == "recovery" and usable
            })
            delivered = 0
            failed = False
            for key in sorted(pending, key=lambda item: (pending[item]["at"], item)):
                item = state["pending"][key]
                if item["action"] == "recovery" and not usable:
                    continue
                payload = notification_payload(
                    item,
                    environment=args.environment,
                    account_alias=args.account_alias,
                    watched_at=now_iso,
                )
                if not deliver(notifier, args.timeout_seconds, payload):
                    failed = True
                    break
                state["pending"].pop(key)
                if item["action"] == "alert":
                    if item["event"]:
                        seen = state["events_seen"]
                        seen.append(key)
                        if len(seen) > MAX_EVENT_MEMORY:
                            del seen[:-MAX_EVENT_MEMORY]
                    else:
                        state["active"][key] = {
                            "code": item["code"],
                            "severity": item["severity"],
                            "observed": item["observed"],
                            "at": item["at"],
                        }
                else:
                    state["active"].pop(key, None)
                save_state(args.state, state)
                delivered += 1
            result = {
                "checked": True,
                "status": "delivery_failed" if failed else "ok",
                "delivered": delivered,
                "pending": len(state["pending"]),
                "alerts": alerts,
                "recoveries": recoveries,
            }
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 1 if failed else 0
    except ValueError as exc:
        print(json.dumps({"checked": False, "status": "error", "error": str(exc)}), file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(json.dumps({"checked": False, "status": "error", "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
