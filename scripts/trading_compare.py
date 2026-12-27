"""Offline D17 daily reports. No broker connections, no trading or notification actions."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from src.trading.comparison import Day, Decision, candidate_report, compare, from_ledger
from src.trading.comparison_markdown import render_markdown
from src.trading.deployment import load_manifest

MAX_BYTES = 16 * 1024 * 1024


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _read(path: Path, model=Day):
    if path.is_symlink() or not path.is_file():
        raise ValueError("regular input file required")
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized input")
    json.loads(raw, object_pairs_hook=_unique)
    return model.model_validate_json(raw)


def _publish(directory: Path, files: dict[str, str]):
    """Publish whole directories on one filesystem. Conflicting replays require a new root."""
    if not directory.is_absolute() or directory.resolve() != directory:
        raise ValueError("absolute local output path required")
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.exists():
        if (directory.is_dir() and {file.name for file in directory.iterdir()} == set(files)
                and all(not (directory / k).is_symlink() and (directory / k).is_file()
                        and (directory / k).read_bytes() == v.encode() for k, v in files.items())):
            return
        raise ValueError("archive conflict")
    with TemporaryDirectory(dir=directory.parent) as temp:
        for name, value in files.items():
            path = Path(temp) / name
            path.write_text(value, encoding="utf-8")
            path.chmod(0o600)
        os.rename(temp, directory)


def run(args):
    manifest = load_manifest(args.manifest)
    if args.command == "export":
        decision = _read(args.decision, Decision)
        if args.output.resolve().is_relative_to(args.root.resolve()):
            raise ValueError("export outside execution root")
        record = from_ledger(manifest, args.root, decision)
        folder = args.output / "exports" / record.instance_id / record.trade_date.isoformat()
        files = {"day.json": record.model_dump_json(indent=2) + "\n"}
    else:
        if args.command == "compare":
            report = compare(manifest, _read(args.stable), _read(args.production))
            branch = Path("comparison") / report["strategy_id"]
        else:
            report = candidate_report(manifest, _read(args.candidate))
            branch = Path("candidates") / report["sides"][0]["instance_id"]
        side = report["sides"][0]
        folder = args.output / branch / side["release"] / report["trade_date"]
        files = {"report.json": json.dumps(report, ensure_ascii=False, sort_keys=True,
                                            indent=2, allow_nan=False) + "\n",
                 "report.md": render_markdown(report)}
    _publish(folder, files)
    return folder


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, fields in (("compare", ("stable", "production")), ("candidate", ("candidate",)),
                         ("export", ("root", "decision"))):
        command = sub.add_parser(name, allow_abbrev=False)
        for field in ("manifest", "output", *fields):
            command.add_argument("--" + field, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(run(args))
        return 0
    except ValidationError as exc:
        fields = [str(e["loc"][0]) if e["loc"] and e["loc"][0] in Day.model_fields else "record"
                  for e in exc.errors(include_input=False, include_url=False)]
        print("日报字段校验失败 " + ", ".join(sorted(set(fields))), file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, ArithmeticError, sqlite3.Error) as exc:
        reason = str(exc)
        if reason.startswith("incomparable inputs: "):
            print("无法配对 " + reason.split(": ", 1)[1], file=sys.stderr)
        elif reason == "archive conflict":
            print("已有不同内容的归档，拒绝覆盖。", file=sys.stderr)
        else:
            print("生成失败，请检查输入、实例绑定、对账状态与输出目录。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
