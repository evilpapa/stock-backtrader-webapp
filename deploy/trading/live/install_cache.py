"""Install a private, ephemeral Valkey for the fixed read-only terminal protocol."""
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import time

ROOT = Path.home() / '.local/share/sbw-live/cache'
IMAGE = 'valkey/valkey@sha256:082126f460d612af52b7266ca1b20e870a2f03487c680fabd1d6c053f6d2d6b1'
NAME = 'sbw-live-valkey'
CONFIG = '''bind 127.0.0.1
port 6380
protected-mode yes
aclfile /private/users.acl
databases 6
save ""
appendonly no
maxmemory 16mb
maxmemory-policy noeviction
'''


def configure():
    ROOT.mkdir(parents=True, exist_ok=True)
    if ROOT.is_symlink() or ROOT.stat().st_uid != os.getuid() or ROOT.stat().st_mode & 0o077:
        raise ValueError('缓存配置目录权限错误')
    acl = ['user default off resetkeys resetchannels -@all']
    for name, rights in [('health', '+ping'), ('relay', '~sbw:live:ro:* +select +set +getdel')]:
        path = ROOT / name
        if not path.exists():
            with path.open('x') as f:
                f.write(secrets.token_urlsafe(32))
        if path.is_symlink() or path.stat().st_mode & 0o077 or path.stat().st_size != 43:
            raise ValueError('缓存凭据无效')
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        acl.append(f'user {name} on #{digest} -@all {rights}')
    for name, body in [('valkey.conf', CONFIG), ('users.acl', '\n'.join(acl) + '\n')]:
        path = ROOT / name
        if not path.exists():
            with path.open('x') as f:
                f.write(body)
        if path.is_symlink() or path.read_text() != body:
            raise ValueError('已有配置不匹配')


def main():
    os.umask(0o077)
    docker = [str(Path.home() / '.kiri/bin/docker')] if platform.system() == 'Darwin' else [
        '/usr/bin/docker', '-H', 'unix:///run/kiri/docker.sock']

    def run(*args):
        return subprocess.check_output([*docker, *args], text=True, timeout=45).strip()

    configure()
    image = run('image', 'inspect', '-f', '{{.Id}}', IMAGE)
    if NAME not in run('ps', '-a', '--format', '{{.Names}}').splitlines():
        run('run', '-d', '--name', NAME, '--label', 'sbw.live=readonly-v1', '--network', 'none',
            '--read-only', '--tmpfs', '/data:rw,noexec,nosuid,nodev', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges', '--restart', 'unless-stopped',
            '--user', f'{os.getuid()}:{os.getgid()}', '-v', f'{ROOT}:/private:ro',
            '--health-cmd', 'REDISCLI_AUTH="$(cat /private/health)" valkey-cli --user health -p 6380 ping | grep -qx PONG',
            '--health-interval', '5s', '--health-timeout', '3s', '--health-retries', '3',
            '--entrypoint', 'valkey-server', image, '/private/valkey.conf')
    for _ in range(16):
        item, = json.loads(run('inspect', NAME))
        if item['Image'] != image or item['Config']['Labels'].get('sbw.live') != 'readonly-v1':
            raise ValueError('现有镜像或标签不符')
        if item['State']['Health']['Status'] == 'healthy':
            print(NAME, 'healthy', item['HostConfig']['NetworkMode'], image[:19])
            return
        time.sleep(1)
    raise RuntimeError('缓存未就绪')


if __name__ == '__main__':
    main()
