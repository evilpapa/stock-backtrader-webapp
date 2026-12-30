"""No external services, accounts or workstation settings are needed."""
from contextlib import closing
import io
import json
import sys
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from deploy.trading.windows import daily_source, node_control, preparation, rolling
from src.datahub.exceptions import ProviderUnavailable
from src.datahub.providers.tushare import DailyHttpsClient


DAYS = ('2026-12-29', '2026-12-30')


def test_daily_only_https(monkeypatch):
    def post(session, url, *, json, timeout, allow_redirects):
        assert not session.trust_env and not allow_redirects and session.verify
        assert url == 'https://api.waditu.com/dataapi/index_daily'
        assert timeout == 12 and json['token'] == 'fake'
        assert json['params']['ts_type_name'] == 'https://api.waditu.com/dataapi'
        return SimpleNamespace(status_code=200, json=lambda: dict(code=0, data=dict(
            fields=['ts_code','trade_date','close'], items=[['000905.SH','20261230',42.]])))
    monkeypatch.setattr(requests.Session, 'post', post)
    with closing(daily_source.client('fake')) as client:
        assert set(client.service.router.providers) == {'tushare'}
        result = client.query('index_daily', ts_code='000905.SH', start_date='20261230', end_date='20261230')
        assert result.close.tolist() == [42.]
    with pytest.raises(AttributeError):
        DailyHttpsClient('fake').stk_mins()
    with pytest.raises(ValueError):
        daily_source.client('')


@pytest.mark.parametrize('status,code,more', [(307,0,False), (400,0,False), (200,-1,False), (200,0,True)])
def test_incomplete_responses_are_not_published(monkeypatch, status, code, more):
    monkeypatch.setattr(requests.Session, 'post', lambda *a, **kw: SimpleNamespace(status_code=status,
        json=lambda: dict(code=code, msg='private-demo', data=dict(has_more=more, fields=[], items=[]))))
    with pytest.raises(ProviderUnavailable) as exc:
        DailyHttpsClient('private-demo').stock_st(trade_date='20261230')
    assert 'private-demo' not in str(exc.value)


class Market:
    def __init__(self, delta=0):
        self.delta = delta
        self.calls = []

    def query(self, name, **query):
        day = query.get('trade_date', query.get('start_date'))
        self.calls.append((day, name))
        if name == 'index_daily':
            return pd.DataFrame([dict(ts_code='000905.SH', trade_date=day, close=8000. + self.delta)])
        size = 1 if name == 'stock_st' else 3000
        return pd.DataFrame(dict(ts_code=[f'{i:06d}.SZ' for i in range(size)], trade_date=day,
                                 **{field: 10. for field in rolling.REQUIRED_COLUMNS[name][2:]}))

    def close(self):
        pass


def test_check_rebuilds_two_days_without_touching_the_seed(tmp_path):
    rolling.update_daily(tmp_path, DAYS[-1], client=Market(), days=DAYS)
    before = {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    source = Market()
    report = daily_source.verify(tmp_path, DAYS[-1], source=source)
    assert report['repeated_skips'] == 5 and len(source.calls) == 10
    assert report['days'][DAYS[-1]]['moneyflow'] == 3000
    assert not list(tmp_path.glob('.daily-check-*'))
    with pytest.raises(AssertionError):
        daily_source.verify(tmp_path, DAYS[-1], source=Market(1.))
    assert before == {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}


def test_failed_comparison_cannot_activate_source(tmp_path, monkeypatch):
    (tmp_path/'private').mkdir()
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(isatty=lambda: False, buffer=io.BytesIO(b'fake')))
    monkeypatch.setattr(daily_source, '_user_protect', lambda b, decrypt: b[::-1])
    monkeypatch.setattr(daily_source, 'client', lambda token: Market())
    with pytest.raises(FileNotFoundError):
        daily_source.check(tmp_path, DAYS[-1], provision=True)
    assert not daily_source.configured(tmp_path)
    (tmp_path/'state').mkdir()
    rolling.update_daily(tmp_path, DAYS[-1], client=Market(), days=DAYS)
    sys.stdin.buffer.seek(0)
    daily_source.check(tmp_path, DAYS[-1], provision=True)
    assert (tmp_path/'private/datahub.dpapi').read_bytes() == b'ekaf'
    assert [p.name for p in (tmp_path/'private').iterdir()] == ['datahub.dpapi']
    with pytest.raises(ValueError):
        daily_source.check(tmp_path, DAYS[-1], provision=True)
    assert daily_source.check(tmp_path, DAYS[-1])['repeated_skips'] == 5
    preparation.update(tmp_path, '2026-12-31')
    assert all(rolling._partition_is_valid(tmp_path, k, '2026-12-31') for k in rolling.DAILY_KINDS)


def test_check_cli_calendar_and_sanitized_response(monkeypatch, capsys):
    report = dict(days={d: dict.fromkeys(rolling.DAILY_KINDS, 1) for d in DAYS}, repeated_skips=5, extra='secret')
    calls = []
    def remote(host, command, timeout):
        calls.append((host, timeout))
        return json.dumps(report).encode()
    monkeypatch.setattr(node_control,'ssh',remote)
    with pytest.raises(ValueError):
        node_control.action('acer','check-daily',day='2027-01-01')
    node_control.action('acer','check-daily',day=DAYS[-1])
    text = capsys.readouterr().out
    assert DAYS[0] in text and DAYS[1] in text and 'secret' not in text
    assert calls == [('acer',240)]


def test_seed_latest_session_is_explicit_and_has_no_paper_dependency(monkeypatch, tmp_path):
    from deploy.trading.windows import seed_rolling
    from src.datahub import config

    calls = []
    def fake_seed(raw, cache, sessions, day, output, **kwargs):
        assert 'state_dir' not in kwargs
        calls.append('refresh_client' in kwargs)
    cal = tmp_path / 'calendar.json'
    cal.write_text(json.dumps(list(DAYS) + ['2099-01-01']))
    monkeypatch.setattr(seed_rolling, 'export_seed', fake_seed)
    monkeypatch.setattr(config, 'resolve_tushare_token', lambda **kw: 'fixture')
    monkeypatch.setattr(daily_source, 'client', lambda token: Market())
    for refresh in (False, True):
        node_control.build_archive('build-seed', DAYS[-1], tmp_path/'out.zip', cal, refresh_last=refresh)
    with pytest.raises(ValueError):
        node_control.build_archive('build-seed', '2099-01-01', tmp_path/'out.zip', cal, refresh_last=True)
    assert calls == [False, True]


def test_final_auction_uses_recorded_day_only(monkeypatch):
    from deploy.trading.windows import seed_rolling
    from src.datahub.auction_tick_repository import AuctionTickRepository

    ticks = pd.DataFrame(dict(security_id=['000001.SZ']*2, md_date=20261230,
        md_time=[92454000, 92457000], last=10., pre_close=10., bid1=10., ask1=10.,
        bid_size1=[100, 122], ask_size1=[100, 122], bid_size2=2, ask_size2=3, min=9., max=11.))
    def recorded(self, kind, req):
        assert req.start == req.end == '20261230' and not req.symbols
        return SimpleNamespace(data=ticks)
    monkeypatch.setattr(AuctionTickRepository, 'query', recorded)
    frozen = seed_rolling._last_auction(DAYS[-1])
    assert frozen[['bid_size154','bid_size157']].values.tolist() == [[100,122]]
    monkeypatch.setattr(AuctionTickRepository, 'query', lambda *args: None)
    with pytest.raises(FileNotFoundError):
        seed_rolling._last_auction(DAYS[-1])


def test_provider_metadata_cannot_change_data_digest(tmp_path):
    frame = pd.DataFrame({'sample': [1.]})
    frame.attrs.update(request_id='request-1', source_path='not-for-export')
    first = rolling._write_partition_files(tmp_path, 'first', frame, {})
    frame.attrs['request_id'] = 'request-2'
    second = rolling._write_partition_files(tmp_path, 'second', frame, {})
    assert first['sha256'] == second['sha256']
    assert not pd.read_parquet(tmp_path/'second.parquet').attrs
    assert frame.attrs['request_id'] == 'request-2'
