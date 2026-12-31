"""Date-locked, read-only Acer auction diagnostic. Never publishes strategy inputs."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time

RELEASE = Path(__file__).resolve().parents[3]
if __name__ == '__main__':
    sys.path.insert(0, str(RELEASE))
    for name in list(os.environ):
        if name.startswith(('BIGQMT_', 'QMT_', 'TUSHARE_', 'VALKEY_')):
            del os.environ[name]
    for name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
        os.environ[name] = '1'

from deploy.trading.windows import autonomous, local_quotes, shm_local
from deploy.trading.windows.shm_evidence import checkpoint
from src.atomic_file import atomic_file, exclusive_file
from src.utils.auction_whole_quote import WholeQuoteAuctionCollector

DAY = '2026-12-31'
CST = local_quotes.CST
BASE = datetime(2026, 12, 31, 9, tzinfo=CST).timestamp()
START, LISTEN, OPEN, END = (BASE + s for s in (540, 780, 900, 1570))
CUTS = {54: BASE + 1494, 57: BASE + 1497}


def stopped(root):
    return (autonomous.stopped(root / 'state') or (root / 'state/auction-20261231.stop').exists()
            or (root / 'state/collect-auction.enabled').exists())


def check_session(root):
    _, account, service = shm_local._compose('acer', root)
    try:
        pong = shm_local._query(service, account, 'ping')
        if (not isinstance(pong, dict) or pong.get('pong') is not True or pong.get('account_id') != account
                or pong.get('account_type') != 'STOCK' or pong.get('allow_order_methods') is not False
                or pong.get('sim_enabled') is not False):
            raise ValueError('identity')
        state = shm_local._call(service, account, 'quote_subscription_status', {})
        return sum(row['clients'] for row in state['combos'] if row['topic'] == local_quotes.TOPIC)
    finally:
        local_quotes._close_transport(service)


def save_chunk(path, collector, received):
    frame = collector.raw_frame()
    frame['received_us'] = received
    with atomic_file(path, replace=False, exist_ok=False) as staged:
        frame.to_parquet(staged, index=False)


class Recorder:
    """Bound the write backlog. Keep exchange and local timestamps even on corrections."""
    def __init__(self, directory, pool):
        self.directory = directory
        self.pool = pool
        self.pending = None
        self.collector = WholeQuoteAuctionCollector(DAY)
        self.received = []
        self.last = 0
        self.part = 0

    def push(self, payload, received):
        count = self.collector.on_push(payload)
        self.received.extend([int(received * 1_000_000)] * count)
        if not self.last:
            self.last = received
        if received - self.last >= 15 or len(self.received) >= 60000:
            self.flush(received)
        return count

    def flush(self, stamp):
        if self.pending:
            self.pending.result()
            self.pending = None
        if self.received:
            self.part += 1
            path = self.directory / f'ticks-{self.part:05}.parquet'
            self.pending = self.pool.submit(save_chunk, path, self.collector, self.received)
        self.collector = WholeQuoteAuctionCollector(DAY)
        self.last, self.received = stamp, []


def coverage(root, directory):
    """Reconstruct both historical all-market and M1 common-arrival cutoffs."""
    import pandas as pd
    from deploy.trading.windows import rolling, auction_cache
    from src.utils.attack_husky_live import AuctionCollector

    daily, _ = rolling._read_verified_partition(root, 'daily', rolling.PREVIOUS[DAY])
    universe = set(daily.ts_code)
    sh_sz_universe = {code for code in universe if code.endswith(('.SH', '.SZ'))}
    bj_universe = {code for code in universe if code.endswith('.BJ')}
    required = auction_cache._required_coverage(len(universe))
    symbols, times, frames = set(), set(), []
    seen_universe = set()
    rows = 0
    for path in sorted(directory.glob('run-*/ticks-*.parquet')):
        frame = pd.read_parquet(path)
        if not frame.md_date.eq(20261231).all():
            raise ValueError('day')
        rows += len(frame)
        symbols.update(frame.security_id)
        times.update(frame.md_time)
        in_universe = frame[frame.security_id.isin(universe)]
        if not in_universe.empty:
            seen_universe.update(in_universe.security_id)
            window = in_universe[in_universe.md_time.between(92000000, 92457000)]
            if not window.empty:
                frames.append(window)
    result = dict(stored_rows=rows, symbols=len(symbols), market_times=len(times), universe=len(universe),
                  seen_universe=len(seen_universe), sh_sz_universe=len(sh_sz_universe),
                  bj_universe=len(bj_universe), required=required, on_time_54=0, on_time_57=0,
                  both_on_time=0, both_final=0, sh_sz_both_on_time=0, sh_sz_both_final=0,
                  bj_both_final=0, carry_both_final=0,
                  m1_required=auction_cache._required_coverage(len(sh_sz_universe)),
                  m1_at57=0, m1_at58=0, m1_at59=0,
                  changed_54=0, changed_57=0, changed_57_plus1s=0, changed_57_plus2s=0,
                  late_rows=0, late_rows_plus2s=0, coverage_ok=False,
                  p50_ms=None, p95_ms=None, p99_ms=None, sh_p95_ms=None, sz_p95_ms=None,
                  bj_p50_ms=None, future_rows=0)
    if not frames:
        return result
    ticks = pd.concat(frames, ignore_index=True).rename(columns={'security_id': 'ts_code'})
    def last_updates(rows):
        # The final update at a given exchange timestamp can *invalidate* an earlier match.
        # Always filter by receive time before doing this, including across file boundaries.
        return rows.drop_duplicates(['ts_code', 'md_time'], keep='last')

    # Carry is diagnostic only. Every valid tick up to 54s is also visible by 57s.
    carry = AuctionCollector(DAY)
    carry.ingest(last_updates(ticks[ticks.md_time <= 92454000]))
    result['carry_both_final'] = len(carry.matched_symbols())
    ticks = ticks[ticks.md_time >= 92439000]
    if ticks.empty:
        return result
    # All rows here are in the same minute. Wall offset includes terminal and exchange latency.
    lag_ms = (ticks.received_us - int((BASE + 1440) * 1e6)) / 1000 - (ticks.md_time - 92400000)
    for q in (50, 95, 99):
        result[f'p{q}_ms'] = round(float(lag_ms.quantile(q / 100)), 3)
    for suffix, key, q in (('.SH', 'sh_p95_ms', 0.95), ('.SZ', 'sz_p95_ms', 0.95), ('.BJ', 'bj_p50_ms', 0.50)):
        subset = lag_ms[ticks.ts_code.str.endswith(suffix)]
        if not subset.empty:
            result[key] = round(float(subset.quantile(q)), 3)
    result['future_rows'] = int((lag_ms < -500).sum())

    def snapshot(rows):
        collector = AuctionCollector(DAY)
        collector.ingest(last_updates(rows))
        return collector.build_snapshots()[0].set_index('ts_code')

    final = snapshot(ticks)
    result['both_final'] = auction_cache._matched_counts(final)[0]
    if not final.empty:
        sh_sz_final = final[final.index.isin(sh_sz_universe)]
        bj_final = final[final.index.isin(bj_universe)]
        result['sh_sz_both_final'] = auction_cache._matched_counts(sh_sz_final)[0]
        result['bj_both_final'] = auction_cache._matched_counts(bj_final)[0]
    result['late_rows'] = int((ticks.received_us > CUTS[57] * 1e6).sum())
    result['late_rows_plus2s'] = int((ticks.received_us > (CUTS[57] + 2) * 1e6).sum())
    together = set(universe)
    b57 = None
    cols57 = [f'{k}57' for k in ('md_time', 'last', 'bid_size1', 'bid_size2', 'ask_size2')]
    def paired(frame):
        return auction_cache._matched_counts(frame[frame.index.isin(sh_sz_universe)])[0]

    for second, cutoff in CUTS.items():
        live = snapshot(ticks[ticks.received_us <= cutoff * 1e6])
        cols = [f'{k}{second}' for k in ('md_time', 'last', 'bid_size1', 'bid_size2', 'ask_size2')]
        a, b = (data.reindex(columns=cols).dropna() for data in (live, final))
        if second == 57:
            b57 = b
            result['m1_at57'] = paired(live)
        result[f'on_time_{second}'] = len(a)
        together.intersection_update(a.index)
        keys = a.index.union(b.index)
        result[f'changed_{second}'] = int((~a.reindex(keys).eq(b.reindex(keys))).any(axis=1).sum())
    for extra, key in ((1, 'changed_57_plus1s'), (2, 'changed_57_plus2s')):
        live_grace = snapshot(ticks[ticks.received_us <= (CUTS[57] + extra) * 1e6])
        result[f'm1_at{57 + extra}'] = paired(live_grace)
        a = live_grace.reindex(columns=cols57).dropna()
        keys = a.index.union(b57.index)
        result[key] = int((~a.reindex(keys).eq(b57.reindex(keys))).any(axis=1).sum())
    result.update(
        both_on_time=len(together),
        sh_sz_both_on_time=len(together & sh_sz_universe),
        coverage_ok=len(together) >= required,
    )
    return result


@contextmanager
def awake():
    import ctypes
    keep = ctypes.windll.kernel32.SetThreadExecutionState
    keep(0x80000001)
    try:
        yield
    finally:
        keep(0x80000000)


def sample(source, report, log, stamp):
    point = checkpoint(source._transport)
    log.write(json.dumps(dict(at=stamp, **point)) + '\n')
    if point['lock_busy']:
        report['busy'] += 1
    elif not (point['header_consistent'] and point['consumer_generation_match']
              and point['consumer_offset_consistent'] and not point['consumer_ahead_write']):
        report['ring_errors'] += 1
    else:
        report['samples'] += 1
        if not report['start_generation']:
            report['start_generation'] = point['generation']
            report['start_cursor'] = point['consumer_seq']
        report['end_generation'] = point['generation']
        report['end_cursor'] = point['consumer_seq']
        report['end_write'] = point['write_seq']
        report['max_unread'] = max(report['max_unread'], point['consumer_unread_frames'])
        report['unread'] = point['consumer_unread_frames']
    return point


def initial(smoke):
    return dict(host='acer', day=DAY, smoke=smoke, phase='waiting', dispatch=False, verified=False,
                clock_ok=True, clock_samples=0, jumps=0, attempts=0, errors=0, first=0, last=0,
                longest_silence=0, max_poll_ms=0, packets=0, raw_events=0, accepted_rows=0,
                samples=0, busy=0, ring_errors=0, max_unread=0, unread=None, overwritten=0,
                skipped=0, generation_changes=0, sequence_gaps=0, faults=0, clients_before=None,
                clients_during=None, clients_after=None, subscribed=0, released=False,
                producer_counters_available=False, ring_observed=False, restarted=False,
                start_generation=0, end_generation=0, start_cursor=0, end_cursor=0, end_write=0,
                subscribed_at=0, full_window=False)


def capture(root, report, recorder, log, publish, deadline):
    smoke = report['smoke']
    last_tick = OPEN
    origin, baseline = time.time(), time.perf_counter()
    next_clock = next_report = 0
    while time.time() < deadline:
        if stopped(root):
            report['phase'] = 'stopped'
            return
        if time.time() >= next_clock:
            report['clock_samples'] += 1
            if not autonomous.clock_ok():
                report['clock_ok'] = False
            next_clock = time.time() + 60
        if not smoke and time.time() < LISTEN:
            publish()
            time.sleep(min(5, max(0, LISTEN - time.time())))
            continue
        report['attempts'] += 1
        try:
            before = check_session(root)
            if report['clients_before'] is None:
                report['clients_before'] = before
            if time.time() >= deadline or stopped(root):
                break
            report.update(phase='listening', released=False)
            with local_quotes.stream('acer', root) as source:
                subscribed_at = time.time()
                if not report['subscribed']:
                    report['subscribed_at'] = subscribed_at
                report['subscribed'] += 1
                report['clients_during'] = check_session(root)
                if not report['clients_during']:
                    raise ValueError('subscription')
                sample(source, report, log, subscribed_at)
                next_sample = subscribed_at + 1
                last_poll = None
                try:
                    while time.time() < deadline and not stopped(root):
                        packets = source.poll()
                        stamp = time.time()
                        if last_poll:
                            report['max_poll_ms'] = max(report['max_poll_ms'], round((stamp-last_poll)*1000))
                        last_poll = stamp
                        if abs((stamp - origin) - (time.perf_counter() - baseline)) > .5:
                            report['jumps'] += 1
                            report['clock_ok'] = False
                            origin, baseline = stamp, time.perf_counter()
                        if not smoke and OPEN <= stamp < BASE + 1500:
                            report['longest_silence'] = max(report['longest_silence'], round(stamp-last_tick, 6))
                        for payload in packets:
                            report['packets'] += 1
                            report['raw_events'] += len(payload)
                            if smoke:
                                continue
                            count = recorder.push(payload, stamp)
                            if count:
                                report['accepted_rows'] += count
                                if not report['first']:
                                    report['first'] = stamp
                                last_tick = report['last'] = stamp
                        if source.faults and set(source.faults).intersection(('heartbeat', 'generation', 'poll')):
                            raise ValueError('stream')
                        if stamp >= next_sample:
                            sample(source, report, log, stamp)
                            next_sample = stamp + 1
                        if not smoke and OPEN <= stamp < BASE + 1500:
                            if stamp - max(last_tick, subscribed_at) > 20:
                                raise ValueError('silent')
                        if stamp >= next_clock and not BASE + 1470 <= stamp <= BASE + 1505:
                            if not autonomous.clock_ok():
                                report['clock_ok'] = False
                            report['clock_samples'] += 1
                            next_clock = stamp + 60
                        if stamp >= next_report:
                            publish()
                            next_report = stamp + 10
                        time.sleep(.02)
                finally:
                    point = sample(source, report, log, time.time())
                    if not point['header_consistent']:
                        report['unread'] = None
                    report['faults'] += len(source.faults)
                    for key in ('overwritten', 'skipped', 'generation_changes', 'sequence_gaps'):
                        report[key] += getattr(source, key)
            report['clients_after'] = check_session(root)
            report['released'] = report['clients_after'] == report['clients_before']
            if stopped(root):
                report['phase'] = 'stopped'
            return
        except (OSError, ValueError, KeyError, RuntimeError, TypeError):
            report.update(phase='retrying', errors=report['errors'] + 1)
            publish()
            if smoke:
                break
            time.sleep(min(5, max(0, deadline - time.time())))


def run(root, smoke):
    start = time.time()
    if smoke:
        if not BASE - 15*3600 <= start < BASE - 9*3600:
            return 3
    elif not START <= start < END - 5:
        return 3
    directory = root / 'diagnostics' / ('smoke-20261230' if smoke else '20261231')
    directory.mkdir(parents=True, exist_ok=True)
    result = root / 'public' / ('auction-smoke.json' if smoke else 'auction-20261231.json')
    report = initial(smoke)
    with exclusive_file(directory / 'capture.lock'):
        attempt = directory / ('run-' + str(time.time_ns()))
        report.update(started=start, restarted=any(directory.glob('run-*')), session=autonomous.session_id())
        attempt.mkdir()
        def publish():
            report['updated'] = time.time()
            autonomous.save(result, report)

        publish()
        try:
            with awake(), ThreadPoolExecutor(1) as pool, (attempt / 'ring.jsonl').open('x', buffering=1) as log:
                writer = Recorder(attempt, pool)
                try:
                    capture(root, report, writer, log, publish, time.time() + 12 if smoke else END)
                finally:
                    writer.flush(time.time())
                    if writer.pending:
                        writer.pending.result()
            if report['phase'] == 'stopped':
                return 4
            report['ring_observed'] = bool(report['samples'] and report['unread'] == 0 and report['released']
                and report['start_generation'] == report['end_generation']
                and not (report['errors'] or report['ring_errors'] or report['faults'] or report['restarted']))
            if not smoke:
                report['full_window'] = bool(0 < report['subscribed_at'] <= OPEN and report['released']
                    and report['attempts'] == 1 and time.time() >= END and not report['restarted'])
                report.update(coverage(root, directory))
            report['phase'] = 'finished'
            if smoke:
                return 0 if report['subscribed'] and report['released'] and report['samples'] else 2
            return 0 if report['accepted_rows'] and report['released'] else 2
        except Exception:
            report['phase'] = 'failed'
            return 1
        finally:
            autonomous.save(attempt / 'result.json', report)
            publish()


def main():
    root = Path(os.environ['LOCALAPPDATA']) / 'sbw-node'
    if (sys.argv[1:] not in (['smoke'], ['capture']) or RELEASE.parent != root / 'releases'
            or (root / 'active.txt').read_text('ascii').strip() != RELEASE.name):
        return 3
    return run(root, sys.argv[1] == 'smoke')


if __name__ == '__main__':
    raise SystemExit(main())
