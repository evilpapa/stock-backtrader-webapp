"""Local execution-host commands. Never expose the control subcommand through the Web app."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from scripts.trading_instance import load_private
from src.trading.operations import ControlHost, Host, collect, control, publish


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("show", "publish", "control"):
        cmd = commands.add_parser(name, allow_abbrev=False)
        cmd.add_argument("--config", required=True, type=Path)
        if name == "publish":
            cmd.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        config = load_private(args.config)
        if args.command == "control":
            host = ControlHost.model_validate(config)
            result = control(host, sys.stdin.buffer.read(4097))
            print(json.dumps(result))
            return 0 if result["accepted"] else 2
        host = Host.model_validate(config)
        if args.command == "show":
            print(collect(host).model_dump_json())
        else:
            summary = publish(host, args.output)
            print(json.dumps(dict(environment=summary.environment, collected_at=summary.collected_at.isoformat())))
        return 0
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error):
        print("monitor unavailable: verify local configuration, binding and ledger", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
