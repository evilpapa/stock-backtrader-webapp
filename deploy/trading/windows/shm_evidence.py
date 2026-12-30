"""Read-only SHM push-ring evidence snapshot; returns only safe integer metrics.

checkpoint(transport) samples the native SharedMemoryTransport push ring header
under a non-blocking guard lock (timeout 0) and the transport's consumer cursor
attributes. It sends no requests, writes no memory, reads no payloads and exposes
no strings, topics, symbols, accounts or raw bytes.

Derived production metrics from consecutive checkpoints (caller-side):
  written_delta        = write2 - write1 (same generation)
  tail_evicted_delta   = tail2 - tail1 (same generation)
  consumer_seq_delta   = consumer_seq2 - consumer_seq1 (same generation)
  dropped_delta        = consumer_read_dropped2 - consumer_read_dropped1
  raw_frames_consumed  = max(consumer_seq_delta - dropped_delta, 0)
  decode_or_flag_skip  = max(raw_frames_consumed - decoded_events, 0)
Producer pre-write drops (encode/oversize/5ms lock timeout/write failure) are not
exposed by the ring header or RPC and therefore cannot be observed from a client.
"""
from __future__ import annotations

import struct

_PUSH_HEADER = struct.Struct('<8sIIQQQQ')
_PUSH_MAGIC = b'BQPSH\x01\x00\x00'
_TIMEOUT = 0x102
_KEYS = (
    'header_available', 'lock_busy', 'magic_ok', 'capacity_bytes',
    'generation', 'write_seq', 'tail_seq', 'write_offset', 'tail_offset',
    'header_consistent', 'retained_frames', 'retained_bytes', 'free_bytes',
    'consumer_state_available', 'consumer_generation', 'consumer_seq',
    'consumer_offset', 'consumer_read_dropped', 'consumer_generation_match',
    'consumer_evicted_frames', 'consumer_unread_frames', 'consumer_behind_tail',
    'consumer_ahead_write', 'consumer_offset_consistent',
    'producer_counters_available', 'producer_published_count', 'producer_dropped_count',
)


def _safe_int(value):
    return int(value) if type(value) is int and value >= 0 else 0


def _zero():
    return {key: 0 for key in _KEYS}


def _read_raw(ring):
    reader = getattr(ring, 'read_bytes', None)
    if callable(reader):
        raw = reader(0, 48)
    else:
        raw = bytes(getattr(ring, 'buffer', b'')[:48])
    return raw if isinstance(raw, (bytes, bytearray, memoryview)) and len(raw) == 48 else None


def _header(transport, result):
    opener = getattr(transport, '_open_push', None)
    if not callable(opener):
        return None
    raw = None
    try:
        with opener(create=False, size=0, map_size=48) as ring:
            locked = getattr(ring, 'locked', None)
            guard = getattr(ring, 'guard', None)
            if callable(locked) and guard is not None:
                with locked(guard, 0) as state:
                    if state == _TIMEOUT:
                        result['lock_busy'] = 1
                        return None
                    raw = _read_raw(ring)
            else:
                raw = _read_raw(ring)
    except Exception:
        return None
    if raw is None:
        return None
    try:
        values = _PUSH_HEADER.unpack(bytes(raw))
    except Exception:
        return None
    result['header_available'] = 1
    magic, capacity, generation, write_seq, tail_seq, write_offset, tail_offset = values
    result.update(
        capacity_bytes=_safe_int(capacity), generation=_safe_int(generation),
        write_seq=_safe_int(write_seq), tail_seq=_safe_int(tail_seq),
        write_offset=_safe_int(write_offset), tail_offset=_safe_int(tail_offset),
    )
    magic_ok = magic == _PUSH_MAGIC
    result['magic_ok'] = int(magic_ok)
    consistent = bool(magic_ok and capacity > 0 and tail_seq <= write_seq
                      and tail_offset <= write_offset
                      and write_offset - tail_offset <= capacity)
    result['header_consistent'] = int(consistent)
    if consistent:
        retained_bytes = write_offset - tail_offset
        result['retained_frames'] = write_seq - tail_seq
        result['retained_bytes'] = retained_bytes
        result['free_bytes'] = capacity - retained_bytes
    return result


def checkpoint(transport) -> dict:
    """Return safe integer ring/consumer snapshot; never raises or blocks."""
    result = _zero()
    try:
        _header(transport, result)
        attrs = ('_push_read_generation', '_push_read_seq', '_push_read_offset', '_push_read_dropped')
        present = 0
        for name in attrs:
            try:
                if hasattr(transport, name):
                    present = 1
            except Exception:
                pass
        result['consumer_state_available'] = present
        if present:
            result['consumer_generation'] = _safe_int(getattr(transport, '_push_read_generation', 0))
            result['consumer_seq'] = _safe_int(getattr(transport, '_push_read_seq', 0))
            result['consumer_offset'] = _safe_int(getattr(transport, '_push_read_offset', 0))
            result['consumer_read_dropped'] = _safe_int(getattr(transport, '_push_read_dropped', 0))
        match = bool(result['header_available'] and result['magic_ok']
                     and result['consumer_state_available']
                     and result['consumer_generation'] != 0
                     and result['consumer_generation'] == result['generation'])
        result['consumer_generation_match'] = int(match)
        if match and result['header_consistent']:
            consumer_seq = result['consumer_seq']
            write_seq = result['write_seq']
            tail_seq = result['tail_seq']
            result['consumer_evicted_frames'] = max(tail_seq - consumer_seq, 0)
            result['consumer_unread_frames'] = max(write_seq - consumer_seq, 0)
            result['consumer_behind_tail'] = int(consumer_seq < tail_seq)
            result['consumer_ahead_write'] = int(consumer_seq > write_seq)
            result['consumer_offset_consistent'] = int(
                result['tail_offset'] <= result['consumer_offset'] <= result['write_offset'])
        server = getattr(transport, '_push_server', None)
        if server is not None:
            result['producer_counters_available'] = 1
            result['producer_published_count'] = _safe_int(
                getattr(transport, '_push_published_count', 0))
            result['producer_dropped_count'] = _safe_int(
                getattr(transport, '_push_dropped_count', 0))
    except Exception:
        return result
    return result
