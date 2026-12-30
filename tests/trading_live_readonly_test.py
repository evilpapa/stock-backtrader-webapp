"""Synthetic only. No connections to Windows, Kiri or a real account."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import time

import pandas as pd
import pytest

from deploy.trading.live import control, readonly, shadow, terminal_read as terminal


SYMBOL = '000001.SZ'


def probe():
    return dict(nonce='a' * 32, issued=100, symbols=[SYMBOL], cost_cents=100_000)


class Fake:
    def __init__(self):
        self.methods = []
        self.rows = dict(ping=dict(pong=True, account_id='demo', account_type='STOCK',
                                   allow_order_methods=False, sim_enabled=False),
                         query_stock_asset=dict(cash=999, frozen_cash=1, total_asset=1100),
                         query_stock_positions=[dict(volume=100, available=0, stock_code=SYMBOL)],
                         query_stock_orders=[], query_stock_trades=[])

    def send_request(self, request, timeout):
        self.methods.append(request['method'])
        return dict(request, ok=True, data=self.rows[request['method']])


def receipt():
    row = dict(environment='live', qmt_host='192.168.0.200', transport='shm', nonce='a' * 32, checked=100)
    transport = Fake()
    assert terminal.inspect_snapshot(transport, 'demo', row, probe())['cash'] == 999
    assert transport.methods == ['ping', 'query_stock_asset', 'query_stock_positions',
                                 'query_stock_orders', 'query_stock_trades']
    return row


def test_private_receipt_and_protection():
    result = receipt()
    readonly.validate(result, probe(), 101)
    assert result['protected'] == [True] and not result['covered'] and result['frozen']
    assert all(s not in json.dumps(result) for s in ('demo', SYMBOL, '999'))
    plan = dict(orders=[{}])
    shadow.protect(plan, result)
    assert plan['conflicts'] == plan['unassigned_positions'] == 1
    assert {'shadow_only', 'unassigned_symbol', 'reference_cost_exceeds_cash', 'frozen_cash'} <= set(
        plan['orders'][0]['blocked_by'])


def test_terminal_release_pinned():
    assert hashlib.sha256(Path(terminal.__file__).read_bytes()).hexdigest() == readonly.TERMINAL_SHA
    assert readonly.TERMINAL_SHA in Path(terminal.__file__).with_name('install_terminal.ps1').read_text()


@pytest.mark.parametrize('method,change', [
    ('ping', dict(allow_order_methods=True)), ('ping', dict(sim_enabled=True)), ('ping', dict(account_id='other')),
    ('query_stock_asset', dict(cash=float('nan'))), ('query_stock_asset', dict(total_asset=-1)),
    ('query_stock_positions', dict(volume=0, available=3)), ('query_stock_positions', dict(stock_code='bad')),
    ('query_stock_orders', dict(account_id='other')), ('query_stock_trades', dict(m_strAccountID='x')),
])
def test_terminal_rejects_invalid(method, change):
    fake = Fake()
    if isinstance(fake.rows[method], list):
        fake.rows[method] = [dict(dict(stock_code=SYMBOL, volume=1, available=0), **change)]
    else:
        fake.rows[method].update(change)
    with pytest.raises(ValueError):
        terminal.inspect_snapshot(fake, 'demo', {}, probe())
    assert fake.methods[-1] == method


@pytest.mark.parametrize('change', [dict(issued=69), dict(issued=106), dict(method='x'), dict(symbols=[SYMBOL]*2),
                                    dict(symbols=[]), dict(cost_cents=True), dict(cost_cents=50_000_001)])
def test_request_boundary(change):
    with pytest.raises(ValueError):
        terminal.read_request({**probe(), **change}, 100)


@pytest.mark.parametrize('change', [dict(nonce='b'*32), dict(checked=94), dict(checked=106), dict(order_permission=0),
                                    dict(protected=[]), dict(account_id='leak'), dict(orders_rows=False),
                                    dict(covered=1), dict(qmt_host='192.168.0.100'), dict(matcher=True)])
def test_receipt_boundary(change):
    with pytest.raises(ValueError):
        readonly.validate({**receipt(), **change}, probe(), 100)


def test_stale_receipt():
    with pytest.raises(ValueError):
        readonly.validate(receipt(), probe(), 146)


@pytest.fixture
def pair(monkeypatch, tmp_path):
    env = readonly.env
    states = dict(local=False, mac=True, observer='mac')
    def inspect(host):
        if states[host.name] is None:
            raise env.Offline()
        state = ('running', 'healthy') if states[host.name] else ('exited', '-')
        return {name: (name, *state) for name in env.ROLES}
    monkeypatch.setattr(env.Host, 'inspect', inspect)
    monkeypatch.setattr(env, 'observer', lambda: states['observer'])
    monkeypatch.setattr(env, 'observing', lambda row, host: row == host)
    monkeypatch.setattr(env, 'TICKET', tmp_path / 'ticket')
    return states


def test_single_owner_and_ticket(pair):
    assert readonly.active()[0] == 'mac'
    pair['local'] = True
    with pytest.raises(ValueError):
        readonly.active()
    pair['mac'] = False
    with pytest.raises(ValueError):
        readonly.active()
    pair['observer'] = 'local'
    assert readonly.active()[0] == 'local'
    pair['mac'] = None
    with pytest.raises(readonly.env.Offline):
        readonly.active()
    readonly.env.TICKET.write_text('daily')
    assert readonly.active()[0] == 'local'
    pair.update(mac=True, local=False, observer='mac')
    assert readonly.active()[0] == 'mac'


def test_handover_discards_result(pair, monkeypatch):
    sent = []
    def query(request):
        pair.update(local=True, mac=False, observer='local')
        return {**receipt(), 'nonce': request['nonce'], 'checked': int(time.time())}
    monkeypatch.setattr(readonly, 'terminal', query)
    monkeypatch.setattr(readonly, 'cache_id', lambda h: h)
    monkeypatch.setattr(readonly, 'exchange', lambda h, c, k, d: sent.append((h,k)) or d)
    with pytest.raises(ValueError, match='变化'):
        readonly.snapshot([dict(symbol=SYMBOL, allocated_cash=1000)])
    assert len(sent) == 1 and sent[0][0] == 'mac' and sent[0][1].endswith(':request')


def test_plan_and_disabled_switches(tmp_path, monkeypatch):
    day = '2026-12-30'
    picks = pd.DataFrame([dict(ts_code=SYMBOL, position=1, limit=10., date=day, budget_fraction=.2)])
    expected = [dict(symbol=SYMBOL, limit_price=10., quantity=9900)]
    row, = shadow.build_orders(picks, day, expected)
    assert row['notional'] == 99000 and row['client_id'].startswith('shadow')
    assert row['executable'] is row['dispatch'] is row['cancel'] is False
    with pytest.raises(ValueError):
        shadow.build_orders(picks, day, [])
    with pytest.raises(ValueError):
        shadow.build_orders(picks, '2026-12-31', expected)
    with pytest.raises(ValueError):
        control.validate(['husky'])
    monkeypatch.setattr(control, 'ROOT', tmp_path)
    monkeypatch.setattr(control, 'SELECTION', tmp_path / 'enabled.json')
    monkeypatch.setattr(control.os, 'umask', lambda *_: None)
    monkeypatch.setattr(shadow, 'replay', lambda *_: pytest.fail('unexpected replay'))
    monkeypatch.setattr(readonly, 'snapshot', lambda *_: pytest.fail('unexpected query'))
    monkeypatch.setattr(sys, 'argv', ['sbw-live', 'enable', '--only', 'snapshot'])
    control.main()
    monkeypatch.setattr(sys, 'argv', ['sbw-live', 'shadow','--date', day])
    with pytest.raises(ValueError, match='M1'):
        control.main()
    monkeypatch.setattr(sys, 'argv', ['sbw-live', 'off'])
    control.main()
    monkeypatch.setattr(sys, 'argv', ['sbw-live', 'snapshot'])
    with pytest.raises(ValueError, match='只读'):
        control.main()


@pytest.mark.parametrize('when', ['2026-12-30T09:25:59', '2026-12-29T10:00:00', '2026-12-31T10:00:00'])
def test_no_catchup(when):
    with pytest.raises(ValueError):
        shadow.check_day('2026-12-30', datetime.fromisoformat(when))
