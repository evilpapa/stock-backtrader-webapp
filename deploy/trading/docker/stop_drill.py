"""Emit one public stop summary from disposable simulation wallets for a D18 transport drill."""
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from src.trading.deployment import load_manifest
from src.trading.operations import Host, publish
from src.trading.portfolio import PortfolioLedger
from src.trading.risk import RiskBook


def main():
    manifest = load_manifest(Path(__file__).resolve().parents[1] / "instances.example.toml")
    with TemporaryDirectory() as temp:
        root = Path(temp).resolve() / "execution"
        path = manifest.account_ledger(root, "sim")
        host = Host(root=str(root), environment="sim", account_alias=manifest.sim.account_alias)
        instances = {i.instance_id: i.model_dump() for i in manifest.instances if i.role == "stable"}
        profile = dict(environment="sim", account_id="synthetic", **manifest.sim.model_dump())
        with closing(PortfolioLedger(path)) as db:
            path.with_name("bindings.json").write_text(json.dumps(dict(profile=profile, instances=instances)))
            for item in instances.values():
                db.create_portfolio("synthetic", item["strategy_id"], item["capital_yuan"], "2026-12-23")
            RiskBook(db, "synthetic").change(mode="emergency_stop", operator="tester", reason="drill")
        summary = publish(host, root.parent / "export")
        print(summary.model_dump_json())


if __name__ == "__main__":
    main()
