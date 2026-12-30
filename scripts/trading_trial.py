"""One-shot production configuration rehearsal. No order or cancellation capability."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import tomllib

from pydantic import BaseModel, ConfigDict

from src.datahub.providers import qmt_bridge
from src.trading.deployment import HUSKY, SMALL, Manifest, load_manifest

ROOT = Path(__file__).resolve().parents[1]
TRADING = ROOT / "deploy/trading"
REFERENCE = ROOT / "docs/trading/examples/d18/kiri"
FEATURES = ("identity", "snapshot", "small", "husky")
STRATEGIES = {"small": ("live-small", SMALL), "husky": ("live-husky", HUSKY)}


class Trial(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    target_session: date
    identity: bool
    snapshot: bool
    small: bool
    husky: bool

    def selection(self, only=None):
        enabled = {name for name in FEATURES if getattr(self, name)}
        selected = set(only) if only is not None else enabled
        if not selected <= enabled or ("snapshot" in selected and "identity" not in selected):
            raise ValueError("选项未启用，或快照缺少身份核验")
        return selected


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def deployment(base, selected):
    require(base.live.channel == "live-vk" and base.live.account_alias == "production-main"
            and (base.live.valkey_port, base.live.valkey_db) == (6380, 5)
            and base.sim.valkey_port != base.live.valkey_port, "正式通道绑定不匹配")
    raw = base.model_dump()
    for name, (key, strategy) in STRATEGIES.items():
        item = base.instance(key)
        require(item.role == "production" and item.strategy_id == strategy, "正式实例不匹配")
    for row in raw["instances"]:
        if row["role"] == "production":
            require(row["mode"] == "disabled" and row["capital_yuan"] == 0, "试跑只接受关闭的基线")
            if any(row["instance_id"] == key and name in selected for name, (key, _) in STRATEGIES.items()):
                row.update(mode="shadow", capital_yuan=1_000_000)  # fixed synthetic reference only
    return Manifest.model_validate(raw)


def read_profile(path, manifest):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                "私有配置必须是本人独占的普通文件")
        profile = qmt_bridge.BridgeProfile.model_validate(tomllib.load(stream))
    require(profile.model_dump() == {"environment": "live", **manifest.live.model_dump()}, "正式身份不匹配")
    return profile


def bridge_check(manifest, snapshot, private=None):
    if private is not None:
        profile = read_profile(private, manifest)
        return qmt_bridge.production_probe(profile, snapshot=snapshot)
    profile = qmt_bridge.BridgeProfile(**manifest.live.model_dump(), environment="live", account_id="synthetic",
                                       username="synthetic", password="not-a-credential")
    from src.datahub.providers.qmt_fixture import fixture_probe
    return fixture_probe(profile, snapshot=snapshot)


def preview(name, item):
    from deploy.trading.docker import strategy_drill as drill
    from src.trading.models import Quote
    from src.utils.commission import ChinaStockCommission

    require(item.mode == "shadow" and item.capital_yuan == drill.CAPITAL, "影子配置异常")
    expected = json.loads((REFERENCE / "x86.json").read_bytes())["decisions"]
    require(expected["trade_date"] == drill.DAY, "样本日期错误")
    reference = expected[item.strategy_id]
    budget = item.capital_yuan
    if name == "small":
        signal = drill.small_signal()
        require(signal.selected_top30 == reference["ranking"] and signal.target_weights == reference["weights"],
                "小市值信号偏离基准")
        at = datetime.fromisoformat(drill.DAY + "T09:31:00+08:00")
        rows = []
        for symbol, weight in signal.target_weights.items():
            quote = Quote(symbol, 10., at, "mock")
            quantity = quote.buy_quantity(budget * weight / quote.price)
            if quantity:
                rows.append((symbol, quantity, quote.price))
    else:
        model = (REFERENCE / "fixture.txt").read_bytes()
        require(hashlib.sha256(model).hexdigest() == expected["model_sha256"], "模型指纹错误")
        with TemporaryDirectory() as tmp:
            for pattern in drill.husky.MODEL_SPECS.values():
                path = Path(tmp) / pattern.format(year=2026)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(model)
            models = drill.husky.load_frozen_models(Path(tmp), 2026)
        picks, ranking = drill.husky.score_milestone_1_candidates(*drill.auction_market(), models)
        require(ranking.ts_code.tolist() == reference["ranking"], "竞价排名偏离基准")
        fee = ChinaStockCommission()
        plan = drill.husky.plan_auction_buy_orders(picks, trade_date=drill.DAY, prev_nav=budget,
                    available_cash=budget, fee_fn=lambda n: fee.getcommission(1, n) if n > 0 else 0.)
        rows = [(r.symbol, r.quantity, r.limit_price) for r in plan]
    baseline = [(r["symbol"], r["quantity"], r["limit_price"]) for r in reference["orders"]]
    require(rows and sorted(rows) == sorted(baseline), "影子计划偏离基准")
    total = sum(q * p for _, q, p in rows)
    require(0 < total <= budget, "超出样本预算")
    return dict(instance=item.instance_id, fixture_date=drill.DAY, fixture_capital=budget,
                plans=len(rows), notional=round(total, 2), matched=True)


def run(config, only=None, *, private=None, confirm=None):
    selected = config.selection(only)
    manifest = deployment(load_manifest(TRADING / "instances.example.toml"), selected)
    if private is not None or confirm is not None:
        require(private is not None and confirm == manifest.live.account_alias and "identity" in selected
                and not selected.intersection(STRATEGIES), "真实只读核验需私有配置、别名确认，不能与样本混跑")
    report = dict(environment="live", target_session=config.target_session.isoformat(),
                  checked=datetime.now(timezone.utc).isoformat(), source="readonly" if private else "synthetic",
                  enabled=sorted(selected), live_capital=None, dispatch=False, cancel=False, scheduled=False,
                  authorized_for_trading=False, plans={}, bridge=None,
                  modes={i.instance_id: i.mode for i in manifest.instances if i.role == "production"})
    if "identity" in selected:
        report["bridge"] = bridge_check(manifest, "snapshot" in selected, private)
    for name, (key, _) in STRATEGIES.items():
        if name in selected:
            report["plans"][name] = preview(name, manifest.instance(key))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="正式环境单次核验，仅影子计划或经明确授权的只读查询")
    parser.add_argument("--config", type=Path, default=TRADING / "live-trial.toml")
    parser.add_argument("--only", nargs="+", choices=FEATURES)
    parser.add_argument("--private", type=Path)
    parser.add_argument("--confirm-readonly")
    args = parser.parse_args(argv)
    try:
        config = Trial.model_validate(tomllib.loads(args.config.read_text()))
        result = run(config, args.only, private=args.private, confirm=args.confirm_readonly)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    except Exception as exc:
        print(f"试跑未通过（{type(exc).__name__}），检查选择项、发布基准或隔离通道。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
