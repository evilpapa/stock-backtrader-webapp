"""Validate data-only daily releases and pin their exact input and program digests."""
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import uuid
import zipfile

from src.atomic_file import exclusive_file

SESSIONS = json.loads(Path(__file__).with_name('sessions.json').read_text('ascii'))
PREVIOUS = dict(zip(SESSIONS[1:], SESSIONS))
ALLOWED = {'acer': ('M1',)}
SYMBOL = re.compile(r'[0-9]{6}\.(?:SH|SZ|BJ)')
BASE = ('volume drift liquidity day night downside payoff loss jump80 deep_ret deep_ret_abs '
        'deep_sweet_ret deep_jump2 deep_jump3 deep_drift deep_q80 sell10').split()
EXTRA = 'expected jump risk median_jump upper_jump prob_jump after_jump delta value'.split()


def eligible(day, strategy):
    return day in PREVIOUS and (strategy == 'SmallCap' or
                               (day not in ('2026-12-31', '2027-12-31') and (strategy == 'M1' or day < '2027-01-01')))


def files(strategy):
    if strategy == 'SmallCap':
        return {'targets.json'}
    names = {'premarket.parquet'} | {f'model_{key}.txt' for key in BASE}
    if strategy == 'M2':
        names.update(f'model_{key}.txt' for key in EXTRA)
        names.update(('touch.parquet', 'index.parquet', 'past.parquet', 'universe.json'))
    return names


def targets(folder):
    weights = json.loads((folder / 'targets.json').read_bytes())
    if (not isinstance(weights, dict) or len(weights) > 500 or
            any(not SYMBOL.fullmatch(k) or type(v) not in (float, int) or not 0 < v <= 1
                for k, v in weights.items()) or math.fsum(weights.values()) > 1.0000001):
        raise ValueError('invalid targets')
    return weights


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def source(root):
    try:
        value = json.loads((root / 'state/input-source.json').read_bytes())
    except FileNotFoundError:
        return 'published'
    if value not in ('published', 'local'):
        raise ValueError('input source')
    return value


def verify(folder, day, strategy, release):
    marker = json.loads((folder / 'receipt.json').read_bytes())
    manifest = json.loads((folder / 'manifest.json').read_bytes())
    if (marker.get('source', 'published') != source(folder.parents[2])
            or marker['release'] != release or marker['manifest'] != digest(folder / 'manifest.json')
            or manifest != dict(schema=1, strategy=strategy, trade_date=day,
                                signal_date=PREVIOUS[day], files=manifest['files'])
            or set(manifest['files']) != files(strategy)):
        raise ValueError('invalid input manifest')
    for name, expected in manifest['files'].items():
        path = folder / name
        if path.is_symlink() or not path.stat().st_size or digest(path) != expected:
            raise ValueError('input changed')
    if strategy == 'SmallCap':
        targets(folder)
    return marker['digest']


def install(root, host, release, day, strategy, sha, *, origin="published"):
    if origin != source(root):
        raise ValueError("inactive input source")
    if (strategy not in ALLOWED.get(host, ()) or not eligible(day, strategy)
            or not re.fullmatch('[0-9a-f]{64}', sha)):
        raise ValueError('unapproved input')
    src = root / (sha + '.zip')
    parent = root / 'inputs' / day
    target = parent / strategy
    parent.mkdir(exist_ok=True, parents=True)
    with exclusive_file(parent / 'publish.lock'):
        if target.exists():
            if verify(target, day, strategy, release) != sha:
                raise ValueError('different input already published')
            return
        if src.stat().st_size > 256 << 20 or digest(src) != sha:
            raise ValueError('input digest')
        stage = parent / ('.' + uuid.uuid4().hex)
        stage.mkdir()
        try:
            with zipfile.ZipFile(src) as archive:
                names = archive.namelist()
                if (set(names) != files(strategy) | {'manifest.json'} or len(names) != len(set(names))
                        or sum(i.file_size for i in archive.infolist()) > 768 << 20):
                    raise ValueError('invalid input archive')
                for name in names:
                    (stage / name).write_bytes(archive.read(name))
            (stage / 'receipt.json').write_text(json.dumps(dict(
                digest=sha, source=origin, release=release, manifest=digest(stage / 'manifest.json'))), 'ascii')
            verify(stage, day, strategy, release)
            stage.rename(target)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
