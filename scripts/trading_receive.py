"""Accept one redacted summary from a trusted, authenticated transport on stdin."""
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from src.monitor_summary import parse_summary, store_summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--environment", choices=("sim", "live"), required=True)
    parser.add_argument("--account-alias", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        summary = parse_summary(sys.stdin.buffer.read(131073), environment=args.environment,
                                account_alias=args.account_alias)
        if summary.collected_at > datetime.now(timezone.utc):
            raise ValueError("future collection time")
        store_summary(args.output, summary)
    except (OSError, ValueError):
        print("summary rejected or storage unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
