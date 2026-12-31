"""Synthetic receipt-time and membership probes, with no data services."""
from contextlib import nullcontext
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from scripts import replay_m1_arrival as replay
from deploy.trading.windows import node_session as session
from src.utils import attack_husky_live as live


def quote(ms, offset, price, code='600001.SH'):
    return dict(md_date=20261231, md_time=92400000 + ms, received_us=replay.FREEZE_US + offset,
                security_id=code, min=9, max=11, pre_close=10, last=price, bid1=price, ask1=price,
                bid2=0, ask2=0, bid_size1=500, ask_size1=500, bid_size2=3, ask_size2=1)


def test_received_time_gates_updates_before_last_tick_wins(monkeypatch):
    frames = []
    monkeypatch.setattr(live, 'prepare_early_cutoff_panel', lambda *args: 'old')
    def score(pre, frozen, path, models, precomputed_early):
        frames.append((frozen.iloc[0].last54, frozen.iloc[0].last57, precomputed_early))
        return pd.DataFrame(), pd.DataFrame()
    monkeypatch.setattr(live, 'score_milestone_1_candidates', score)
    ticks = pd.DataFrame([
        quote(51000, -5_000_000, 9.9), quote(54000, -2_500_000, 10.1),
        quote(57000, 0, 10.4), quote(57000, 1, 10.8, '920001.BJ'),
        quote(54000, 2, 10.3), dict(quote(57000, 3, 10.4), ask1=10.2),
        quote(57001, 4, 11), quote(57000, 5, 10.5)])
    out = replay.replay(ticks, pd.DataFrame({'ts_code':['600001.SH']}), {})
    assert [v['delay_us'] for v in out[:4]] == [0, 2, 3, 5]
    assert frames[:4] == [(10.1, 10.4, 'old'), (10.3, 10.4, None), (10.3, 10.3, None), (10.3, 10.5, None)]
    assert frames[-1] == frames[3]
    with pytest.raises(ValueError):
        list(replay.arrivals(ticks.iloc[::-1], {'600001.SH'}))
    with pytest.raises(ValueError):
        list(replay.arrivals(ticks.assign(md_date=20261230), {'600001.SH'}))


def test_mixed_legacy_panel_cannot_affect_m1_ranks(monkeypatch):
    pre = pd.DataFrame({'ts_code': ['600001.SH', '920001.BJ', '300001.SZ']})
    def score(pm, *args, precomputed_early):
        assert list(pm.ts_code) == ['600001.SH', '300001.SZ']
        assert precomputed_early is None
        return pd.DataFrame()
    monkeypatch.setattr(live, 'score_auction_shortlist', score)
    live.score_milestone_1_candidates(pre, None, None, {}, precomputed_early=pre)
    order = dict(symbol='920001.BJ', side='buy', quantity=100, client_id='x', limit_price=10.)
    with pytest.raises(ValueError):
        session.check_orders([order], [])


def test_late_quotes_go_to_cache_only_even_if_poll_crosses_freeze(monkeypatch, tmp_path):
    class Feed:
        faults = []
        verified = False
        times = iter(['09:24:56.000', '09:24:57.001', '09:24:59.999', '09:25:00.001'])
        clock = '09:19:20.000'
        def poll(self):
            self.clock = next(self.times)
            return [{'at': self.clock}]
    stream = Feed()
    sent = {}
    class Channel:
        def __init__(self, name, *args):
            self.name = name
            sent[name] = []
        def receive(self, guard):
            if not sent[self.name]:
                return {'ready': True}
            if self.name == 'M1':
                assert stream.clock < '09:25:00'
                return {'orders': []}
            return dict(complete=False, count=2)
        def post(self, data):
            sent[self.name].append(json.loads(data))
        def close(self):
            pass
    monkeypatch.setattr(session, 'Channel', Channel)
    monkeypatch.setattr(session.local_quotes, 'stream', lambda *a: nullcontext(stream))
    def guard(limit):
        if limit == '09:19:30':
            return '09:18:00'
        assert stream.clock < limit
        return stream.clock
    _, verified = session.auction('acer', tmp_path, '2027-01-05', {'M1':tmp_path}, guard, cache=True)
    assert not verified and sent['cache'][-1] == {'op':'freeze','verified':False}
    assert [m['op'] for m in sent['M1']] == ['push','freeze']
    assert [m['payload']['at'] for m in sent['cache'][:-1]] == ['09:24:56.000','09:24:57.001','09:24:59.999']


def test_drain_rejects_fault_before_freezing():
    source = SimpleNamespace(faults=['generation'], poll=lambda: [])
    with pytest.raises(session.Abort, match='push'):
        session._drain_cache(source, None, lambda _: '09:24:58')
