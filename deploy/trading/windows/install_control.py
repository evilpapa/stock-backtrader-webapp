"""Install Linux user-level status collection and morning-only snapshot publishing."""
from pathlib import Path
import shlex
import subprocess

from src.atomic_file import atomic_file

PROJECT = Path(__file__).resolve().parents[3]
HOME = Path.home()
BIN = HOME / '.local/bin/sbw-node'
UNITS = HOME / '.config/systemd/user'
OWNER = '# managed by deploy/trading/windows/install_control.py'


def write(path, body, mode=0o600):
    if path.is_symlink() or path.exists() and OWNER not in path.read_text('utf8').splitlines():
        raise ValueError(f'unmanaged target {path}')
    with atomic_file(path) as tmp:
        tmp.write_text(body, 'utf8')
        tmp.chmod(mode)


def main():
    write(BIN, f'''#!/bin/sh
{OWNER}
set -eu
umask 077
cd {shlex.quote(str(PROJECT))}
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
exec .venv/bin/python -B -m deploy.trading.windows.node_control "$@"
''', 0o700)
    timers = []
    for action, schedule in [
        ('status', 'OnActiveSec=2s\nOnUnitActiveSec=25s'),
        ('sync', 'OnActiveSec=15s\nOnUnitActiveSec=75s'),
        ('publish', 'OnCalendar=Mon..Fri *-*-* 08:53:00 Asia/Shanghai\n'
                    'OnCalendar=Mon..Fri *-*-* 09:06:00 Asia/Shanghai'),
    ]:
        name = 'sbw-node-' + action
        write(UNITS / (name + '.service'), f'''{OWNER}
[Unit]
Description=Windows shadow node {action}
[Service]
Type=oneshot
ExecStart=%h/.local/bin/sbw-node {action}
TimeoutStartSec={'30' if action == 'status' else '420'}
UMask=0077
''')
        write(UNITS / (name + '.timer'), f'''{OWNER}
[Unit]
Description=Windows shadow node {action}
[Timer]
{schedule}
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
''')
        timers.append(name + '.timer')
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', '--user', 'enable', '--now', *timers], check=True)


if __name__ == '__main__':
    main()
