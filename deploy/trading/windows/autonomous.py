"""Local Windows account manager. This release has no order or cancellation path."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

RELEASE = Path(__file__).resolve().parents[3]
if __name__ in ('__main__', '__mp_main__'):
    sys.path.insert(0, str(RELEASE))

from deploy.trading.windows import node_inputs as inputs, node_watch, shm_local, node_sync, preparation
from deploy.trading.windows.node_session import Abort, REFERENCE, auction, check_orders, now
from src.atomic_file import atomic_file, exclusive_file
from src.monitor_summary import AutonomousSummary, ShadowStatus, autonomous_snapshot

MODES = ('disabled', 'observe', 'shadow')
WINDOW = {'M1': ('09:16:00', '09:18:30')}
CLOSE = {'M1': ('15:15', '16:05')}


def stop(root: Path):
    # Deliberately independent of manager.lock so an in-flight batch can be halted.
    root.mkdir(exist_ok=True, parents=True)
    with (root / 'STOP').open('ab') as handle:
        handle.write((now().isoformat() + ' local emergency stop\n').encode())
        handle.flush()
        os.fsync(handle.fileno())
    deadline = time.monotonic() + 2
    while True:
        try:
            with exclusive_file(root / 'dispatch.lock'):
                return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.01)


def stopped(root: Path) -> bool:
    try:
        (root / 'STOP').lstat()
    except FileNotFoundError:
        return False
    return True


def save(path, value):
    # A Windows tempfile directory owned by an elevated installer can exclude
    # the same user's Limited logon task. Inherit the private parent ACL directly.
    path.parent.mkdir(exist_ok=True, parents=True)
    temp = path.with_name('.' + uuid.uuid4().hex)
    try:
        with temp.open('x', encoding='utf8') as output:
            json.dump(value, output, allow_nan=False, separators=(',', ':'))
            output.flush()
            os.fsync(output.fileno())
        # Windows NTFS can raise transient PermissionError when an external reader
        # (local watch thread or SSH status read) holds the target open briefly.
        for attempt in range(6):
            try:
                temp.replace(path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        temp.unlink(missing_ok=True)


def modes(root, host):
    data = json.loads((root / 'state/modes.json').read_bytes())
    if host not in inputs.ALLOWED or set(data) != set(inputs.ALLOWED[host]) or any(v not in MODES for v in data.values()):
        raise ValueError('modes')
    return data


def clock(stamp):
    return stamp.strftime('%H:%M:%S.%f')


TIME_SOURCES = {b'time.windows.com', b'ntp.aliyun.com', b'ntp.tencent.com', b'time.cloudflare.com'}


def valid_time_status(raw):
    # Win10 w32tm uses translated labels but keeps field order and ASCII values.
    try:
        fields = [line.split(b':', 1)[1].strip() for line in raw.splitlines() if line.strip()]
        return (len(fields) == 16 and fields[0].split(b'(')[0].strip() == b'0'
                and 1 <= int(fields[1].split(b'(')[0]) <= 15
                and fields[7].lower().partition(b',')[0] in TIME_SOURCES
                and fields[7].lower().partition(b',')[2] in (b'', b'0x8', b'0x9')
                and fields[-2].split(b'(')[0].strip() == b'0'
                and abs(float(fields[9].removesuffix(b's'))) <= .5
                and 0 <= float(fields[-1].removesuffix(b's')) <= 12 * 3600)
    except (IndexError, ValueError, OverflowError):
        return False


def clock_ok():
    try:
        tool = Path(os.environ['SystemRoot']) / 'System32/w32tm.exe'
        return valid_time_status(subprocess.check_output([str(tool), '/query', '/status', '/verbose'],
            timeout=4, creationflags=subprocess.CREATE_NO_WINDOW, stderr=subprocess.DEVNULL))
    except (OSError, KeyError, subprocess.SubprocessError):
        return False


class Manager:
    def __init__(self, host, root, release, session, db):
        if host not in inputs.ALLOWED:
            raise ValueError('unsupported host')
        self.prep = preparation.Scheduler(root, release)
        self.last_export = None
        self.exported_at = -1e9
        self.clock_ok = None
        self.host, self.root, self.release, self.session = host, root, release, session
        self.state = root / 'state'
        self.db = db
        self.exit = threading.Event()
        self.watch = threading.Thread(target=node_watch.run, args=(host, root, self.exit), daemon=True)
        self.account = 'idle'
        self.checked = None
        self.info = {}
        self.busy = set()
        self.last_query = self.last_beat = -1e9
        self.beat_failures = 0
        self.last_clock_check = -1e9
        self.last_day = None
        self.last_check = None
        self.worker = None
        self.results = {}
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS runs(day TEXT, name TEXT, stage TEXT, digest TEXT, '
                       'payload TEXT, PRIMARY KEY(day,name))')
            db.execute("UPDATE runs SET stage='interrupted' WHERE stage='running'")
            db.execute('CREATE TABLE IF NOT EXISTS checks(day TEXT, stamp TEXT, result TEXT, checked TEXT, '
                       'PRIMARY KEY(day,stamp))')

    def halted(self):
        return stopped(self.state) or stopped(self.root)

    def closing(self):
        return (self.state / 'shutdown').exists() or self.exit.is_set()

    def check_clock(self):
        self.clock_ok = clock_ok()
        self.last_clock_check = time.monotonic()

    def refresh(self):
        try:
            self.info = shm_local.snapshot(self.host, self.root)
            self.account, self.checked = 'ok', now()
            if self.info['unknown'] and not (self.state / 'review.json').exists():
                save(self.state / 'review.json', dict(since=self.checked.isoformat(), reason='unknown'))
        except Exception:
            self.info, self.account, self.checked = {}, 'offline', None
        self.last_query = time.monotonic()

    def status(self, name, mode, stamp):
        day = stamp.date().isoformat()
        stage = None
        row = self.db.execute('SELECT stage,payload FROM runs WHERE day=? AND name=?', (day, name)).fetchone()
        if row:
            stage, payload = row
            orders = json.loads(payload).get('orders', [])
            return ShadowStatus(strategy=name, mode=mode, stage=stage, plans=len(orders),
                                protected=sum(o['protected'] for o in orders))
        if mode != 'shadow':
            stage = mode
        elif self.halted():
            stage = 'stopped'
        elif not inputs.SESSIONS[0] < day <= inputs.SESSIONS[-1]:
            stage = 'calendar'
        elif not inputs.eligible(day, name):
            stage = 'closed'
        elif clock(stamp) >= WINDOW[name][1]:
            stage = 'missed'
        else:
            stage = 'ready' if (self.root / 'inputs' / day / name / 'receipt.json').is_file() else 'missing'
        return ShadowStatus(strategy=name, mode=mode, stage=stage)

    def heartbeat(self, shutdown=False):
        stamp = now()
        config = modes(self.root, self.host)
        stopped = self.halted()
        workers = [self.status(n, config[n], stamp) for n in inputs.ALLOWED[self.host]]
        phase = 'running' if self.busy else 'idle'
        review = (self.state / 'review.json').exists()
        if (review or self.clock_ok is False or self.account == 'offline'
                or self.info.get('unknown') or self.info.get('frozen')):
            phase = 'blocked'
        if stopped:
            phase = 'stopped'
        try:
            progress = json.loads((self.state / 'preparation.json').read_bytes())
        except FileNotFoundError:
            progress = {'phase': 'seed' if not (self.root / 'rolling').exists() else 'waiting'}
        except (OSError, ValueError):
            progress = {'phase': 'error'}
        item = AutonomousSummary(host=self.host, issued=stamp, release=self.release, session=self.session,
            phase='shutdown' if shutdown else phase, stopped=stopped, dispatch=False, workers=workers,
            account=self.account, checked=self.checked, unknown=self.info.get('unknown') if self.account == 'ok' else None,
            frozen=self.info.get('frozen') if self.account == 'ok' else None, watch=self.watch.is_alive(), review=review,
            clock_ok=self.clock_ok, source=inputs.source(self.root), preparation=progress['phase'], data_day=progress.get('data_day'),
            backup=self.backup_path(stamp.date().isoformat()).is_file())
        # No network I/O here. Retry a failed export on the next heartbeat.
        fingerprint = item.model_dump_json(exclude={'issued', 'checked'})
        if self.last_export != fingerprint or time.monotonic() - self.exported_at >= 600:
            try:
                node_sync.emit(self.root, self.db, item)
            except (OSError, sqlite3.Error, ValueError):
                self.last_export = None
            else:
                self.last_export = fingerprint
                self.exported_at = time.monotonic()
        item = item.model_copy(update={'outbox': self.last_export is not None})
        try:
            save(self.root / 'public/status.json', item.model_dump(mode='json'))
        except PermissionError as exc:
            # A locked public file must never replay a query or a claimed job.
            # Leave the old timestamp intact. Retry only on subsequent ticks.
            self.beat_failures += 1
            self.note_failure('heartbeat', exc)
            if shutdown or self.beat_failures >= 3:
                raise
            return
        self.beat_failures = 0
        self.last_beat = time.monotonic()

    def note_failure(self, stage, exc):
        """Keep a local diagnostic even under pythonw, without exception text or paths."""
        frame = exc.__traceback__
        line = None
        while frame is not None:
            if frame.tb_frame.f_code.co_filename == __file__:
                line = frame.tb_lineno
            frame = frame.tb_next
        try:
            save(self.state / 'last-failure.json', dict(
                at=now().isoformat(), release=self.release, stage=stage, line=line,
                error=type(exc).__name__, winerror=getattr(exc, 'winerror', None),
                errno=getattr(exc, 'errno', None), failed_heartbeats=self.beat_failures))
        except OSError:
            pass

    def claim(self, day, names):
        with self.db:
            for name in names:
                self.db.execute("INSERT INTO runs VALUES(?,?,'running','','{}')", (day, name))
        self.busy = set(names)

    def finish(self):
        with self.db:
            for name in self.busy:
                stage, digest, data = self.results.get(name, ('worker', '', {}))
                self.db.execute('UPDATE runs SET stage=?,digest=?,payload=? WHERE day=? AND name=?',
                                (stage, digest, json.dumps(data, allow_nan=False), self.last_day, name))
        self.busy.clear()
        self.worker = None
        self.last_beat = -1e9

    def compute(self, day, names):
        import psutil
        start, mono = now(), time.monotonic()
        folders, digests = {}, {}

        def guard(end):
            stamp = now()
            if self.closing() or self.halted():
                raise Abort('stopped')
            if stamp.date().isoformat() != day or abs((stamp-start).total_seconds()-(time.monotonic()-mono)) > 1:
                raise Abort('clock')
            if clock(stamp) >= end:
                raise Abort('timeout')
            if psutil.virtual_memory().available < (900 << 20):
                raise Abort('memory')
            return clock(stamp)

        try:
            for name in names:
                if name == 'cache':
                    continue
                folder = self.root / 'inputs' / day / name
                try:
                    digests[name] = inputs.verify(folder, day, name, self.release)
                    folders[name] = folder
                except FileNotFoundError:
                    self.results[name] = ('missing', '', {})
                except Exception:
                    self.results[name] = ('input', '', {})
            if not folders and 'cache' not in names:
                return
            if self.account != 'ok' or time.monotonic() - self.last_query > 60:
                raise Abort('offline')
            if self.clock_ok is not True:
                raise Abort('clock')
            data, verified = auction(self.host, self.root, day, folders, guard, cache='cache' in names)
            if self.halted() or self.closing():
                raise Abort('stopped')
            for name, reply in data.items():
                if name == 'cache':
                    self.results[name] = ('done' if reply['complete'] else 'unverified', '', reply)
                    continue
                orders = check_orders(reply['orders'], self.info['protected'])
                counts = {k: reply[k] for k in ('raw', 'accepted', 'matched')}
                if any(type(v) is not int or v < 0 for v in counts.values()):
                    raise Abort('worker')
                if not 0 < counts['matched'] <= counts['accepted'] <= counts['raw']:
                    raise Abort('push')
                self.results[name] = ('done' if verified else 'unverified', digests[name], dict(
                    release=self.release, reference=REFERENCE, dispatch=False, orders=orders, **counts,
                    review=(self.state / 'review.json').exists(), checked=self.checked.isoformat(), unknown=self.info['unknown'], frozen=self.info['frozen']))
        except Exception as exc:
            reason = exc.args[0] if isinstance(exc, Abort) else 'worker'
            for name in names:
                self.results.setdefault(name, (reason, digests.get(name, ''), {}))

    def backup_path(self, day):
        return self.root / 'private' / (day + '.sqlite')

    def reconcile(self, day, current):
        # Read-only broker checks. Unattributed lots never become strategy inventory.
        for at in sorted({at for n in inputs.ALLOWED[self.host] for at in CLOSE[n]}):
            if current[:5] != at:
                continue
            if self.db.execute('SELECT 1 FROM checks WHERE day=? AND stamp=?', (day, at)).fetchone():
                continue
            if self.last_check == (day, at):
                continue
            self.last_check = day, at
            self.refresh()
            if self.account == 'ok':
                with self.db:
                    self.db.execute('INSERT INTO checks VALUES(?,?,?,?)', (day, at,
                                    json.dumps(self.info), self.checked.isoformat()))
        if current >= '16:10' and not self.backup_path(day).exists():
            with atomic_file(self.backup_path(day)) as tmp, closing(sqlite3.connect(tmp)) as backup:
                self.db.backup(backup)
                if backup.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('backup')

    def tick(self, stamp):
        day, current = stamp.date().isoformat(), clock(stamp)
        if self.worker and not self.worker.is_alive():
            self.finish()
        if not self.busy:
            self.prep.tick(stamp, not self.halted() and not self.closing() and modes(self.root, self.host)['M1'] == 'shadow')
            # The time service may recover (or lose sync) overnight. Refresh
            # independently of QMT and never adjust the machine clock here.
            if day != self.last_day or time.monotonic() - self.last_clock_check >= (300 if self.clock_ok else 60):
                self.check_clock()
            if day != self.last_day:
                self.info, self.account, self.checked = {}, 'idle', None
                self.last_day, self.last_query = day, -1e9
            if day in inputs.PREVIOUS and '08:30' <= current < '16:30':
                interval = 60 if self.account == 'offline' else 300
                if time.monotonic() - self.last_query >= interval:
                    self.refresh()
                self.reconcile(day, current)
                if not self.halted() and not self.closing():
                    config = modes(self.root, self.host)
                    names = [n for n, (left, right) in WINDOW.items() if config.get(n) == 'shadow'
                             and inputs.eligible(day, n) and left <= current < right
                             and not self.db.execute('SELECT 1 FROM runs WHERE day=? AND name=?', (day, n)).fetchone()]
                    # Collection also runs on a no-buy day, only after dedicated local enablement.
                    if (config['M1'] == 'shadow' and WINDOW['M1'][0] <= current < WINDOW['M1'][1]
                            and (self.state / 'collect-auction.enabled').is_file()
                            and (self.root / 'rolling').is_dir()
                            and not self.db.execute("SELECT 1 FROM runs WHERE day=? AND name='cache'", (day,)).fetchone()):
                        names.append('cache')
                    if names:
                        self.check_clock()
                        if time.monotonic() - self.last_query > 10:
                            self.refresh()
                        self.claim(day, names)
                        self.results = {}
                        self.worker = threading.Thread(target=self.compute, args=(day, names))
                        self.worker.start()
            else:
                if self.account == 'ok' and time.monotonic() - self.last_query >= 300:
                    self.account, self.checked = 'idle', None
                if day in inputs.PREVIOUS and current >= '16:30' and not self.backup_path(day).exists():
                    # Late recovery can still preserve the ledger. Never replay a missed query.
                    self.reconcile(day, current)
        if time.monotonic() - self.last_beat >= 10:
            self.heartbeat()

    def serve(self):
        self.watch.start()
        try:
            while not self.closing():
                self.tick(now())
                self.exit.wait(1)
        except Exception as exc:
            self.note_failure('tick', exc)
            raise
        finally:
            self.exit.set()
            self.prep.close()
            if self.worker:
                self.worker.join(35)
                if not self.worker.is_alive():
                    self.finish()
            self.watch.join(5)
            self.heartbeat(shutdown=True)
            (self.state / 'shutdown').unlink(missing_ok=True)


def session_id():
    import ctypes
    value = ctypes.c_ulong()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(value)) or not value.value:
        raise RuntimeError('interactive login required')
    return value.value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['bind', 'serve', 'status', 'stop', 'shutdown', 'install', 'mode',
                                            'source', 'seed', 'models', 'setup-daily', 'check-daily'])
    parser.add_argument('--host', required=True, choices=inputs.ALLOWED)
    parser.add_argument('--strategy')
    parser.add_argument('--mode', choices=MODES)
    parser.add_argument('--day')
    parser.add_argument('--source', choices=['published', 'local'])
    parser.add_argument('--sha256')
    args = parser.parse_args()
    host, cmd = args.host, args.command
    root = Path(os.environ['LOCALAPPDATA']) / 'sbw-node'
    state = root / 'state'
    if RELEASE.parent != root / 'releases' or (root / 'active.txt').read_text('ascii').strip() != RELEASE.name:
        raise ValueError('inactive release')
    for key in list(os.environ):
        if key.startswith(('BIGQMT_', 'QMT_', 'TUSHARE_', 'VALKEY_')):
            del os.environ[key]
    for key in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
        os.environ[key] = '1'
    if cmd == 'stop':
        stop(state)
        return
    if cmd == 'shutdown':
        save(state / 'shutdown', True)
        return
    shm_local._require_host(host)
    if cmd == 'status':
        print(autonomous_snapshot((root / 'public/status.json').read_bytes(), host, now()).model_dump_json())
    elif cmd in ('setup-daily', 'check-daily'):
        from deploy.trading.windows.daily_source import check
        stamp = now()
        if (args.day not in inputs.PREVIOUS or args.day > stamp.date().isoformat()
                or '08:30' <= clock(stamp) < '16:30'):
            raise ValueError('invalid daily check')
        with exclusive_file(state / 'maintenance.lock'):
            try:
                print(json.dumps(check(root, args.day, provision=cmd == 'setup-daily')))
            except Exception as exc:
                raise SystemExit('daily check failed ' + type(exc).__name__) from None
    elif cmd in ('seed', 'models'):
        if not re.fullmatch('[0-9a-f]{64}', args.sha256 or '') or '08:30' <= clock(now()) < '16:30':
            raise ValueError('invalid maintenance request')
        from deploy.trading.windows import annual_models, seed_rolling
        with exclusive_file(state / 'maintenance.lock'):
            archive = root / (args.sha256 + '.zip')
            loader = seed_rolling if cmd == 'seed' else annual_models
            loader.receive(root, archive, args.sha256)
            archive.unlink()
    elif cmd == 'install':
        if (args.strategy not in inputs.ALLOWED[host] or args.day != now().date().isoformat()
                or not '08:30' <= clock(now()) < WINDOW[args.strategy][0]):
            raise ValueError('outside publication window')
        inputs.install(root, host, RELEASE.name, args.day, args.strategy, args.sha256)
        (root / (args.sha256 + '.zip')).unlink(missing_ok=True)
    else:
        with exclusive_file(state / 'manager.lock'):
            if cmd == 'bind':
                shm_local.bind(host, root)
                if not (state / 'modes.json').exists():
                    save(state / 'modes.json', {s: 'shadow' for s in inputs.ALLOWED[host]})
            elif cmd == 'source':
                if not args.source or '08:30' <= clock(now()) < '16:30':
                    raise ValueError('invalid source change')
                if args.source == 'local':
                    proof = json.loads((state / 'matched.json').read_bytes())
                    if (proof['release'] != RELEASE.name or proof['day'] not in inputs.PREVIOUS
                            or not (root / 'rolling').is_dir()):
                        raise ValueError('verify same-release candidate parity first')
                save(state / 'input-source.json', args.source)
            elif cmd == 'mode':
                config = modes(root, host)
                if args.strategy not in config or args.mode is None:
                    raise ValueError('invalid strategy or mode')
                config[args.strategy] = args.mode
                save(state / 'modes.json', config)
            else:
                modes(root, host)
                with closing(sqlite3.connect(root / 'private/node.sqlite')) as db:
                    Manager(host, root, RELEASE.name, session_id(), db).serve()


if __name__ == '__main__':
    main()
