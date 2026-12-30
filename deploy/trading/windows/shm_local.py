"""Local same-session SHM binding and read-only snapshot for Windows nodes.

This module uses only the Python standard library.  The deployed adapter's native
SharedMemoryTransport is imported from the local adapter checkout (Dell
D:/bigqmt-adapter, Acer C:/bigqmt-adapter); no global package, other QMT install,
Valkey or .env credential is used.

Public API:
    bind(host, root)      one-time local account binding at root/private/account.local
    snapshot(host, root)  fixed read-only ping + asset/positions/orders/trades check

All failures raise ValueError with a fixed, non-sensitive reason code only.
"""
from __future__ import annotations

import math
import os
import re
import socket
import sys
import time
import uuid
from pathlib import Path

HOSTS = {
    'acer': {'name': 'acer-pc', 'ip': '192.168.0.200'},
    'dell': {'name': 'dell-pc', 'ip': '192.168.0.100'},
}
ADAPTER = {
    'acer': Path('C:/bigqmt-adapter'),
    'dell': Path('D:/bigqmt-adapter'),
}
READS = ('query_stock_asset', 'query_stock_positions', 'query_stock_orders', 'query_stock_trades')
NEEDED_ENV = (
    'BIGQMT_ACCOUNT_ID',
    'BIGQMT_ADAPTER',
    'BIGQMT_SHM_NAMESPACE',
    'BIGQMT_SHM_MAX_REQUEST_BYTES',
    'BIGQMT_SHM_MAX_RESPONSE_BYTES',
    'BIGQMT_RPC_ALLOW_ORDER_METHODS',
    'BIGQMT_SIM_ENABLED',
)
_TIMEOUT = 6
_MAX_ACCOUNT = 128
_CODE = re.compile(r'[0-9]{6}\.(SH|SZ|BJ)\Z')
_ACCOUNT = re.compile(r'[\x21-\x7e]{1,%d}\Z' % _MAX_ACCOUNT)
_KNOWN_STATUS = frozenset(('48', '49', '50', '51', '52', '53', '54', '55', '56', '57'))
_SAFE = frozenset((
    'host', 'config', 'account', 'binding', 'shm', 'profile', 'timeout',
    'reply', 'permission', 'rows', 'values', 'snapshot', 'bind', 'method',
))


def _fail(reason: str):
    raise ValueError(reason)


def _guard(fallback, function):
    try:
        return function()
    except ValueError as exc:
        reason = exc.args[0] if exc.args and isinstance(exc.args[0], str) else None
        if reason in _SAFE:
            raise
        raise ValueError(fallback) from None
    except Exception:
        raise ValueError(fallback) from None


def _host(host: str) -> str:
    if not isinstance(host, str):
        _fail('host')
    key = host.strip().lower()
    if key in ('acer', 'acer-pc'):
        return 'acer'
    if key in ('dell', 'dell-pc'):
        return 'dell'
    _fail('host')


def _require_host(host: str) -> str:
    key = _host(host)
    try:
        name = socket.gethostname()
        if not isinstance(name, str) or name.lower() != HOSTS[key]['name']:
            _fail('host')
        addrs = socket.gethostbyname_ex(name)[2]
        if HOSTS[key]['ip'] not in addrs:
            _fail('host')
    except ValueError:
        raise
    except Exception:
        _fail('host')
    return key


def _read_env(adapter: Path) -> dict:
    """Read only the needed .env fields; ignore all other entries."""
    path = Path(adapter) / '.env'
    try:
        text = path.read_text(encoding='utf-8-sig')
    except Exception:
        _fail('config')
    env = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[7:].lstrip()
        if '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        if key not in NEEDED_ENV:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        env[key] = value
    return env


def _account(env: dict) -> str:
    account = env.get('BIGQMT_ACCOUNT_ID', '')
    if not account or not _ACCOUNT.fullmatch(account):
        _fail('account')
    return account


def _profile(key: str, env: dict) -> str:
    if env.get('BIGQMT_ADAPTER') != 'shm':
        _fail('profile')
    if key == 'acer':
        for field in ('BIGQMT_RPC_ALLOW_ORDER_METHODS', 'BIGQMT_SIM_ENABLED'):
            if field in env and env[field] != '0':
                _fail('permission')
    return _account(env)


def _read_binding(path: Path, account: str=None) -> str:
    try:
        if not path.is_file():
            _fail('binding')
        value = path.read_text(encoding='ascii')
    except ValueError:
        raise
    except Exception:
        _fail('binding')
    if account is not None and value != account:
        _fail('binding')
    if not _ACCOUNT.fullmatch(value):
        _fail('binding')
    return value


def _verify_live_binding(account: str):
    profile = os.environ.get('USERPROFILE')
    if not profile:
        _fail('binding')
    path = Path(profile) / 'sbw-live' / 'account.local'
    _read_binding(path, account)


def _adapter(key: str) -> Path:
    try:
        return Path(ADAPTER[key])
    except Exception:
        _fail('config')


def _load_transport(adapter: Path):
    src = Path(adapter) / 'src'
    transport_file = src / 'bigqmt_signal_trader' / 'transports' / 'shm_transport.py'
    if not transport_file.is_file():
        _fail('shm')
    try:
        if str(src) not in sys.path:
            sys.path.insert(0, str(src))
        from bigqmt_signal_trader.transports.shm_transport import SharedMemoryTransport
    except Exception:
        _fail('shm')
    if not callable(SharedMemoryTransport):
        _fail('shm')
    return SharedMemoryTransport


def _call(transport, account: str, method: str, params: dict=None, timeout: float=None):
    """Send one fixed-envelope RPC and validate timeout/reply identity/status."""
    if method not in ('ping', *READS, 'subscribe_whole_quote', 'quote_keepalive',
                      'unsubscribe_whole_quote', 'get_full_tick', 'quote_subscription_status'):
        _fail('method')
    if timeout is None:
        timeout = _TIMEOUT
    request = dict(
        schema_version=1,
        request_id=uuid.uuid4().hex,
        account_id=account,
        method=method,
        params=dict(params or {}),
        timeout_seconds=timeout,
        _received_at=time.time(),
    )
    try:
        reply = transport.send_request(request, timeout)
    except Exception as exc:
        name = type(exc).__name__.lower()
        if 'timeout' in name:
            _fail('timeout')
        _fail('shm')
    if not isinstance(reply, dict):
        _fail('reply')
    if reply.get('ok') is not True or reply.get('server_error'):
        _fail('reply')
    for key in ('request_id', 'method', 'account_id'):
        if reply.get(key) != request[key]:
            _fail('reply')
    if 'data' not in reply:
        _fail('reply')
    return reply['data']


def _query(transport, account: str, method: str):
    if method not in ('ping', *READS):
        _fail('method')
    params = {'account_id': account, 'account_type': 'STOCK'}
    if method in ('query_stock_orders', 'query_stock_trades'):
        params['strategy_name'] = ''
    if method == 'query_stock_orders':
        params['cancelable_only'] = False
    return _call(transport, account, method, params)


def _check_row(account: str, row, require_code: bool = True) -> str:
    if not isinstance(row, dict):
        _fail('rows')
    for key in ('account_id', 'accountID', 'm_strAccountID'):
        if key in row and row.get(key) != account:
            _fail('rows')
    code = ''
    if require_code:
        code = row.get('stock_code')
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            _fail('rows')
    return code


def _status_unknown(row: dict) -> bool:
    raw = row.get('status', row.get('order_status', row.get('m_nOrderStatus')))
    if raw is None or isinstance(raw, bool):
        return True
    if isinstance(raw, (int, float)):
        if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
            return True
        text = str(int(raw))
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return True
        if text.endswith('.0') and text[:-2].isdigit():
            text = text[:-2]
    else:
        return True
    return text not in _KNOWN_STATUS


def _compose(host: str, root):
    """Validate host/profile/binding and build a local SHM transport client.

    Returns (host_key, account, transport). No RPC is sent here.
    """
    key = _require_host(host)
    env = _read_env(_adapter(key))
    account = _profile(key, env)
    if key == 'acer':
        _verify_live_binding(account)
    root_path = Path(root)
    _read_binding(root_path / 'private' / 'account.local', account)
    namespace = env.get('BIGQMT_SHM_NAMESPACE', '')
    if not namespace or len(namespace) > 128:
        _fail('config')
    try:
        max_request = int(env['BIGQMT_SHM_MAX_REQUEST_BYTES'])
        max_response = int(env['BIGQMT_SHM_MAX_RESPONSE_BYTES'])
    except Exception:
        _fail('config')
    if max_request <= 0 or max_response <= 0:
        _fail('config')
    cls = _load_transport(_adapter(key))
    try:
        transport = cls(account_id=account, namespace=namespace,
                        max_request_bytes=max_request, max_response_bytes=max_response)
    except Exception:
        _fail('shm')
    return key, account, transport


def _snapshot(host: str, root) -> dict:
    key, account, transport = _compose(host, root)
    probe = getattr(transport, 'probe_server', None)
    if probe is not None:
        try:
            probe(timeout_ms=200)
        except Exception:
            _fail('shm')
    pong = _query(transport, account, 'ping')
    if not isinstance(pong, dict) or pong.get('pong') is not True:
        _fail('reply')
    if pong.get('account_id') != account or pong.get('account_type') != 'STOCK':
        _fail('account')
    allow_order = pong.get('allow_order_methods')
    sim_enabled = pong.get('sim_enabled')
    if type(allow_order) is not bool or type(sim_enabled) is not bool:
        _fail('permission')
    if key == 'acer' and (allow_order is not False or sim_enabled is not False):
        _fail('permission')
    permission = allow_order
    matcher = sim_enabled

    asset = _query(transport, account, 'query_stock_asset')
    if not isinstance(asset, dict):
        _fail('values')
    _check_row(account, asset, require_code=False)
    amounts = {}
    for field in ('cash', 'frozen_cash', 'total_asset'):
        value = asset.get(field)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            _fail('values')
        amounts[field] = value
    frozen = amounts['frozen_cash'] != 0

    positions_rows = _query(transport, account, 'query_stock_positions')
    if not isinstance(positions_rows, list):
        _fail('rows')
    protected = set()
    for row in positions_rows:
        code = _check_row(account, row)
        protected.add(code)
        volume = row.get('volume')
        available = row.get('available', row.get('can_use_volume'))
        if not all(type(n) in (int, float) and math.isfinite(n) and int(n) == n
                   for n in (volume, available)) or not 0 <= available <= volume:
            _fail('values')

    orders_rows = _query(transport, account, 'query_stock_orders')
    if not isinstance(orders_rows, list):
        _fail('rows')
    unknown = 0
    for row in orders_rows:
        code = _check_row(account, row)
        protected.add(code)
        if _status_unknown(row):
            unknown += 1

    trades_rows = _query(transport, account, 'query_stock_trades')
    if not isinstance(trades_rows, list):
        _fail('rows')
    for row in trades_rows:
        code = _check_row(account, row)
        protected.add(code)

    return {
        'positions': len(positions_rows),
        'orders': len(orders_rows),
        'trades': len(trades_rows),
        'unknown': unknown,
        'frozen': bool(frozen),
        'permission': bool(permission),
        'matcher': bool(matcher),
        'protected': sorted(protected),
    }


def bind(host: str, root) -> None:
    """Create root/private/account.local once, or verify an existing one matches."""
    def work():
        key = _require_host(host)
        env = _read_env(_adapter(key))
        account = _profile(key, env)
        if key == 'acer':
            _verify_live_binding(account)
        private = Path(root) / 'private'
        try:
            private.mkdir(parents=True, exist_ok=True)
        except Exception:
            _fail('binding')
        target = private / 'account.local'
        if target.exists() or target.is_symlink():
            _read_binding(target, account)
            return None
        try:
            with target.open('x', encoding='ascii') as handle:
                handle.write(account)
            return None
        except FileExistsError:
            _read_binding(target, account)
            return None
        except Exception:
            _fail('binding')
    return _guard('bind', work)


def snapshot(host: str, root) -> dict:
    """Return the fixed redacted local-account snapshot or raise ValueError."""
    return _guard('snapshot', lambda: _snapshot(host, root))
