"""Acer rolling M1 inputs. Heavy work is isolated from the account manager."""
from contextlib import closing
import hashlib
import json
import multiprocessing
from pathlib import Path
import time
import uuid
import zipfile

from deploy.trading.windows import annual_models, daily_source, node_inputs as inputs
from deploy.trading.windows.node_session import now
from src.atomic_file import atomic_file, exclusive_file


def window(stamp):
    day, clock = stamp.date().isoformat(), stamp.strftime('%H:%M')
    if day not in inputs.PREVIOUS:
        return None
    if '08:30' <= clock < '09:12':
        return day, '08:30' if clock < '09:08' else '09:08'
    if '17:30' <= clock < '21:00':
        tomorrow = next((d for d, prev in inputs.PREVIOUS.items() if prev == day), None)
        if tomorrow:
            return tomorrow, '17:30' if clock < '19:30' else '19:30'
    return None


def report(root, day, phase, **fields):
    with atomic_file(root / 'state/preparation.json') as path:
        path.write_text(json.dumps(dict(day=day, phase=phase, **fields)), 'ascii')
    return phase


def update(root, signal):
    from deploy.trading.windows import rolling
    with closing(daily_source.open_daily(root)) as client:
        rolling.update_daily(root, signal, client=client, min_symbols=3000)


def compare(folder, day, release, candidates, models):
    import pandas as pd
    inputs.verify(folder, day, 'M1', release)
    for key in inputs.BASE:
        name = f'model_{key}.txt'
        if inputs.digest(models / name) != inputs.digest(folder / name):
            return False
    reference = pd.read_parquet(folder / 'premarket.parquet')
    try:
        pd.testing.assert_frame_equal(candidates.reset_index(drop=True), reference.reset_index(drop=True),
                                      check_dtype=False, check_like=False, atol=1e-10, rtol=1e-10)
    except AssertionError:
        return False
    return True


def local_input(root, release, day, candidates, models):
    # Use the exact same verifier and one-shot receipt as an SSH publication.
    path = root / ('.input-' + uuid.uuid4().hex)
    try:
        with zipfile.ZipFile(path, 'x') as bundle:
            files = {}
            for name in sorted(inputs.files('M1')):
                data = (candidates.to_parquet(index=False) if name == 'premarket.parquet'
                        else (models / name).read_bytes())
                files[name] = hashlib.sha256(data).hexdigest()
                bundle.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
            manifest = dict(schema=1, strategy='M1', trade_date=day, signal_date=inputs.PREVIOUS[day], files=files)
            bundle.writestr(zipfile.ZipInfo('manifest.json'), json.dumps(manifest))
        sha = inputs.digest(path)
        path = path.rename(root / (sha + '.zip'))
        stamp = now()
        if stamp.date().isoformat() != day or not '08:30' <= stamp.strftime('%H:%M') < '09:16':
            raise ValueError('late')
        inputs.install(root, 'acer', release, day, 'M1', sha, origin='local')
    finally:
        path.unlink(missing_ok=True)


def prepare(root: Path, release: str, day: str, morning: bool):
    from deploy.trading.windows import rolling
    signal = inputs.PREVIOUS[day]
    fields = {}
    if not (root / 'rolling').is_dir():
        return report(root, day, 'seed')
    if daily_source.configured(root):
        try:
            update(root, signal)
        except Exception:
            return report(root, day, 'daily')
    if not all(rolling._partition_is_valid(root, k, signal) for k in rolling.DAILY_KINDS):
        return report(root, day, 'daily' if daily_source.configured(root) else 'source')
    fields['data_day'] = signal
    if not rolling._partition_is_valid(root, rolling.AUCTION_KIND, signal):
        return report(root, day, 'auction', **fields)
    if not inputs.eligible(day, 'M1'):
        return report(root, day, 'closed', **fields)
    try:
        models, through = annual_models.verified(root, day)
        if through > signal:
            raise ValueError('future model')
    except (ValueError, OSError):
        return report(root, day, 'model', **fields)
    candidates = rolling.prepare(root, day)
    fields['candidates'] = len(candidates)
    folder = root / 'inputs' / day / 'M1'
    if inputs.source(root) == 'published':
        if not folder.is_dir():
            return report(root, day, 'candidate', **fields)
        matched = compare(folder, day, release, candidates, models)
        marker = root / 'state/matched.json'
        if matched:
            with atomic_file(marker) as path:
                path.write_text(json.dumps(dict(day=day, release=release)), 'ascii')
        else:
            marker.unlink(missing_ok=True)
        return report(root, day, 'matched' if matched else 'mismatch', **fields)
    if morning:
        local_input(root, release, day, candidates, models)
    return report(root, day, 'ready' if morning else 'candidate', **fields)


def _job(root, release, day, morning):
    try:
        with exclusive_file(root / 'state/maintenance.lock'):
            prepare(root, release, day, morning)
    except Exception:
        report(root, day, 'error')


class Scheduler:
    def __init__(self, root, release):
        self.root, self.release = root, release
        self.last = self.child = None

    def close(self):
        if self.child:
            if self.child.is_alive():
                self.child.terminate()
            self.child.join(5)
            self.child.close()
            self.child = None

    def tick(self, stamp, enabled):
        slot = window(stamp)
        if self.child:
            if not self.child.is_alive():
                if self.child.exitcode:
                    report(self.root, self.last[0], 'error')
                self.close()
            elif not enabled or time.monotonic() - self.started > 240 or (
                    self.last[1] < '12:00' and stamp.strftime('%H:%M') >= '09:15'):
                self.close()
                report(self.root, self.last[0], 'error')
        if not enabled or not slot or self.last == slot or self.child:
            return
        self.last = slot
        if not (self.root / 'rolling').is_dir():
            report(self.root, slot[0], 'seed')
            return
        report(self.root, slot[0], 'running')
        self.started = time.monotonic()
        child = multiprocessing.get_context('spawn').Process(target=_job,
            args=(self.root, self.release, slot[0], slot[1] < '12:00'), daemon=True)
        child.start()
        self.child = child
