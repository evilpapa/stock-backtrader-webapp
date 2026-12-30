"""Local redacted alert journal on Acer and its independent SSH observer on Linux."""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import tempfile
import threading

from src.monitor_summary import autonomous_snapshot

INTERVAL = 30.0
MAX_AGE = 60
MAX_STATUS_BYTES = 8192
MAX_EVENT_BYTES = 1024
MAX_EVENTS_BYTES = 65536
_SCHEMA = 'node-watch.v1'
_SAFE_TEXT = re.compile(r'[\x20-\x7e]{1,64}\Z')
_STATE_PRIORITY = {'offline': 4, 'stopped': 3, 'stale': 2, 'clock': 2, 'unknown': 1, 'ok': 0}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _status_path(root: Path) -> Path:
    return Path(root) / 'public' / 'status.json'


def _watch_dir(root: Path) -> Path:
    return Path(root) / 'watch'


def _watch_status_path(root: Path) -> Path:
    return _watch_dir(root) / 'status.json'


def _events_path(root: Path) -> Path:
    return _watch_dir(root) / 'events.jsonl'


def _read_bounded(path: Path):
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > MAX_STATUS_BYTES:
            return None
        with path.open('rb') as stream:
            data = stream.read(MAX_STATUS_BYTES + 1)
        if not data or len(data) > MAX_STATUS_BYTES:
            return None
        return data
    except Exception:
        return None


def _atomic_write(path: Path, data: bytes):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _parsed_dt(value):
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except Exception:
            return None
    else:
        return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(timezone.utc)


def _field(model, name, default=None):
    try:
        if hasattr(model, name):
            return getattr(model, name)
    except Exception:
        pass
    if isinstance(model, dict):
        return model.get(name, default)
    return default


def _safe_phase(value):
    if value is None:
        return None
    if isinstance(value, str) and _SAFE_TEXT.fullmatch(value):
        return value
    text = ''.join(ch if 0x20 <= ord(ch) < 0x7f else '?' for ch in str(value))
    return text[:64] or None


def _entry(source: str, state: str, reasons, *, phase=None, issued=None,
           age=None, stopped=None, unknown=None, account=None):
    return {
        'state': state,
        'alarm': state != 'ok',
        'reasons': sorted(set(reasons)),
        'host': source,
        'phase': _safe_phase(phase),
        'issued': issued.isoformat() if isinstance(issued, datetime) else None,
        'age_seconds': round(age, 3) if isinstance(age, (int, float)) and math.isfinite(age) else None,
        'stopped': stopped if type(stopped) is bool else None,
        'unknown': unknown if (type(unknown) is int and unknown >= 0) else None,
        'account': account if account in ('ok', 'offline', 'idle') else None,
    }


def _offline_entry(source: str, reason='offline'):
    return _entry(source, 'offline', [reason])


def _looks_stale(raw, now, error_text=''):
    text = str(error_text).lower()
    if any(word in text for word in ('stale', 'expired', 'too old', 'future', 'max_age')):
        return True
    if not raw:
        return False
    try:
        obj = json.loads(raw.decode('utf-8'))
        if not isinstance(obj, dict):
            return False
        stamp = _parsed_dt(obj.get('issued'))
        if stamp is None or now.tzinfo is None:
            return False
        age = (now - stamp).total_seconds()
        return age < 0 or age > MAX_AGE
    except Exception:
        return False


def _evaluate(source: str, raw, now: datetime):
    if raw is None:
        return _offline_entry(source)
    try:
        model = autonomous_snapshot(raw, source, now, max_age=MAX_AGE)
    except Exception as exc:
        if _looks_stale(raw, now, exc):
            return _entry(source, 'stale', ['stale'])
        return _offline_entry(source)
    try:
        if _field(model, 'host') != source:
            return _offline_entry(source)
        stopped = _field(model, 'stopped')
        if type(stopped) is not bool:
            return _offline_entry(source)
        unknown = _field(model, 'unknown')
        if unknown is not None and (type(unknown) is not int or unknown < 0):
            return _offline_entry(source)
        account = _field(model, 'account')
        if account not in ('ok', 'offline', 'idle'):
            return _offline_entry(source)
        issued = _parsed_dt(_field(model, 'issued'))
        if issued is None or now.tzinfo is None:
            return _offline_entry(source)
        age = (now - issued).total_seconds()
        if not math.isfinite(age):
            return _offline_entry(source)
        reasons = []
        if stopped:
            reasons.append('stopped')
        if age < 0 or age > MAX_AGE:
            reasons.append('stale')
        if (unknown is not None and unknown > 0) or _field(model, 'review', False):
            reasons.append('unknown')
        if _field(model, 'frozen', False):
            reasons.append('frozen')
        if _field(model, 'clock_ok') is False:
            reasons.append('clock')
        if account == 'offline' or _field(model, 'phase') == 'shutdown':
            reasons.append('account_offline')
        if 'offline' in reasons or 'account_offline' in reasons:
            state = 'offline'
        elif 'stopped' in reasons:
            state = 'stopped'
        elif 'stale' in reasons:
            state = 'stale'
        elif 'unknown' in reasons or 'frozen' in reasons:
            state = 'unknown'
        elif reasons:
            state = reasons[0]
        else:
            state = 'ok'
        return _entry(source, state, reasons, phase=_field(model, 'phase'), issued=issued,
                      age=age, stopped=stopped, unknown=unknown, account=account)
    except Exception:
        return _offline_entry(source)


def _combine(entries):
    state = max((entry['state'] for entry in entries.values()),
                key=lambda value: _STATE_PRIORITY.get(value, 0), default='ok')
    reasons = sorted({reason for entry in entries.values() for reason in entry['reasons']})
    return state, reasons


def _previous_entries(root: Path):
    raw = _read_bounded(_watch_status_path(root))
    if raw is None:
        return {}
    try:
        obj = json.loads(raw.decode('utf-8'))
    except Exception:
        return {}
    if not isinstance(obj, dict) or obj.get('schema_version') != _SCHEMA:
        return {}
    sources = obj.get('sources')
    return sources if isinstance(sources, dict) else {}


def _event_line(event):
    raw = json.dumps(event, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')
    if len(raw) + 1 > MAX_EVENT_BYTES:
        return None
    return raw + b'\n'


def _append_event(root: Path, event):
    line = _event_line(event)
    if line is None:
        return
    path = _events_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            return
        size = path.stat().st_size if path.is_file() else 0
        if size + len(line) > MAX_EVENTS_BYTES:
            backup = path.with_name(path.name + '.1')
            try:
                if backup.exists() or backup.is_symlink():
                    os.unlink(backup)
                os.replace(path, backup)
            except OSError:
                try:
                    path.unlink()
                except OSError:
                    return
        with path.open('ab') as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        return


def _record_cycle(root: Path, host: str, now: datetime, raws: dict):
    root = Path(root)
    sources = ('acer',)
    entries = {source: _evaluate(source, raws.get(source), now) for source in sources}
    state, reasons = _combine(entries)
    previous = _previous_entries(root)
    events = []
    for source in sources:
        entry = entries[source]
        old = previous.get(source)
        if isinstance(old, dict):
            old_state = old.get('state')
            old_alarm = bool(old.get('alarm'))
            old_reasons = old.get('reasons') if isinstance(old.get('reasons'), list) else []
            same = (old_state == entry['state']
                    and sorted(str(item) for item in old_reasons) == entry['reasons'])
            if same:
                continue
            if entry['alarm']:
                events.append({'at': now.isoformat(), 'host': host, 'source': source,
                               'kind': 'alert', 'before': old_state, 'after': entry['state'],
                               'reasons': entry['reasons']})
            elif old_alarm:
                events.append({'at': now.isoformat(), 'host': host, 'source': source,
                               'kind': 'recovery', 'before': old_state, 'after': 'ok',
                               'reasons': []})
        elif entry['alarm']:
            events.append({'at': now.isoformat(), 'host': host, 'source': source,
                           'kind': 'alert', 'before': None, 'after': entry['state'],
                           'reasons': entry['reasons']})
    status = {
        'schema_version': _SCHEMA,
        'checked_at': now.isoformat(),
        'host': host,
        'state': state,
        'alarm': state != 'ok',
        'reasons': reasons,
        'sources': entries,
    }
    payload = json.dumps(status, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')
    if len(payload) > MAX_STATUS_BYTES:
        raise ValueError('status')
    _atomic_write(_watch_status_path(root), payload)
    for event in events:
        _append_event(root, event)
    return status


def record(root: Path, raw: bytes | None, now: datetime):
    return _record_cycle(root, 'acer', now, {'acer': raw})


def run(host: str, root: Path, stop: threading.Event):
    if host != 'acer':
        raise ValueError('host')
    while not stop.is_set():
        try:
            record(root, _read_bounded(_status_path(root)), _now())
        except OSError:
            pass
        stop.wait(INTERVAL)
