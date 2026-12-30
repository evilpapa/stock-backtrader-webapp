"""Synthetic tests for node_sync (local temp dirs/sqlite only; no repo/network)."""
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from deploy.trading.windows import node_sync

NOW = datetime(2026, 12, 30, 7, 10, 0, tzinfo=timezone.utc)
RELEASE = 'a' * 64
WORKER = SimpleNamespace(strategy='M1', mode='shadow', stage='ready', plans=0, protected=0)


def make_summary(**changes):
    data = dict(host='acer', issued=NOW, release=RELEASE, session=42, phase='idle',
                stopped=False, dispatch=False, account='ok', checked=NOW,
                unknown=0, frozen=False, workers=[WORKER], watch=True, review=False, backup=False)
    data.update(changes)
    return SimpleNamespace(**data)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.acer_root = self.base / 'acer'
        self.linux_root = self.base / 'linux'
        self.db = sqlite3.connect(':memory:')
        self.db.execute('CREATE TABLE runs(day TEXT, name TEXT, stage TEXT, digest TEXT, payload TEXT, PRIMARY KEY(day,name))')
        self.db.execute('CREATE TABLE checks(day TEXT, stamp TEXT, result TEXT, checked TEXT, PRIMARY KEY(day,stamp))')

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def outbox(self):
        return self.acer_root / 'public' / 'outbox'

    def manifest(self):
        return json.loads((self.outbox() / 'manifest.json').read_text('ascii'))

    def reader(self, box=None, overrides=None, calls=False):
        box = box or self.outbox()
        overrides = overrides or {}
        record = []
        def read(name):
            assert name in ('manifest.json',) or name.startswith('event-') or name.startswith('daily-')
            assert '/' not in name and '\\' not in name and '..' not in name
            record.append(name)
            if name in overrides:
                value = overrides[name]
                if isinstance(value, Exception):
                    raise value
                return value
            return (Path(box) / name).read_bytes()
        return read, record

    def pull_ok(self, box=None, overrides=None):
        read, calls = self.reader(box, overrides)
        result = node_sync.pull(self.linux_root, read)
        return result, calls


class EmitTests(Base):
    def test_events_are_monotonic_deduped_and_recovery(self):
        node_sync.emit(self.acer_root, self.db, make_summary())
        self.assertEqual(self.manifest()['last_seq'], 0)
        node_sync.emit(self.acer_root, self.db, make_summary(stopped=True, phase='stopped'))
        manifest = self.manifest()
        self.assertEqual(manifest['last_seq'], 1)
        self.assertEqual([e['seq'] for e in manifest['events']], [1])
        event = json.loads((self.outbox() / 'event-00000001.json').read_text('ascii'))
        self.assertEqual(event['event'], 'alert')
        self.assertEqual(event['added'], ['stopped'])
        self.assertEqual(event['at'], NOW.isoformat())
        # duplicate heartbeat / same state -> no new package
        node_sync.emit(self.acer_root, self.db, make_summary(stopped=True, phase='stopped', issued=NOW + timedelta(seconds=10)))
        self.assertEqual(self.manifest()['last_seq'], 1)
        self.assertEqual(sorted(p.name for p in self.outbox().glob('event-*.json')), ['event-00000001.json'])
        # new risk while already stopped -> monotonic next seq
        node_sync.emit(self.acer_root, self.db, make_summary(stopped=True, phase='stopped', unknown=2))
        event2 = json.loads((self.outbox() / 'event-00000002.json').read_text('ascii'))
        self.assertEqual(event2['seq'], 2)
        self.assertEqual(event2['added'], ['unknown'])
        self.assertEqual(event2['event'], 'change')
        # recovery clears all risks in seq 3
        node_sync.emit(self.acer_root, self.db, make_summary(unknown=0))
        event3 = json.loads((self.outbox() / 'event-00000003.json').read_text('ascii'))
        self.assertEqual((event3['seq'], event3['event'], event3['resolved']),
                         (3, 'recovery', ['stopped', 'unknown']))
        self.assertEqual(self.manifest()['last_seq'], 3)
        # clean restart: reload state from same sqlite/outbox
        node_sync.emit(self.acer_root, self.db, make_summary(review=True))
        self.assertEqual(self.manifest()['last_seq'], 4)
        # worker risk stage
        bad = SimpleNamespace(strategy='M1', mode='shadow', stage='push', plans=1, protected=0)
        node_sync.emit(self.acer_root, self.db, make_summary(workers=[bad]))
        event5 = json.loads((self.outbox() / 'event-00000005.json').read_text('ascii'))
        self.assertEqual(event5['added'], ['worker:M1:push'])

    def test_daily_summary_is_desensitized_and_backup_only(self):
        secret_codes = ['600000.SH', 'SECRET-ACCOUNT', '123456.78']
        payload = json.dumps({
            'orders': [
                {'symbol': '600000.SH', 'quantity': 100, 'price': 123.45, 'protected': True},
                {'symbol': '000001.SZ', 'quantity': 200, 'protected': False},
            ],
            'raw': 3, 'accepted': 2, 'matched': 2, 'review': True, 'unknown': 1, 'frozen': True,
            'account': 'SECRET-ACCOUNT', 'amount': 123456.78,
        })
        self.db.execute("INSERT INTO runs VALUES(?,?,?,?,?)",
                        ('2026-12-30', 'M1', 'done', 'b' * 64, payload))
        self.db.execute("INSERT INTO runs VALUES(?,?,?,?,?)",
                        ('2026-12-30', 'SECRET-STRATEGY', 'missing', '', '{}'))
        self.db.execute("INSERT INTO checks VALUES(?,?,?,?)",
                        ('2026-12-30', '15:15', json.dumps({'protected': ['600000.SH'], 'cash': 999999}),
                         '2026-12-30T07:15:00+00:00'))
        self.db.commit()
        # backup false -> no daily
        node_sync.emit(self.acer_root, self.db, make_summary(backup=False))
        self.assertEqual(self.manifest()['daily'], [])
        # backup true -> daily package with stats only, no private data
        node_sync.emit(self.acer_root, self.db, make_summary(backup=True))
        manifest = self.manifest()
        self.assertEqual(len(manifest['daily']), 1)
        self.assertEqual(manifest['daily'][0]['day'], '2026-12-30')
        daily_text = (self.outbox() / 'daily-2026-12-30.json').read_text('ascii')
        daily = json.loads(daily_text)
        self.assertEqual(daily['kind'], 'daily')
        self.assertEqual(daily['day'], '2026-12-30')
        stats = daily['stats']
        self.assertEqual(stats['runs']['M1']['runs'], 1)
        self.assertEqual(stats['runs']['M1']['stages'], {'done': 1})
        self.assertEqual(stats['runs']['M1']['orders'], 2)
        self.assertEqual(stats['runs']['M1']['protected'], 1)
        self.assertEqual(stats['runs']['M1']['raw'], 3)
        self.assertEqual(stats['runs']['M1']['accepted'], 2)
        self.assertEqual(stats['runs']['M1']['matched'], 2)
        self.assertEqual(stats['checks']['count'], 1)
        self.assertEqual(stats['checks']['stamps'], ['15:15'])
        self.assertEqual(stats['input_digests'], ['b' * 64])
        for secret in secret_codes + ['SECRET-STRATEGY', '999999']:
            self.assertNotIn(secret, daily_text)
        # repeated emit / same day does not create duplicate daily or change first snapshot
        self.db.execute("UPDATE checks SET stamp='15:18' WHERE stamp='15:15'")
        self.db.commit()
        node_sync.emit(self.acer_root, self.db, make_summary(backup=True, issued=NOW + timedelta(seconds=10)))
        manifest2 = self.manifest()
        self.assertEqual(len(manifest2['daily']), 1)
        self.assertEqual(manifest2['daily'][0]['sha256'], manifest['daily'][0]['sha256'])

    def test_reject_dispatch_and_history_rollback(self):
        with self.assertRaises(ValueError):
            node_sync.emit(self.acer_root, self.db, make_summary(dispatch=True))
        night = NOW.replace(hour=17)
        node_sync.emit(self.acer_root, self.db, make_summary(backup=True, issued=night))
        progress, _ = self.pull_ok()
        self.assertEqual(progress['latest_day'], '2026-12-31')
        manifest = self.manifest()
        manifest['daily'] = []
        with self.assertRaisesRegex(ValueError, 'rollback'):
            self.pull_ok(overrides={'manifest.json': json.dumps(manifest).encode()})

    def test_emit_repairs_missing_outbox_files(self):
        node_sync.emit(self.acer_root, self.db, make_summary(stopped=True))
        (self.outbox() / 'event-00000001.json').unlink()
        node_sync.emit(self.acer_root, self.db, make_summary(stopped=True))
        self.assertTrue((self.outbox() / 'event-00000001.json').is_file())
        self.assertEqual(self.manifest()['last_seq'], 1)


class PullTests(Base):
    def setUp(self):
        super().setUp()
        node_sync.emit(self.acer_root, self.db, make_summary(stopped=True, phase='stopped'))
        node_sync.emit(self.acer_root, self.db, make_summary(stopped=True, phase='stopped', unknown=1))
        node_sync.emit(self.acer_root, self.db, make_summary())

    def test_pull_normal_and_duplicate_reentrant(self):
        result, calls = self.pull_ok()
        self.assertEqual(result['status'], 'ok')
        self.assertIsNone(result['error'])
        self.assertEqual((result['last_seq'], result['manifest_last_seq'], result['backlog']), (3, 3, 0))
        self.assertEqual(result['events'], 3)
        self.assertEqual(calls, ['manifest.json', 'event-00000001.json', 'event-00000002.json', 'event-00000003.json'])
        progress_path = self.linux_root / node_sync.PROGRESS_NAME
        self.assertTrue(progress_path.is_file())
        progress = json.loads(progress_path.read_text('ascii'))
        self.assertEqual(progress['last_seq'], 3)
        for field in ('schema_version', 'host', 'checked_at', 'status', 'error', 'last_seq',
                      'manifest_last_seq', 'backlog', 'events', 'last_event_at', 'daily_count',
                      'latest_day', 'daily_days', 'manifest_sha256'):
            self.assertIn(field, progress)
        # second pull is idempotent and does not re-read committed events
        result2, calls2 = self.pull_ok()
        self.assertEqual(result2['last_seq'], 3)
        self.assertEqual(calls2, ['manifest.json'])
        with sqlite3.connect(self.linux_root / node_sync.DB_NAME) as local:
            self.assertEqual(local.execute('SELECT COUNT(*) FROM events').fetchone()[0], 3)
            seqs = [r[0] for r in local.execute('SELECT seq FROM events ORDER BY seq')]
        self.assertEqual(seqs, [1, 2, 3])

    def test_transport_failure_partial_then_resume(self):
        failed = {'event-00000002.json': OSError('link dropped')}
        read, calls = self.reader(overrides=failed)
        result = node_sync.pull(self.linux_root, read)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['error'], 'transport')
        self.assertEqual((result['last_seq'], result['manifest_last_seq'], result['backlog']), (1, 3, 2))
        # resume after disconnection; committed seq1 is not re-read, 2/3 are fetched
        result2, calls2 = self.pull_ok()
        self.assertEqual((result2['status'], result2['last_seq'], result2['backlog']), ('ok', 3, 0))
        self.assertEqual(calls2, ['manifest.json', 'event-00000002.json', 'event-00000003.json'])
        self.assertEqual(result2['events'], 3)
        # manifest fetch failure returns offline and preserves checkpoint
        read_bad, _ = self.reader(overrides={'manifest.json': OSError('offline')})
        result3 = node_sync.pull(self.linux_root, read_bad)
        self.assertEqual((result3['status'], result3['error'], result3['last_seq']), ('offline', 'transport', 3))

    def test_restart_resume_from_local_sqlite(self):
        read1, _ = self.reader(overrides={'event-00000003.json': OSError('drop')})
        first = node_sync.pull(self.linux_root, read1)
        self.assertEqual((first['last_seq'], first['status']), (2, 'partial'))
        node_sync.emit(self.acer_root, self.db, make_summary(review=True))
        result, calls = self.pull_ok()
        self.assertEqual((result['status'], result['last_seq'], result['backlog']), ('ok', 4, 0))
        self.assertEqual(calls, ['manifest.json', 'event-00000003.json', 'event-00000004.json'])
        with sqlite3.connect(self.linux_root / node_sync.DB_NAME) as local:
            rows = local.execute('SELECT seq, at FROM events ORDER BY seq').fetchall()
        self.assertEqual([r[0] for r in rows], [1, 2, 3, 4])
        self.assertEqual(rows[-1][1], NOW.isoformat())

    def test_out_of_order_manifest_is_sorted(self):
        manifest = self.manifest()
        manifest['events'] = list(reversed(manifest['events']))
        custom = self.base / 'custom_outbox'
        custom.mkdir()
        for item in manifest['events']:
            (custom / item['file']).write_bytes((self.outbox() / item['file']).read_bytes())
        raw = json.dumps(manifest).encode('ascii')
        (custom / 'manifest.json').write_bytes(raw)
        result, calls = self.pull_ok(box=custom)
        self.assertEqual((result['status'], result['last_seq']), ('ok', 3))
        self.assertEqual(calls, ['manifest.json', 'event-00000001.json', 'event-00000002.json', 'event-00000003.json'])
        # sequence gap manifest rejected, no local advance
        self.linux_root2 = self.base / 'linux2'
        manifest_bad = json.loads(raw)
        manifest_bad['events'] = [e for e in manifest_bad['events'] if e['seq'] != 2]
        manifest_bad['last_seq'] = 2
        bad_box = self.base / 'bad_box'; bad_box.mkdir()
        for item in manifest_bad['events']:
            (bad_box / item['file']).write_bytes((self.outbox() / item['file']).read_bytes())
        (bad_box / 'manifest.json').write_bytes(json.dumps(manifest_bad).encode('ascii'))
        read, _ = self.reader(box=bad_box)
        with self.assertRaises(ValueError):
            node_sync.pull(self.linux_root2, read)
        self.assertFalse((self.linux_root2 / node_sync.PROGRESS_NAME).exists() is False)
        progress = json.loads((self.linux_root2 / node_sync.PROGRESS_NAME).read_text('ascii'))
        self.assertEqual((progress['status'], progress['error'], progress['last_seq']), ('error', 'sequence', 0))

    def test_same_seq_different_content_rejected(self):
        result, _ = self.pull_ok()
        self.assertEqual(result['last_seq'], 3)
        manifest = self.manifest()
        target = manifest['events'][0]
        changed = json.loads((self.outbox() / target['file']).read_text('ascii'))
        changed['at'] = '2026-12-30T09:00:00+00:00'
        raw = node_sync._canonical(changed)
        target['sha256'] = node_sync._sha256(raw)
        target['size'] = len(raw)
        manifest_bytes = node_sync._canonical(manifest)
        read, _ = self.reader(overrides={
            'manifest.json': manifest_bytes,
            target['file']: raw,
        })
        with self.assertRaises(ValueError) as ctx:
            node_sync.pull(self.linux_root, read)
        self.assertEqual(str(ctx.exception), 'conflict')
        progress = json.loads((self.linux_root / node_sync.PROGRESS_NAME).read_text('ascii'))
        self.assertEqual((progress['status'], progress['error'], progress['last_seq']), ('error', 'conflict', 3))
        with sqlite3.connect(self.linux_root / node_sync.DB_NAME) as local:
            self.assertEqual(local.execute('SELECT COUNT(*) FROM events').fetchone()[0], 3)
            self.assertEqual(local.execute('SELECT payload FROM events WHERE seq=1').fetchone()[0],
                             (self.outbox() / target['file']).read_text('ascii'))

    def test_wrong_host_rejected(self):
        manifest = self.manifest()
        manifest['host'] = 'dell'
        read, _ = self.reader(overrides={'manifest.json': node_sync._canonical(manifest)})
        with self.assertRaises(ValueError) as ctx:
            node_sync.pull(self.linux_root, read)
        self.assertEqual(str(ctx.exception), 'host')
        self.assertFalse((self.linux_root / node_sync.DB_NAME).exists() is False)
        # event payload with wrong host rejected after host check
        manifest2 = self.manifest()
        manifest2['host'] = 'acer'
        entry = manifest2['events'][0]
        payload = json.loads((self.outbox() / entry['file']).read_text('ascii'))
        payload['host'] = 'dell'
        raw = node_sync._canonical(payload)
        entry['sha256'] = node_sync._sha256(raw); entry['size'] = len(raw)
        read2, _ = self.reader(overrides={
            'manifest.json': node_sync._canonical(manifest2), entry['file']: raw})
        with self.assertRaises(ValueError) as ctx2:
            node_sync.pull(self.linux_root, read2)
        self.assertEqual(str(ctx2.exception), 'host')
        with sqlite3.connect(self.linux_root / node_sync.DB_NAME) as local:
            self.assertEqual(local.execute('SELECT COUNT(*) FROM events').fetchone()[0], 0)

    def test_daily_package_pull_and_idempotent(self):
        self.db.execute("INSERT INTO runs VALUES(?,?,?,?,?)",
                        ('2026-12-30', 'M1', 'done', 'c' * 64, json.dumps({'orders': [], 'raw': 0})))
        self.db.commit()
        node_sync.emit(self.acer_root, self.db, make_summary(backup=True))
        result, calls = self.pull_ok()
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['daily_count'], 1)
        self.assertEqual(result['latest_day'], '2026-12-30')
        self.assertIn('daily-2026-12-30.json', calls)
        result2, calls2 = self.pull_ok()
        self.assertEqual(result2['daily_count'], 1)
        self.assertNotIn('daily-2026-12-30.json', calls2)

    def test_integrity_failure_leaves_checkpoint(self):
        entry = self.manifest()['events'][1]
        read, _ = self.reader(overrides={entry['file']: b'{"broken":true}'})
        # seq1 commits, seq2 has size/sha mismatch -> integrity error, no seq2 commit
        with self.assertRaises(ValueError) as ctx:
            node_sync.pull(self.linux_root, read)
        self.assertEqual(str(ctx.exception), 'integrity')
        with sqlite3.connect(self.linux_root / node_sync.DB_NAME) as local:
            self.assertEqual(local.execute('SELECT COUNT(*) FROM events').fetchone()[0], 1)
            self.assertEqual(local.execute('SELECT value FROM meta WHERE key=?', ('last_seq',)).fetchone()[0], '1')


if __name__ == '__main__':
    unittest.main(verbosity=2)
