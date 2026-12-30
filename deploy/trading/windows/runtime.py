"""Assemble the Windows CPython 3.12 offline wheels from this checkout's uv.lock."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import zipfile

from packaging.tags import cpython_tags, compatible_tags
from packaging.utils import parse_wheel_filename

ROOT = Path(__file__).resolve().parents[3]
REQUIRED = '''tushare pyyaml loguru backtrader empyrical-reloaded pandas-datareader pydantic duckdb
              lightgbm psutil pyarrow filelock matplotlib setuptools'''.split()


def dependencies():
    packages = tomllib.loads((ROOT / 'uv.lock').read_text())['package']
    chosen = {}
    todo = REQUIRED.copy()
    while todo:
        key = todo.pop()
        if key in chosen:
            continue
        # This locked subset has one version per name. Fail on a future platform fork.
        package, = [p for p in packages if p['name'] == key]
        chosen[key] = package
        todo.extend(d['name'] for d in package.get('dependencies', []))
    return [chosen[k] for k in sorted(chosen)]


def select(package):
    platforms = ['win_amd64']
    tags = list(cpython_tags((3, 12), abis=['cp312'], platforms=platforms))
    tags.extend(compatible_tags((3, 12), 'cp312', platforms=platforms))
    for tag in tags:
        for wheel in package.get('wheels', []):
            if tag in parse_wheel_filename(wheel['url'].split('/')[-1])[-1]:
                return wheel
    if package['name'] == 'peewee':
        return package['sdist']
    raise ValueError('no Windows wheel for ' + package['name'])


def download(folder, package):
    item = select(package)
    url = item['url']
    if not url.startswith('https://files.pythonhosted.org/packages/'):
        raise ValueError('unexpected package source')
    path = folder / url.split('/')[-1]
    subprocess.run(['curl', '-fsS', '--retry', '2', '--max-time', '120', '-o', str(path), url], check=True)
    if 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest() != item['hash']:
        raise ValueError('package checksum mismatch')
    if path.suffix != '.whl':
        subprocess.run(['uv', 'build', '--wheel', '--out-dir', str(folder), str(path)],
                       check=True, env=dict(os.environ, NO_SQLITE='1'))
        path = folder / f"peewee-{package['version']}-py3-none-any.whl"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return path, f"{package['name']}=={package['version']} --hash=sha256:{digest}"


def build(target):
    with TemporaryDirectory() as work, ThreadPoolExecutor(max_workers=5) as pool:
        wheels = list(pool.map(lambda p: download(Path(work), p), dependencies()))
        with zipfile.ZipFile(target, 'x') as archive:
            for path, _ in wheels:
                archive.write(path, path.name)
            archive.writestr('requirements.txt', ''.join(line + '\n' for _, line in wheels))
    return hashlib.sha256(target.read_bytes()).hexdigest()


if __name__ == '__main__':
    print(build(Path(sys.argv[1])))
