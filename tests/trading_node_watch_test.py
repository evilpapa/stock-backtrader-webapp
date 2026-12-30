"""Synthetic tests for node_watch (no Windows, real certs, sockets, or network)."""
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from deploy.trading.windows import node_watch

NOW = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
ACCOUNT = 'synthetic-acct'


def make_model(host='acer', age=0.0, stopped=False, unknown=0, account='ok', phase='running', issued=None):
    if issued is None:
        issued = NOW - timedelta(seconds=age)
    return SimpleNamespace(host=host, issued=issued, phase=phase, stopped=stopped,
                           unknown=unknown, account=account, other_secret='must-not-copy')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'public').mkdir()
        self.calls = []
        self.models = {}
        def snapshot(raw, host, now, max_age=60):
            self.calls.append((raw, host, now, max_age))
            configured = self.models.get(host)
            if isinstance(configured, Exception):
                raise configured
            if isinstance(configured, dict):
                opts = dict(configured)
                if 'issued' not in opts and 'age' not in opts:
                    opts['issued'] = now
                return make_model(host=host, **opts)
            if host in self.models:
                return configured
            raise ValueError('missing')
        self.snapshot = snapshot
        self.old_snapshot = node_watch.autonomous_snapshot
        node_watch.autonomous_snapshot = snapshot
        self.write_status('acer', b'{"host":"acer"}')
        self.write_status('dell', b'{"host":"dell"}')
        self.models = {'acer': {}, 'dell': {}}

    def tearDown(self):
        node_watch.autonomous_snapshot = self.old_snapshot
        self.tmp.cleanup()

    def write_status(self, source_host, data):
        path = self.root / 'public' / 'status.json'
        if source_host == 'dell':
            path.write_bytes(data)
        else:
            path.write_bytes(data)

    def status(self):
        return json.loads((self.root / 'watch' / 'status.json').read_text(encoding='ascii'))

    def events(self):
        path = self.root / 'watch' / 'events.jsonl'
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding='ascii').splitlines() if line]

    def test_evaluate_fields_and_conditions(self):
        raw = b'{"host":"acer"}'
        result = node_watch._evaluate('acer', raw, NOW)
        self.assertEqual(self.calls[-1], (raw, 'acer', NOW, 60))
        self.assertEqual(result['state'], 'ok')
        self.assertFalse(result['alarm'])
        self.assertNotIn('other_secret', result)
        self.assertEqual(result['phase'], 'running')
        self.assertEqual(result['issued'], NOW.isoformat())
        self.assertEqual(result['unknown'], 0)
        self.assertEqual(result['account'], 'ok')

        self.models['acer'] = {'stopped': True}
        self.assertEqual(node_watch._evaluate('acer', raw, NOW)['state'], 'stopped')
        self.models['acer'] = {'unknown': 2}
        r = node_watch._evaluate('acer', raw, NOW)
        self.assertEqual((r['state'], r['reasons']), ('unknown', ['unknown']))
        self.models['acer'] = {'account': 'offline'}
        r = node_watch._evaluate('acer', raw, NOW)
        self.assertEqual(r['state'], 'offline')
        self.assertIn('account_offline', r['reasons'])
        self.models['acer'] = {'unknown': None}
        self.assertEqual(node_watch._evaluate('acer', raw, NOW)['state'], 'ok')
        self.models['acer'] = {'stopped': True, 'unknown': 1, 'account': 'idle'}
        r = node_watch._evaluate('acer', raw, NOW)
        self.assertEqual(r['state'], 'stopped')
        self.assertEqual(r['reasons'], ['stopped', 'unknown'])

    def test_evaluate_stale_future_and_errors(self):
        raw = b'{"host":"acer"}'
        self.models['acer'] = {'age': 61}
        r = node_watch._evaluate('acer', raw, NOW)
        self.assertEqual(r['state'], 'stale')
        self.assertIn('stale', r['reasons'])
        self.models['acer'] = {'age': -1}
        self.assertEqual(node_watch._evaluate('acer', raw, NOW)['state'], 'stale')
        self.models['acer'] = ValueError('stale checkpoint')
        self.assertEqual(node_watch._evaluate('acer', raw, NOW)['state'], 'stale')
        self.models['acer'] = ValueError('stale')
        self.assertEqual(node_watch._evaluate('acer', raw, NOW)['state'], 'stale')
        self.models['acer'] = ValueError('broken summary')
        self.assertEqual(node_watch._evaluate('acer', raw, NOW)['state'], 'offline')
        self.models['acer'] = ValueError('bad')
        old_raw = json.dumps({'host': 'acer', 'issued': (NOW - timedelta(seconds=90)).isoformat()}).encode()
        self.assertEqual(node_watch._evaluate('acer', old_raw, NOW)['state'], 'stale')
        self.assertEqual(node_watch._evaluate('acer', None, NOW)['state'], 'offline')
        self.models['acer'] = {'host': 'dell'}
        self.assertEqual(node_watch._evaluate('acer', raw, NOW)['state'], 'offline')
        self.models['acer'] = SimpleNamespace(host='acer', issued=NOW, stopped='no', unknown=0, account='ok', phase='x')
        self.assertEqual(node_watch._evaluate('acer', raw, NOW)['state'], 'offline')
        self.models['acer'] = SimpleNamespace(host='acer', issued=NOW, stopped=False, unknown=True, account='ok', phase='x')
        self.assertEqual(node_watch._evaluate('acer', raw, NOW)['state'], 'offline')

    def test_dedupe_and_recovery_records_local_only(self):
        raw = b'{"host":"acer"}'
        node_watch._record_cycle(self.root, 'acer', NOW, {'acer': raw})
        self.assertEqual(self.status()['state'], 'ok')
        self.assertEqual(self.events(), [])
        self.models['acer'] = {'stopped': True}
        node_watch._record_cycle(self.root, 'acer', NOW + timedelta(seconds=30), {'acer': raw})
        ev = self.events()
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]['kind'], 'alert')
        self.assertEqual(ev[0]['after'], 'stopped')
        self.assertEqual(ev[0]['before'], 'ok')
        # same condition at next tick is deduplicated
        node_watch._record_cycle(self.root, 'acer', NOW + timedelta(seconds=60), {'acer': raw})
        self.assertEqual(len(self.events()), 1)
        # recovery is recorded once
        self.models['acer'] = {}
        node_watch._record_cycle(self.root, 'acer', NOW + timedelta(seconds=90), {'acer': raw})
        ev = self.events()
        self.assertEqual(len(ev), 2)
        self.assertEqual(ev[-1]['kind'], 'recovery')
        self.assertEqual(ev[-1]['before'], 'stopped')
        self.assertEqual(ev[-1]['after'], 'ok')
        node_watch._record_cycle(self.root, 'acer', NOW + timedelta(seconds=120), {'acer': raw})
        self.assertEqual(len(self.events()), 2)
        text = (self.root / 'watch' / 'status.json').read_text(encoding='ascii')
        self.assertNotIn(ACCOUNT, text)
        self.assertNotIn('other_secret', text)

    def test_observer_records_loss_and_recovery(self):
        node_watch.record(self.root, None, NOW)
        node_watch.record(self.root, b'{}', NOW + timedelta(seconds=10))
        self.assertEqual([event['kind'] for event in self.events()], ['alert', 'recovery'])
        with self.assertRaises(ValueError):
            node_watch.run('dell', self.root, threading.Event())

    def test_status_bounds_and_event_size_cap(self):
        oversized = b'x' * (node_watch.MAX_STATUS_BYTES + 1)
        (self.root / 'public' / 'status.json').write_bytes(oversized)
        self.models['acer'] = {}
        status = node_watch.record(self.root, node_watch._read_bounded(self.root / 'public/status.json'), NOW)
        self.assertEqual(status['sources']['acer']['state'], 'offline')
        self.assertLessEqual((self.root / 'watch' / 'status.json').stat().st_size, node_watch.MAX_STATUS_BYTES)
        # force many transitions and keep bounded files
        raw = b'{"host":"acer"}'
        with mock.patch.object(node_watch, 'MAX_EVENTS_BYTES', 300):
            for i in range(40):
                node_watch._append_event(self.root, {
                    'at': NOW.isoformat(), 'host': 'acer', 'source': 'acer', 'kind': 'alert',
                    'before': 'ok', 'after': 'unknown', 'reasons': ['unknown'], 'n': i,
                })
        main = self.root / 'watch' / 'events.jsonl'
        backup = self.root / 'watch' / 'events.jsonl.1'
        self.assertTrue(main.is_file())
        self.assertLessEqual(main.stat().st_size, 300)
        if backup.exists():
            self.assertLessEqual(backup.stat().st_size, 300)
