"""Synthetic wall clock, native transport contract and terminal diagnostics."""
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from deploy.trading.windows import auction_probe as probe, rolling


def tick(second=51, price=10, offset=0):
    return {'time': int((probe.BASE + 1440 + second + offset) * 1000), 'lastClose': 10,
            'bidPrice': [price, 0], 'askPrice': [price, 0], 'lastPrice': 0,
            'bidVol': [500, 1], 'askVol': [500, 0]}


@pytest.fixture
def daily(monkeypatch):
    def partition(root, kind, day):
        assert (kind, day) == ('daily', '2026-12-30')
        return pd.DataFrame({'ts_code': ['600001.SH', '600002.SH', '600003.SH']}), {}
    monkeypatch.setattr(rolling, '_read_verified_partition', partition)


def test_late_and_repeated_quotes_do_not_rewrite_earlier_cutoffs(tmp_path, daily):
    dest = tmp_path / 'run-1'
    dest.mkdir()
    with ThreadPoolExecutor(1) as pool:
        writer = probe.Recorder(dest, pool)
        assert writer.push({'600001.SH': tick(offset=-86400)}, probe.CUTS[54] - 1) == 0
        assert writer.push({'600001.SH': tick(), '600002.SH': tick()}, probe.CUTS[54] - 1) == 2
        assert writer.push({'600001.SH': tick(51, 10.1), '600003.SH': tick(54)}, probe.CUTS[54] + .1) == 2
        writer.push({'600001.SH': tick(57, 10.2)}, probe.CUTS[57] + .1)
        writer.flush(probe.END)
    result = probe.coverage(tmp_path, tmp_path)
    assert result['stored_rows'] == 5 and result['symbols'] == 3
    assert result['on_time_54'] == result['both_on_time'] == 2
    assert result['on_time_57'] == result['both_final'] == 3
    assert result['changed_54'] == 2 and result['changed_57'] == 1
    assert result['late_rows'] == 1 and result['future_rows'] == 0
    assert result['p95_ms'] > 1000 and not result['coverage_ok']
    assert not (tmp_path / 'rolling').exists()


class Clock:
    def __init__(self, start):
        self.stamp = start
    def time(self):
        return self.stamp
    def time_ns(self):
        return int(self.stamp * 1e9)
    def perf_counter(self):
        return self.stamp
    def sleep(self, seconds):
        self.stamp += max(1, seconds)


@pytest.fixture
def simulation(tmp_path, monkeypatch, daily):
    clock = Clock(probe.START)
    monkeypatch.setattr(probe, 'time', clock)
    monkeypatch.setattr(probe, 'awake', nullcontext)
    monkeypatch.setattr(probe.autonomous, 'session_id', lambda: 2)
    monkeypatch.setattr(probe.autonomous, 'clock_ok', lambda: False)
    tracking = SimpleNamespace(active=False, visits=0, silent=False, failures=0, lost=False)

    class Stream:
        _transport = None
        generation_changes = skipped = overwritten = sequence_gaps = 0
        def __init__(self):
            self.faults = []
        def poll(self):
            if tracking.lost:
                self.faults.append('generation')
                tracking.lost = False
            if tracking.silent or not probe.OPEN <= clock.time() <= probe.BASE + 1500:
                return []
            return [{'600001.SH': tick(int(clock.time() - probe.BASE - 1440))}]

    @contextmanager
    def stream(host, root):
        assert host == 'acer' and not tracking.active
        tracking.visits += 1
        tracking.active = True
        try:
            yield Stream()
        finally:
            tracking.active = False

    monkeypatch.setattr(probe.local_quotes, 'stream', stream)
    monkeypatch.setattr(probe, 'check_session', lambda root: int(tracking.active))
    monkeypatch.setattr(probe, 'checkpoint', lambda t: dict(lock_busy=0, header_consistent=1,
        consumer_generation_match=1, consumer_ahead_write=0, consumer_offset_consistent=1,
        consumer_unread_frames=0, consumer_seq=1, write_seq=1, generation=7))
    return clock, tracking


def report(root):
    return json.loads((root / 'public/auction-20261231.json').read_bytes())


def test_year_end_observes_without_approval_or_dispatch(tmp_path, simulation):
    clock, tracking = simulation
    assert probe.run(tmp_path, False) == 0
    data = report(tmp_path)
    assert data['phase'] == 'finished' and data['full_window'] and data['ring_observed']
    assert data['both_on_time'] == 1 and data['accepted_rows'] == data['stored_rows']
    assert not data['verified'] and not data['producer_counters_available']
    assert not data['clock_ok'] and not data['dispatch'] and not tracking.active
    assert '600001' not in str(data)
    assert probe.run(tmp_path, False) == 3 and tracking.visits == 1


def test_silent_subscription_reconnects_and_never_passes(tmp_path, simulation):
    clock, tracking = simulation
    tracking.silent = True
    assert probe.run(tmp_path, False) == 2
    data = report(tmp_path)
    assert data['errors'] > 0 and data['attempts'] > 1 and data['both_final'] == 0
    assert not data['full_window'] and not data['ring_observed'] and not tracking.active


def test_generation_loss_retained_on_recovery(tmp_path, simulation):
    clock, tracking = simulation
    tracking.lost = True
    assert probe.run(tmp_path, False) == 0
    data = report(tmp_path)
    assert data['attempts'] == 2 and data['faults'] == data['errors'] == 1
    assert not data['full_window'] and data['released']


@pytest.mark.parametrize('flag', ['STOP', 'collect-auction.enabled', 'auction-20261231.stop'])
def test_conflict_or_stop_fails_before_subscription(flag, tmp_path, simulation):
    clock, tracking = simulation
    (tmp_path / 'state').mkdir()
    (tmp_path / 'state' / flag).touch()
    assert probe.run(tmp_path, False) == 4 and not tracking.visits


def test_window_and_smoke_isolation(tmp_path, simulation):
    clock, tracking = simulation
    assert probe.run(tmp_path, True) == 3
    clock.stamp = probe.BASE - 12 * 3600
    assert probe.run(tmp_path, False) == 3
    assert probe.run(tmp_path, True) == 0
    assert tracking.visits == 1 and not list(tmp_path.rglob('*.parquet'))
    assert not (tmp_path / 'public/auction-20261231.json').exists()


def test_session_checks_are_read_only(tmp_path, monkeypatch):
    pong = dict(pong=True, account_id='test', account_type='STOCK', allow_order_methods=False, sim_enabled=False)
    calls = []
    def request(msg, timeout):
        calls.append(msg['method'])
        data = pong if msg['method'] == 'ping' else {'combos': [{'topic':'SH,SZ','clients':1}]}
        return dict(msg, ok=True, data=data)
    transport = SimpleNamespace(send_request=request)
    monkeypatch.setattr(probe.shm_local, '_compose', lambda *_: ('acer', 'test', transport))
    assert probe.check_session(tmp_path) == 1
    pong['allow_order_methods'] = True
    with pytest.raises(ValueError, match='identity'):
        probe.check_session(tmp_path)
    assert calls == ['ping','quote_subscription_status','ping']


def test_linux_readback_only_imports_finished_public_metrics(tmp_path, monkeypatch, capsys):
    from deploy.trading.windows import node_control
    info = probe.initial(False)
    info['secret'] = 'private payload'
    def read(host, command, timeout):
        assert host == 'acer' and command.endswith(r'public\auction-20261231.json')
        return json.dumps(info).encode()
    monkeypatch.setattr(node_control, 'ssh', read)
    dest = tmp_path / 'auction-20261231.json'
    assert node_control.auction_report(tmp_path) and not dest.exists()
    info.update(phase='finished', stored_rows=20, accepted_rows=20, required=3000, both_on_time=10,
                both_final=10, changed_54=1, changed_57=1, released=True)
    assert not node_control.auction_report(tmp_path)
    saved = dest.read_bytes()
    assert b'private payload' not in saved and not json.loads(saved)['verified']
    for bad in ({'verified':True}, {'smoke':True}, {'host':'dell'}, {'dispatch':True},
                {'phase':'bad'}, {'p95_ms':float('nan')}, {'errors':'private payload'}, {'day':'2027-01-04'}):
        original = info.copy()
        info.update(bad)
        assert node_control.auction_report(tmp_path)
        info = original
    assert saved == dest.read_bytes() and 'private payload' not in capsys.readouterr().out


def test_coverage_reports_exchange_carry_and_grace_diagnostics(tmp_path, monkeypatch):
    def partition(root, kind, day):
        assert (kind, day) == ('daily', '2026-12-30')
        return pd.DataFrame({
            'ts_code': ['600001.SH', '000001.SZ', '000002.SZ', '830001.BJ'],
        }), {}
    monkeypatch.setattr(rolling, '_read_verified_partition', partition)

    dest = tmp_path / 'run-1'
    dest.mkdir()
    with ThreadPoolExecutor(1) as pool:
        writer = probe.Recorder(dest, pool)
        # 000002.SZ only has an earlier valid quote at 09:21:00 (outside the 15s cutoff windows)
        early_tick = tick(second=0, price=10)
        early_tick['time'] = int((probe.BASE + 1260) * 1000)  # 09:21:00
        assert writer.push({'000002.SZ': early_tick}, probe.BASE + 1260.5) == 1
        # SH arrives on time at 54s (+0.5s) and 57s (+0.8s, late for +0s, on time for +1s)
        assert writer.push({'600001.SH': tick(51, 10.0)}, probe.CUTS[54] - 2.5) == 1
        assert writer.push({'600001.SH': tick(57, 10.1)}, probe.CUTS[57] + 0.8) == 1
        # SZ arrives on time at 54s and late at 57s (+1.5s, on time for +2s)
        assert writer.push({'000001.SZ': tick(51, 10.0)}, probe.CUTS[54] - 2.0) == 1
        assert writer.push({'000001.SZ': tick(57, 10.2)}, probe.CUTS[57] + 1.5) == 1
        # BJ has a quote at 54s/57s with 2.5s lag (still late at +2s)
        assert writer.push({'830001.BJ': tick(54, 10.0)}, probe.CUTS[54] + 2.5) == 1
        assert writer.push({'830001.BJ': tick(57, 10.3)}, probe.CUTS[57] + 2.5) == 1
        writer.flush(probe.END)

    result = probe.coverage(tmp_path, tmp_path)
    assert result['universe'] == 4 and result['seen_universe'] == 4
    assert result['sh_sz_universe'] == 3 and result['bj_universe'] == 1
    assert result['both_on_time'] == 2 and result['sh_sz_both_on_time'] == 2
    assert result['both_final'] == 3 and result['sh_sz_both_final'] == 2 and result['bj_both_final'] == 1
    assert result['carry_both_final'] == 4  # 000002.SZ recovered when carrying from 09:20
    assert result['changed_57'] == 3
    assert result['changed_57_plus1s'] == 2  # SH arrived by +1s; SZ (+1.5s) and BJ (+2.5s) remain
    assert result['changed_57_plus2s'] == 1  # Only BJ (+2.5s) remains after +2s
    assert result['late_rows'] == 3 and result['late_rows_plus2s'] == 1
    assert result['sh_p95_ms'] is not None and result['sz_p95_ms'] is not None and result['bj_p50_ms'] == 2500.0
    assert not result['coverage_ok']


def test_linux_readback_retries_transient_errors_and_preserves_ring_counters(tmp_path, monkeypatch):
    from deploy.trading.windows import node_control
    info = probe.initial(False)
    info.update(
        phase='finished', stored_rows=20, accepted_rows=20, required=3000, both_on_time=10,
        both_final=10, changed_54=1, changed_57=2, released=True, clock_samples=17,
        start_generation=2829521362, end_generation=2829521362, start_cursor=0, end_cursor=100,
        end_write=100, session=2, seen_universe=5577, sh_sz_universe=5217, sh_sz_both_on_time=4410,
        sh_sz_both_final=4646, bj_universe=360, bj_both_final=13, carry_both_final=5072,
        changed_57_plus1s=1377, changed_57_plus2s=5, late_rows_plus2s=100,
        sh_p95_ms=1037.4, sz_p95_ms=1686.2, bj_p50_ms=2948.2,
    )
    calls = []

    def flaky(host, command, timeout):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise OSError('transient disconnect')
        if len(calls) == 2:
            return json.dumps({**info, 'phase': 'listening'}).encode()
        return json.dumps(info).encode()

    monkeypatch.setattr(node_control, 'ssh', flaky)
    assert not node_control.auction_report(tmp_path, retries=3, retry_delay=0)
    assert len(calls) == 3
    saved = json.loads((tmp_path / 'auction-20261231.json').read_bytes())
    assert saved['start_generation'] == 2829521362 and saved['end_write'] == 100
    assert saved['clock_samples'] == 17 and saved['seen_universe'] == 5577
    assert saved['changed_57_plus2s'] == 5 and saved['bj_p50_ms'] == 2948.2

    # Reject negative or boolean ring counter values without retrying
    bad_calls = []
    def bad_counter(host, command, timeout):
        bad_calls.append(1)
        return json.dumps({**info, 'end_write': -1}).encode()

    monkeypatch.setattr(node_control, 'ssh', bad_counter)
    assert node_control.auction_report(tmp_path, retries=3, retry_delay=0)
    assert len(bad_calls) == 1


def test_correction_can_invalidate_a_match_after_the_on_time_cut(tmp_path, daily):
    dest = tmp_path / 'run-1'
    dest.mkdir()
    with ThreadPoolExecutor(1) as pool:
        writer = probe.Recorder(dest, pool)
        writer.push({'600001.SH': tick(54)}, probe.CUTS[54])
        writer.flush(probe.CUTS[54])
        writer.push({'600001.SH': dict(tick(54), askVol=[100, 0])}, probe.CUTS[57] + .1)
        writer.flush(probe.END)
    info = probe.coverage(tmp_path, tmp_path)
    assert info['m1_at57'] == info['both_on_time'] == 1
    assert info['m1_at58'] == info['m1_at59'] == info['carry_both_final'] == info['both_final'] == 0
