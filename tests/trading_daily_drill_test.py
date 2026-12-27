from datetime import datetime
import json
from pathlib import Path

import pytest

from deploy.trading.docker import daily_drill as daily, drill_observer as observer


APP = Path(__file__).resolve().parents[1] / 'docs/trading/examples/d18/kiri'


def at(hms, day=daily.DAYS[0]):
    return datetime.strptime(day + hms, '%Y-%m-%d%H%M%S').replace(tzinfo=daily.TZ)


def test_session_idempotence(tmp_path):
    daily.smoke(tmp_path, APP)
    folder = tmp_path / daily.DAYS[0]
    assert len(list(folder.glob('*.json'))) == 17
    archive = daily.read(folder / 'archive.json')['result']
    assert archive['mode'] == 'emergency_stop' and archive['pending'] == 0
    assert archive['balances'] == daily.read(APP / 'recovery.json')['close']['balances']
    assert archive['backup'] == daily.service.digest(folder / 'backup.sqlite')
    assert daily.tick(tmp_path, APP, lambda: at('164501')) == ('complete', 17)
    assert daily.tick(tmp_path, APP, lambda: at('073000', '2026-12-26')) == ('waiting', 0)
    assert daily.tick(tmp_path, APP, lambda: at('073000', '2026-12-28')) == ('running', 1)
    assert daily.read(folder / 'archive.json')['result'] == archive


def test_closed_calendar(tmp_path):
    assert daily.tick(tmp_path, APP, lambda: at('090000', '2026-12-24')) == ('waiting', 0)
    assert daily.tick(tmp_path, APP, lambda: at('090000', '2027-01-01')) == ('expired', 0)
    with pytest.raises(RuntimeError, match='previous archive missing'):
        daily.tick(tmp_path, APP, lambda: at('090000', '2026-12-28'))
    assert not list(tmp_path.iterdir())


def test_missed_and_interrupted(tmp_path):
    assert daily.tick(tmp_path, APP, lambda: at('072959')) == ('waiting', 0)
    with pytest.raises(RuntimeError, match='expired'):
        daily.tick(tmp_path, APP, lambda: at('082000'))
    with pytest.raises(RuntimeError, match='interrupted'):
        daily.tick(tmp_path, APP, lambda: at('073000'))
    assert not list(tmp_path.rglob('*.sqlite'))


def test_auction_rechecks_deadline_before_dispatch(tmp_path):
    for start, _, _ in daily.JOBS[:5]:
        daily.tick(tmp_path, APP, lambda: at(start))
    times = iter([at('092457'), at('092458'), at('092500')])
    with pytest.raises(RuntimeError, match='expired'):
        daily.tick(tmp_path, APP, lambda: next(times))
    assert not (tmp_path / daily.DAYS[0] / 'auction.json').exists()
    with daily.closing(daily.PortfolioLedger(next(tmp_path.rglob('portfolios.sqlite')), existing_only=True)) as db:
        assert not db.orders(daily.ACCOUNT, daily.HUSKY)
    with pytest.raises(RuntimeError, match='interrupted'):
        daily.tick(tmp_path, APP, lambda: at('092459'))


def packet(t, **changes):
    data = dict(time=t, executor=t, daily=t, safe=True, ok=True, completed=0, source='sbw-drill-v1')
    return {**data, **changes}


def test_transport_loss_does_not_infer_stale_producers(tmp_path):
    first = observer.observe(tmp_path, {}, packet(100, daily=91, executor=95), 100)
    second = observer.observe(tmp_path, first, None, 129)
    assert not second['active']
    offline = observer.observe(tmp_path, second, None, 135)
    assert offline['active'] == ['link_stale']
    fresh = observer.observe(tmp_path, offline, packet(142, completed=1), 142)
    assert not fresh['active']
    assert len((tmp_path / 'progress.jsonl').read_text().splitlines()) == 2


def test_outage_and_recovery(tmp_path):
    s = observer.observe(tmp_path, {}, packet(100, ok=False), 100)
    for t in (130, 131, 160):
        s = observer.observe(tmp_path, s, None, t)
    assert s['active'] == ['link_stale', 'schedule_failed']
    s = observer.observe(tmp_path, daily.read(tmp_path / 'observer.json'), packet(170, daily=100), 170)
    assert s['active'] == ['daily_stale', 'schedule_failed']
    s = observer.observe(tmp_path, s, packet(180), 180)
    assert not s['active']
    events = [json.loads(line) for line in (tmp_path / 'alerts.jsonl').read_text().splitlines()]
    assert len(events) == 6
    assert [e['action'] for e in events if e['code'] == 'link_stale'] == ['alert', 'recovery']


@pytest.mark.parametrize('bad', [None, {}, packet(199), packet(206), packet(200, extra=5),
                                 packet(200, source='live'), packet(200, safe=1)])
def test_invalid_packets_never_refresh(tmp_path, bad):
    state = observer.observe(tmp_path, {}, packet(200), 200)
    failed = observer.observe(tmp_path, state, bad, 200)
    assert not failed['connected'] and failed['last'] == packet(200)


def test_public_fields_only(tmp_path):
    root = tmp_path / 'daily'
    (root / 'state').mkdir(parents=True)
    public = tmp_path / 'public'
    public.mkdir()
    assert observer.status(root)['daily'] == 0
    (root / 'state/heartbeat.json').write_text(json.dumps(dict(source='paper-daily-v1', completed=0,
          time=100, state='failed', extra='private')))
    summary = daily.read(APP / 'sim.json')
    (public / 'sim.json').write_text(json.dumps(summary))
    result = observer.status(root)
    assert result['safe'] and not result['ok']
    assert not {'account_alias', 'instances', 'events', 'extra'} & result.keys()
    summary['environment'] = 'live'
    (public / 'sim.json').write_text(json.dumps(summary))
    assert not observer.status(root)['safe']


def test_observer_switch_requires_new_heartbeats_and_records_source(tmp_path):
    old = observer.observe(tmp_path, {}, packet(90), 90)
    target = dict(host='local', issued=100)
    state = observer.select_host(tmp_path, old, target, packet(140, daily=96), 140, lambda _: None)
    assert state['host'] == 'mac' and state['pending'] == 'local' and not state['active']
    state = observer.select_host(tmp_path, state, target, packet(145), 145)
    assert state['host'] == 'local' and not state['pending'] and state['connected']
    state = observer.select_host(tmp_path, state, target, None, 177)
    assert state['active'] == ['link_stale']
    state = observer.select_host(tmp_path, state, target, packet(180), 180)
    assert not state['active']
    events = [json.loads(line) for line in (tmp_path / 'alerts.jsonl').read_text().splitlines()]
    assert [(e['host'], e['action']) for e in events] == [('local', 'alert'), ('local', 'recovery')]
    assert daily.read(tmp_path / 'handover.jsonl')['host'] == 'local'


def test_planned_change_does_not_suppress_risk_or_unbounded_outage(tmp_path):
    target = dict(host='local', issued=100)
    state = observer.select_host(tmp_path, {}, target, None, 145, lambda _: packet(145, safe=False))
    assert state['active'] == ['ledger_unsafe']
    state = observer.select_host(tmp_path, state, target, None, 190)
    assert state['host'] == 'local' and state['active'] == ['ledger_unsafe', 'link_stale']
