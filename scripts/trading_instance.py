"""Run one manifest-bound simulation stage. No implicit account, service or data root."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import stat
import tomllib
from collections.abc import Callable
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path

from src.atomic_file import atomic_file
from src.trading import ExecutionEngine, PortfolioLedger
from src.trading.deployment import (
    HUSKY, ORDER_STAGES, SMALL, Instance, Layout, Manifest, instance_profile, load_manifest, open_instance_bridge,
)
from src.trading.market import SHANGHAI, live_quotes
from src.trading.portfolio import positions_outside_strategy
from src.trading.release import published_inputs

QUERIES = {"status", "holdings", "plan"}


def load_private(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("private profile requires an owner-only regular file")
        return tomllib.load(stream)


def _validate_stage(item: Instance, stage: str, enable_orders: bool) -> None:
    if item.environment != "sim" or item.strategy_id not in ORDER_STAGES:
        raise ValueError("unsupported simulation instance")
    allowed = {
        "observe": {"status", "holdings"},
        "shadow": QUERIES,
        "auto": QUERIES | {"prepare", "reconcile"} | ORDER_STAGES[item.strategy_id],
    }
    if stage not in allowed.get(item.mode, set()):
        raise ValueError("stage not permitted for this mode or strategy")
    if enable_orders is not (stage in ORDER_STAGES[item.strategy_id]):
        raise ValueError("--enable-orders required exclusively for order stages")


def account_bindings(profile, instances=()) -> dict:
    """Shared on-disk contract for initial registration and offline migration."""
    return {
        "profile": {**profile.model_dump(), "account_id": profile.account_id},
        "instances": {item.instance_id: item.model_dump() for item in instances},
    }


def _bind_wallet(layout: Layout, item: Instance, profile, stage: str, day: str) -> bool:
    """Only prepare may enrol a fresh instance. Never adopt a pre-existing wallet or state."""
    path = layout.ledger
    directory = path.parent
    registry = directory / "bindings.json"
    if registry.is_symlink():
        raise ValueError("unexpected binding link")
    if stage == "prepare":
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not directory.exists() and stage in QUERIES:
        return False
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if stage == "prepare" else fcntl.LOCK_SH)
        initial = account_bindings(profile)
        bindings = json.loads(registry.read_text()) if registry.exists() else initial
        if bindings["profile"] != initial["profile"]:
            raise ValueError("account binding changed")
        instances = bindings["instances"]
        if instances and not path.is_file():
            raise ValueError("bound ledger missing")
        if item.instance_id in instances:
            if instances[item.instance_id] != item.model_dump():
                raise ValueError("instance binding changed")
            return True
        if any(row["strategy_id"] == item.strategy_id for row in instances.values()):
            raise ValueError("strategy already bound to another instance")
        if stage in QUERIES:
            return False
        if stage != "prepare":
            raise ValueError("unregistered instance requires prepare")
        if (path.exists() and not instances) or (layout.state.exists() and any(layout.state.iterdir())):
            raise ValueError("unregistered ledger or state requires migration")
        with closing(PortfolioLedger(path)) as ledger:
            if any(row["account"] != profile.account_id or row["strategy"] == item.strategy_id
                   for row in ledger.wallets()):
                raise ValueError("unexpected existing wallet")
            ledger.create_portfolio(profile.account_id, item.strategy_id, item.capital_yuan, day)
        instances[item.instance_id] = item.model_dump()
        with atomic_file(registry) as staged:
            staged.write_text(json.dumps(bindings, sort_keys=True))
            staged.chmod(0o600)
    finally:
        os.close(fd)
    return True


def _wallet(ledger, profile, item):
    wallet = ledger.wallet(profile.account_id, item.strategy_id)
    if wallet["initial_cash"] != item.capital_yuan:
        raise ValueError("wallet budget changed")
    return wallet


def check_scheduled_wallet(layout: Layout, item: Instance, profile, day: str) -> None:
    """A scheduled prepare must not create replacement wallets on a missing mount."""
    if not layout.state.is_dir() or not _bind_wallet(layout, item, profile, "status", day):
        raise ValueError("missing migrated instance")
    with PortfolioLedger.query_snapshot(layout.ledger) as ledger:
        _wallet(ledger, profile, item)


def _plan(item, state, day, wallet, positions, bridge, now):
    """Preview today's isolated inputs in memory. Shadow uses its own empty starting portfolio."""
    tag = day.replace("-", "")
    cash = wallet["cash"] if wallet else item.capital_yuan
    if item.strategy_id == HUSKY:
        import pandas as pd
        from scripts import attack_husky_daily as daily

        picks = pd.read_csv(state / f"picks_{tag}.csv")
        prev_nav = (daily.load_prev_nav(state, item.capital_yuan, account=wallet["account"],
                                        strategy=item.strategy_id) if wallet else item.capital_yuan)
        orders = daily.plan_auction_buy_orders(picks, trade_date=day, prev_nav=prev_nav,
                                               available_cash=cash, fee_fn=daily._commission_fee_fn)
        return [{"symbol": o.symbol, "quantity": o.quantity, "limit_price": o.limit_price} for o in orders]

    from scripts import small_cap_v5_daily as daily

    if not (state / f"targets_{tag}.csv").is_file():
        raise ValueError("today's instance targets missing")
    _, weights, _ = daily._load_today_targets(state, day, item.strategy_id)
    symbols = set(weights) | set(positions)
    if not symbols:
        return []
    with bridge() as (_, service):
        quotes = live_quotes(service, symbols, now)
    equity = cash + sum(quotes[s].price * row["quantity"] for s, row in positions.items())
    return [{"symbol": s, "current_quantity": positions.get(s, {}).get("quantity", 0),
             "target_quantity": quotes[s].buy_quantity(equity * weights.get(s, 0) / quotes[s].price),
             "price": quotes[s].price, "tradable": quotes[s].tradable} for s in sorted(symbols)]


def _query(item, layout, profile, stage, day, registered, bridge, now, *, plan_dir=None):
    wallet, positions = None, {}
    report = {"instance": item.instance_id, "strategy": item.strategy_id, "release": item.release,
              "mode": item.mode, "command": stage, "trade_date": day, "account_alias": profile.account_alias}
    if registered:
        with PortfolioLedger.query_snapshot(layout.ledger) as ledger:
            wallet = _wallet(ledger, profile, item)
            positions = ledger.positions(profile.account_id, item.strategy_id)
            report.update(cash=wallet["cash"], positions=positions,
                          unresolved_count=len(ledger.unresolved(profile.account_id, item.strategy_id)))
    if stage == "holdings" or (stage == "status" and item.mode == "observe"):
        with bridge() as (broker, _):
            snapshot = broker.snapshot()
        report.update(account_positions=snapshot["positions"], account_cash=snapshot["cash"])
        if registered:
            report["outside_strategy"] = positions_outside_strategy(snapshot, positions)
    elif stage == "plan":
        if item.mode == "auto" and not registered:
            raise ValueError("unregistered instance requires prepare")
        report["planned"] = _plan(item, plan_dir or layout.state, day, wallet, positions, bridge, now)
    else:
        report.update(registered=registered, state_present=layout.state.is_dir())
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return 0


def run_stage(manifest: Manifest, instance_id: str, private: dict, root: Path, stage: str, *,
              enable_orders: bool = False, start_guard: Callable[[], None] | None = None) -> int:
    item = manifest.instance(instance_id)
    _validate_stage(item, stage, enable_orders)
    profile = instance_profile(manifest, instance_id, private)
    layout = manifest.layout(root.resolve(), instance_id)
    now = datetime.now(SHANGHAI)
    day = now.date().isoformat()
    tag = day.replace("-", "")
    for path in (layout.state, layout.ledger, layout.state / f"targets_{tag}.csv",
                 layout.state / f"picks_{tag}.csv", layout.state / ".lock"):
        if path is not None and path.resolve() != path:
            raise ValueError("instance paths cannot use symlinks")
    if start_guard is not None:
        start_guard()
        check_scheduled_wallet(layout, item, profile, day)
        registered = True
    else:
        registered = layout.ledger is not None and _bind_wallet(layout, item, profile, stage, day)

    def bridge():
        return open_instance_bridge(manifest, instance_id, private,
                                    order_stage=stage if enable_orders else None)

    if stage == "plan" and registered and item.strategy_id == SMALL:
        with published_inputs(layout.ledger, manifest, stage, now) as inputs:
            return _query(item, layout, profile, stage, day, registered, bridge, now,
                          plan_dir=inputs.data if inputs else None)
    if stage in QUERIES:
        return _query(item, layout, profile, stage, day, registered, bridge, now)
    if stage != "prepare" and not layout.state.is_dir():
        raise ValueError("bound state missing")
    with published_inputs(layout.ledger, manifest, stage, now) as inputs:
        return _daily(item, profile, stage, day, layout, bridge, enable_orders, start_guard, inputs)


def _daily(item, profile, stage, day, layout, bridge, enable_orders, start_guard, inputs):
    tag = day.replace("-", "")
    command = "execute" if stage == "resume" else stage
    argv = [command, "--account", profile.account_id, "--strategy", item.strategy_id,
            "--capital", str(item.capital_yuan), "--ledger", str(layout.ledger), "--state-dir", str(layout.state)]
    if item.strategy_id == SMALL:
        from scripts import small_cap_v5_daily as daily

        if inputs is None and command == "execute" and not (layout.state / f"targets_{tag}.csv").is_file():
            raise ValueError("prepare today's instance targets before execution")
        if stage in {"cleanup", "resume"}:
            argv.extend(["--seconds", "180" if stage == "cleanup" else "300"])
    else:
        from scripts import attack_husky_daily as daily

        argv.extend(["--variant", "milestone-1"])
    if enable_orders:
        argv.append("--enable-orders")
    if stage == "cleanup":
        argv.append("--cancel-unfilled")
    args = daily.parse_args(argv)
    args.start_guard = start_guard
    if inputs:
        if start_guard:
            start_guard()
        if stage == "prepare":
            opened, signal, trade = daily._check_is_trading_day(day)
            if not opened or trade != day or signal != inputs.signal_date:
                raise ValueError("published signal differs from exchange calendar")
            print(json.dumps(dict(status="verified", instance=item.instance_id, trade_date=day,
                                  snapshot=inputs.data.parent.name)))
            return 0
        print(json.dumps(dict(instance=item.instance_id, stage=stage, program=inputs.program.parent.name,
                              snapshot=inputs.data.parent.name if inputs.data else None)))
        args.published = inputs
        if item.strategy_id == HUSKY:
            args.cache_dir = inputs.program / "models"
            args.raw_data_dir = inputs.data
    with ExitStack() as resources:
        def context_factory(**options):
            if start_guard is not None:
                start_guard()
            if (options["account_id"], options["strategy_id"], options["ledger_path"], options["enable_orders"]) != (
                    profile.account_id, item.strategy_id, layout.ledger, enable_orders):
                raise ValueError("stage binding changed")
            if not layout.ledger.is_file():
                raise ValueError("bound ledger missing")
            ledger = resources.enter_context(closing(PortfolioLedger(layout.ledger, require_risk=True)))
            _wallet(ledger, profile, item)
            if stage == "resume" and not ledger.get_batch(profile.account_id, item.strategy_id, day):
                raise ValueError("resume requires today's persisted rebalance")
            broker, service = resources.enter_context(bridge())
            return ledger, broker, service, ExecutionEngine(ledger, broker, item.strategy_id)

        return daily._run_daily(args, day, context_factory=context_factory)[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("stage", choices=sorted(QUERIES | {"prepare", "reconcile"} | set.union(*ORDER_STAGES.values())))
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--private", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--enable-orders", action="store_true")
    args = parser.parse_args(argv)
    return run_stage(load_manifest(args.manifest), args.instance, load_private(args.private), args.root,
                     args.stage, enable_orders=args.enable_orders)


if __name__ == "__main__":
    raise SystemExit(main())
