"""Desensitized Acer -> Linux incremental result sync (stdlib sqlite3 only).

Acer side:
    emit(root, db, summary)
  * persists risk transitions in the passed sqlite3 connection (node_sync_* tables)
  * writes numbered immutable event packages and optional daily summaries to
    root/public/outbox/ with atomic writes, then atomically updates manifest.json
  * files are flat strict basenames: event-XXXXXXXX.json, daily-YYYY-MM-DD.json

Linux side:
    pull(root, read) -> dict
  * read(name) is called only with strict basenames relative to Acer's outbox
  * stores accepted data in root/node_sync.sqlite and writes root/sync-progress.json
  * validates host == 'acer', contiguous sequence, package sha256/size, and rejects
    same-seq different-content conflicts; commits one package per transaction so a
    retry is reentrant from root/public/outbox after transport failures/restarts.

Progress JSON fields (UI):
  schema_version, host, checked_at, status('ok'/'offline'/'partial'/'error'),
  error(None or static code), last_seq, manifest_last_seq, backlog, events,
  last_event_at, last_event_received_at, daily_count, latest_day, daily_days,
  manifest_sha256.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
import tempfile

SCHEMA = 'node-sync.v1'
PROGRESS_SCHEMA = 'node-sync-progress.v1'
HOST = 'acer'
OUTBOX_REL = Path('public') / 'outbox'
DB_NAME = 'node_sync.sqlite'
PROGRESS_NAME = 'sync-progress.json'
MANIFEST = 'manifest.json'
MAX_PACKAGE_BYTES = 65536
MAX_MANIFEST_BYTES = 1048576
_EVENT_FILE = re.compile(r'^event-([0-9]{8})\.json\Z')
_DAILY_FILE = re.compile(r'^daily-([0-9]{4}-[0-9]{2}-[0-9]{2})\.json\Z')
_DAY = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z')
_SHA = re.compile(r'^[0-9a-f]{64}\Z')
_STAMP = re.compile(r'^[0-9]{2}:[0-9]{2}\Z')
_STRATEGIES = ('M1', 'cache')
_WORKER_STAGES = frozenset((
    'missing', 'ready', 'closed', 'calendar', 'running', 'stopped', 'missed',
    'offline', 'worker', 'push', 'clock', 'input', 'done', 'disabled', 'observe',
    'interrupted', 'memory', 'timeout', 'unverified',
))
_RISK_STAGES = frozenset((
    'missing', 'stopped', 'missed', 'offline', 'worker', 'push', 'clock',
    'input', 'interrupted', 'memory', 'timeout', 'unverified',
))


def _field(obj, name, default=None):
    try:
        if hasattr(obj, name):
            return getattr(obj, name)
    except Exception:
        pass
    if isinstance(obj, dict):
        return obj.get(name, default)
    return default


def _fail(reason):
    raise ValueError(reason)


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                      allow_nan=False).encode('ascii')


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_dt(value):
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
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _safe_strategy(value):
    value = str(value or '')
    return value if value in _STRATEGIES else 'other'


def _safe_stage(value):
    value = str(value or '')
    return value if value in _WORKER_STAGES else 'other'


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


def _write_if_changed(path: Path, data: bytes):
    try:
        if path.is_file() and not path.is_symlink() and path.read_bytes() == data:
            return False
    except OSError:
        pass
    _atomic_write(path, data)
    return True


# ---------------------------------------------------------------- Acer emit

def _summary_model(summary):
    host = _field(summary, 'host')
    if host != HOST:
        _fail('host')
    if _field(summary, 'dispatch') is not False:
        _fail('dispatch')
    issued = _parse_dt(_field(summary, 'issued'))
    if issued is None:
        _fail('summary')
    release = _field(summary, 'release')
    if not isinstance(release, str) or not release or len(release) > 128:
        _fail('summary')
    phase = _field(summary, 'phase')
    if not isinstance(phase, str) or len(phase) > 32:
        _fail('summary')
    stopped = _field(summary, 'stopped')
    if type(stopped) is not bool:
        _fail('summary')
    account = _field(summary, 'account')
    if account not in ('ok', 'offline', 'idle'):
        _fail('summary')
    unknown = _field(summary, 'unknown')
    if unknown is not None and (type(unknown) is not int or unknown < 0):
        _fail('summary')
    frozen = _field(summary, 'frozen')
    if frozen is not None and type(frozen) is not bool:
        _fail('summary')
    review = bool(_field(summary, 'review'))
    watch = bool(_field(summary, 'watch'))
    backup = bool(_field(summary, 'backup'))
    session = _field(summary, 'session')
    if type(session) is not int or session <= 0:
        session = 0
    checked_raw = _field(summary, 'checked')
    checked = None
    if checked_raw is not None:
        stamp = _parse_dt(checked_raw)
        checked = stamp.isoformat() if stamp is not None else None
    workers = []
    raw_workers = _field(summary, 'workers') or []
    if not isinstance(raw_workers, (list, tuple)):
        _fail('summary')
    for item in raw_workers:
        workers.append({
            'strategy': _safe_strategy(_field(item, 'strategy')),
            'mode': _field(item, 'mode') if _field(item, 'mode') in ('disabled', 'observe', 'shadow') else 'other',
            'stage': _safe_stage(_field(item, 'stage')),
            'plans': max(0, int(_field(item, 'plans', 0) or 0)) if type(_field(item, 'plans', 0)) is int else 0,
            'protected': max(0, int(_field(item, 'protected', 0) or 0)) if type(_field(item, 'protected', 0)) is int else 0,
        })
    safe_summary = {
        'host': host, 'issued': issued.isoformat(), 'release': release, 'session': session,
        'phase': phase, 'stopped': stopped, 'dispatch': False, 'account': account,
        'checked': checked, 'unknown': unknown, 'frozen': frozen, 'review': review, 'watch': watch,
        'backup': backup, 'workers': workers,
        'clock_ok': _safe_bool(_field(summary, 'clock_ok')),
        'source': 'local' if _field(summary, 'source') == 'local' else 'published',
    }
    return safe_summary, issued, backup


def _risk_codes(summary):
    codes = set()
    if summary['clock_ok'] is False:
        codes.add('clock')
    if summary['stopped']:
        codes.add('stopped')
    if summary['phase'] == 'blocked':
        codes.add('blocked')
    if summary['phase'] == 'shutdown':
        codes.add('shutdown')
    if summary['account'] == 'offline':
        codes.add('offline')
    if summary['unknown'] is not None and summary['unknown'] > 0:
        codes.add('unknown')
    if summary['frozen'] is True:
        codes.add('frozen')
    if summary['review'] is True:
        codes.add('review')
    if summary['watch'] is False:
        codes.add('watch')
    for worker in summary['workers']:
        stage = worker['stage']
        if stage in _RISK_STAGES:
            codes.add('worker:' + worker['strategy'] + ':' + stage)
    return sorted(codes)


def _init_acer_db(db):
    db.execute('CREATE TABLE IF NOT EXISTS node_sync_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS node_sync_events(seq INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS node_sync_daily(day TEXT PRIMARY KEY, payload TEXT NOT NULL)')


def _meta_get(db, key, default=None):
    row = db.execute('SELECT value FROM node_sync_meta WHERE key=?', (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row[0])
    except Exception:
        return default


def _meta_set(db, key, value):
    db.execute('INSERT INTO node_sync_meta(key,value) VALUES(?,?) '
               'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, json.dumps(value, ensure_ascii=True, separators=(',', ':'))))


def _load_acer_state(db):
    _init_acer_db(db)
    last_seq = 0
    row = db.execute('SELECT COALESCE(MAX(seq),0) FROM node_sync_events').fetchone()
    if row and type(row[0]) is int:
        last_seq = row[0]
    meta_seq = _meta_get(db, 'last_seq')
    if isinstance(meta_seq, int) and meta_seq > last_seq:
        last_seq = meta_seq
    old_risk = []
    meta_risk = _meta_get(db, 'last_risk')
    if isinstance(meta_risk, list):
        old_risk = sorted(str(x) for x in meta_risk)
    elif last_seq:
        row = db.execute('SELECT payload FROM node_sync_events WHERE seq=?', (last_seq,)).fetchone()
        if row:
            try:
                old_risk = sorted(json.loads(row[0]).get('risk', []))
            except Exception:
                old_risk = []
    return last_seq, old_risk


def _safe_int(value):
    return value if type(value) is int and value >= 0 else None


def _safe_bool(value):
    return value if type(value) is bool else None


def _payload_stats(payload_text):
    try:
        obj = json.loads(payload_text) if isinstance(payload_text, str) else payload_text
    except Exception:
        obj = {}
    if not isinstance(obj, dict):
        obj = {}
    orders = obj.get('orders')
    if not isinstance(orders, list):
        orders = []
    return {
        'orders': len(orders),
        'plan_sha256': _sha256(_canonical(orders)) if orders else None,
        'cache_count': _safe_int(obj.get('count')),
        'cache_complete': _safe_bool(obj.get('complete')),
        'protected': sum(1 for o in orders if isinstance(o, dict) and o.get('protected') is True),
        'raw': _safe_int(obj.get('raw')),
        'accepted': _safe_int(obj.get('accepted')),
        'matched': _safe_int(obj.get('matched')),
        'review': _safe_bool(obj.get('review')),
        'unknown': _safe_int(obj.get('unknown')),
        'frozen': _safe_bool(obj.get('frozen')),
    }


def _daily_stats(db, day):
    runs = {}
    digests = set()
    rows = db.execute('SELECT name, stage, digest, payload FROM runs WHERE day=?', (day,)).fetchall()
    for name, stage, digest, payload in rows:
        strategy = _safe_strategy(name)
        stage_name = _safe_stage(stage)
        bucket = runs.setdefault(strategy, {
            'runs': 0, 'stages': {}, 'orders': 0, 'protected': 0,
            'raw': None, 'accepted': None, 'matched': None,
            'review': None, 'unknown': None, 'frozen': None,
        })
        bucket['runs'] += 1
        bucket['stages'][stage_name] = bucket['stages'].get(stage_name, 0) + 1
        stats = _payload_stats(payload)
        for key in ('orders', 'protected'):
            bucket[key] += stats[key]
        for key in ('raw', 'accepted', 'matched'):
            if stats[key] is not None:
                bucket[key] = (bucket[key] or 0) + stats[key]
        for key in ('review', 'unknown', 'frozen', 'plan_sha256', 'cache_count', 'cache_complete'):
            if stats[key] is not None:
                bucket[key] = stats[key]
        if isinstance(digest, str) and _SHA.fullmatch(digest):
            digests.add(digest)
    for bucket in runs.values():
        bucket['stages'] = dict(sorted(bucket['stages'].items()))
    check_rows = db.execute('SELECT stamp, checked FROM checks WHERE day=? ORDER BY stamp', (day,)).fetchall()
    stamps = []
    latest_checked = None
    for stamp, checked in check_rows:
        if isinstance(stamp, str) and _STAMP.fullmatch(stamp):
            stamps.append(stamp)
        if isinstance(checked, str) and len(checked) <= 40 and re.fullmatch(r'[0-9T:\-+.Z]+', checked):
            if latest_checked is None or checked > latest_checked:
                latest_checked = checked
    return {
        'runs': dict(sorted(runs.items())),
        'checks': {
            'count': len(check_rows),
            'stamps': sorted(set(stamps)),
            'latest_checked': latest_checked,
        },
        'input_digests': sorted(digests),
    }


def _build_daily(db, summary, issued):
    day = issued.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    payload = {
        'schema': SCHEMA,
        'kind': 'daily',
        'host': HOST,
        'release': summary['release'],
        'day': day,
        'issued': summary['issued'],
        'session': summary['session'],
        'summary': summary,
        'stats': _daily_stats(db, day),
    }
    return day, payload


def _sync_outbox(root: Path, db, release: str, generated_at: str):
    outbox = Path(root) / OUTBOX_REL
    outbox.mkdir(parents=True, exist_ok=True)
    rows = db.execute('SELECT seq, payload FROM node_sync_events ORDER BY seq').fetchall()
    events = []
    expected_seq = 1
    for seq, payload_text in rows:
        if type(seq) is not int or seq != expected_seq:
            _fail('sequence')
        payload_bytes = payload_text.encode('ascii') if isinstance(payload_text, str) else bytes(payload_text)
        if len(payload_bytes) > MAX_PACKAGE_BYTES:
            _fail('size')
        filename = f'event-{seq:08d}.json'
        _write_if_changed(outbox / filename, payload_bytes)
        events.append({
            'seq': seq,
            'file': filename,
            'sha256': _sha256(payload_bytes),
            'size': len(payload_bytes),
        })
        expected_seq += 1
    daily = []
    for day, payload_text in db.execute('SELECT day, payload FROM node_sync_daily ORDER BY day').fetchall():
        if not isinstance(day, str) or not _DAY.fullmatch(day):
            _fail('sequence')
        payload_bytes = payload_text.encode('ascii') if isinstance(payload_text, str) else bytes(payload_text)
        if len(payload_bytes) > MAX_PACKAGE_BYTES:
            _fail('size')
        filename = f'daily-{day}.json'
        _write_if_changed(outbox / filename, payload_bytes)
        daily.append({
            'day': day,
            'file': filename,
            'sha256': _sha256(payload_bytes),
            'size': len(payload_bytes),
        })
    manifest = {
        'schema': SCHEMA,
        'host': HOST,
        'release': release,
        'generated_at': generated_at,
        'last_seq': len(events),
        'events': events,
        'daily': daily,
    }
    manifest_bytes = _canonical(manifest)
    _write_if_changed(outbox / MANIFEST, manifest_bytes)
    return manifest


def emit(root: Path, db: sqlite3.Connection, summary) -> None:
    """Persist one heartbeat's risk transition/daily summary and atomically update outbox."""
    safe, issued, backup = _summary_model(summary)
    risk = _risk_codes(safe)
    _init_acer_db(db)
    last_seq, old_risk = _load_acer_state(db)
    with db:
        if risk != old_risk:
            seq = last_seq + 1
            added = sorted(set(risk) - set(old_risk))
            resolved = sorted(set(old_risk) - set(risk))
            kind = 'alert' if risk and not old_risk else ('recovery' if old_risk and not risk else 'change')
            event = {
                'schema': SCHEMA,
                'kind': 'event',
                'seq': seq,
                'at': safe['issued'],
                'host': HOST,
                'release': safe['release'],
                'session': safe['session'],
                'phase': safe['phase'],
                'stopped': safe['stopped'],
                'account': safe['account'],
                'unknown': safe['unknown'],
                'frozen': safe['frozen'],
                'review': safe['review'],
                'watch': safe['watch'],
                'backup': safe['backup'],
                'event': kind,
                'risk': risk,
                'added': added,
                'resolved': resolved,
                'workers': safe['workers'],
            }
            payload_bytes = _canonical(event)
            if len(payload_bytes) > MAX_PACKAGE_BYTES:
                _fail('size')
            db.execute('INSERT INTO node_sync_events(seq,payload) VALUES(?,?)',
                       (seq, payload_bytes.decode('ascii')))
            _meta_set(db, 'last_seq', seq)
            _meta_set(db, 'last_risk', risk)
            last_seq = seq
            old_risk = risk
        _meta_set(db, 'last_release', safe['release'])
        _meta_set(db, 'last_issued', safe['issued'])
        if backup:
            day, daily_payload = _build_daily(db, safe, issued)
            existing = db.execute('SELECT payload FROM node_sync_daily WHERE day=?', (day,)).fetchone()
            if existing is None:
                daily_bytes = _canonical(daily_payload)
                if len(daily_bytes) > MAX_PACKAGE_BYTES:
                    _fail('size')
                db.execute('INSERT INTO node_sync_daily(day,payload) VALUES(?,?)',
                           (day, daily_bytes.decode('ascii')))
    _sync_outbox(root, db, safe['release'], safe['issued'])


# ---------------------------------------------------------------- Linux pull

def _init_local_db(db):
    db.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, host TEXT NOT NULL, '
               'file TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, at TEXT, '
               'payload TEXT NOT NULL, received_at TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS daily(day TEXT PRIMARY KEY, host TEXT NOT NULL, '
               'file TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, '
               'payload TEXT NOT NULL, received_at TEXT NOT NULL)')


def _local_get(db, key, default=None):
    row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row[0])
    except Exception:
        return default


def _local_set(db, key, value):
    db.execute('INSERT INTO meta(key,value) VALUES(?,?) '
               'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, json.dumps(value, ensure_ascii=True, separators=(',', ':'))))


def _valid_file(name, kind=None, day=None):
    if not isinstance(name, str) or '/' in name or '\\' in name or name in ('', '.', '..'):
        return False
    if name == MANIFEST:
        return kind in (None, 'manifest')
    if kind == 'event':
        match = _EVENT_FILE.fullmatch(name)
        return bool(match) and int(match.group(1)) > 0
    if kind == 'daily':
        match = _DAILY_FILE.fullmatch(name)
        if not match:
            return False
        try:
            date.fromisoformat(match.group(1))
        except ValueError:
            return False
        return day is None or match.group(1) == day
    return False


def _write_progress(root: Path, progress: dict):
    _atomic_write(Path(root) / PROGRESS_NAME, _canonical(progress))


def _progress_state(db, status, error, manifest_last_seq=None, manifest_sha=None):
    events = db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
    daily_count = db.execute('SELECT COUNT(*) FROM daily').fetchone()[0]
    latest_day = db.execute('SELECT MAX(day) FROM daily').fetchone()[0]
    days = [row[0] for row in db.execute('SELECT day FROM daily ORDER BY day').fetchall()]
    last_seq = _local_get(db, 'last_seq', 0)
    if type(last_seq) is not int or last_seq < 0:
        last_seq = 0
    stored_manifest = _local_get(db, 'manifest_last_seq')
    if manifest_last_seq is None and type(stored_manifest) is int:
        manifest_last_seq = stored_manifest
    backlog = max(manifest_last_seq - last_seq, 0) if type(manifest_last_seq) is int else None
    return {
        'schema_version': PROGRESS_SCHEMA,
        'host': HOST,
        'checked_at': _now_iso(),
        'status': status,
        'error': error,
        'last_seq': last_seq,
        'manifest_last_seq': manifest_last_seq if type(manifest_last_seq) is int else None,
        'backlog': backlog,
        'events': events,
        'last_event_at': _local_get(db, 'last_event_at'),
        'last_event_received_at': _local_get(db, 'last_event_received_at'),
        'daily_count': daily_count,
        'latest_day': latest_day,
        'daily_days': days,
        'manifest_sha256': manifest_sha or _local_get(db, 'manifest_sha256'),
    }


def _manifest_entries(manifest):
    if not isinstance(manifest, dict) or manifest.get('schema') != SCHEMA or manifest.get('host') != HOST:
        _fail('host' if isinstance(manifest, dict) and manifest.get('host') != HOST else 'manifest')
    last_seq = manifest.get('last_seq')
    if type(last_seq) is not int or last_seq < 0:
        _fail('manifest')
    raw_events = manifest.get('events')
    raw_daily = manifest.get('daily')
    if not isinstance(raw_events, list) or not isinstance(raw_daily, list):
        _fail('manifest')
    if len(raw_events) != last_seq:
        _fail('sequence')
    events = []
    seen = set()
    for item in raw_events:
        if not isinstance(item, dict):
            _fail('manifest')
        seq = item.get('seq')
        file = item.get('file')
        digest = item.get('sha256')
        size = item.get('size')
        if type(seq) is not int or seq <= 0 or seq in seen or not _valid_file(file, 'event') \
                or file != f'event-{seq:08d}.json' or not isinstance(digest, str) \
                or not _SHA.fullmatch(digest) or type(size) is not int or not 0 <= size <= MAX_PACKAGE_BYTES:
            _fail('manifest')
        seen.add(seq)
        events.append({'seq': seq, 'file': file, 'sha256': digest, 'size': size})
    events.sort(key=lambda item: item['seq'])
    if [e['seq'] for e in events] != list(range(1, last_seq + 1)):
        _fail('sequence')
    daily = []
    seen_days = set()
    for item in raw_daily:
        if not isinstance(item, dict):
            _fail('manifest')
        day = item.get('day')
        file = item.get('file')
        digest = item.get('sha256')
        size = item.get('size')
        if not isinstance(day, str) or not _DAY.fullmatch(day) or day in seen_days:
            _fail('manifest')
        try:
            date.fromisoformat(day)
        except ValueError:
            _fail('manifest')
        if not _valid_file(file, 'daily', day) or file != f'daily-{day}.json' \
                or not isinstance(digest, str) or not _SHA.fullmatch(digest) \
                or type(size) is not int or not 0 <= size <= MAX_PACKAGE_BYTES:
            _fail('manifest')
        seen_days.add(day)
        daily.append({'day': day, 'file': file, 'sha256': digest, 'size': size})
    daily.sort(key=lambda item: item['day'])
    return last_seq, events, daily


def _read_remote(read, name):
    if name != MANIFEST and not (_valid_file(name, 'event') or _valid_file(name, 'daily')):
        _fail('manifest')
    try:
        data = read(name)
    except Exception:
        return None
    if isinstance(data, (bytearray, memoryview)):
        data = bytes(data)
    if not isinstance(data, bytes):
        return None
    return data


class _TransportError(Exception):
    pass


def _verify_package(data, entry):
    if data is None:
        raise _TransportError('transport')
    if len(data) > MAX_PACKAGE_BYTES or len(data) != entry['size'] or _sha256(data) != entry['sha256']:
        _fail('integrity')
    try:
        payload = json.loads(data.decode('ascii'))
    except Exception:
        _fail('integrity')
    if not isinstance(payload, dict):
        _fail('integrity')
    return payload


def pull(root: Path, read) -> dict:
    """Pull Acer outbox packages into local sqlite and write UI progress JSON."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / DB_NAME
    db = sqlite3.connect(str(db_path), timeout=30)
    try:
        _init_local_db(db)
        stored_host = _local_get(db, 'host')
        if stored_host not in (None, HOST):
            _fail('host')
        with db:
            _local_set(db, 'host', HOST)
        manifest_raw = None
        try:
            manifest_raw = read(MANIFEST)
        except Exception:
            manifest_raw = None
        if isinstance(manifest_raw, (bytearray, memoryview)):
            manifest_raw = bytes(manifest_raw)
        if not isinstance(manifest_raw, bytes) or len(manifest_raw) > MAX_MANIFEST_BYTES:
            progress = _progress_state(db, 'offline', 'transport')
            _write_progress(root, progress)
            return progress
        try:
            manifest = json.loads(manifest_raw.decode('ascii'))
        except Exception:
            progress = _progress_state(db, 'offline', 'transport')
            _write_progress(root, progress)
            return progress
        manifest_sha = _sha256(manifest_raw)
        try:
            manifest_last_seq, events, daily = _manifest_entries(manifest)
        except ValueError as exc:
            progress = _progress_state(db, 'error', exc.args[0] if exc.args else 'manifest')
            _write_progress(root, progress)
            raise
        local_last = _local_get(db, 'last_seq', 0)
        if type(local_last) is not int or local_last < 0:
            local_last = 0
        # Validate all already-committed seqs against manifest; reject conflicts.
        for entry in events:
            row = db.execute('SELECT sha256, payload FROM events WHERE seq=?', (entry['seq'],)).fetchone()
            if row is None:
                if entry['seq'] <= local_last:
                    progress = _progress_state(db, 'error', 'sequence', manifest_last_seq, manifest_sha)
                    _write_progress(root, progress)
                    _fail('sequence')
                continue
            if row[0] != entry['sha256']:
                progress = _progress_state(db, 'error', 'conflict', manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                _fail('conflict')
        known_days = {d for (d,) in db.execute('SELECT day FROM daily')}
        if (manifest_last_seq < max(local_last, _local_get(db, 'manifest_last_seq', 0))
                or not known_days.issubset(item['day'] for item in daily)):
            progress = _progress_state(db, 'error', 'rollback', manifest_last_seq, manifest_sha)
            _write_progress(root, progress)
            _fail('rollback')
        with db:
            _local_set(db, 'manifest_last_seq', manifest_last_seq)
            _local_set(db, 'manifest_sha256', manifest_sha)
        for entry in events:
            seq = entry['seq']
            if seq <= local_last:
                continue
            data = _read_remote(read, entry['file'])
            try:
                payload = _verify_package(data, entry)
            except _TransportError:
                progress = _progress_state(db, 'partial', 'transport', manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                return progress
            except ValueError as exc:
                progress = _progress_state(db, 'error', exc.args[0] if exc.args else 'integrity',
                                           manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                raise
            if payload.get('schema') != SCHEMA or payload.get('kind') != 'event':
                progress = _progress_state(db, 'error', 'manifest', manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                _fail('manifest')
            if payload.get('host') != HOST:
                progress = _progress_state(db, 'error', 'host', manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                _fail('host')
            if payload.get('seq') != seq:
                progress = _progress_state(db, 'error', 'sequence', manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                _fail('sequence')
            if seq != local_last + 1:
                progress = _progress_state(db, 'error', 'sequence', manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                _fail('sequence')
            now = _now_iso()
            payload_text = data.decode('ascii')
            with db:
                existing = db.execute('SELECT sha256 FROM events WHERE seq=?', (seq,)).fetchone()
                if existing is not None:
                    if existing[0] != entry['sha256']:
                        _fail('conflict')
                else:
                    db.execute('INSERT INTO events(seq,host,file,sha256,size,at,payload,received_at) '
                               'VALUES(?,?,?,?,?,?,?,?)',
                               (seq, HOST, entry['file'], entry['sha256'], entry['size'],
                                payload.get('at'), payload_text, now))
                    _local_set(db, 'last_seq', seq)
                    _local_set(db, 'last_event_at', payload.get('at'))
                    _local_set(db, 'last_event_received_at', now)
            local_last = seq
        for entry in daily:
            day = entry['day']
            row = db.execute('SELECT sha256 FROM daily WHERE day=?', (day,)).fetchone()
            if row is not None:
                if row[0] != entry['sha256']:
                    progress = _progress_state(db, 'error', 'conflict', manifest_last_seq, manifest_sha)
                    _write_progress(root, progress)
                    _fail('conflict')
                continue
            data = _read_remote(read, entry['file'])
            try:
                payload = _verify_package(data, entry)
            except _TransportError:
                progress = _progress_state(db, 'partial', 'transport', manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                return progress
            except ValueError as exc:
                progress = _progress_state(db, 'error', exc.args[0] if exc.args else 'integrity',
                                           manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                raise
            if payload.get('schema') != SCHEMA or payload.get('kind') != 'daily' \
                    or payload.get('day') != day:
                progress = _progress_state(db, 'error', 'manifest', manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                _fail('manifest')
            if payload.get('host') != HOST:
                progress = _progress_state(db, 'error', 'host', manifest_last_seq, manifest_sha)
                _write_progress(root, progress)
                _fail('host')
            now = _now_iso()
            payload_text = data.decode('ascii')
            with db:
                db.execute('INSERT INTO daily(day,host,file,sha256,size,payload,received_at) '
                           'VALUES(?,?,?,?,?,?,?)',
                           (day, HOST, entry['file'], entry['sha256'], entry['size'], payload_text, now))
        progress = _progress_state(db, 'ok', None, manifest_last_seq, manifest_sha)
        _write_progress(root, progress)
        return progress
    except ValueError:
        raise
    except _TransportError:
        progress = _progress_state(db, 'partial', 'transport')
        _write_progress(root, progress)
        return progress
    finally:
        db.close()
