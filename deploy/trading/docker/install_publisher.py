"""Install only the read-only status publisher as the current Mac user's LaunchAgent."""
import os
from pathlib import Path
import plistlib
import subprocess


if __name__ == '__main__':
    root = Path.home() / '.local/share/sbw-drill/daily-v1'
    label = 'local.sbw.drill.status'
    job = Path.home() / 'Library/LaunchAgents' / (label + '.plist')
    os.umask(0o077)
    with job.open('xb') as f:
        plistlib.dump(dict(Label=label, ProgramArguments=['/usr/bin/python3', '-I', '-B',
                          str(root / 'drill_observer.py'), 'serve'], RunAtLoad=True,
                          KeepAlive=True, ThrottleInterval=30, ProcessType='Background',
                          StandardErrorPath=str(root / 'publisher.err')), f)
    subprocess.run(['launchctl', 'bootstrap', 'gui/' + str(os.getuid()), str(job)], check=True)
