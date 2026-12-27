"""Inspect or change registered simulation risk controls locally, without opening a broker."""
from __future__ import annotations

import argparse
import json
from contextlib import closing
from pathlib import Path

from scripts.trading_instance import load_private
from src.trading.portfolio import PortfolioLedger
from src.trading.risk import MODES, Policy, RiskBook, bindings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("status", "install", *MODES))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--account-alias", required=True)
    parser.add_argument("--instance")
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--operator")
    parser.add_argument("--reason")
    parser.add_argument("--revision", type=int)
    args = parser.parse_args(argv)
    alias = args.account_alias
    if not alias or alias in (".", "..") or Path(alias).name != alias:
        parser.error("invalid simulation alias")
    path = args.root.resolve() / "sim" / alias / "portfolios.sqlite"
    if path.resolve() != path or not path.is_file():
        raise ValueError("registered simulation ledger required")
    profile, _ = bindings(path)
    account = profile["account_id"]
    if args.action == "status":
        if any(v is not None for v in (args.policy, args.instance, args.operator, args.reason, args.revision)):
            parser.error("status only accepts root and account alias")
        with PortfolioLedger.query_snapshot(path) as ledger:
            result = RiskBook(ledger, account).status()
    else:
        if not args.operator or not args.reason:
            parser.error("changes require operator and reason")
        if (args.action == "install") != bool(args.policy):
            parser.error("--policy is required exclusively for install")
        policy = Policy.model_validate(load_private(args.policy)) if args.policy else None
        with closing(PortfolioLedger(path)) as ledger:
            book = RiskBook(ledger, account)
            revision = book.change(operator=args.operator, reason=args.reason, revision=args.revision,
                                   instance=args.instance, policy=policy, mode=None if policy else args.action)
        result = dict(action=args.action, revision=revision)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
