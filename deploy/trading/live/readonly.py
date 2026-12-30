"""Single-use read receipts. No generic QMT RPC or default adapter connection."""
import base64
import json
from pathlib import Path
import shlex
import subprocess
import time
import uuid

from deploy.trading.docker import sbw_env as env
from .terminal_read import read_request, require

NAME = 'sbw-live-valkey'
TERMINAL_SHA = '6039c70ecedb9d0aac2dbbfb946de07d3901949c04caad8fc3ae597b0eb6fc1b'
PS = r"""
$ErrorActionPreference='Stop'
$dir=Join-Path $env:USERPROFILE 'sbw-live'
Set-Location $dir
$t=Get-ScheduledTask -TaskName 'SBW-Live-ReadOnly' -TaskPath '\'
$py=Join-Path $env:USERPROFILE '.pyenv\pyenv-win\versions\3.12.10\python.exe'
if ($t.State -ne 'Ready' -or $t.Actions.Count -ne 1 -or $t.Triggers.Count -or
    $t.Actions.Execute -ne $py -or $t.Actions.WorkingDirectory -ne $dir -or
    $t.Actions.Arguments -cne '-I -B terminal_read.py' -or $t.Principal.RunLevel -ne 'Limited' -or
    $t.Principal.LogonType -ne 'Interactive' -or (Get-FileHash terminal_read.py).Hash -ne 'HASH') {throw 'terminal'}
$body=[Console]::ReadLine()
[IO.File]::WriteAllText((Join-Path $dir 'request.json'),$body,[Text.Encoding]::ASCII)
Start-ScheduledTask -InputObject $t
for ($i=0; $i -lt 80; $i++) {
 Start-Sleep -Milliseconds 500
 if (Test-Path status.json) {
  $reply=Get-Content status.json -Raw | ConvertFrom-Json
  if ($reply.nonce -ceq ($body | ConvertFrom-Json).nonce) {Get-Content status.json -Raw; exit 0}
 }
}
throw 'timeout'
"""


def terminal(request):
    command = base64.b64encode(PS.replace('HASH', TERMINAL_SHA).encode('utf-16-le')).decode()
    args = ['ssh', '-o', 'HostName=192.168.0.200', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'ConnectTimeout=6', 'acer-pc', 'powershell.exe -NoProfile -NonInteractive -EncodedCommand ' + command]
    result = subprocess.run(args, input=(json.dumps(request) + '\n').encode('ascii'), capture_output=True, timeout=50)
    require(result.returncode == 0, '正式终端身份、任务或新鲜回包未通过')
    return json.loads(result.stdout)


def active():
    local = env.Host('local').inspect()
    try:
        mac = env.Host('mac').inspect()
    except env.Offline:
        if not (env.TICKET.is_file() and env.TICKET.read_text() == local['daily'][0]):
            raise
        mac = None
    if env.healthy(local) and (mac is None or env.stopped(mac)):
        name, states = 'local', local
    elif mac and env.healthy(mac) and env.stopped(local):
        name, states = 'mac', mac
    else:
        raise ValueError('未确认唯一健康主机')
    require(env.observing(env.observer(), name), '异机观察未确认主机')
    return name, tuple(s[0] for s in states.values())


def cache_id(host):
    item, = json.loads(env.Host(host).docker('inspect', NAME))
    config, opts = item['Config'], item['HostConfig']
    base = Path.home() if host == 'local' else Path('/Users/lijing')
    mounts = {m['Destination']: m for m in item['Mounts']}
    require(item['Name'] == '/' + NAME and config['Labels'].get('sbw.live') == 'readonly-v1'
            and item['Image'] == 'sha256:' + env.IMAGES[host][0]
            and config['Cmd'] == ['/private/valkey.conf'] and config['Entrypoint'] == ['valkey-server']
            and opts['NetworkMode'] == 'none' and opts['ReadonlyRootfs'] and not opts['Privileged']
            and not opts['PortBindings'] and set(mounts) == {'/private', '/data'}
            and mounts['/data']['Type'] == 'tmpfs' and not mounts['/private']['RW']
            and mounts['/private']['Source'] == str(base / '.local/share/sbw-live/cache')
            and item['State']['Status'] == 'running' and item['State']['Health']['Status'] == 'healthy',
            '独立缓存未就绪或部署不符')
    return item['Id']


def exchange(host, container, key, data):
    # Pass the value over stdin, so it never appears in a process list.
    args = ['exec', '-i', container, 'sh', '-ec',
            'export REDISCLI_AUTH="$(cat /private/relay)"; '
            'exec valkey-cli --raw --user relay -p 6380 -n 5 "$@"', 'relay']
    def cli(cmd, body=''):
        full = args + cmd
        run = (['/usr/bin/docker', '-H', 'unix:///run/kiri/docker.sock', *full] if host == 'local'
               else env.SSH + ['"$HOME/.kiri/bin/docker" ' + shlex.join(full)])
        return env.run(run, body).strip()

    name = 'sbw:live:ro:' + key
    payload = json.dumps(data, allow_nan=False, sort_keys=True)
    require(cli(['-X', 'BODY', 'SET', name, 'BODY', 'EX', '60', 'NX'], payload) == 'OK', '缓存写入失败')
    retrieved = cli(['GETDEL', name])
    require(retrieved == payload, '缓存回读不符或已消费')
    return json.loads(retrieved)


def validate(reply, request, now):
    fixed = dict(environment='live', qmt_host='192.168.0.200', transport='shm', nonce=request['nonce'],
                 step='complete', ok=True, account_verified=True, order_permission=False, matcher=False, asset_rows=1)
    counts = ('positions_rows', 'orders_rows', 'trades_rows')
    require(set(reply) == {*fixed, *counts, 'checked', 'protected', 'covered', 'frozen'}
            and all(type(reply[k]) is type(v) and reply[k] == v for k, v in fixed.items()), '只读身份或权限异常')
    require(type(reply['checked']) is int and request['issued'] - 5 <= reply['checked'] <= now + 5
            and 0 <= now - request['issued'] <= 60 and now - reply['checked'] <= 45, '只读结果过期')
    require(all(type(reply[k]) is int and reply[k] >= 0 for k in counts)
            and isinstance(reply['protected'], list) and len(reply['protected']) == len(request['symbols'])
            and all(type(x) is bool for x in [*reply['protected'], reply['covered'], reply['frozen']]), '账户摘要异常')


def snapshot(orders):
    owner = active()
    host = owner[0]
    container = cache_id(host)
    nonce = uuid.uuid4().hex
    probe = dict(nonce=nonce, issued=int(time.time()), symbols=[r['symbol'] for r in orders],
                 cost_cents=sum(round(r['allocated_cash'] * 100) for r in orders))
    request = read_request(exchange(host, container, nonce + ':request', probe), time.time())
    reply = terminal(request)
    validate(reply, request, time.time())
    require(active() == owner and cache_id(host) == container, '主机或容器发生变化')
    result = exchange(host, container, nonce + ':response', reply)
    validate(result, probe, time.time())
    return host, result
