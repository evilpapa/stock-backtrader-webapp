"""Pure synthetic tests for shm_evidence.checkpoint (stdlib only)."""
import struct
import unittest
from contextlib import contextmanager

from deploy.trading.windows import shm_evidence as ev

MAGIC = b'BQPSH\x01\x00\x00'


def header(capacity=4096, generation=7, write_seq=10, tail_seq=3,
           write_offset=300, tail_offset=100, magic=MAGIC):
    return struct.pack('<8sIIQQQQ', magic, capacity, generation, write_seq, tail_seq,
                       write_offset, tail_offset)


class Ring:
    def __init__(self, raw, locked_state=0, support_lock=True):
        self.raw = raw
        self.guard = object()
        self.locked_state = locked_state
        self.support_lock = support_lock
        self.wait_ms = None
        self.entered = 0

    def read_bytes(self, offset, length):
        assert offset == 0 and length == 48
        return self.raw[:length]

    @contextmanager
    def locked(self, guard, millis):
        self.wait_ms = millis
        self.entered += 1
        yield self.locked_state


class Transport:
    def __init__(self, raw=None, locked_state=0, support_lock=True, raise_open=False):
        self.ring = Ring(raw, locked_state, support_lock) if raw is not None else None
        self.raise_open = raise_open
        self._push_read_generation = None
        self._push_read_seq = 0
        self._push_read_offset = 0
        self._push_read_dropped = 0
        self._push_published_count = 0
        self._push_dropped_count = 0

    @contextmanager
    def _open_push(self, *, create, size=0, map_size=None):
        assert create is False and size == 0 and map_size == 48
        if self.raise_open or self.ring is None:
            raise OSError('not running')
        yield self.ring


class Tests(unittest.TestCase):
    def assertInts(self, result):
        self.assertEqual(set(result), set(ev._KEYS))
        for key, value in result.items():
            self.assertIs(type(value), int, key)
            self.assertGreaterEqual(value, 0, key)

    def test_header_and_consistent_consumer_metrics(self):
        t = Transport(header())
        t._push_read_generation = 7
        t._push_read_seq = 8
        t._push_read_offset = 250
        t._push_read_dropped = 2
        r = ev.checkpoint(t)
        self.assertInts(r)
        self.assertEqual(r['header_available'], 1)
        self.assertEqual(r['magic_ok'], 1)
        self.assertEqual(r['header_consistent'], 1)
        self.assertEqual((r['capacity_bytes'], r['generation'], r['write_seq'], r['tail_seq'],
                          r['write_offset'], r['tail_offset']), (4096, 7, 10, 3, 300, 100))
        self.assertEqual((r['retained_frames'], r['retained_bytes'], r['free_bytes']),
                         (7, 200, 3896))
        self.assertEqual(r['lock_busy'], 0)
        self.assertEqual(r['consumer_state_available'], 1)
        self.assertEqual(r['consumer_generation_match'], 1)
        self.assertEqual((r['consumer_seq'], r['consumer_offset'], r['consumer_read_dropped']),
                         (8, 250, 2))
        self.assertEqual((r['consumer_evicted_frames'], r['consumer_unread_frames']),
                         (0, 2))
        self.assertEqual((r['consumer_behind_tail'], r['consumer_ahead_write'],
                          r['consumer_offset_consistent']), (0, 0, 1))
        self.assertEqual((r['producer_counters_available'], r['producer_published_count'],
                          r['producer_dropped_count']), (0, 0, 0))
        self.assertEqual(t.ring.wait_ms, 0)
        self.assertEqual(t.ring.entered, 1)

    def test_consumer_evicted_behind_tail_and_ahead(self):
        t = Transport(header(write_seq=10, tail_seq=6))
        t._push_read_generation = 7
        t._push_read_seq = 4
        t._push_read_offset = 50
        r = ev.checkpoint(t)
        self.assertEqual((r['consumer_evicted_frames'], r['consumer_unread_frames'],
                          r['consumer_behind_tail'], r['consumer_offset_consistent']), (2, 6, 1, 0))
        t._push_read_seq = 12
        t._push_read_offset = 500
        r2 = ev.checkpoint(t)
        self.assertEqual((r2['consumer_evicted_frames'], r2['consumer_unread_frames'],
                          r2['consumer_behind_tail'], r2['consumer_ahead_write']), (0, 0, 0, 1))
        t._push_read_generation = 8
        r3 = ev.checkpoint(t)
        self.assertEqual(r3['consumer_generation_match'], 0)
        self.assertEqual((r3['consumer_evicted_frames'], r3['consumer_unread_frames']), (0, 0))

    def test_lock_busy_returns_unavailable_without_reading(self):
        t = Transport(header(), locked_state=0x102)
        r = ev.checkpoint(t)
        self.assertInts(r)
        self.assertEqual((r['lock_busy'], r['header_available'], r['magic_ok'],
                          r['header_consistent']), (1, 0, 0, 0))
        self.assertEqual(r['retained_frames'], 0)
        self.assertEqual(t.ring.wait_ms, 0)

    def test_missing_or_raising_ring_is_safe(self):
        for t in (Transport(raw=None), Transport(header(), raise_open=True), object()):
            r = ev.checkpoint(t)
            self.assertInts(r)
            self.assertEqual((r['header_available'], r['magic_ok'], r['header_consistent']),
                             (0, 0, 0))

    def test_inconsistent_magic_or_bounds(self):
        cases = [
            header(magic=b'BADMAGIC'),
            header(capacity=0),
            header(write_seq=2, tail_seq=3),
            header(write_offset=100, tail_offset=200),
            header(capacity=100, write_offset=300, tail_offset=100),
        ]
        for raw in cases:
            t = Transport(raw)
            t._push_read_generation = 7
            t._push_read_seq = 5
            r = ev.checkpoint(t)
            self.assertInts(r)
            self.assertEqual(r['header_available'], 1)
            self.assertEqual(r['header_consistent'], 0)
            self.assertEqual((r['retained_frames'], r['retained_bytes'], r['free_bytes']), (0, 0, 0))
            self.assertEqual((r['consumer_evicted_frames'], r['consumer_unread_frames']), (0, 0))

    def test_no_consumer_attrs_and_no_lock_support(self):
        t = Transport(header(), support_lock=False)
        del t._push_read_generation
        del t._push_read_seq
        del t._push_read_offset
        del t._push_read_dropped
        # transport still has ring without lock; use bare object carrying opener
        class Bare:
            _open_push = t._open_push
        r = ev.checkpoint(Bare())
        self.assertInts(r)
        self.assertEqual(r['header_available'], 1)
        self.assertEqual(r['consumer_state_available'], 0)
        self.assertEqual(r['consumer_generation_match'], 0)

    def test_producer_counters_only_when_server_object(self):
        t = Transport(header())
        t._push_server = object()
        t._push_published_count = 123
        t._push_dropped_count = 4
        r = ev.checkpoint(t)
        self.assertInts(r)
        self.assertEqual((r['producer_counters_available'], r['producer_published_count'],
                          r['producer_dropped_count']), (1, 123, 4))

    def test_no_mutation_and_only_ints(self):
        t = Transport(header())
        t._push_read_generation = 7
        t._push_read_seq = 9
        t._push_read_offset = 280
        t._push_read_dropped = 1
        before = dict(t.__dict__)
        r = ev.checkpoint(t)
        self.assertInts(r)
        self.assertEqual(t.__dict__.keys(), before.keys())
        self.assertEqual(t._push_read_seq, 9)
        for value in r.values():
            self.assertNotIsInstance(value, (bool, str, bytes))


if __name__ == '__main__':
    unittest.main(verbosity=2)
