#!/usr/local/bin/python
"""Local-only drill notification sink."""
import json
from pathlib import Path
import sys


if __name__ == "__main__":
    event = json.load(sys.stdin)
    path = Path("/watch/alerts.jsonl")
    if path.exists() and path.stat().st_size >= 1024 * 1024:
        path.replace(path.with_suffix(".previous"))
    with path.open("a") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")
