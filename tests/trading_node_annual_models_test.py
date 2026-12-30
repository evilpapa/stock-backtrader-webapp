"""Synthetic offline tests for annual_models (no real data/accounts/network)."""
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from deploy.trading.windows import annual_models as am
from deploy.trading.windows import build_inputs, node_inputs

KEYS = tuple(node_inputs.BASE)
MODEL_BYTES = {key: f'synthetic-model-{key}'.encode() for key in KEYS}


def model_files(tmp_path):
    folder = tmp_path / 'source_models'
    folder.mkdir(exist_ok=True)
    paths = {}
    for key in KEYS:
        path = folder / f'{key}.bin'
        path.write_bytes(MODEL_BYTES[key])
        paths[key] = path
    return paths


def make_export(tmp_path, monkeypatch, day='2027-01-04', name='bundle.zip'):
    paths = model_files(tmp_path)
    calls = []
    def resolver(trade_date, *, state_dir, cache_dir):
        calls.append((trade_date, state_dir, cache_dir))
        return dict(paths)
    monkeypatch.setattr(build_inputs, '_resolve_m1_models', resolver)
    out = tmp_path / name
    digest = am.export_models(day, out, state_dir=tmp_path / 'state', cache_dir=tmp_path / 'cache')
    return out, digest, calls


def manifest_of(archive):
    with zipfile.ZipFile(archive) as z:
        return json.loads(z.read('manifest.json').decode())


def build_zip(path, manifest, files):
    manifest_bytes = am._canonical(manifest)
    with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('manifest.json', manifest_bytes)
        for name, data in sorted(files.items()):
            z.writestr(name, data)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rezip_from(tmp_path, source, name, mutate_manifest=None, mutate_files=None):
    with zipfile.ZipFile(source) as z:
        manifest = json.loads(z.read('manifest.json').decode())
        files = {n: z.read(n) for n in z.namelist() if n != 'manifest.json'}
    if mutate_manifest:
        mutate_manifest(manifest)
    if mutate_files:
        mutate_files(files)
    out = tmp_path / name
    digest = build_zip(out, manifest, files)
    return out, digest


def test_export_2027_and_2026_manifest_and_hashes(tmp_path, monkeypatch):
    out, digest, calls = make_export(tmp_path, monkeypatch, '2027-01-04')
    assert len(digest) == 64 and digest == am._sha_file(out)
    assert calls == [('2027-01-04', tmp_path / 'state', tmp_path / 'cache')]
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
        assert names == {'manifest.json'} | {f'model_{k}.txt' for k in KEYS}
        manifest = json.loads(z.read('manifest.json').decode())
        assert manifest['schema'] == 1 and manifest['strategy'] == 'M1'
        assert manifest['year'] == 2027 and manifest['preview'] is False
        assert (manifest['first'], manifest['last'], manifest['through']) == (
            '2027-01-04', '2027-12-31', '2026-12-31')
        assert set(manifest['models']) == set(KEYS) and set(manifest['files']) == {
            f'model_{k}.txt' for k in KEYS}
        for k in KEYS:
            data = z.read(f'model_{k}.txt')
            assert data == MODEL_BYTES[k]
            assert manifest['models'][k] == hashlib.sha256(data).hexdigest()
            assert manifest['files'][f'model_{k}.txt'] == manifest['models'][k]
        assert str(tmp_path) not in z.read('manifest.json').decode()

    out26, digest26, calls26 = make_export(tmp_path, monkeypatch, '2026-12-30', 'bundle26.zip')
    manifest26 = manifest_of(out26)
    assert manifest26['year'] == 2026 and manifest26['preview'] is False
    assert manifest26['through'] == '2025-12-31'
    assert manifest26['first'] == '2026-12-28' and manifest26['last'] == '2026-12-31'
    assert digest26 == am._sha_file(out26)


def test_export_rejects_existing_bad_day_and_resolver_error(tmp_path, monkeypatch):
    paths = model_files(tmp_path)
    monkeypatch.setattr(build_inputs, '_resolve_m1_models', lambda *a, **k: dict(paths))
    out = tmp_path / 'exists.zip'; out.write_bytes(b'x')
    with pytest.raises(FileExistsError):
        am.export_models('2027-01-04', out, state_dir=tmp_path, cache_dir=tmp_path)
    with pytest.raises(ValueError):
        am.export_models('2027/01/04', tmp_path / 'bad.zip', state_dir=tmp_path, cache_dir=tmp_path)
    def reject(*a, **k):
        raise ValueError('preview')
    monkeypatch.setattr(build_inputs, '_resolve_m1_models', reject)
    target = tmp_path / 'nope.zip'
    with pytest.raises(ValueError, match='preview'):
        am.export_models('2027-01-04', target, state_dir=tmp_path, cache_dir=tmp_path)
    assert not target.exists()


def test_receive_verified_and_idempotent(tmp_path, monkeypatch):
    out, digest, _ = make_export(tmp_path, monkeypatch, '2027-01-04')
    root = tmp_path / 'root'
    info = am.receive(root, out, digest)
    assert info['year'] == 2027 and info['through'] == '2026-12-31'
    target = root / 'models' / '2027'
    assert Path(info['path']) == target
    assert sorted(p.name for p in target.iterdir()) == sorted(
        ['manifest.json'] + [f'model_{k}.txt' for k in KEYS])
    directory, cutoff = am.verified(root, '2027-01-04')
    assert directory == target and cutoff == '2026-12-31'
    assert am.verified(root, '2027-12-30') == (target, '2026-12-31')
    assert am.receive(root, out, digest) == info

    # Bad digest / bad source never touches existing target
    with pytest.raises(ValueError):
        am.receive(root, out, '0' * 64)
    with pytest.raises(ValueError):
        am.receive(root, out, digest.upper())
    with pytest.raises(ValueError):
        am.receive(root, tmp_path / 'missing.zip', digest)


def test_receive_rejects_conflict_without_overwrite(tmp_path, monkeypatch):
    out, digest, _ = make_export(tmp_path, monkeypatch, '2027-01-04')
    root = tmp_path / 'root'
    am.receive(root, out, digest)
    original = (root / 'models/2027/model_volume.txt').read_bytes()

    # Build conflicting zip with fixed manifest after files changed
    with zipfile.ZipFile(out) as z:
        base_manifest = json.loads(z.read('manifest.json').decode())
    changed_files = {f'model_{k}.txt': MODEL_BYTES[k] for k in KEYS}
    changed_files['model_volume.txt'] = b'changed-model'
    changed_manifest = json.loads(json.dumps(base_manifest))
    changed_manifest['models']['volume'] = hashlib.sha256(b'changed-model').hexdigest()
    changed_manifest['files']['model_volume.txt'] = changed_manifest['models']['volume']
    conflict = tmp_path / 'conflict.zip'
    cdigest = build_zip(conflict, changed_manifest, changed_files)
    with pytest.raises((am.ModelConflict, ValueError, FileExistsError)):
        am.receive(root, conflict, cdigest)
    assert (root / 'models/2027/model_volume.txt').read_bytes() == original
    assert am.verified(root, '2027-01-04')[1] == '2026-12-31'


def test_receive_rejects_preview_dates_hashes_and_archive_shape(tmp_path, monkeypatch):
    out, digest, _ = make_export(tmp_path, monkeypatch, '2027-01-04')
    root = tmp_path / 'root'
    # preview true
    bad, bd = rezip_from(tmp_path, out, 'preview.zip', mutate_manifest=lambda m: m.update(preview=True))
    with pytest.raises(ValueError):
        am.receive(root, bad, bd)
    # wrong year
    bad, bd = rezip_from(tmp_path, out, 'year.zip', mutate_manifest=lambda m: m.update(year=2026))
    with pytest.raises(ValueError):
        am.receive(root, bad, bd)
    # non-session available date
    bad, bd = rezip_from(tmp_path, out, 'date.zip', mutate_manifest=lambda m: m.update(first='2027-01-01'))
    with pytest.raises(ValueError):
        am.receive(root, bad, bd)
    # cutoff not before first
    bad, bd = rezip_from(tmp_path, out, 'cutoff.zip', mutate_manifest=lambda m: m.update(through='2027-01-04'))
    with pytest.raises(ValueError):
        am.receive(root, bad, bd)
    # reversed window
    bad, bd = rezip_from(tmp_path, out, 'window.zip', mutate_manifest=lambda m: m.update(first='2027-12-31', last='2027-01-04'))
    with pytest.raises(ValueError):
        am.receive(root, bad, bd)
    # model hash mismatch
    def corrupt(files):
        files['model_drift.txt'] = b'corrupt'
    bad, bd = rezip_from(tmp_path, out, 'hash.zip', mutate_files=corrupt)
    with pytest.raises(ValueError):
        am.receive(root, bad, bd)
    # extra file
    bad, bd = rezip_from(tmp_path, out, 'extra.zip', mutate_files=lambda f: f.update({'extra.txt': b'x'}))
    with pytest.raises(ValueError):
        am.receive(root, bad, bd)
    # missing file
    bad, bd = rezip_from(tmp_path, out, 'missing.zip', mutate_files=lambda f: f.pop('model_volume.txt'))
    with pytest.raises(ValueError):
        am.receive(root, bad, bd)
    assert not (root / 'models' / '2027').exists()
    # directory tampering after a good receive -> verified rejects
    good_root = tmp_path / 'good'
    am.receive(good_root, out, digest)
    (good_root / 'models/2027/model_volume.txt').write_bytes(b'changed')
    with pytest.raises(ValueError):
        am.verified(good_root, '2027-01-04')
    (good_root / 'models/2027/model_volume.txt').write_bytes(MODEL_BYTES['volume'])
    (good_root / 'models/2027/extra.txt').write_text('x')
    with pytest.raises(ValueError):
        am.verified(good_root, '2027-01-04')


def test_verified_date_boundaries_and_2026(tmp_path, monkeypatch):
    out, digest, _ = make_export(tmp_path, monkeypatch, '2027-01-04')
    root = tmp_path / 'root'
    am.receive(root, out, digest)
    for bad_day in ('2027-01-03', '2027-12-31', '2026-12-30', '2027-01-04T00:00:00', 'bad'):
        with pytest.raises((ValueError, FileNotFoundError)):
            am.verified(root, bad_day)
    out26, digest26, _ = make_export(tmp_path, monkeypatch, '2026-12-30', 'bundle26.zip')
    am.receive(root, out26, digest26)
    assert am.verified(root, '2026-12-28') == (root / 'models/2026', '2025-12-31')
    assert am.verified(root, '2026-12-30') == (root / 'models/2026', '2025-12-31')
    with pytest.raises(ValueError):
        am.verified(root, '2026-12-31')
    # preview manifest in directory is rejected by verified
    manifest_path = root / 'models/2027/manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['preview'] = True
    manifest_path.write_text(am._canonical(manifest).decode())
    with pytest.raises(ValueError, match='preview'):
        am.verified(root, '2027-01-04')


def test_manifest_supports_models_only_mapping(tmp_path, monkeypatch):
    out, digest, _ = make_export(tmp_path, monkeypatch, '2027-01-04')
    manifest = manifest_of(out)
    manifest.pop('files')
    with zipfile.ZipFile(out) as z:
        files = {n: z.read(n) for n in z.namelist() if n != 'manifest.json'}
    alt = tmp_path / 'models_only.zip'
    ad = build_zip(alt, manifest, files)
    root = tmp_path / 'root'
    info = am.receive(root, alt, ad)
    assert info['year'] == 2027
    assert am.verified(root, '2027-01-04')[1] == '2026-12-31'
