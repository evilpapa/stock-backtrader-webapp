"""Synthetic tests for shm_local (no Windows, QMT, account, or network access)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy.trading.windows import shm_local

ACCOUNT = 'synthetic-acct'
CFG = (
    'BIGQMT_ACCOUNT_ID=' + ACCOUNT + '\n'
    'BIGQMT_ADAPTER=shm\n'
    'BIGQMT_SHM_NAMESPACE=qmt_shm\n'
    'BIGQMT_SHM_MAX_REQUEST_BYTES=1048576\n'
    'BIGQMT_SHM_MAX_RESPONSE_BYTES=33554432\n'
    'BIGQMT_RPC_ALLOW_ORDER_METHODS=0\n'
    'BIGQMT_SIM_ENABLED=0\n'
    'BIGQMT_VK_PASSWORD=not-parsed\n'
)


class FakeTransport:
    data = {}
    ping = None
    send_error = None
    probe_error = None
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.requests = []
        FakeTransport.instances.append(self)

    def probe_server(self, timeout_ms=0):
        if FakeTransport.probe_error:
            raise FakeTransport.probe_error

    def send_request(self, request, timeout):
        self.requests.append((request, timeout))
        if FakeTransport.send_error:
            raise FakeTransport.send_error
        method = request['method']
        data = FakeTransport.ping if method == 'ping' else FakeTransport.data[method]
        reply = dict(request, ok=True, data=data)
        reply['server_error'] = ''
        return reply


def default_data():
    return {
        'ping': dict(pong=True, account_id=ACCOUNT, account_type='STOCK',
                     allow_order_methods=False, sim_enabled=False),
        'query_stock_asset': dict(cash=1000.0, frozen_cash=0.0, total_asset=1000.0),
        'query_stock_positions': [dict(stock_code='600000.SH', volume=100, available=50)],
        'query_stock_orders': [dict(stock_code='000001.SZ', status='56')],
        'query_stock_trades': [dict(stock_code='600000.SH')],
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.acer_adapt = self.base / 'acer_adapter'
        self.dell_adapt = self.base / 'dell_adapter'
        for p in (self.acer_adapt, self.dell_adapt):
            p.mkdir()
            (p / '.env').write_text(CFG, encoding='utf-8')
        self.old_adapter = shm_local.ADAPTER
        shm_local.ADAPTER = {'acer': self.acer_adapt, 'dell': self.dell_adapt}
        self.host = 'acer'
        self.hostname = 'acer-pc'
        self.ip = '192.168.0.200'
        self.root = self.base / 'node'
        self.userprofile = self.base / 'profile'
        self.userprofile.mkdir()
        self.live = self.userprofile / 'sbw-live' / 'account.local'
        self.live.parent.mkdir()
        self.live.write_text(ACCOUNT, encoding='ascii')
        self.env_patch = mock.patch.dict(os.environ, {'USERPROFILE': str(self.userprofile)}, clear=False)
        self.env_patch.start()
        self.sock1 = mock.patch.object(shm_local.socket, 'gethostname', side_effect=lambda: self.hostname)
        self.sock2 = mock.patch.object(shm_local.socket, 'gethostbyname_ex', side_effect=lambda name: (name, [], [self.ip]))
        self.sock1.start(); self.sock2.start()
        FakeTransport.data = default_data()
        FakeTransport.ping = FakeTransport.data['ping']
        FakeTransport.send_error = None
        FakeTransport.probe_error = None
        FakeTransport.instances = []
        self.load = mock.patch.object(shm_local, '_load_transport', return_value=FakeTransport)
        self.load.start()
        self.host = 'acer'

    def tearDown(self):
        self.load.stop(); self.sock2.stop(); self.sock1.stop(); self.env_patch.stop()
        shm_local.ADAPTER = self.old_adapter
        self.tmp.cleanup()

    def set_dell(self):
        self.host = 'dell'; self.hostname = 'dell-pc'; self.ip = '192.168.0.100'

    def bound(self):
        self.assertEqual(shm_local.bind(self.host, self.root), None)
        return self.root

    def test_bind_creates_once_and_idempotent(self):
        self.bound()
        target = self.root / 'private' / 'account.local'
        self.assertEqual(target.read_text(encoding='ascii'), ACCOUNT)
        self.bound()
        self.assertEqual(target.read_text(encoding='ascii'), ACCOUNT)

    def test_bind_existing_mismatch(self):
        self.root.joinpath('private').mkdir(parents=True)
        (self.root / 'private' / 'account.local').write_text('other', encoding='ascii')
        with self.assertRaises(ValueError):
            shm_local.bind(self.host, self.root)

    def test_bind_acer_checks_live_binding(self):
        self.live.write_text('different', encoding='ascii')
        with self.assertRaises(ValueError):
            shm_local.bind(self.host, self.root)
        self.assertFalse((self.root / 'private' / 'account.local').exists())
        self.live.unlink()
        with self.assertRaises(ValueError):
            shm_local.bind(self.host, self.root)
        self.live.write_text(ACCOUNT, encoding='ascii')
        self.assertEqual(shm_local.bind(self.host, self.root), None)

    def test_bind_dell_does_not_require_live_binding(self):
        self.set_dell()
        self.live.unlink()
        self.bound()
        self.assertTrue((self.root / 'private' / 'account.local').is_file())

    def test_bind_host_mismatch(self):
        self.hostname = 'other-pc'
        with self.assertRaises(ValueError):
            shm_local.bind(self.host, self.root)

    def test_snapshot_returns_exact_redacted_shape(self):
        self.bound()
        result = shm_local.snapshot(self.host, self.root)
        self.assertEqual(result, {
            'positions': 1, 'orders': 1, 'trades': 1, 'unknown': 0,
            'frozen': False, 'permission': False, 'matcher': False,
            'protected': ['000001.SZ', '600000.SH'],
        })
        self.assertEqual(set(result), {'positions', 'orders', 'trades', 'unknown', 'frozen',
                                       'permission', 'matcher', 'protected'})
        self.assertIs(type(result['positions']), int)
        self.assertIs(type(result['unknown']), int)
        self.assertIs(type(result['frozen']), bool)
        self.assertIs(type(result['permission']), bool)
        self.assertIs(type(result['matcher']), bool)
        self.assertTrue(all(type(s) is str for s in result['protected']))
        t = FakeTransport.instances[-1]
        self.assertEqual(t.kwargs, dict(account_id=ACCOUNT, namespace='qmt_shm',
                                        max_request_bytes=1048576, max_response_bytes=33554432))
        self.assertEqual([r[0]['method'] for r in t.requests],
                         ['ping', 'query_stock_asset', 'query_stock_positions',
                          'query_stock_orders', 'query_stock_trades'])
        self.assertTrue(all(timeout == 6 for _, timeout in t.requests))
        for req, _ in t.requests:
            self.assertEqual(req['account_id'], ACCOUNT)
            self.assertEqual(req['params']['account_type'], 'STOCK')
            self.assertEqual(req['timeout_seconds'], 6)
        orders_req = t.requests[3][0]
        self.assertEqual(orders_req['params']['strategy_name'], '')
        self.assertIs(orders_req['params']['cancelable_only'], False)
        self.assertEqual(t.requests[4][0]['params']['strategy_name'], '')
        self.assertFalse(any(key in result for key in ('account', 'account_id', 'cash', 'total_asset')))

    def test_frozen_and_unknown_statuses(self):
        self.bound()
        FakeTransport.data['query_stock_asset']['frozen_cash'] = 1.0
        FakeTransport.data['query_stock_orders'] = [
            dict(stock_code='600000.SH', status='50'),
            dict(stock_code='600001.SH', status='86'),
            dict(stock_code='600002.SH', status='255'),
            dict(stock_code='600003.SH'),
            dict(stock_code='600004.SH', status=56),
            dict(stock_code='600005.SH', status='missing-code'),
        ]
        result = shm_local.snapshot(self.host, self.root)
        self.assertTrue(result['frozen'])
        self.assertEqual(result['orders'], 6)
        self.assertEqual(result['unknown'], 4)
        self.assertEqual(result['protected'], ['600000.SH', '600001.SH', '600002.SH',
                                               '600003.SH', '600004.SH', '600005.SH'])

    def test_acer_requires_both_permissions_false(self):
        self.bound()
        FakeTransport.data['ping']['allow_order_methods'] = True
        with self.assertRaises(ValueError):
            shm_local.snapshot(self.host, self.root)
        FakeTransport.data['ping']['allow_order_methods'] = False
        FakeTransport.data['ping']['sim_enabled'] = True
        with self.assertRaises(ValueError):
            shm_local.snapshot(self.host, self.root)

    def test_dell_returns_actual_booleans(self):
        self.set_dell()
        self.bound()
        FakeTransport.data['ping']['allow_order_methods'] = True
        FakeTransport.data['ping']['sim_enabled'] = True
        result = shm_local.snapshot(self.host, self.root)
        self.assertTrue(result['permission']); self.assertTrue(result['matcher'])

    def test_acer_env_permission_fields_checked_if_present(self):
        (self.acer_adapt / '.env').write_text(CFG.replace('BIGQMT_RPC_ALLOW_ORDER_METHODS=0', 'BIGQMT_RPC_ALLOW_ORDER_METHODS=1'))
        with self.assertRaises(ValueError):
            shm_local.bind(self.host, self.root)

    def test_snapshot_requires_binding_and_profile(self):
        with self.assertRaises(ValueError):
            shm_local.snapshot(self.host, self.root)
        self.bound()
        self.set_dell()
        (self.dell_adapt / '.env').write_text(CFG.replace('BIGQMT_ADAPTER=shm', 'BIGQMT_ADAPTER=valkey'))
        with self.assertRaises(ValueError):
            shm_local.bind(self.host, self.root)

    def test_timeout_is_value_error_without_data(self):
        self.bound()
        FakeTransport.send_error = TimeoutError('secret-account-9999')
        with self.assertRaises(ValueError) as ctx:
            shm_local.snapshot(self.host, self.root)
        self.assertEqual(str(ctx.exception), 'timeout')
        self.assertNotIn('secret', str(ctx.exception))

    def test_reply_and_row_identity_validation(self):
        self.bound()
        orig = FakeTransport.send_request
        def bad_reply(self, request, timeout):
            reply = orig(self, request, timeout)
            if request['method'] == 'query_stock_asset':
                reply['request_id'] = 'wrong'
            return reply
        with mock.patch.object(FakeTransport, 'send_request', bad_reply):
            with self.assertRaises(ValueError):
                shm_local.snapshot(self.host, self.root)
        FakeTransport.data = default_data()
        FakeTransport.data['query_stock_orders'] = [dict(stock_code='000001.SZ', status='56', accountID='leak')]
        with self.assertRaises(ValueError) as ctx:
            shm_local.snapshot(self.host, self.root)
        self.assertNotIn('leak', str(ctx.exception))

    def test_invalid_values_and_rows_rejected_without_leak(self):
        self.bound()
        cases = [
            ('query_stock_asset', dict(cash=float('nan'))),
            ('query_stock_asset', dict(total_asset=-1)),
            ('query_stock_positions', dict(volume=0, available=3)),
            ('query_stock_positions', dict(stock_code='bad')),
            ('query_stock_orders', dict(stock_code='600000.XX')),
            ('query_stock_trades', dict(m_strAccountID='secret-other')),
        ]
        for method, change in cases:
            FakeTransport.data = default_data()
            if isinstance(FakeTransport.data[method], list):
                row = dict(stock_code='600000.SH', volume=1, available=0)
                row.update(change)
                FakeTransport.data[method] = [row]
            else:
                FakeTransport.data[method].update(change)
            with self.assertRaises(ValueError) as ctx:
                shm_local.snapshot(self.host, self.root)
            self.assertNotIn(ACCOUNT, str(ctx.exception))
            self.assertNotIn('scope', str(ctx.exception))

    def test_bad_ping_and_shm_failure(self):
        self.bound()
        FakeTransport.data['ping']['pong'] = False
        with self.assertRaises(ValueError):
            shm_local.snapshot(self.host, self.root)
        FakeTransport.data = default_data(); FakeTransport.ping = FakeTransport.data['ping']
        FakeTransport.probe_error = OSError('secret-path')
        with self.assertRaises(ValueError) as ctx:
            shm_local.snapshot(self.host, self.root)
        self.assertEqual(str(ctx.exception), 'shm')

    def test_host_mismatch(self):
        self.bound()
        self.ip = '192.168.9.9'
        with self.assertRaises(ValueError):
            shm_local.snapshot(self.host, self.root)


if __name__ == '__main__':
    unittest.main(verbosity=2)
