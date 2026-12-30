"""Acer-only daily data source. Never consume broker settings or use a fallback."""
from __future__ import annotations

from contextlib import closing
import ctypes
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory


def _user_protect(data: bytes, *, decrypt: bool) -> bytes:
    """Use Windows DPAPI with CurrentUser scope and no UI or machine fallback."""
    class Blob(ctypes.Structure):
        _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    result = Blob()
    library = ctypes.WinDLL('crypt32', use_last_error=True)
    transform = library.CryptUnprotectData if decrypt else library.CryptProtectData
    if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError('Windows user data protection unavailable')
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(result.data, 0, result.size)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def configured(root: Path) -> bool:
    return (root / 'private/datahub.dpapi').is_file()


def client(token: str):
    from src.datahub.providers.tushare import DailyHttpsClient, TushareProvider
    from src.datahub.router import DataRouter
    from src.datahub.service import MarketDataService
    from src.utils.datahub_client import DataHubClient

    provider = TushareProvider(pro_client=DailyHttpsClient(token))
    service = MarketDataService(DataRouter({'tushare': provider}))
    return DataHubClient(service=service, data_source='tushare')


def open_daily(root: Path):
    path = root / 'private/datahub.dpapi'
    if path.is_symlink() or path.stat().st_size > 8192:
        raise ValueError('invalid configuration')
    return client(_user_protect(path.read_bytes(), decrypt=True).decode('ascii'))


def verify(root: Path, day: str, *, source) -> dict:
    """Rebuild two sessions with the actual incremental path in a disposable cache."""
    import pandas as pd
    from deploy.trading.windows import rolling, node_inputs

    previous = node_inputs.PREVIOUS[day]
    rows = {}
    with TemporaryDirectory(dir=root, prefix='.daily-check-') as tmp:
        scratch = Path(tmp)
        for session in (previous, day):
            result = rolling.update_daily(scratch, session, client=source, min_symbols=3000)
            rows[session] = {}
            for kind in rolling.DAILY_KINDS:
                if result['updated'][kind] != [session]:
                    raise ValueError('unexpected increment')
                actual, _ = rolling._read_verified_partition(scratch, kind, session)
                expected, _ = rolling._read_verified_partition(root, kind, session)
                pd.testing.assert_frame_equal(actual, expected, check_dtype=False, atol=1e-10, rtol=1e-10)
                rows[session][kind] = len(actual)
        repeat = rolling.update_daily(scratch, day, client=source, min_symbols=3000)
        if repeat['skipped_partitions'] != len(rolling.DAILY_KINDS) or any(repeat['updated'].values()):
            raise ValueError('unexpected rewrite')
    return {'days': rows, 'repeated_skips': repeat['skipped_partitions']}


def check(root: Path, day: str, *, provision: bool = False) -> dict:
    """Publish protected credentials only after an authenticated, matching readback."""
    if not provision:
        with closing(open_daily(root)) as source:
            return verify(root, day, source=source)
    import getpass
    import sys

    path = root / 'private/datahub.dpapi'
    if path.exists() or path.is_symlink() or path.parent.is_symlink() or path.parent.is_junction():
        raise ValueError('refuse to replace existing source')
    token = getpass.getpass('Tushare token ') if sys.stdin.isatty() else sys.stdin.buffer.read(512).decode('ascii').strip()
    if not 1 <= len(token) < 512:
        raise ValueError('invalid input')
    protected = _user_protect(token.encode('ascii'), decrypt=False)
    with closing(client(_user_protect(protected, decrypt=True).decode('ascii'))) as source:
        result = verify(root, day, source=source)
    # A temporary directory on Windows can give the file a logon-specific ACL.
    # Stage in private itself so the limited interactive user inherits access.
    with NamedTemporaryFile(dir=path.parent, prefix='.daily-', delete_on_close=False) as tmp:
        tmp.write(protected)
        tmp.close()
        os.link(tmp.name, path)  # first writer wins, including concurrent provisioning
    return result
