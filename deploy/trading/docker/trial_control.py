#!/usr/bin/env python3
"""Run a one-shot isolated shadow trial on the Mac or the local Kiri host."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import subprocess
import sys

BASE = Path.home() / '.local/share/sbw-trial'
APP = BASE / 'release'
RUNTIME = Path.home() / '.local/share/sbw-drill/runtime-20261224'
FEATURES = {'identity': '桥接身份与禁单校验', 'snapshot': '账户快照（需同时勾选身份）',
            'small': 'Small Cap V5 影子计划', 'husky': 'Attack Husky M1 影子计划'}
IMAGES = {'Darwin': 'cdb18f199a08339bec8793e16f9c38251d7b91fd1dcf76461279f78aaf069cad',
          'Linux': '723f5e668f1236dad0dddf33cafd94cf6761ae91d42885cc04213133fb41d6d9'}


def validate(selection):
    if not isinstance(selection, list) or not all(name in FEATURES for name in selection):
        raise ValueError('试跑选项无效')
    if 'snapshot' in selection and 'identity' not in selection:
        raise ValueError('账户快照需要同时勾选桥接身份')
    return [k for k in FEATURES if k in selection]


def write_json(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def trial(selected):
    system = platform.system()
    docker = [str(Path.home() / '.kiri/bin/docker')] if system == 'Darwin' else [
        '/usr/bin/docker', '-H', 'unix:///run/kiri/docker.sock']
    for line in (BASE / 'files.sha256').read_text().splitlines():
        checksum, filename = line.split('  ', 1)
        if hashlib.sha256((APP / filename).read_bytes()).hexdigest() != checksum:
            raise ValueError('试跑程序校验失败')
    cmd = docker + ['run', '--rm', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                    '--security-opt', 'no-new-privileges', '--user', f'{os.getuid()}:{os.getgid()}',
                    '--tmpfs', '/tmp:rw,nosuid,nodev', '-w', '/app', '-v', f'{APP}:/app:ro',
                    '-v', f'{RUNTIME}/site:/site:ro', '-v', f'{RUNTIME}/libs:/libs:ro',
                    '-e', 'PYTHONPATH=/app:/site', '-e', 'LD_LIBRARY_PATH=/libs', '-e', 'HOME=/tmp',
                    '-e', 'OMP_NUM_THREADS=1', '-e', 'OPENBLAS_NUM_THREADS=1', 'sha256:' + IMAGES[system],
                    'python', '-B', '-m', 'scripts.trading_trial', '--only', *selected]
    output = subprocess.run(cmd, capture_output=True, timeout=100)
    if output.returncode:
        raise RuntimeError('Kiri 试跑失败，未保存新选择。请核对镜像、依赖与基准文件。')
    data = json.loads(output.stdout)
    if (data['source'] != 'synthetic' or data['enabled'] != sorted(selected)
            or any(data[k] is not False for k in ('dispatch', 'cancel', 'scheduled', 'authorized_for_trading'))):
        raise ValueError('试跑结果与权限不符')
    write_json(BASE / 'last.json', data)
    return data


def handle(action, selected):
    path = BASE / 'selection.json'
    with (BASE / 'trial.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        saved = validate(json.loads(path.read_bytes())) if path.exists() else list(FEATURES)
        options = validate(selected) if selected is not None else saved
        if action == 'run' and not set(options) <= set(saved):
            raise ValueError('选项已关闭。请通过 choose 或 save 显式启用')
        if action == 'off':
            options = []
        result = None
        if options and action in ('run', 'save'):
            result = trial(options)
        if action in ('off', 'save'):
            write_json(path, options)
            saved = options
        return {'host': platform.system(), 'saved': saved, 'result': result}


def request(action, selected, local):
    if local or platform.system() == 'Darwin':
        return handle(action, selected)
    command = ['python3', '.local/share/sbw-trial/control.py', '--local', '--json', action]
    if selected is not None:
        command += ['--only', *validate(selected)]
    response = subprocess.run(['ssh', '-o', 'HostName=192.168.2.200', '-o', 'BatchMode=yes', '-o',
                               'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=6', 'mac', shlex.join(command)],
                              timeout=120, stdout=subprocess.PIPE, check=True)
    return json.loads(response.stdout)


def choose(saved):
    args = ['kdialog', '--title', '正式环境试跑 · 保存并运行一次', '--separate-output', '--checklist',
            '合成数据，禁止实盘委托和撤单。取消全部勾选可关闭试跑。']
    for key, label in FEATURES.items():
        args.extend([key, label, 'on' if key in saved else 'off'])
    result = subprocess.run(args, text=True, capture_output=True)
    if result.returncode == 1:
        return None
    result.check_returncode()
    return validate(shlex.split(result.stdout))


def main():
    parser = argparse.ArgumentParser(description='默认 Mac，仅运行一次合成试跑。save 保存选择并试跑，off 全关。')
    parser.add_argument('action', choices=('run', 'save', 'status', 'off', 'choose'), default='run', nargs='?')
    parser.add_argument('--only', nargs='+', choices=FEATURES)
    parser.add_argument('--local', action='store_true', help='仅操作当前主机')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    if args.action == 'save' and not args.only:
        parser.error('save 必须指定 --only')
    if args.only and args.action not in ('run', 'save'):
        parser.error('此操作不接受 --only')
    if args.action == 'choose':
        selected = choose(request('status', None, args.local)['saved'])
        if selected is None:
            return
        args.action, args.only = ('save', selected) if selected else ('off', None)
    value = request(args.action, args.only, args.local)
    if args.json:
        print(json.dumps(value, ensure_ascii=False))
        return
    print('Mac' if value['host'] == 'Darwin' else 'Linux', '· 正式配置试跑 · 合成数据 · 不交易 · 无定时任务')
    print('已保存选项', '、'.join(FEATURES[k] for k in value['saved']) or '全部关闭')
    data = value['result']
    if data:
        print('本次通过', '、'.join(FEATURES[k] for k in data['enabled']))
        for key, row in data['plans'].items():
            print(FEATURES[key], row['plans'], '笔计划，样本日', row['fixture_date'])
        print('未连接真实 QMT，未启用正式调度、买卖或撤单。')


if __name__ == '__main__':
    os.umask(0o077)
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f'试跑未完成。{exc}')
