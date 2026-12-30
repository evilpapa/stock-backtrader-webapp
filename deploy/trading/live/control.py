"""Linux one-shot CLI, explicitly separate from the synthetic sbw-trial switches."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import sys
import time
import uuid

from . import readonly, shadow
from .terminal_read import require

ROOT = Path.home() / '.local/share/sbw-live'
SELECTION = ROOT / 'enabled.json'


@contextmanager
def lock(path):
    with path.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def write(path, value):
    tmp = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
    with tmp.open('x') as f:
        json.dump(value, f, indent=2, allow_nan=False, ensure_ascii=False)
        f.write('\n')
    tmp.replace(path)


def validate(value):
    require(value in ([], ['snapshot'], ['snapshot', 'husky']), 'M1 影子需要只读核对，选择无效')
    return value


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='正式只读与竞价后影子试算，不发单、不撤单、无调度')
    commands = parser.add_subparsers(dest='action', required=True)
    for key in ('status', 'off', 'check', 'snapshot'):
        commands.add_parser(key)
    commands.add_parser('enable').add_argument('--only', nargs='+', required=True, choices=['snapshot', 'husky'])
    commands.add_parser('shadow').add_argument('--date', required=True)
    args = parser.parse_args()
    require(not ROOT.is_symlink() and ROOT.stat().st_uid == os.getuid() and not ROOT.stat().st_mode & 0o077,
            '本机只读工作目录权限错误')
    with lock(ROOT / 'run.lock'):
        if args.action in ('enable', 'off'):
            chosen = [] if args.action == 'off' else [k for k in ('snapshot', 'husky') if k in args.only]
            write(SELECTION, validate(chosen))
        enabled = validate(json.loads(SELECTION.read_text())) if SELECTION.exists() else []
        print('允许按需运行', '、'.join(enabled) or '已关闭', '· 无委托和撤单权限')
        if args.action in ('enable', 'off', 'status'):
            return
        if args.action == 'check':
            with lock(readonly.env.BASE / 'controller.lock'):
                for host in ('local', 'mac'):
                    nonce = uuid.uuid4().hex
                    readonly.exchange(host, readonly.cache_id(host), nonce, dict(test=nonce))
                    print(host, '隔离缓存回读通过')
                print('当前主机', readonly.active()[0])
            return
        require('snapshot' in enabled, '只读未开启')
        plan = None
        if args.action == 'shadow':
            require('husky' in enabled, 'M1 未开启')
            plan = shadow.replay(args.date)
        with lock(readonly.env.BASE / 'controller.lock'):
            host, receipt = readonly.snapshot(plan['orders'] if plan else [])
            if plan:
                shadow.protect(plan, receipt)
            result = dict(host=host, recorded=int(time.time()), dispatch=False, cancel=False, executable=False,
                          account_snapshot=receipt, shadow=plan)
            path = ROOT / (args.action + '-' + receipt['nonce'] + '.json')
            write(path, result)
        print(host, '正式只读通过，持仓行数', receipt['positions_rows'], '委托', receipt['orders_rows'],
              '成交', receipt['trades_rows'])
        if plan:
            print('M1 事后影子买单', len(plan['orders']), '同证券保护', plan['conflicts'], '实际派送 0')
        print(path)


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        msg = str(exc) if type(exc) is ValueError else type(exc).__name__
        sys.exit('只读试跑中止，未生成本次成功报告。' + msg[:100])
