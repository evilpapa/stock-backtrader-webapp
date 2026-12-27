"""Inspect, import or select a local simulation program or daily snapshot."""
import argparse
import json
from pathlib import Path

from src.trading.deployment import load_manifest
from src.trading.release import describe, install, select


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("digest").add_argument("source", type=Path)
    for name in ("install", "activate", "publish", "rollback"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("--manifest", type=Path, required=True)
        command.add_argument("--root", type=Path, required=True)
        command.add_argument("--sha256", required=True)
        if name == "install":
            command.add_argument("kind", choices=("programs", "snapshots"))
            command.add_argument("source", type=Path)
    args = parser.parse_args(argv)
    if args.action == "digest":
        result = describe(args.source)
    else:
        manifest = load_manifest(args.manifest)
        ledger = manifest.account_ledger(args.root.resolve(), "sim")
        if args.action == "install":
            path = install(ledger, args.source, args.sha256, args.kind)
            result = dict(directory=str(path), sha256=args.sha256)
        else:
            result = select(ledger, args.action, args.sha256, manifest=manifest)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
