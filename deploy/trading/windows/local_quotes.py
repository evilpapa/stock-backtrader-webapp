"""Local same-session SHM read-only whole-quote stream and latest-price lookup.

Only four adapter RPC methods are ever sent:
    subscribe_whole_quote, quote_keepalive, unsubscribe_whole_quote, get_full_tick

Public API:
    with stream(host, root) as source:
        for payload in source.poll():
            collector.on_push(payload)
    prices(host, root, symbols) -> dict[str, float]
"""
from __future__ import annotations

import math
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from deploy.trading.windows import shm_local
from deploy.trading.windows.shm_evidence import checkpoint

MARKETS = ('SH', 'SZ', 'BJ')
TOPIC = ','.join(sorted(MARKETS))  # BJ,SH,SZ
HEARTBEAT_SECONDS = 3.0
RPC_TIMEOUT = 6
POLL_LIMIT = 4096
STALE_MS = 30000
FUTURE_MS = 2000
CST = timezone(timedelta(hours=8))
_CODE = re.compile(r'[0-9]{6}\.(SH|SZ|BJ)\Z')
_SAFE = frozenset((
    'host', 'config', 'account', 'binding', 'shm', 'profile', 'timeout',
    'reply', 'permission', 'rows', 'values', 'snapshot', 'bind', 'method',
    'stream', 'quotes', 'symbols', 'identity', 'unsubscribe', 'subscribe',
))


def _fail(reason: str):
    raise ValueError(reason)


def _guard(fallback, function):
    try:
        return function()
    except ValueError as exc:
        reason = exc.args[0] if exc.args and isinstance(exc.args[0], str) else None
        if reason in _SAFE:
            raise
        raise ValueError(fallback) from None
    except Exception:
        raise ValueError(fallback) from None


def _compose(host, root):
    """Use shm_local's host/profile/binding validation and transport assembly."""
    try:
        return shm_local._compose(host, root)
    except ValueError:
        raise
    except Exception:
        _fail('shm')


def _close_transport(transport):
    stop = getattr(transport, 'stop', None)
    if callable(stop):
        try:
            stop()
        except Exception:
            pass


def _ring_header(transport):
    header = checkpoint(transport)
    return header if header['header_consistent'] and header['generation'] else None


class _QuoteStream:
    def __init__(self, host, root):
        self.host = host
        self.root = root
        self.client_id = 'sbw-lqc-' + uuid.uuid4().hex
        self.sub_id = 'sbw-lqs-' + uuid.uuid4().hex
        self.topic = TOPIC
        self.verified = False
        self.generation = None
        self.generation_changes = 0
        self.overwritten = 0
        self.skipped = 0
        self.sequence_gaps = 0
        self.faults = []
        self.producer_counts = None
        self._transport = None
        self._account = None
        self._subscribed = False
        self._closed = False
        self._last_heartbeat = 0.0
        self._next_seq = None
        self._expected_session = None
        self._expected_seq = None

    def _fault(self, reason):
        self.verified = False
        self.faults.append(reason)

    def _init_history(self):
        header = _ring_header(self._transport)
        if header is not None:
            self._transport._push_read_generation = header['generation']
            self._transport._push_read_seq = header['write_seq']
            self._transport._push_read_offset = header['write_offset']
            self.generation = header['generation']
            self._next_seq = header['write_seq']
            self.overwritten = int(getattr(self._transport, '_push_read_dropped', 0) or 0)
            return
        # Synthetic/low-level-less transport: drain pre-existing ring history before subscribing.
        poll = getattr(self._transport, 'poll_push_events', None)
        if callable(poll):
            for _ in range(16):
                try:
                    events = poll(max_frames=POLL_LIMIT, lock_timeout_ms=0)
                except Exception:
                    break
                if not events:
                    break
        self.generation = getattr(self._transport, '_push_read_generation', None)
        self._next_seq = getattr(self._transport, '_push_read_seq', None)
        self.overwritten = int(getattr(self._transport, '_push_read_dropped', 0) or 0)

    def _open(self):
        def work():
            key, account, transport = _compose(self.host, self.root)
            self._account = account
            self._transport = transport
            self.verified = False
            self._init_history()
            self._subscribed = True
            data = shm_local._call(
                transport, account, 'subscribe_whole_quote',
                {'client_id': self.client_id, 'sub_id': self.sub_id, 'codes': list(MARKETS)},
                RPC_TIMEOUT,
            )
            if not isinstance(data, dict):
                _fail('reply')
            topic = data.get('topic')
            combo = data.get('combo_key')
            if topic is not None and topic != TOPIC:
                _fail('identity')
            if combo is not None and combo != TOPIC:
                _fail('identity')
            if topic is None and combo is None:
                _fail('reply')
            self.topic = topic if topic is not None else combo
            self._last_heartbeat = time.monotonic()
            self.verified = False  # legacy unnumbered SHM pushes have no producer count
            self.producer_counts = None
            return self
        try:
            return _guard('stream', work)
        except Exception:
            if self._subscribed:
                self._best_effort_unsubscribe()
            if getattr(self, '_transport', None) is not None:
                _close_transport(self._transport)
            raise

    def _best_effort_unsubscribe(self):
        if getattr(self, '_transport', None) is None or getattr(self, '_account', None) is None:
            return
        try:
            shm_local._call(
                self._transport, self._account, 'unsubscribe_whole_quote',
                {'client_id': self.client_id, 'sub_id': self.sub_id}, RPC_TIMEOUT,
            )
        except Exception:
            pass

    def _heartbeat(self):
        if self._transport is None or self._account is None:
            return False
        now = time.monotonic()
        if now - self._last_heartbeat < HEARTBEAT_SECONDS:
            return True
        try:
            shm_local._call(
                self._transport, self._account, 'quote_keepalive',
                {'client_id': self.client_id, 'sub_id': self.sub_id}, RPC_TIMEOUT,
            )
        except Exception:
            self._fault('heartbeat')
            return False
        self._last_heartbeat = now
        return True

    def _handle_event(self, topic, data, out):
        if topic != self.topic:
            return  # frame belongs to another subscription sharing the ring
        payload = data
        if isinstance(data, dict) and {'session', 'seq', 'payload'}.issubset(data.keys()):
            session = data.get('session')
            seq = data.get('seq')
            inner = data.get('payload')
            if (not isinstance(session, str) or not session or type(seq) is not int or seq < 0
                    or not isinstance(inner, dict)):
                self._fault('identity')
                return
            if 'client_id' in data and data.get('client_id') != self.client_id:
                self._fault('identity')
                return
            if 'sub_id' in data and data.get('sub_id') != self.sub_id:
                self._fault('identity')
                return
            if self._expected_session is None:
                self._expected_session = session
                self._expected_seq = seq
            elif session != self._expected_session:
                self.sequence_gaps += 1
                self._fault('identity')
                self._expected_session = session
                self._expected_seq = seq
            elif seq != self._expected_seq + 1:
                self.sequence_gaps += 1
                self._fault('sequence')
                self._expected_seq = seq
            else:
                self._expected_seq = seq
            payload = inner
        if not isinstance(payload, dict):
            self._fault('payload')
            return
        if payload:
            out.append(payload)

    def poll(self):
        """Non-blocking read of newly pushed payloads (list of dicts)."""
        if self._closed or self._transport is None:
            return []
        self._heartbeat()

        def work():
            prev_gen = getattr(self._transport, '_push_read_generation', None)
            prev_seq = getattr(self._transport, '_push_read_seq', None)
            prev_drop = self.overwritten
            try:
                events = self._transport.poll_push_events(max_frames=POLL_LIMIT, lock_timeout_ms=0)
            except Exception:
                self._fault('poll')
                return []
            if not isinstance(events, (list, tuple)):
                self._fault('frame')
                return []
            gen_after = getattr(self._transport, '_push_read_generation', None)
            if prev_gen is not None and gen_after != prev_gen:
                self.generation_changes += 1
                self._fault('generation')
                self.generation = gen_after
                self._expected_session = None
                self._expected_seq = None
                self._next_seq = None
                prev_seq = None
            elif gen_after is not None:
                self.generation = gen_after
            drop_after = getattr(self._transport, '_push_read_dropped', None)
            if type(drop_after) is int and drop_after > prev_drop:
                self.overwritten = drop_after
                self._fault('overwrite')
            seq_after = getattr(self._transport, '_push_read_seq', None)
            if type(seq_after) is int and type(prev_seq) is int:
                # The native cursor also advances over frames evicted before decoding.
                consumed = seq_after - prev_seq - (self.overwritten - prev_drop)
                if consumed < 0:
                    self._fault('sequence')
                elif consumed > len(events):
                    self.skipped += consumed - len(events)
                    self._fault('decode')
                elif consumed < len(events):
                    self._fault('sequence')
                self._next_seq = seq_after
            elif type(seq_after) is int:
                self._next_seq = seq_after
            out = []
            for item in events:
                if not isinstance(item, (tuple, list)) or len(item) != 2:
                    self._fault('frame')
                    continue
                topic, data = item
                if not isinstance(topic, str):
                    self._fault('identity')
                    continue
                self._handle_event(topic, data, out)
            return out
        return _guard('stream', work)

    def _close(self, raise_errors=True):
        if self._closed:
            return
        self._closed = True
        error = None
        if self._subscribed and self._transport is not None and self._account is not None:
            self._subscribed = False
            try:
                shm_local._call(
                    self._transport, self._account, 'unsubscribe_whole_quote',
                    {'client_id': self.client_id, 'sub_id': self.sub_id}, RPC_TIMEOUT,
                )
            except Exception as exc:
                error = exc
        _close_transport(self._transport)
        if error is not None and raise_errors:
            if isinstance(error, ValueError) and error.args and error.args[0] in _SAFE:
                raise error
            _fail('unsubscribe')


@contextmanager
def stream(host, root):
    """Fixed SH/SZ/BJ whole-quote subscription over the local same-session SHM ring."""
    source = _QuoteStream(host, root)
    source._open()
    body_error = False
    try:
        yield source
    except BaseException:
        body_error = True
        raise
    finally:
        source._close(raise_errors=not body_error)


def _parse_time_ms(tick):
    raw = tick.get('time')
    if raw is None or raw == '':
        raw = tick.get('timetag')
    if raw is None or raw == '':
        raw = tick.get('datetime')
    if raw is None or raw == '' or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if not math.isfinite(raw) or raw <= 0:
            return None
        if raw >= 1e11:
            return int(raw)
        if raw >= 1e8:
            return int(raw * 1000)
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.isdigit():
            return _parse_time_ms({'time': int(text)})
        try:
            stamp = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except Exception:
            stamp = None
            for fmt in ('%Y-%m-%d %H:%M:%S', '%Y%m%d %H:%M:%S', '%Y%m%d%H%M%S'):
                try:
                    stamp = datetime.strptime(text[:19], fmt)
                    break
                except Exception:
                    pass
            if stamp is None:
                return None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=CST)
        return int(stamp.timestamp() * 1000)
    return None


def _suspended(tick):
    value = None
    source_key = None
    for key in ('openInt', 'securityStatus', 'security_status'):
        if key in tick and tick.get(key) not in (None, ''):
            value = tick[key]
            source_key = key
            break
    if value is None and 'stockStatus' in tick and tick.get('stockStatus') not in (None, ''):
        value = tick['stockStatus']
        source_key = 'stockStatus'
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    try:
        number = float(value)
    except Exception:
        return True
    if not math.isfinite(number) or not number.is_integer():
        return True
    allowed = {3, 11, 12, 13} if source_key == 'stockStatus' else {11, 12, 13}
    return int(number) not in allowed


def _latest_prices(host, root, symbols):
    key, account, transport = _compose(host, root)
    try:
        if not isinstance(symbols, (list, tuple)):
            _fail('symbols')
        codes = []
        seen = set()
        for symbol in symbols:
            if not isinstance(symbol, str) or not _CODE.fullmatch(symbol):
                _fail('symbols')
            if symbol not in seen:
                seen.add(symbol)
                codes.append(symbol)
        if not codes:
            return {}
        data = shm_local._call(transport, account, 'get_full_tick', {'codes': codes}, RPC_TIMEOUT)
        if not isinstance(data, dict):
            _fail('reply')
        now_ms = int(time.time() * 1000)
        now_date = datetime.fromtimestamp(now_ms / 1000.0, CST).date()
        result = {}
        for symbol in codes:
            tick = data.get(symbol)
            if not isinstance(tick, dict):
                continue
            if 'symbol' in tick and tick.get('symbol') != symbol:
                continue
            stamp_ms = _parse_time_ms(tick)
            if stamp_ms is None:
                continue
            stamp_date = datetime.fromtimestamp(stamp_ms / 1000.0, CST).date()
            if stamp_date != now_date:
                continue
            age_ms = now_ms - stamp_ms
            if age_ms < -FUTURE_MS or age_ms > STALE_MS:
                continue
            if _suspended(tick):
                continue
            price = tick.get('lastPrice')
            if type(price) not in (int, float) or isinstance(price, bool) or not math.isfinite(price) or price <= 0:
                continue
            result[symbol] = float(price)
        return result
    finally:
        _close_transport(transport)


def prices(host, root, symbols):
    """Latest same-day, fresh, non-suspended lastPrice for the requested stock codes."""
    return _guard('quotes', lambda: _latest_prices(host, root, symbols))
