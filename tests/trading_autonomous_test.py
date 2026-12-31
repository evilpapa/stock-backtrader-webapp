"""Offline node lifecycle. All account, clock and quote sources are synthetic."""
from datetime import datetime, timedelta
import hashlib
import json
import sqlite3
import zipfile

import pytest

from deploy.trading.windows import autonomous as app, node_control, node_inputs as inputs, node_session
from src.monitor_summary import autonomous_snapshot

DAY = '2026-12-30'
VERSION = 'a' * 64
STAMP = datetime.fromisoformat(DAY + 'T09:16:00+08:00')
CODE = '000001.SZ'


def bundle(root, previous='2026-12-29', extra=False):
    raw = json.dumps({CODE: .25}).encode()
    path = root / 'stage.zip'
    manifest = dict(schema=1, strategy='M1', trade_date=DAY, signal_date=previous,
                    files={name: hashlib.sha256(raw).hexdigest() for name in inputs.files('M1')})
    with zipfile.ZipFile(path, 'w') as z:
        for name in manifest['files']:
            z.writestr(name, raw)
        z.writestr('manifest.json', json.dumps(manifest))
        if extra:
            z.writestr('../other', 'no')
    sha = inputs.digest(path)
    path.rename(root / f'{sha}.zip')
    return sha


@pytest.fixture
def manager(tmp_path, monkeypatch):
    app.save(tmp_path / 'state/modes.json', {s: 'shadow' for s in inputs.ALLOWED['acer']})
    monkeypatch.setattr(app, 'clock_ok', lambda: True)
    monkeypatch.setattr(app, 'now', lambda: STAMP)
    monkeypatch.setattr(app.shm_local, 'snapshot', lambda *_: dict(unknown=1, frozen=False, protected=[CODE]))
    order = dict(client_id='demo', quantity=100, limit_price=10., symbol=CODE, side='buy')
    monkeypatch.setattr(app, 'auction', lambda *a, **kw: (
        {'M1': dict(orders=[order], raw=1, matched=1, accepted=1)}, True))
    db = sqlite3.connect(':memory:')
    yield app.Manager('acer', tmp_path, VERSION, 2, db)
    db.close()


def install(manager):
    sha = bundle(manager.root)
    inputs.install(manager.root, 'acer', VERSION, DAY, 'M1', sha)
    return sha


def test_end_to_end_and_restart(manager):
    sha = install(manager)
    manager.tick(STAMP)
    manager.worker.join(5)
    manager.tick(STAMP)
    assert manager.worker is None
    stage, actual, payload = manager.db.execute('select stage,digest,payload from runs').fetchone()
    assert (stage, actual) == ('done', sha)
    plan = json.loads(payload)
    assert plan['unknown'] == 1 and plan['review'] and not plan['dispatch']
    assert plan['orders'][0]['protected'] and not plan['orders'][0]['dispatch']
    raw = (manager.root / 'public/status.json').read_bytes()
    assert CODE.encode() not in raw
    item = autonomous_snapshot(raw, 'acer', STAMP)
    assert item.phase == 'blocked' and item.review and item.workers[0].plans == 1
    reboot = app.Manager('acer', manager.root, VERSION, 2, manager.db)
    reboot.tick(STAMP)
    assert reboot.worker is None and manager.db.execute('select count(*) from runs').fetchone()[0] == 1


def test_crash_never_replays(manager):
    manager.claim(DAY, ['M1'])
    reboot = app.Manager('acer', manager.root, VERSION, 2, manager.db)
    reboot.tick(STAMP)
    assert reboot.worker is None
    assert reboot.status('M1', 'shadow', STAMP).stage == 'interrupted'


def test_late_and_halt(manager):
    install(manager)
    late = STAMP + timedelta(minutes=4)
    manager.tick(late)
    assert manager.status('M1', 'shadow', late).stage == 'missed'
    app.stop(manager.state)
    manager.tick(STAMP)
    assert manager.worker is None and manager.halted()
    assert manager.status('M1', 'shadow', STAMP).stage == 'stopped'


def test_config_modes(manager):
    assert app.modes(manager.root, 'acer')['M1'] == 'shadow'
    with pytest.raises(ValueError):
        app.modes(manager.root, 'dell')
    app.save(manager.state / 'modes.json', {'M1': 'auto'})
    with pytest.raises(ValueError):
        app.modes(manager.root, 'acer')
    with pytest.raises(ValueError):
        node_control.action('acer', 'mode', 'M2', 'shadow')
    with pytest.raises(ValueError):
        node_control.action('acer', 'mode', 'M1', 'auto')


def test_package_identity_and_integrity(manager):
    root = manager.root
    sha = install(manager)
    inputs.install(root, 'acer', VERSION, DAY, 'M1', sha)
    for host, version in [('dell', VERSION), ('acer', 'b' * 64)]:
        with pytest.raises(ValueError):
            inputs.install(root, host, version, DAY, 'M1', sha)
    folder = root / 'inputs' / DAY / 'M1'
    (folder / 'premarket.parquet').write_text('{}')
    with pytest.raises(ValueError):
        inputs.verify(folder, DAY, 'M1', VERSION)


@pytest.mark.parametrize('fields', [dict(previous='2026-12-28'), dict(extra=True)])
def test_package_rejects_invalid(tmp_path, fields):
    with pytest.raises(ValueError):
        inputs.install(tmp_path, 'acer', VERSION, DAY, 'M1', bundle(tmp_path, **fields))
    assert not (tmp_path / 'inputs' / DAY / 'M1').exists()


def test_calendar():
    assert inputs.PREVIOUS['2027-01-04'] == '2026-12-31'
    assert not inputs.eligible('2027-12-31', 'M1')
    assert not inputs.eligible('2026-12-31', 'M1')
    assert not inputs.eligible('2027-01-04', 'M2')
    assert not inputs.eligible('2027-01-01', 'M1')


@pytest.mark.parametrize('field,value', [('side', 'sell'), ('quantity', 101), ('limit_price', 1e6),
                                          ('limit_price', float('nan')), ('quantity', True)])
def test_reject_bad_order(field, value):
    order = dict(client_id='a', symbol=CODE, side='buy', quantity=100, limit_price=10.)
    with pytest.raises(ValueError):
        node_session.check_orders([order, order], [])
    order[field] = value
    with pytest.raises(ValueError):
        node_session.check_orders([order], [])


def test_backup_and_check_independent_of_buys(manager):
    app.stop(manager.state)
    for _ in range(2):
        manager.reconcile(DAY, '16:05:01')
    manager.reconcile(DAY, '16:10:02')
    with sqlite3.connect(manager.backup_path(DAY)) as db:
        assert db.execute('select count(*) from checks').fetchone()[0] == 1
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_monitor_rejects_future_stale_wrong_host_and_conflict(manager):
    manager.tick(STAMP + timedelta(minutes=5))
    raw = (manager.root / 'public/status.json').read_bytes()
    for host, delta in [('dell', 0), ('acer', -1), ('acer', 61)]:
        with pytest.raises(ValueError):
            autonomous_snapshot(raw, host, STAMP + timedelta(seconds=delta))
    dest = manager.root / 'collector'
    item = node_control.store(dest, 'acer', raw, STAMP)
    for change in [dict(release='b'*64), dict(dispatch=True), dict(code=CODE),
                   dict(issued=STAMP - timedelta(seconds=10))]:
        changed = json.dumps({**item.model_dump(mode='json'), **change}, default=str).encode()
        with pytest.raises(ValueError):
            node_control.store(dest, 'acer', changed, STAMP)


def test_node_ui_is_read_only(manager, monkeypatch):
    from streamlit.testing.v1 import AppTest
    manager.tick(STAMP + timedelta(minutes=5))
    raw = (manager.root / 'public/status.json').read_bytes()
    node_control.store(manager.root, 'acer', raw, STAMP)
    monkeypatch.setenv('QUANT_NODE_MONITOR_DIR', str(manager.root))
    ui = AppTest.from_string('''
from src.frames.trading_monitor import _render_autonomous_nodes
from datetime import datetime
_render_autonomous_nodes(datetime.fromisoformat('2026-12-30T09:16:05+08:00'), 60)
''').run()
    assert not ui.exception and not ui.button
    assert len(ui.table) == 2
    assert any('待复核' in w.value for w in ui.warning)
    assert not any('Dell' in w.value for w in ui.warning)


def test_publish_only_acer_and_calendar_skip(tmp_path, monkeypatch):
    from deploy.trading.windows import build_inputs
    tick = [datetime.fromisoformat('2027-01-04T08:53:00+08:00')]

    class Clock:
        @staticmethod
        def now(tz):
            return tick[0]

    calls = []
    def build(strategy, day, path):
        calls.append(('built', strategy, day))
        path.write_bytes(b'synthetic models')
        return inputs.digest(path)

    def upload(host, path, timeout):
        assert inputs.digest(path) == path.stem
        calls.append(('upload', host))

    def installed(host, command, strategy, day, sha):
        assert sha == hashlib.sha256(b'synthetic models').hexdigest()
        calls.append((command, host, strategy))

    monkeypatch.setattr(node_control, 'datetime', Clock)
    monkeypatch.setattr(build_inputs, 'build_inputs', build)
    monkeypatch.setattr(node_control, 'ssh', upload)
    monkeypatch.setattr(node_control, 'action', installed)
    with pytest.raises(ValueError):
        node_control.publish(['dell'], ['M1'], tmp_path)
    assert not node_control.publish(['acer'], ['M1'], tmp_path)
    assert calls == [('built', 'M1', '2027-01-04'), ('upload', 'acer'), ('install', 'acer', 'M1')]
    calls.clear()
    tick[0] = tick[0].replace(day=1)
    assert not node_control.publish(['acer'], ['M1'], tmp_path)
    assert not calls
    tick[0] = tick[0].replace(day=4, hour=10)
    with pytest.raises(ValueError):
        node_control.publish(['acer'], ['M1'], tmp_path)


def test_urgent_stops_and_review_persist(manager, monkeypatch):
    manager.refresh()
    assert (manager.state / 'review.json').exists()
    monkeypatch.setattr(app.shm_local, 'snapshot', lambda *_: dict(unknown=0, frozen=False, protected=[]))
    manager.refresh()
    manager.heartbeat()
    item = autonomous_snapshot((manager.root / 'public/status.json').read_bytes(), 'acer', STAMP)
    assert item.review and not item.unknown and item.phase == 'blocked'
    app.stop(manager.state)
    reboot = app.Manager('acer', manager.root, VERSION, 2, manager.db)
    reboot.tick(STAMP)
    assert reboot.halted() and reboot.worker is None


def test_unavailable_account_still_records_a_terminal_result(manager, monkeypatch):
    install(manager)
    def unavailable(*args):
        raise TimeoutError('must not appear in status')
    monkeypatch.setattr(app.shm_local, 'snapshot', unavailable)
    manager.tick(STAMP)
    manager.worker.join(5)
    manager.tick(STAMP)
    raw = (manager.root / 'public/status.json').read_bytes()
    assert b'must not appear' not in raw
    item = autonomous_snapshot(raw, 'acer', STAMP)
    assert item.account == 'offline' and item.workers[0].stage == 'offline'
    assert item.unknown is None and not item.dispatch


def test_pack_node_builds_deterministic_bundle(tmp_path):
    from deploy.trading.windows import pack_node

    first = tmp_path / 'node-1.zip'
    second = tmp_path / 'node-2.zip'
    digest = pack_node.pack(first)
    assert digest == pack_node.pack(second)
    with zipfile.ZipFile(first) as archive:
        names = set(archive.namelist())
        assert 'deploy/trading/windows/autonomous.py' in names
        assert 'deploy/trading/windows/sessions.json' in names
        assert not any(name.startswith('deploy/trading/fixtures/') for name in names)
        assert b'DEFAULT_SIM_ACCOUNT_ID = "synthetic"' in archive.read('src/utils/small_cap_live.py')


def test_time_service_readback_and_clock_block(manager, monkeypatch):
    raw = b'#: 0(ok)\n#: 5 (NTP)\n' + b'#: 0\n' * 5 + b'#: time.windows.com,0x9 \n#: 10\n'
    raw += b'#: -0.271s\n' + b'#: 0\n' * 5 + b'#: 280.0s\n'
    assert app.valid_time_status(raw)
    for name in (b'ntp.aliyun.com,0x9', b'ntp.tencent.com', b'time.cloudflare.com,0x8'):
        assert app.valid_time_status(raw.replace(b'time.windows.com,0x9', name))
    assert app.valid_time_status(raw.replace(b'0.271', b'0.500'))
    for bad in (raw.replace(b'0(ok)', b'3(bad)'), raw.replace(b'0.271', b'0.501'),
                raw.replace(b'time.windows.com', b'not.time.windows.com'),
                raw.replace(b'0x9', b'0x1'), raw.replace(b'0\n#: 280', b'1\n#: 280')):
        assert not app.valid_time_status(bad)
    for wrong in (b'', raw.replace(b'time.windows.com', b'Local CMOS Clock'),
                  raw.replace(b'0.271', b'1.001'), raw.replace(b'280.0', b'86400.0')):
        assert not app.valid_time_status(wrong)
    install(manager)
    monkeypatch.setattr(app, 'clock_ok', lambda: False)
    monkeypatch.setattr(app, 'auction', lambda *a, **kw: pytest.fail('clock guard'))
    manager.tick(STAMP)
    manager.worker.join(5)
    manager.tick(STAMP)
    assert manager.status('M1', 'shadow', STAMP).stage == 'clock'


def test_after_hours_clock_recovers_and_late_backup_requires_no_broker(manager, monkeypatch):
    stamp = STAMP.replace(hour=19)
    monkeypatch.setattr(app, 'now', lambda: stamp)
    monkeypatch.setattr(app.shm_local, 'snapshot', lambda *_: pytest.fail('after-hours broker query'))
    results = iter([False, True, False])
    monkeypatch.setattr(app, 'clock_ok', lambda: next(results))
    manager.tick(stamp)
    assert manager.clock_ok is False
    raw = (manager.root / 'public/status.json').read_bytes()
    status = autonomous_snapshot(raw, 'acer', stamp)
    assert status.phase == 'blocked' and status.backup and status.account == 'idle'
    with sqlite3.connect(manager.backup_path(DAY)) as backup:
        assert backup.execute('pragma integrity_check').fetchone()[0] == 'ok'
        assert backup.execute('select count(*) from checks').fetchone()[0] == 0
    manager.tick(stamp)
    assert manager.clock_ok is False
    manager.last_clock_check -= 61
    manager.tick(stamp)
    assert manager.clock_ok is True
    manager.last_clock_check -= 61
    manager.tick(stamp)
    assert manager.clock_ok is True
    manager.last_clock_check -= 240
    manager.tick(stamp)
    assert manager.clock_ok is False and not manager.busy


def test_source_cutover_never_mixes_inputs(manager):
    sha = install(manager)
    app.save(manager.state / 'input-source.json', 'local')
    with pytest.raises(ValueError, match='inactive'):
        inputs.install(manager.root, 'acer', VERSION, DAY, 'M1', sha)
    with pytest.raises(ValueError, match='manifest'):
        inputs.install(manager.root, 'acer', VERSION, DAY, 'M1', sha, origin='local')
    with pytest.raises(ValueError):
        app.Manager('dell', manager.root, VERSION, 2, manager.db)


def test_reconnect_requires_current_heartbeat_and_replays_once(manager, monkeypatch):
    from deploy.trading.windows import node_sync
    manager.refresh()
    manager.reconcile(DAY, '16:10')
    manager.heartbeat()
    replica = manager.root / 'replica'
    replica.mkdir()
    received = []
    def read(name):
        received.append(name)
        return (manager.root / 'public/outbox' / name).read_bytes()
    class Clock:
        @staticmethod
        def now(zone):
            return STAMP
    monkeypatch.setattr(node_control, 'datetime', Clock)
    monkeypatch.setattr(node_control.time, 'sleep', lambda delay: None)
    monkeypatch.setattr(node_control, 'pull', lambda _: b'')
    monkeypatch.setattr(node_control, 'read_package', read)
    assert node_control.sync(replica) and not received
    monkeypatch.setattr(node_control, 'pull', lambda _: (manager.root / 'public/status.json').read_bytes())
    assert not node_control.sync(replica)
    assert received == ['manifest.json', 'event-00000001.json', 'daily-' + DAY + '.json']
    received.clear()
    assert not node_control.sync(replica) and received == ['manifest.json']
    state = json.loads((replica / node_sync.PROGRESS_NAME).read_bytes())
    assert state['backlog'] == 0 and state['latest_day'] == DAY


def test_maintenance_builds_only_offline(tmp_path, monkeypatch):
    from deploy.trading.windows import annual_models, seed_rolling
    monkeypatch.setattr(node_control, 'ssh', lambda *a, **kw: pytest.fail('unexpected connection'))
    monkeypatch.setattr(annual_models, 'export_models', lambda day, path: (day, path))
    monkeypatch.setattr(seed_rolling, 'export_seed', lambda *a, **kw: (a[2], a[3], kw['confirmed_empty_st_days']))
    out = tmp_path / 'store.zip'
    calendar = tmp_path / 'cal.json'
    calendar.write_text(json.dumps([DAY]))
    assert node_control.build_archive('build-seed', DAY, out, calendar, [DAY]) == ([DAY], DAY, [DAY])
    assert node_control.build_archive('build-models', '2027-01-04', out) == ('2027-01-04', out)
    with pytest.raises(ValueError):
        node_control.build_archive('build-models', '2026-12-31', out)
    with pytest.raises(ValueError):
        node_control.build_archive('build-seed', '2026-12-31', out, calendar)
    with pytest.raises(ValueError):
        node_control.action('dell', 'start')
    with pytest.raises(ValueError):
        node_control.read_package('../private/node.sqlite')


def test_heartbeat_contention_waits_before_read(tmp_path):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event
    attempted = Event()

    def observe():
        attempted.set()
        with node_control.heartbeat_lock(tmp_path):
            return 'online'

    with ThreadPoolExecutor(max_workers=1) as pool:
        with node_control.heartbeat_lock(tmp_path):
            result = pool.submit(observe)
            assert attempted.wait(2)
            with pytest.raises(TimeoutError):
                result.result(timeout=.04)
        assert result.result(timeout=2) == 'online'


def test_progress_ui_is_separate_from_heartbeat(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest
    monkeypatch.setenv('QUANT_NODE_MONITOR_DIR', str(tmp_path))
    progress = dict(schema_version='node-sync-progress.v1', host='acer', status='partial',
                    checked_at=STAMP.isoformat(), backlog=3, latest_day='2026-12-29')
    path = tmp_path / 'sync-progress.json'
    app.save(path, progress)
    ui = AppTest.from_string('''
from src.frames.trading_monitor import _render_autonomous_nodes
from datetime import datetime
_render_autonomous_nodes(datetime.fromisoformat('2026-12-30T09:16:10+08:00'), 60)
''').run()
    assert not ui.exception and any('暂无有效心跳' in w.value for w in ui.warning)
    assert any('2026-12-29' in c.value and '待接收事件 3' in c.value for c in ui.caption)
    app.save(path, {**progress, 'host': 'dell'})
    ui.run()
    assert any('暂无有效回传进度' in c.value for c in ui.caption)


def test_save_retries_transient_permission_error_and_cleans_up_on_persistent_failure(tmp_path, monkeypatch):
    from pathlib import Path
    target = tmp_path / 'public/status.json'
    real_replace = Path.replace
    attempts = []

    def flaky_replace(self, dest):
        attempts.append(dest)
        if len(attempts) < 3:
            raise PermissionError('simulated Windows concurrent reader lock')
        return real_replace(self, dest)

    monkeypatch.setattr(Path, 'replace', flaky_replace)
    monkeypatch.setattr(app.time, 'sleep', lambda _: None)
    app.save(target, {'ok': True})
    assert len(attempts) == 3
    assert json.loads(target.read_text('utf8')) == {'ok': True}

    def always_locked(self, dest):
        raise PermissionError('persistent lock')

    monkeypatch.setattr(Path, 'replace', always_locked)
    with pytest.raises(PermissionError):
        app.save(target, {'ok': False})
    assert [p.name for p in target.parent.iterdir()] == ['status.json']


def test_publish_cli_handles_stale_or_offline_node_without_traceback(monkeypatch, capsys, tmp_path):
    import sys
    monkeypatch.setattr(node_control, 'ROOT', tmp_path)
    monkeypatch.setattr(node_control, 'pull', lambda host: b'')
    monkeypatch.setattr(node_control.time, 'sleep', lambda _: None)
    monkeypatch.setattr(sys, 'argv', ['sbw-node', 'publish'])
    assert node_control.main() is True
    assert 'acer offline or stale' in capsys.readouterr().out


def test_heartbeat_lock_never_refreshes_stale_status_or_replays(manager, monkeypatch):
    write = app.save
    def lock(path, value):
        if path.name == 'status.json':
            raise PermissionError('do not log this private path')
        return write(path, value)
    monkeypatch.setattr(app, 'save', lock)
    manager.heartbeat()
    manager.heartbeat()
    assert manager.beat_failures == 2 and not (manager.root / 'public/status.json').exists()
    with pytest.raises(PermissionError):
        manager.heartbeat()
    failure = json.loads((manager.state / 'last-failure.json').read_bytes())
    assert failure['stage'] == 'heartbeat' and failure['failed_heartbeats'] == 3
    assert 'private path' not in str(failure)
    monkeypatch.setattr(app, 'save', write)
    manager.heartbeat()
    assert manager.beat_failures == 0 and manager.db.execute('SELECT count(*) FROM runs').fetchone()[0] == 0
