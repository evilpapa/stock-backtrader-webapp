"""Synthetic tests for local_quotes (no Windows/QMT/network/real subscription)."""
import struct
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from deploy.trading.windows import shm_local
from deploy.trading.windows import local_quotes

ACCOUNT = 'synthetic-acct'
CFG = (
    'BIGQMT_ACCOUNT_ID=' + ACCOUNT + '\n'
    'BIGQMT_ADAPTER=shm\n'
    'BIGQMT_SHM_NAMESPACE=qmt_shm\n'
    'BIGQMT_SHM_MAX_REQUEST_BYTES=1048576\n'
    'BIGQMT_SHM_MAX_RESPONSE_BYTES=33554432\n'
    'BIGQMT_RPC_ALLOW_ORDER_METHODS=0\n'
    'BIGQMT_SIM_ENABLED=0\n'
)
CST = timezone(timedelta(hours=8))


class FakeRing:
    def __init__(self, header):
        self.header = header
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read_bytes(self, offset, length): return self.header[:length]


class FakeTransport:
    instances = []
    data = {}
    events = []
    subscribe_data = None
    errors = {}
    header = None
    skip_seq_extra = 0
    generation = 1

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.requests = []
        self._push_read_generation = None
        self._push_read_seq = 0
        self._push_read_dropped = 0
        self.stopped = False
        FakeTransport.instances.append(self)

    def stop(self):
        self.stopped = True

    def _open_push(self, *, create, size=0, map_size=None):
        if FakeTransport.header is None:
            raise OSError('no ring')
        return FakeRing(FakeTransport.header)

    def send_request(self, request, timeout):
        self.requests.append((request, timeout))
        method = request['method']
        if method == 'subscribe_whole_quote':
            if method in FakeTransport.errors:
                raise FakeTransport.errors[method]
            data = FakeTransport.subscribe_data
            if data is None:
                data = {'combo_key': local_quotes.TOPIC, 'topic': local_quotes.TOPIC, 'push_endpoint': ''}
        elif method in ('quote_keepalive', 'unsubscribe_whole_quote'):
            if method in FakeTransport.errors:
                raise FakeTransport.errors[method]
            data = {}
        elif method == 'get_full_tick':
            if method in FakeTransport.errors:
                raise FakeTransport.errors[method]
            data = FakeTransport.data
        else:
            raise AssertionError('unexpected RPC method: ' + method)
        return dict(request, ok=True, server_error='', data=data)

    def poll_push_events(self, max_frames=64, lock_timeout_ms=0):
        events = FakeTransport.events[:max_frames]
        del FakeTransport.events[:len(events)]
        self._push_read_generation = FakeTransport.generation
        self._push_read_seq += len(events) + FakeTransport.skip_seq_extra
        FakeTransport.skip_seq_extra = 0
        return events

    def push(self, topic, payload):
        FakeTransport.events.append((topic, payload))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.adapt = self.base / 'adapter'
        self.adapt.mkdir()
        (self.adapt / '.env').write_text(CFG, encoding='utf-8')
        self.old_adapter = shm_local.ADAPTER
        shm_local.ADAPTER = {'dell': self.adapt, 'acer': self.adapt}
        self.host = 'dell'
        self.hostname = 'dell-pc'
        self.ip = '192.168.0.100'
        self.root = self.base / 'node'
        self.sock1 = mock.patch.object(shm_local.socket, 'gethostname', side_effect=lambda: self.hostname)
        self.sock2 = mock.patch.object(shm_local.socket, 'gethostbyname_ex', side_effect=lambda name: (name, [], [self.ip]))
        self.sock1.start(); self.sock2.start()
        self.load = mock.patch.object(shm_local, '_load_transport', return_value=FakeTransport)
        self.load.start()
        FakeTransport.instances = []
        FakeTransport.data = {}
        FakeTransport.events = []
        FakeTransport.subscribe_data = None
        FakeTransport.errors = {}
        FakeTransport.header = None
        FakeTransport.skip_seq_extra = 0
        FakeTransport.generation = 1
        self.assertEqual(shm_local.bind(self.host, self.root), None)

    def tearDown(self):
        self.load.stop(); self.sock2.stop(); self.sock1.stop()
        shm_local.ADAPTER = self.old_adapter
        self.tmp.cleanup()

    def methods(self, fake):
        return [req['method'] for req, _ in fake.requests]

    def test_stream_subscribe_poll_history_and_unsubscribe(self):
        fake_class = FakeTransport
        # Pre-existing historical ring frame must never be delivered to collector.
        fake_class.events.append((local_quotes.TOPIC, {'600000.SH': {'time': 1, 'lastPrice': 1.0}}))
        with local_quotes.stream(self.host, self.root) as source:
            fake = fake_class.instances[-1]
            self.assertIs(source.verified, False)
            self.assertEqual(source.topic, 'BJ,SH,SZ')
            subscribe = fake.requests[0][0]
            self.assertEqual(subscribe['method'], 'subscribe_whole_quote')
            self.assertEqual(subscribe['params'], {
                'client_id': source.client_id, 'sub_id': source.sub_id, 'codes': ['SH', 'SZ', 'BJ'],
            })
            self.assertEqual(source.poll(), [])
            fresh = {'000001.SZ': {'time': 123, 'lastPrice': 10.0}}
            fake.push('BJ,SH,SZ', fresh)
            fake.push('SH', {'600000.SH': {'time': 124, 'lastPrice': 9.0}})  # other subscription topic
            self.assertEqual(source.poll(), [fresh])
            self.assertEqual(source.poll(), [])
            self.assertIs(source.verified, False)
            self.assertEqual(self.methods(fake), ['subscribe_whole_quote'])
            ids = (source.client_id, source.sub_id)
        self.assertEqual(self.methods(fake), ['subscribe_whole_quote', 'unsubscribe_whole_quote'])
        unsub = fake.requests[-1][0]
        self.assertEqual(unsub['params'], {'client_id': ids[0], 'sub_id': ids[1]})
        self.assertTrue(fake.stopped)
        self.assertEqual(set(self.methods(fake)) - {
            'subscribe_whole_quote', 'quote_keepalive', 'unsubscribe_whole_quote', 'get_full_tick'}, set())

    def test_stream_ids_are_unique_and_cleanup_on_body_error(self):
        ids = []
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                with local_quotes.stream(self.host, self.root) as source:
                    ids.append((source.client_id, source.sub_id))
                    raise RuntimeError('boom')
        self.assertNotEqual(ids[0], ids[1])
        for fake in FakeTransport.instances:
            unsub = [r for r, _ in fake.requests if r['method'] == 'unsubscribe_whole_quote']
            self.assertEqual(len(unsub), 1)
            self.assertEqual(unsub[0]['params']['sub_id'], fake.requests[0][0]['params']['sub_id'])
            self.assertTrue(fake.stopped)

    def test_subscription_identity_checked(self):
        FakeTransport.subscribe_data = {'combo_key': 'SH,SZ', 'topic': 'SH,SZ'}
        with self.assertRaises(ValueError):
            with local_quotes.stream(self.host, self.root):
                pass
        FakeTransport.subscribe_data = {}
        with self.assertRaises(ValueError):
            with local_quotes.stream(self.host, self.root):
                pass

    def test_keepalive_and_failure_degrade(self):
        with local_quotes.stream(self.host, self.root) as source:
            fake = FakeTransport.instances[-1]
            with mock.patch.object(local_quotes, 'HEARTBEAT_SECONDS', 0.0):
                source.poll()
                keep = [r for r, _ in fake.requests if r['method'] == 'quote_keepalive']
                self.assertEqual(len(keep), 1)
                self.assertEqual(keep[0]['params'], {'client_id': source.client_id, 'sub_id': source.sub_id})
                FakeTransport.errors['quote_keepalive'] = TimeoutError('secret')
                source.poll()
                self.assertIs(source.verified, False)
                self.assertIn('heartbeat', source.faults)

    def test_generation_overwrite_decode_skip(self):
        with local_quotes.stream(self.host, self.root) as source:
            fake = FakeTransport.instances[-1]
            FakeTransport.events.append((local_quotes.TOPIC, {'600000.SH': {'n': 1}}))
            FakeTransport.generation = 2
            self.assertEqual(source.poll(), [{'600000.SH': {'n': 1}}])
            self.assertGreaterEqual(source.generation_changes, 1)
            self.assertIn('generation', source.faults)
            self.assertIs(source.verified, False)
            # overwrite counter advance
            FakeTransport.events.append((local_quotes.TOPIC, {'600000.SH': {'n': 2}}))
            fake._push_read_dropped = 2
            FakeTransport.skip_seq_extra = 2
            source.poll()
            self.assertEqual(source.overwritten, 2)
            self.assertEqual(source.skipped, 0)
            self.assertIn('overwrite', source.faults)
            # decode/frame skip: seq advances by 2 while one event returned
            FakeTransport.events.append((local_quotes.TOPIC, {'600000.SH': {'n': 3}}))
            FakeTransport.skip_seq_extra = 1
            self.assertEqual(source.poll(), [{'600000.SH': {'n': 3}}])
            self.assertGreaterEqual(source.skipped, 1)
            self.assertIn('decode', source.faults)

    def test_guarded_sequence_and_identity(self):
        with local_quotes.stream(self.host, self.root) as source:
            fake = FakeTransport.instances[-1]
            FakeTransport.events = [
                (local_quotes.TOPIC, {'session': 's1', 'seq': 1, 'payload': {'A': {'x': 1}}}),
                (local_quotes.TOPIC, {'session': 's1', 'seq': 2, 'payload': {'A': {'x': 2}}}),
            ]
            self.assertEqual(source.poll(), [{'A': {'x': 1}}, {'A': {'x': 2}}])
            FakeTransport.events = [
                (local_quotes.TOPIC, {'session': 's1', 'seq': 4, 'payload': {'A': {'x': 4}}}),
            ]
            self.assertEqual(source.poll(), [{'A': {'x': 4}}])
            self.assertGreaterEqual(source.sequence_gaps, 1)
            self.assertIn('sequence', source.faults)
            FakeTransport.events = [
                (local_quotes.TOPIC, {'session': 's2', 'seq': 1, 'payload': {'A': {'x': 5}}}),
                (local_quotes.TOPIC, {'session': 's2', 'seq': 2, 'client_id': 'other', 'payload': {'A': {'x': 6}}}),
            ]
            self.assertEqual(source.poll(), [{'A': {'x': 5}}])
            self.assertIn('identity', source.faults)
            self.assertEqual(self.methods(fake), ['subscribe_whole_quote'])

    def test_ring_header_baseline_skips_history(self):
        header = struct.pack('<8sIIQQQQ', b'BQPSH\x01\x00\x00', 4096, 7, 3, 0, 30, 0)
        FakeTransport.header = header
        with local_quotes.stream(self.host, self.root):
            fake = FakeTransport.instances[-1]
            self.assertEqual(fake._push_read_generation, 7)
            self.assertEqual(fake._push_read_seq, 3)
            self.assertEqual(fake._push_read_offset, 30)
        FakeTransport.header = None

    def test_prices_filters_same_day_stale_future_suspended_and_bad_rows(self):
        now = int(datetime(2026, 12, 30, 10, 0, 0, tzinfo=CST).timestamp() * 1000)
        today = now
        ticks = {
            '600000.SH': {'time': now, 'lastPrice': 10.5, 'openInt': 13},
            '000001.SZ': {'time': now - 1000, 'lastPrice': 11.0, 'openInt': 12},
            '600001.SH': {'time': now - 31000, 'lastPrice': 12.0, 'openInt': 13},  # stale
            '600002.SH': {'time': now + 3000, 'lastPrice': 13.0, 'openInt': 13},   # future
            '600003.SH': {'time': today - 86400000, 'lastPrice': 14.0, 'openInt': 13},  # prior day
            '600004.SH': {'time': now, 'lastPrice': 15.0, 'openInt': 10},  # suspended
            '600005.SH': {'time': now, 'lastPrice': 0.0, 'openInt': 13},
            '600006.SH': {'time': now, 'lastPrice': 16.0, 'stockStatus': 3},
            '600007.SH': {'time': now, 'lastPrice': 17.0, 'symbol': '999999.SH', 'openInt': 13},
            '600008.SH': {'time': 'bad', 'lastPrice': 18.0, 'openInt': 13},
        }
        FakeTransport.data = ticks
        with mock.patch.object(local_quotes.time, 'time', return_value=now / 1000.0):
            out = local_quotes.prices(self.host, self.root, list(ticks.keys()))
        self.assertEqual(out, {'600000.SH': 10.5, '000001.SZ': 11.0, '600006.SH': 16.0})
        fake = FakeTransport.instances[-1]
        self.assertEqual(self.methods(fake), ['get_full_tick'])
        req = fake.requests[0][0]
        self.assertEqual(req['method'], 'get_full_tick')
        self.assertEqual(req['params'], {'codes': list(ticks.keys())})
        self.assertTrue(fake.stopped)

    def test_prices_validation_errors_and_empty(self):
        with self.assertRaises(ValueError):
            local_quotes.prices(self.host, self.root, '600000.SH')
        with self.assertRaises(ValueError):
            local_quotes.prices(self.host, self.root, ['bad'])
        self.assertEqual(local_quotes.prices(self.host, self.root, []), {})
        self.assertEqual(FakeTransport.instances[-1].requests, [])
        FakeTransport.errors['get_full_tick'] = TimeoutError('secret-account')
        with self.assertRaises(ValueError) as ctx:
            local_quotes.prices(self.host, self.root, ['600000.SH'])
        self.assertEqual(str(ctx.exception), 'timeout')
        self.assertNotIn('secret', str(ctx.exception))

    def test_binding_validation_used_by_both(self):
        (self.root / 'private' / 'account.local').write_text('other', encoding='ascii')
        with self.assertRaises(ValueError):
            with local_quotes.stream(self.host, self.root):
                pass
        with self.assertRaises(ValueError):
            local_quotes.prices(self.host, self.root, ['600000.SH'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
