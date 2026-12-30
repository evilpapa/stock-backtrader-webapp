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
        data = pong if msg['method'] == 'ping' else {'combos': [{'topic':'BJ,SH,SZ','clients':1}]}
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
