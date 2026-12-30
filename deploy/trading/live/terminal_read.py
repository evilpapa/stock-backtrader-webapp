"""Single fixed read-only check on the production Windows terminal, in its logged-in session."""
import json
import math
from pathlib import Path
import re
import socket
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parent
ADAPTER = Path(r'C:\bigqmt-adapter')
READS = ('query_stock_asset', 'query_stock_positions', 'query_stock_orders', 'query_stock_trades')


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def read_request(value, now):
    require(set(value) == {'nonce', 'issued', 'symbols', 'cost_cents'}, 'fields')
    require(re.fullmatch('[a-f0-9]{32}', value['nonce']) and type(value['issued']) is int
            and -5 <= now - value['issued'] <= 30, 'expired')
    symbols = value['symbols']
    require(isinstance(symbols, list) and len(set(symbols)) == len(symbols) <= 5
            and all(re.fullmatch(r'[0-9]{6}\.(SH|SZ|BJ)', s) for s in symbols), 'symbols')
    require(type(value['cost_cents']) is int and 0 <= value['cost_cents'] <= 50_000_000
            and bool(symbols) == bool(value['cost_cents']), 'cost')
    return value


def inspect_snapshot(transport, account, status, probe):
    def query(method):
        require(method in ('ping', *READS), 'method')
        status['step'] = method
        params = {'account_id': account, 'account_type': 'STOCK'}
        if method in ('query_stock_orders', 'query_stock_trades'):
            params['strategy_name'] = ''
        if method == 'query_stock_orders':
            params['cancelable_only'] = False
        request = dict(schema_version=1, request_id=uuid.uuid4().hex, account_id=account, method=method,
                       params=params, timeout_seconds=6, _received_at=time.time())
        reply = transport.send_request(request, 6)
        require(reply.get('ok') is True and not reply.get('server_error'), 'read_failed')
        require(all(reply.get(k) == request[k] for k in ('request_id', 'method', 'account_id')), 'identity')
        return reply['data']

    pong = query('ping')
    require(pong.get('pong') is True and pong.get('account_id') == account
            and pong.get('account_type') == 'STOCK', 'account')
    require(pong.get('allow_order_methods') is False and pong.get('sim_enabled') is False, 'permission')
    status.update(account_verified=True, order_permission=False, matcher=False)
    amounts = {}
    protected = set()
    for method in READS:
        data = query(method)
        if method == 'query_stock_asset':
            require(isinstance(data, dict), 'asset')
            for key in ('cash', 'frozen_cash', 'total_asset'):
                value = data.get(key)
                require(type(value) in (int, float) and math.isfinite(value) and value >= 0, 'balance')
                amounts[key] = value
            rows = [data]
        else:
            require(isinstance(data, list), 'rows')
            rows = data
        for row in rows:
            require(isinstance(row, dict) and all(row.get(k, account) == account for k in
                    ('account_id', 'accountID', 'm_strAccountID')), 'row_account')
            if method != 'query_stock_asset':
                code = row.get('stock_code', '')
                require(re.fullmatch(r'[0-9]{6}\.(SH|SZ|BJ)', code), 'stock_code')
                protected.add(code)
            if method == 'query_stock_positions':
                volume, free = row.get('volume'), row.get('available', row.get('can_use_volume'))
                require(all(type(n) in (int, float) and math.isfinite(n) and int(n) == n
                            for n in (volume, free)) and 0 <= free <= volume, 'volume')
        status[method[12:] + '_rows'] = len(rows)
    status.update(step='complete', ok=True, frozen=amounts['frozen_cash'] != 0,
                  covered=amounts['cash'] >= probe['cost_cents'] / 100,
                  protected=[s in protected for s in probe['symbols']])
    return amounts


def save(name, value):
    path = ROOT / name
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, allow_nan=False), encoding='ascii')
    tmp.replace(path)


def main():
    status = dict(ok=False, checked=int(time.time()), step='config', environment='live',
                  qmt_host='192.168.0.200', transport='shm')
    try:
        require(socket.gethostname().lower() == 'acer-pc' and status['qmt_host'] in
                socket.gethostbyname_ex(socket.gethostname())[2], 'host')
        from dotenv import dotenv_values
        env = dotenv_values(ADAPTER / '.env', interpolate=False)
        account = env.get('BIGQMT_ACCOUNT_ID', '')
        require(account and env.get('BIGQMT_ADAPTER') == 'shm' and env.get('BIGQMT_RPC_ALLOW_ORDER_METHODS') == '0', 'profile')
        binding = ROOT / 'account.local'
        if sys.argv[1:] == ['--bind']:
            with binding.open('x', encoding='ascii') as output:
                output.write(account)
            return 0
        require(not sys.argv[1:] and binding.read_text(encoding='ascii') == account, 'binding')
        path = ROOT / 'request.json'
        probe = read_request(json.loads(path.read_text(encoding='ascii')), status['checked'])
        path.unlink()
        status['nonce'] = probe['nonce']
        sys.path.insert(0, str(ADAPTER / 'src'))
        from bigqmt_signal_trader.transports.shm_transport import SharedMemoryTransport
        status['step'] = 'shm'
        transport = SharedMemoryTransport(account_id=account, namespace=env['BIGQMT_SHM_NAMESPACE'],
                        max_request_bytes=int(env['BIGQMT_SHM_MAX_REQUEST_BYTES']),
                        max_response_bytes=int(env['BIGQMT_SHM_MAX_RESPONSE_BYTES']))
        transport.probe_server(timeout_ms=200)
        totals = inspect_snapshot(transport, account, status, probe)
        save('assets.json', dict(checked=status['checked'], **totals))
    except Exception as exc:
        status.update(ok=False, error=type(exc).__name__)
    save('status.json', status)
    return 0 if status['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
