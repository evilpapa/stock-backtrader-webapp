"""Low-frequency M1 annual model bundle export (Linux) and Acer verification (stdlib).

Interface:
  export_models(day, output, *, state_dir=None, cache_dir=None) -> str
      Build a flat zip with 17 model_KEY.txt files + manifest.json using
      deploy.trading.windows.build_inputs._resolve_m1_models (2026 existing
      verification, 2027 approved non-preview rollover). Returns zip SHA-256.
  receive(root, source, digest) -> dict
      Verify source zip SHA-256 == digest, reject preview/bad dates/hashes/
      archive extras/path tricks, extract atomically to root/models/<year>/
      (17 model_KEY.txt + manifest.json). Existing conflicting bundle is never
      overwritten (ModelConflict is both ValueError and FileExistsError).
  verified(root, day) -> tuple[Path, str]
      Return (root/models/<year>, training_cutoff YYYY-MM-DD) after rechecking
      non-preview manifest, year, available session window [first, last),
      cutoff < first, exact files and sha256 sums.

Manifest schema:
  {"schema":1,"strategy":"M1","version":..., "year":YYYY,"preview":false,
   "first":"YYYY-MM-DD","last":"YYYY-MM-DD","through":"YYYY-MM-DD",
   "models":{key:sha256,...17},"files":{"model_KEY.txt":sha256,...17}}
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
import re
import shutil
import tempfile
import uuid
import zipfile

from deploy.trading.windows import node_inputs

SCHEMA = 1
STRATEGY = 'M1'
MANIFEST = 'manifest.json'
MAX_ARCHIVE_BYTES = 512 << 20
MAX_MANIFEST_BYTES = 128 << 10
MAX_MODEL_BYTES = 128 << 20
_DAY = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z')
_SHA = re.compile(r'^[0-9a-f]{64}\Z')
_FILE = re.compile(r'^model_([a-z][a-z0-9_]*)\.txt\Z')


class ModelConflict(ValueError, FileExistsError):
    """Same year already published with different content."""


def _fail(reason):
    raise ValueError(reason)


def _base_keys():
    base = tuple(node_inputs.BASE)
    if len(base) != 17 or len(set(base)) != 17:
        _fail('models')
    return base


def _sessions():
    sessions = tuple(node_inputs.SESSIONS)
    if not sessions:
        _fail('date')
    return set(sessions)


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                      allow_nan=False).encode('ascii')


def _iso_date(value: str, reason: str = 'date') -> str:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        _fail(reason)
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        _fail(reason)


def _validate_manifest(manifest, *, expected_year=None, day=None):
    if not isinstance(manifest, dict):
        _fail('manifest')
    if manifest.get('preview') is not False:
        _fail('preview')
    if manifest.get('schema') != SCHEMA:
        _fail('manifest')
    if manifest.get('strategy') != STRATEGY:
        _fail('strategy')
    year = manifest.get('year')
    if type(year) is not int or year not in (2026, 2027):
        _fail('year')
    if expected_year is not None and year != expected_year:
        _fail('year')
    first = _iso_date(manifest.get('first'))
    last = _iso_date(manifest.get('last'))
    through = _iso_date(manifest.get('through'), 'cutoff')
    if first[:4] != str(year) or last[:4] != str(year):
        _fail('year')
    if not first < last:
        _fail('date')
    if not through < first:
        _fail('cutoff')
    sessions = _sessions()
    if first not in sessions or last not in sessions:
        _fail('date')
    active = sorted(d for d in sessions if d.startswith(str(year) + '-'))
    if first != active[0] or last != active[-1] or through != f'{year - 1}-12-31':
        _fail('cutoff')
    if day is not None:
        day_iso = _iso_date(day)
        if day_iso not in sessions or not (first <= day_iso < last):
            _fail('date')
    keys = _base_keys()
    expected_keys = set(keys)
    expected_files = {f'model_{key}.txt' for key in keys}
    has_hash_map = False
    if 'files' in manifest:
        files = manifest.get('files')
        if not isinstance(files, dict) or set(files) != expected_files or any(
                not isinstance(v, str) or not _SHA.fullmatch(v) for v in files.values()):
            _fail('manifest')
        has_hash_map = True
    if 'models' in manifest:
        models = manifest.get('models')
        if not isinstance(models, dict) or set(models) != expected_keys or any(
                not isinstance(v, str) or not _SHA.fullmatch(v) for v in models.values()):
            _fail('manifest')
        if 'files' in manifest and any(
                manifest['files'][f'model_{key}.txt'] != models[key] for key in keys):
            _fail('manifest')
        has_hash_map = True
    if not has_hash_map:
        _fail('manifest')
    version = manifest.get('version')
    if version is not None and (not isinstance(version, str) or not 0 < len(version) <= 128):
        _fail('manifest')
    return {
        'year': year, 'first': first, 'last': last, 'through': through,
        'version': version, 'raw': manifest,
    }


def _manifest_hashes(manifest, keys):
    models = manifest.get('models')
    files = manifest.get('files')
    out = {}
    for key in keys:
        value = None
        if isinstance(models, dict):
            value = models[key]
        if isinstance(files, dict):
            other = files[f'model_{key}.txt']
            if value is not None and other != value:
                _fail('manifest')
            value = other
        if not isinstance(value, str) or not _SHA.fullmatch(value):
            _fail('manifest')
        out[key] = value
    return out


def _check_zip_names(archive, keys):
    expected = {MANIFEST} | {f'model_{key}.txt' for key in keys}
    infos = archive.infolist()
    names = [info.filename for info in infos]
    if len(names) != len(set(names)) or set(names) != expected:
        _fail('archive')
    if sum(info.file_size for info in infos) > MAX_ARCHIVE_BYTES:
        _fail('archive')
    for info in infos:
        name = info.filename
        if info.is_dir() or '/' in name or '\\' in name or name in ('.', '..') or Path(name).name != name:
            _fail('archive')
        if info.flag_bits & 0x1:
            _fail('archive')
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            _fail('archive')


def _read_zip(archive, name, limit):
    info = archive.getinfo(name)
    if info.file_size < 0 or info.file_size > limit:
        _fail('archive')
    data = archive.read(name)
    if len(data) != info.file_size or len(data) > limit:
        _fail('archive')
    return data


def export_models(day: str, output: Path, *, state_dir=None, cache_dir=None) -> str:
    """Build the verified M1 annual model zip; return its SHA-256 hex digest."""
    day_iso = _iso_date(day, 'date')
    output = Path(output)
    if output.exists():
        raise FileExistsError('output exists')
    # Lazy Linux-only dependencies (pandas/build_inputs/rollover/live).
    try:
        from deploy.trading.windows import build_inputs
    except Exception:
        _fail('config')
    live = build_inputs.live
    state_path = Path(state_dir) if state_dir is not None else Path(live.PAPER_STATE_DIR)
    cache_path = Path(cache_dir) if cache_dir is not None else Path(live.DEFAULT_CACHE_DIR)
    try:
        resolved = build_inputs._resolve_m1_models(
            day_iso, state_dir=state_path, cache_dir=cache_path)
    except Exception:
        raise
    keys = _base_keys()
    if not isinstance(resolved, dict) or set(resolved) != set(keys):
        _fail('models')
    year = int(day_iso[:4])
    if year == int(live.DEFAULT_MODEL_YEAR):
        through = f'{year - 1}-12-31'
        sessions = [d for d in node_inputs.SESSIONS if d.startswith(f'{year}-')]
        if sessions:
            first, last = min(sessions), max(sessions)
        else:
            first = f'{year}-01-01'
            last = str(live.DEFAULT_MAX_BUY_DATE)
    elif year == int(build_inputs.rollover.YEAR):
        through = _iso_date(build_inputs.rollover.LAST_LABEL, 'cutoff')
        first = _iso_date(build_inputs.rollover.FIRST_SESSION, 'date')
        last = _iso_date(build_inputs.rollover.LAST_SESSION, 'date')
    else:
        _fail('year')
    files = {}
    models = {}
    for key in keys:
        path = Path(resolved[key])
        if path.is_symlink() or not path.is_file():
            _fail('models')
        size = path.stat().st_size
        if size <= 0 or size > MAX_MODEL_BYTES:
            _fail('models')
        data = path.read_bytes()
        filename = f'model_{key}.txt'
        files[filename] = data
        models[key] = _sha_bytes(data)
    manifest = {
        'schema': SCHEMA,
        'strategy': STRATEGY,
        'version': getattr(build_inputs.paper_book, 'VERSION', 'milestone-1'),
        'year': year,
        'preview': False,
        'first': first,
        'last': last,
        'through': through,
        'models': models,
        'files': {f'model_{k}.txt': models[k] for k in keys},
    }
    _validate_manifest(manifest, expected_year=year)
    manifest_bytes = _canonical(manifest)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.' + output.name + '.', dir=str(output.parent))
    os.close(fd)
    temp = Path(temp_name)
    try:
        with zipfile.ZipFile(temp, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            def add(name, data):
                info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                archive.writestr(info, data)
            add(MANIFEST, manifest_bytes)
            for name in sorted(files):
                add(name, files[name])
        os.replace(temp, output)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise
    return _sha_file(output)


def _verify_directory(directory: Path, *, expected_year=None, day=None):
    if directory.is_symlink() or not directory.is_dir():
        raise FileNotFoundError('models')
    manifest_path = directory / MANIFEST
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise FileNotFoundError('models')
    size = manifest_path.stat().st_size
    if size <= 0 or size > MAX_MANIFEST_BYTES:
        _fail('manifest')
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except Exception:
        _fail('manifest')
    meta = _validate_manifest(manifest, expected_year=expected_year, day=day)
    keys = _base_keys()
    hashes = _manifest_hashes(manifest, keys)
    expected = {MANIFEST} | {f'model_{key}.txt' for key in keys}
    entries = list(directory.iterdir())
    if {p.name for p in entries} != expected:
        _fail('archive')
    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            _fail('archive')
        if entry.name == MANIFEST:
            continue
        if entry.stat().st_size <= 0 or entry.stat().st_size > MAX_MODEL_BYTES:
            _fail('archive')
        match = _FILE.fullmatch(entry.name)
        if not match or match.group(1) not in hashes:
            _fail('archive')
        if _sha_file(entry) != hashes[match.group(1)]:
            _fail('hash')
    return meta, hashes


def receive(root: Path, source: Path, digest: str) -> dict:
    """Validate and atomically install an annual model zip into root/models/<year>/."""
    if not isinstance(digest, str) or not _SHA.fullmatch(digest):
        _fail('digest')
    source = Path(source)
    if source.is_symlink() or not source.is_file():
        _fail('source')
    try:
        if source.stat().st_size > MAX_ARCHIVE_BYTES or _sha_file(source) != digest:
            _fail('digest')
    except ValueError:
        raise
    except OSError:
        _fail('source')
    keys = _base_keys()
    try:
        with zipfile.ZipFile(source) as archive:
            _check_zip_names(archive, keys)
            manifest_bytes = _read_zip(archive, MANIFEST, MAX_MANIFEST_BYTES)
            try:
                manifest = json.loads(manifest_bytes.decode('utf-8'))
            except Exception:
                _fail('manifest')
            meta = _validate_manifest(manifest)
            year = meta['year']
            hashes = _manifest_hashes(manifest, keys)
            model_bytes = {}
            for key in keys:
                name = f'model_{key}.txt'
                data = _read_zip(archive, name, MAX_MODEL_BYTES)
                if not data or _sha_bytes(data) != hashes[key]:
                    _fail('hash')
                model_bytes[name] = data
    except ValueError:
        raise
    except (zipfile.BadZipFile, OSError):
        _fail('archive')
    root = Path(root)
    models_dir = root / 'models'
    target = models_dir / str(year)
    info = {
        'schema': SCHEMA, 'strategy': STRATEGY, 'version': meta['version'],
        'year': year, 'directory': str(target), 'path': str(target),
        'cutoff': meta['through'], 'through': meta['through'],
        'first': meta['first'], 'last': meta['last'], 'sha256': digest,
        'models': len(keys), 'files': len(keys),
    }
    if target.exists() or target.is_symlink():
        try:
            existing_meta, existing_hashes = _verify_directory(target, expected_year=year)
        except Exception:
            raise ModelConflict('conflict') from None
        existing_manifest = existing_meta['raw']
        if _canonical(existing_manifest) != _canonical(manifest) or existing_hashes != hashes:
            raise ModelConflict('conflict')
        return info
    models_dir.mkdir(parents=True, exist_ok=True)
    stage = models_dir / ('.models-' + uuid.uuid4().hex)
    stage.mkdir()
    try:
        (stage / MANIFEST).write_bytes(manifest_bytes)
        for name, data in model_bytes.items():
            (stage / name).write_bytes(data)
        _verify_directory(stage, expected_year=year)
        try:
            stage.rename(target)
        except FileExistsError:
            raise ModelConflict('conflict') from None
        except OSError:
            if target.exists() or target.is_symlink():
                raise ModelConflict('conflict') from None
            raise
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
    return info


def verified(root: Path, day: str) -> tuple[Path, str]:
    """Return (model directory, training cutoff YYYY-MM-DD) for an available day."""
    day_iso = _iso_date(day, 'date')
    year = int(day_iso[:4])
    target = Path(root) / 'models' / str(year)
    meta, _ = _verify_directory(target, expected_year=year, day=day_iso)
    return target, meta['through']
