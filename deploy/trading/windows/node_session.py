"""One local market feed, bounded independent shadow workers. No broker writes."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import multiprocessing
import queue
import threading
import time

from deploy.trading.windows import local_quotes, node_inputs

CST = timezone(timedelta(hours=8))
REFERENCE = 1_000_000  # Fictional, independent of asset queries.


def now():
    return datetime.now(CST)


class Abort(Exception):
    pass


def check_orders(orders, protected):
    if not isinstance(orders, list) or len(orders) > 500:
        raise ValueError('invalid plans')
    symbols, ids = set(), set()
    result = []
    cost = 0
    for row in orders:
        symbol, key, qty, price = (row[k] for k in ('symbol', 'client_id', 'quantity', 'limit_price'))
        if (not node_inputs.SYMBOL.fullmatch(symbol) or not symbol.endswith(('.SH', '.SZ'))
                or symbol in symbols or row['side'] != 'buy'
                or type(qty) is not int or qty <= 0 or qty % 100 or type(price) not in (int, float)
                or not 0 < price <= REFERENCE or not isinstance(key, str) or not 1 <= len(key) <= 128
                or key in ids):
            raise ValueError('invalid shadow order')
        symbols.add(symbol)
        ids.add(key)
        cost += price * qty
        result.append(dict(symbol=symbol, client_id=key, quantity=qty, limit_price=price,
                           side='buy', protected=symbol in protected, dispatch=False))
    if cost > REFERENCE + .01:
        raise ValueError('shadow budget exceeded')
    return result


class Channel:
    """Never let a slow scorer block the reader or a STOP request."""
    def __init__(self, strategy, day, directory):
        if strategy == 'cache':
            from deploy.trading.windows.auction_cache import cache_worker as worker
            params = day, directory
        else:
            from deploy.trading.windows.shadow_worker import worker
            params = strategy, day, directory
        ctx = multiprocessing.get_context('spawn')
        self.pipe, child = ctx.Pipe()
        self.process = ctx.Process(target=worker, args=(child, *params), daemon=True)
        self.process.start()
        child.close()
        self.mail = queue.Queue(8)
        self.error = threading.Event()
        self.sender = threading.Thread(target=self._send, daemon=True)
        self.sender.start()

    def _send(self):
        try:
            while (packet := self.mail.get()) is not None:
                self.pipe.send_bytes(packet)
        except (EOFError, OSError, ValueError):
            self.error.set()

    def post(self, data):
        if self.error.is_set() or not self.process.is_alive():
            raise Abort('worker')
        try:
            self.mail.put_nowait(data)
        except queue.Full:
            raise Abort('push') from None

    def receive(self, guard):
        while not self.pipe.poll(.03):
            guard()
            if self.error.is_set() or not self.process.is_alive():
                raise Abort('worker')
        reply = json.loads(self.pipe.recv_bytes(131072))
        if not isinstance(reply, dict) or 'error' in reply:
            raise Abort('worker')
        return reply

    def close(self):
        if self.process.is_alive():
            self.process.terminate()
        self.process.join(3)
        self.pipe.close()
        while self.sender.is_alive():
            try:
                self.mail.put(None, timeout=.2)
                break
            except queue.Full:
                continue
        self.sender.join(1)
        self.process.close()


def _forward(payloads, recipients):
    for payload in payloads:
        data = json.dumps(dict(op='push', payload=payload), allow_nan=False, separators=(',', ':')).encode()
        if len(data) > 16 << 20:
            raise Abort('push')
        for ch in recipients:
            ch.post(data)


def _drain_cache(source, collector, guard):
    # No decision worker can receive these packets. The cache collector still
    # rejects exchange timestamps later than 09:24:57 regardless of arrival.
    while guard('09:25:45') < '09:25:00':
        payloads = source.poll()
        if source.faults:
            raise Abort('push')
        if guard('09:25:45') >= '09:25:00':
            break
        _forward(payloads, [collector])
        time.sleep(.008)


def auction(host, root, day, folders, guard, *, cache=False):
    with ExitStack() as stack:
        channels = {}
        for name, folder in folders.items():
            guard('09:19:30')
            ch = channels[name] = Channel(name, day, folder)
            stack.callback(ch.close)
            if ch.receive(lambda: guard('09:19:30')) != {'ready': True}:
                raise Abort('worker')
        collector = None
        if cache:
            collector = Channel('cache', day, root)
            stack.callback(collector.close)
            if collector.receive(lambda: guard('09:19:30')) != {'ready': True}:
                raise Abort('worker')
        if not channels and not collector:
            raise Abort('input')
        while guard('09:20:00') < '09:19:20':
            time.sleep(.1)
        with local_quotes.stream(host, root) as source:
            guard('09:20:00')
            early = False
            seen = None
            recipients = list(channels.values())
            if collector:
                recipients.append(collector)
            while (clock := guard('09:25:00')) < '09:24:57':
                payloads = source.poll()
                if source.faults:
                    raise Abort('push')
                # Poll may block on a keepalive. Use the actual read completion
                # time, not the earlier loop time, to decide the destination.
                if payloads and guard('09:25:00') >= '09:24:57':
                    if collector:
                        _forward(payloads, [collector])
                    break
                if payloads:
                    _forward(payloads, recipients)
                    seen = time.monotonic()
                if clock >= '09:20:15' and (seen is None or time.monotonic() - seen > 15):
                    raise Abort('push')
                if not early and clock >= '09:24:54.500':
                    early = True
                    for ch in channels.values():
                        ch.post(b'{"op":"early"}')
                time.sleep(.008 if early else .025)
            if seen is None or time.monotonic() - seen > 5:
                raise Abort('push')
            for ch in channels.values():
                ch.post(b'{"op":"freeze"}')
            results = {name: ch.receive(lambda: guard('09:25:00')) for name, ch in channels.items()}
            guard('09:25:00')
            verified = source.verified
            if collector:
                _drain_cache(source, collector, guard)
                verified = verified and source.verified
        if collector:
            # Parquet persistence runs outside the deadline for the trading decision.
            collector.post(json.dumps(dict(op='freeze', verified=verified)).encode())
            saved = collector.receive(lambda: guard('09:25:45'))
            if type(saved.get('complete')) is not bool or type(saved.get('count')) is not int:
                raise Abort('worker')
            results['cache'] = saved
        return results, verified
