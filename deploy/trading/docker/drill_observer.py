"""Synthetic drill only. One small status packet per mutually authenticated connection."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import ssl
import time

HOSTS = {'mac': '192.168.2.200', 'local': '192.168.2.100'}
HANDOVER_LIMIT = 90
DELL = '192.168.0.100'
PORT = 19443
MAX_AGE = 30
ROOT = Path(__file__).resolve().parent


def channel(folder, server, host='mac'):
    local, peer = (host, 'dell') if server else ('dell', host)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    cert = folder / (peer + '.crt')
    ctx.load_verify_locations(str(cert))
    ctx.load_cert_chain(str(folder / (local + '.crt')), str(folder / (local + '.key')))
    return ctx, ssl.PEM_cert_to_DER_cert(cert.read_text('ascii'))


def status(root):
    # Never relay orders, balances, account identifiers, exception text or arbitrary strings.
    packet = {'source': 'sbw-drill-v1', 'time': int(time.time())}
    try:
        s = json.loads((root.parent / 'public/sim.json').read_bytes())
        if (s['environment'], s['account_alias']) != ('sim', 'paper-main'):
            raise ValueError
        ts = datetime.fromisoformat(s['collected_at'])
        if not ts.tzinfo:
            raise ValueError
        packet['executor'] = int(ts.timestamp())
        packet['safe'] = (s['mode'] == 'emergency_stop' and s['authorization_window'] == 'missing'
                          and s['unknown'] == s['unresolved'] == 0 and len(s['instances']) == 2
                          and all(i['mode'] == 'emergency_stop' and i['pending'] == 0 for i in s['instances']))
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        packet['executor'] = 0
        packet['safe'] = False
    try:
        s = json.loads((root / 'state/heartbeat.json').read_bytes())
        if s['source'] != 'paper-daily-v1':
            raise ValueError
        packet['daily'] = int(s['time'])
        packet['ok'] = s['state'] in ('waiting', 'running', 'complete')
        packet['completed'] = int(s['completed'])
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        packet.update(daily=0, ok=False, completed=0)
    return packet


def serve(host):
    ctx, trusted = channel(ROOT / 'tls', True, host)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOSTS[host], PORT))
        listener.listen(4)
        while True:
            conn, addr = listener.accept()
            with conn:
                if addr[0] != DELL:
                    continue
                conn.settimeout(4)
                try:
                    with ctx.wrap_socket(conn, server_side=True) as tls:
                        if tls.getpeercert(binary_form=True) == trusted:
                            tls.sendall(json.dumps(status(ROOT)).encode() + b'\n')
                except OSError:
                    continue


def fetch(ctx, trusted, host='mac'):
    # Both publishers accept only the observer's LAN address, even with a VPN route.
    with socket.create_connection((HOSTS[host], PORT), timeout=4, source_address=(DELL, 0)) as sock:
        with ctx.wrap_socket(sock, server_hostname='sbw-' + host) as tls:
            if tls.getpeercert(binary_form=True) != trusted:
                raise ValueError
            with tls.makefile('rb') as stream:
                line = stream.readline(1025)
            if len(line) > 1024 or not line.endswith(b'\n'):
                raise ValueError
            return json.loads(line)


def validate(row, previous, now):
    if (not isinstance(row, dict) or row.get('source') != 'sbw-drill-v1'
            or set(row) != {'source','time','executor','daily','completed','safe','ok'}
            or any(type(row[k]) is not int or row[k] < 0 for k in ('time','executor','daily','completed'))
            or any(type(row[k]) is not bool for k in ('safe','ok'))
            or abs(row['time'] - now) > 5 or row['time'] < previous.get('time', 0)):
        raise ValueError
    return row


def evaluate(row, active, now):
    if not row or not -5 <= now - row['time'] <= MAX_AGE:
        return active | {'link_stale'}
    result = set()
    for key, flag, problem in [('daily', 'ok', 'schedule_failed'), ('executor', 'safe', 'ledger_unsafe')]:
        if not -5 <= now - row[key] <= MAX_AGE:
            result.add(key + '_stale')
            if problem in active:
                result.add(problem)
        elif not row[flag]:
            result.add(problem)
    return result


def observe(root, old, packet, now, host='mac', pending=None):
    switched = host != old.get('host', 'mac')
    if switched:
        old = {'active': old.get('active', [])}
    last = old.get('last', {})
    try:
        last = validate(packet, last, now)
        connected = True
    except ValueError:
        connected = False
    active = set(old.get('active', []))
    # Old payloads cannot show a new service failure or prove recovery during a link outage.
    if connected:
        new = evaluate(last, active, now)
        if last['completed'] != old.get('last', {}).get('completed'):
            progress = root / 'progress.jsonl'
            if progress.exists() and progress.stat().st_size > 1048576:
                progress.replace(root / 'progress.previous')
            with progress.open('a', encoding='ascii') as f:
                print(json.dumps(dict(at=now, host=host, completed=last['completed'], ok=last['ok'])), file=f)
    elif not last or not -5 <= now - last['time'] <= MAX_AGE:
        new = active | {'link_stale'}
    else:
        new = active
    if pending:
        # Defer only new stale-heartbeat alarms during bounded, planned transfers.
        stale = {'daily_stale', 'executor_stale', 'link_stale'}
        new = (new - stale) | (active & stale)
    if switched:
        with (root / 'handover.jsonl').open('a', encoding='ascii') as f:
            print(json.dumps(dict(at=now, host=host, connected=connected, active=sorted(new))), file=f)
    events = sorted(new - active), sorted(active - new)
    path = root / 'alerts.jsonl'
    for action, codes in zip(('alert', 'recovery'), events):
        for code in codes:
            if path.exists() and path.stat().st_size > 1048576:
                path.replace(root / 'alerts.previous')
            with path.open('a', encoding='utf-8') as f:
                print(json.dumps(dict(at=now, host=host, action=action, code=code, source='sbw-drill-v1')), file=f)
                f.flush()
                os.fsync(f.fileno())
    state = dict(host=host, pending=pending, checked=now, connected=connected, last=last, active=sorted(new))
    tmp = root / 'observer.tmp'
    tmp.write_text(json.dumps(state), encoding='ascii')
    tmp.replace(root / 'observer.json')
    return state


def poll(host):
    try:
        return validate(fetch(*channel(ROOT, False, host), host), {}, int(time.time()))
    except (OSError, ValueError):
        return None


def select_host(root, old, target, packet, now, read=poll):
    host = target['host']
    current = old.get('host', 'mac')
    issued = target['issued']
    if current != host and 0 <= now - issued < HANDOVER_LIMIT:
        if not packet or min(packet['daily'], packet['executor']) < issued:
            return observe(root, old, read(current), now, current, pending=host)
    return observe(root, old, packet, now, host)


def follow(host):
    packet = poll(host)
    now = int(time.time())
    state = json.loads((ROOT / 'observer.json').read_bytes())
    if not (packet and packet['safe'] and -5 <= now - packet['executor'] <= MAX_AGE
            and 0 <= now - state['checked'] <= 15):
        raise SystemExit('publisher or observer unavailable')
    tmp = ROOT / 'target.tmp'
    tmp.write_text(json.dumps(dict(host=host, issued=now)), encoding='ascii')
    tmp.replace(ROOT / 'target.json')
    print(json.dumps(dict(host=host, issued=now)))


def watch():
    path = ROOT / 'observer.json'
    state = json.loads(path.read_bytes()) if path.exists() else {}
    config = ROOT / 'target.json'
    while True:
        target = json.loads(config.read_bytes()) if config.exists() else dict(host=state.get('host', 'mac'), issued=0)
        packet = poll(target['host'])
        state = select_host(ROOT, state, target, packet, int(time.time()))
        time.sleep(5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('role', choices=('serve', 'watch', 'probe', 'follow', 'report'))
    parser.add_argument('host', choices=HOSTS, nargs='?', default='mac')
    args = parser.parse_args()
    if args.role == 'serve':
        serve(args.host)
    elif args.role == 'watch':
        watch()
    elif args.role == 'follow':
        follow(args.host)
    elif args.role == 'report':
        print((ROOT / 'observer.json').read_text('ascii'))
    else:
        row = poll(args.host)
        if not row:
            raise SystemExit('publisher unavailable')
        print(json.dumps(row))
