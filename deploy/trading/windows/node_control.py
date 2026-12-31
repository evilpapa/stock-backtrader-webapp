"""Linux operator CLI. Only daily inputs, redacted status and fixed local controls."""
import argparse
import base64
import json
import math
import re
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from zoneinfo import ZoneInfo

from deploy.trading.windows import node_watch, node_sync
from deploy.trading.windows.node_inputs import ALLOWED, eligible, PREVIOUS, digest
from src.atomic_file import atomic_file, exclusive_file
from src.monitor_summary import AutonomousSummary, autonomous_snapshot

HOSTS = {'acer': '192.168.0.200'}
ROOT = Path.home() / '.local/share/sbw-node'
TASK = 'SBW-Autonomous-Node'
CST = ZoneInfo('Asia/Shanghai')


def ssh(host, command, timeout=20):
    options = ['-oBatchMode=yes', '-oStrictHostKeyChecking=yes', '-oConnectTimeout=5',
               '-oHostName=' + HOSTS[host]]
    target = host + '-pc'
    if isinstance(command, Path):
        args = ['scp', '-q', *options, str(command), target + ':AppData/Local/sbw-node/' + command.name]
    else:
        args = ['ssh', '-T', *options, target, command]
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=timeout)


def action(host, cmd, strategy=None, mode=None, day=None, sha=None):
    if host not in HOSTS:
        raise ValueError('unsupported node')
    if cmd not in ('start', 'stop', 'shutdown', 'install', 'mode', 'seed', 'models', 'source', 'check-daily'):
        raise ValueError('unsupported operation')
    args = f'{cmd} --host {host}'
    if cmd == 'check-daily':
        if day not in PREVIOUS:
            raise ValueError('unsupported daily check')
        args += f' --day {day}'
    if cmd == 'source':
        if mode not in ('local', 'published'):
            raise ValueError('source')
        args += ' --source ' + mode
    if cmd in ('seed', 'models'):
        if not sha or not re.fullmatch('[0-9a-f]{64}', sha):
            raise ValueError('release digest')
        args += ' --sha256 ' + sha
    if cmd in ('mode', 'install'):
        if strategy not in ALLOWED[host]:
            raise ValueError('unsupported strategy')
        args += f' --strategy {strategy}'
        if cmd == 'mode':
            if mode not in ('observe', 'disabled', 'shadow'):
                raise ValueError('unsupported mode')
            args += ' --mode ' + mode
        else:
            if not eligible(day, strategy) or len(sha) != 64 or bytes.fromhex(sha).hex() != sha:
                raise ValueError('bad release')
            args += f' --day {day} --sha256 {sha}'
    script = """$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
$r=Join-Path $env:LOCALAPPDATA 'sbw-node'
$h=(Get-Content (Join-Path $r 'active.txt') -Raw).Trim()
if ($h -cnotmatch '^[0-9a-f]{64}$'){throw 'inactive'}
$p=Join-Path $r ('releases/'+$h+'/deploy/trading/windows/autonomous.py')
$t=Get-ScheduledTask -TaskName SBW-Autonomous-Node
"""
    if cmd == 'start':
        script += f"""if($t.Actions[0].Execute -ne (Join-Path $r 'venv\\Scripts\\pythonw.exe') -or
    $t.Actions[0].Arguments -ne ('-IB "'+$p+'" serve --host {host}')){{throw 'unexpected action'}}
if ($t.State -eq 'Ready'){{Start-ScheduledTask -TaskName {TASK}}}
"""
    else:
        if cmd == 'shutdown':
            script += "if ($t.State -ne 'Running'){exit 0}\n"
        script += f"& (Join-Path $r 'venv/Scripts/python.exe') -IB $p {args}\nexit $LASTEXITCODE"
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    timeout = {'seed': 900, 'check-daily': 240}.get(cmd, 90)
    result = ssh(host, 'powershell.exe -NoProfile -NonInteractive -EncodedCommand ' + encoded, timeout)
    if cmd == 'check-daily':
        summary = json.loads(result)
        if set(summary['days']) != {PREVIOUS[day], day} or summary['repeated_skips'] != 5:
            raise ValueError('incomplete daily check')
        for date in (PREVIOUS[day], day):
            counts = summary['days'][date]
            values = [counts[key] for key in ('daily', 'daily_basic', 'moneyflow', 'stock_st', 'index_000905.SH')]
            if not all(type(v) is int and 0 < v < 100000 for v in values):
                raise ValueError('invalid daily check')
            print(host, date, 'daily, daily_basic, moneyflow, stock_st, index', *values)


def pull(host):
    try:
        return ssh(host, r'type %LOCALAPPDATA%\sbw-node\public\status.json', 10)
    except (OSError, subprocess.SubprocessError):
        return b''


def store(root, host, raw, now):
    item = autonomous_snapshot(raw, host, now)
    dest = root / (host + '.json')
    if dest.is_file():
        previous = AutonomousSummary.model_validate_json(dest.read_bytes())
        if previous.host != host or item.issued < previous.issued or (
                item.issued == previous.issued and item != previous):
            raise ValueError('regressed status')
    with atomic_file(dest) as tmp:
        tmp.write_text(item.model_dump_json(), encoding='utf8')
    return item


def collect(hosts, root):
    failed = False
    for host in hosts:
        raw = pull(host)
        time.sleep(.7)
        stamp = datetime.now(timezone.utc)
        try:
            item = store(root, host, raw, stamp)
        except (ValueError, OSError):
            node_watch.record(root, None, stamp)
            print(host, 'offline or stale')
            failed = True
            continue
        node_watch.record(root, raw, stamp)
        print(host, item.issued.isoformat(timespec='seconds'), item.phase, 'SHM', item.account,
              'clock', item.clock_ok, 'source', item.source, 'preparation', item.preparation, 'outbox', item.outbox,
              'unknown', item.unknown, 'review', item.review, 'dispatch', item.dispatch,
              *(f'{w.strategy}/{w.mode}/{w.stage}/{w.plans}' for w in item.workers))
    return failed


def read_package(name):
    if not re.fullmatch(r'(?:manifest|event-[0-9]{8}|daily-[0-9]{4}-[0-9]{2}-[0-9]{2})\.json', name):
        raise ValueError('unexpected outbox member')
    return ssh('acer', r'type %LOCALAPPDATA%\sbw-node\public\outbox' + '\\' + name, 12)


def auction_report(root, smoke=False, *, retries=3, retry_delay=0.5):
    """Import a fixed summary only. A diagnostic can never certify the producer."""
    name = 'auction-smoke.json' if smoke else 'auction-20261231.json'
    keys = ('clock_ok clock_samples jumps attempts errors started updated subscribed_at first last '
            'longest_silence packets raw_events accepted_rows samples busy ring_errors max_unread unread '
            'overwritten skipped generation_changes sequence_gaps faults subscribed released ring_observed '
            'restarted full_window start_generation end_generation start_cursor end_cursor end_write session '
            'stored_rows symbols market_times universe seen_universe required on_time_54 on_time_57 '
            'both_on_time both_final sh_sz_universe sh_sz_both_on_time sh_sz_both_final bj_universe '
            'bj_both_final carry_both_final changed_54 changed_57 changed_57_plus1s changed_57_plus2s '
            'late_rows late_rows_plus2s coverage_ok p50_ms p95_ms p99_ms sh_p95_ms sz_p95_ms bj_p50_ms '
            'future_rows max_poll_ms clients_before clients_during clients_after m1_required m1_at57 m1_at58 m1_at59')
    non_negative_ints = (
        'clock_samples', 'start_generation', 'end_generation', 'start_cursor', 'end_cursor', 'end_write',
        'session', 'seen_universe', 'sh_sz_universe', 'sh_sz_both_on_time', 'sh_sz_both_final',
        'bj_universe', 'bj_both_final', 'carry_both_final', 'changed_57_plus1s', 'changed_57_plus2s',
        'late_rows_plus2s', 'm1_required', 'm1_at57', 'm1_at58', 'm1_at59',
    )
    attempts = max(1, int(retries))
    clean = None
    for attempt in range(attempts):
        try:
            raw = ssh('acer', r'type %LOCALAPPDATA%\sbw-node\public' + '\\' + name, 12)
            if len(raw) > 8192:
                raise ValueError('oversize')
            data = json.loads(raw)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            if attempt + 1 < attempts:
                time.sleep(retry_delay)
                continue
            print('acer auction summary unavailable or invalid')
            return True
        except ValueError:
            print('acer auction summary unavailable or invalid')
            return True
        try:
            if (not isinstance(data, dict) or data.get('host') != 'acer' or data.get('day') != '2026-12-31'
                    or data.get('smoke') is not smoke or data.get('verified') is not False
                    or data.get('dispatch') is not False or data.get('producer_counters_available') is not False
                    or data.get('phase') not in ('waiting', 'listening', 'retrying', 'stopped', 'failed', 'finished')):
                raise ValueError('identity')
            # The remote file is untrusted. Copy only these scalar counters and flags.
            parsed = {k: data[k] for k in keys.split() if k in data}
            if any(v is not None and (type(v) not in (int, float, bool) or not math.isfinite(v))
                   for v in parsed.values()):
                raise ValueError('metrics')
            if not all(type(parsed[k]) is int and parsed[k] >= 0 for k in ('packets', 'accepted_rows', 'errors')):
                raise ValueError('missing counters')
            for k in non_negative_ints:
                if k in parsed and parsed[k] is not None and (type(parsed[k]) is not int or parsed[k] < 0):
                    raise ValueError('metrics')
            parsed.update(host='acer', day='2026-12-31', smoke=smoke, phase=data['phase'], verified=False,
                          producer_counters_available=False, dispatch=False)
            if parsed['phase'] == 'finished' and not smoke:
                if not all(type(parsed[k]) is int and parsed[k] >= 0 for k in
                           ('both_on_time', 'both_final', 'required', 'stored_rows', 'changed_54', 'changed_57')):
                    raise ValueError('missing coverage')
        except (ValueError, TypeError, KeyError, OverflowError):
            print('acer auction summary unavailable or invalid')
            return True
        clean = parsed
        if clean['phase'] in ('waiting', 'listening', 'retrying') and attempt + 1 < attempts:
            time.sleep(retry_delay)
            continue
        break
    print(json.dumps(clean, sort_keys=True, allow_nan=False))
    if clean['phase'] != 'finished':
        return True
    with atomic_file(root / name) as staged:
        staged.write_text(json.dumps(clean, sort_keys=True, indent=2) + '\n', encoding='utf8')
    return not (clean.get('released') is True and (smoke or clean['accepted_rows'] > 0))


@contextmanager
def heartbeat_lock(root):
    # The observer and the history timer can fire together. Serialize the *read*
    # as well as the write so the older SSH response never replaces a newer one.
    with ExitStack() as stack:
        until = time.monotonic() + 12
        while True:
            try:
                stack.enter_context(exclusive_file(root / 'status.lock'))
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise
                time.sleep(.1)
        yield


def sync(root):
    # A historical response can never refresh a heartbeat or clear a current alert.
    with exclusive_file(root / 'sync.lock'):
        with heartbeat_lock(root):
            raw = pull('acer')
            time.sleep(.7)
            try:
                item = store(root, 'acer', raw, datetime.now(timezone.utc))
                online = item.outbox and item.phase != 'shutdown'
            except (ValueError, OSError):
                online = False
        progress = node_sync.pull(root, read_package if online else lambda _: None)
        print('acer', progress['status'], 'events', progress['last_seq'], 'pending',
              progress['backlog'], 'latest', progress['latest_day'])
        return progress['status'] != 'ok'


def release(kind, archive, sha):
    if not re.fullmatch('[a-f0-9]{64}', sha) or digest(archive) != sha:
        raise ValueError('package digest')
    with TemporaryDirectory(dir=ROOT) as work:
        from shutil import copyfile
        path = Path(work) / (sha + '.zip')
        copyfile(archive, path)
        ssh('acer', path, 600)
        action('acer', kind, sha=sha)
    print('acer', kind, 'installed', sha)


def publish(hosts, strategies, root):
    if hosts != ['acer'] or list(strategies) != ['M1']:
        raise ValueError('unsupported publication')
    stamp = datetime.now(CST)
    day = stamp.date().isoformat()
    if day not in PREVIOUS and min(PREVIOUS) <= day <= max(PREVIOUS):
        print(day, 'closed')
        return False
    if day not in PREVIOUS or not '08:30' <= stamp.strftime('%H:%M') < '09:16':
        raise ValueError('outside publication window')
    from deploy.trading.windows.build_inputs import build_inputs
    failed = False
    with TemporaryDirectory(dir=root) as folder:
        for strategy in strategies:
            if not eligible(day, strategy):
                print(day, strategy, 'closed')
                continue
            try:
                path = Path(folder) / (strategy + '.zip')
                sha = build_inputs(strategy, day, path)
                path = path.rename(path.with_name(sha + '.zip'))
            except Exception as exc:
                print(day, strategy, 'input rejected', type(exc).__name__)
                failed = True
                continue
            for host in hosts:
                if strategy not in ALLOWED[host]:
                    continue
                try:
                    ssh(host, path, 90)
                    action(host, 'install', strategy, day=day, sha=sha)
                    print(day, host, strategy, 'verified', sha)
                except (ValueError, OSError, subprocess.SubprocessError):
                    print(day, host, strategy, 'not published')
                    failed = True
    return failed


def build_archive(kind, day, dest, calendar=None, empty_st=(), *, refresh_last=False):
    """Build a low-frequency data release without connecting to the node."""
    if not dest.is_absolute() or dest.suffix != '.zip' or dest.exists():
        raise ValueError('expected a new absolute zip path')
    if kind == 'build-models':
        if not eligible(day, 'M1') or calendar or empty_st or refresh_last:
            raise ValueError('invalid model release')
        from deploy.trading.windows.annual_models import export_models
        return export_models(day, dest)
    if kind != 'build-seed' or not calendar or not calendar.is_absolute():
        raise ValueError('supply an absolute calendar path')
    from deploy.trading.windows.seed_rolling import export_seed
    from src.utils import attack_husky_live as live
    sessions = json.loads(calendar.read_bytes())
    if not isinstance(sessions, list) or day not in sessions:
        raise ValueError('invalid calendar')
    if refresh_last:
        from deploy.trading.windows import daily_source
        from src.datahub.config import resolve_tushare_token
        stamp = datetime.now(CST)
        if day > stamp.date().isoformat() or (day == stamp.date().isoformat() and stamp.hour < 17):
            raise ValueError('final session not yet closed')
        with closing(daily_source.client(resolve_tushare_token(dotenv_path=Path('.env')))) as client:
            return export_seed(live.DEFAULT_RAW_DATA_DIR, live.DEFAULT_CACHE_DIR, sessions, day, dest,
                               confirmed_empty_st_days=empty_st, refresh_client=client)
    return export_seed(live.DEFAULT_RAW_DATA_DIR, live.DEFAULT_CACHE_DIR, sessions, day, dest,
                       confirmed_empty_st_days=empty_st)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('source', 'sync', 'seed', 'models', 'status', 'publish',
                                              'start', 'stop', 'shutdown', 'mode', 'build-models', 'build-seed',
                                              'check-daily', 'auction'))
    parser.add_argument('host', nargs='?', choices=tuple(HOSTS))
    parser.add_argument('--strategy', choices=ALLOWED['acer'])
    parser.add_argument('--mode', choices=('disabled', 'observe', 'shadow'))
    parser.add_argument('--source', choices=('published', 'local'))
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--sha256')
    parser.add_argument('--day')
    parser.add_argument('--smoke', action='store_true', help='read the auction connectivity test only')
    parser.add_argument('--calendar', type=Path)
    parser.add_argument('--empty-st', action='append', default=[])
    parser.add_argument('--refresh-last', action='store_true',
                        help='use authorized daily API and recorded auction CSV for final seed session only')
    args = parser.parse_args()
    if args.smoke and args.command != 'auction':
        parser.error('--smoke is only valid for auction')
    if args.refresh_last and args.command != 'build-seed':
        parser.error('--refresh-last is only valid for build-seed')
    if args.command in ('build-models', 'build-seed'):
        if args.host or not args.day or not args.archive:
            parser.error('build locally with --day and --archive, without a host')
        print(build_archive(args.command, args.day, args.archive, args.calendar, args.empty_st,
                            refresh_last=args.refresh_last))
        return False
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    hosts = [args.host] if args.host else list(HOSTS)
    if args.strategy and not any(args.strategy in ALLOWED[h] for h in hosts):
        parser.error('unsupported strategy for host')
    if args.command == 'sync':
        return sync(ROOT)
    if args.command == 'auction':
        return auction_report(ROOT, args.smoke)
    if args.command in ('seed', 'models'):
        if not (args.host and args.archive and args.sha256):
            parser.error('specify host, --archive and --sha256')
        with exclusive_file(ROOT / 'publish.lock'):
            release(args.command, args.archive, args.sha256)
        return False
    if args.command == 'status':
        with heartbeat_lock(ROOT):
            return collect(hosts, ROOT)
    if args.command == 'publish':
        # Avoid rebuilding an unused SSH package after a validated source cutover.
        raw = pull('acer')
        time.sleep(.7)
        try:
            if autonomous_snapshot(raw, 'acer', datetime.now(timezone.utc)).source == 'local':
                print('acer daily publication disabled')
                return False
        except ValueError:
            print('acer offline or stale')
            return True
        with exclusive_file(ROOT / 'publish.lock'):
            return publish(hosts, [args.strategy] if args.strategy else ALLOWED['acer'], ROOT)
    if not args.host:
        parser.error('explicit host required')
    if args.command == 'mode' and not (args.strategy and args.mode):
        parser.error('specify strategy and mode')
    action(args.host, args.command, args.strategy, args.source if args.command == 'source' else args.mode,
           day=args.day)
    print(args.host, args.command, 'verified' if args.command == 'check-daily' else 'request accepted')
    return False


if __name__ == '__main__':
    raise SystemExit(int(main()))
