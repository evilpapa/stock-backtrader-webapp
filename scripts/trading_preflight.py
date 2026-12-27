"""Inspect deployment metadata locally, without starting trading services."""
from __future__ import annotations

import argparse
import json
import platform
import sys
from pathlib import Path

from src.trading.deployment import Manifest, load_manifest


def platform_checks() -> dict[str, bool]:
    try:
        os_info = platform.freedesktop_os_release()
    except OSError:
        os_info = {}
    return {
        "debian_13": os_info.get("ID") == "debian" and os_info.get("VERSION_ID") == "13",
        "arm64": platform.machine().lower() in {"aarch64", "arm64"},
        "python_312": sys.version_info[:2] == (3, 12),
        "systemd": Path("/run/systemd/system").is_dir(),
    }


def describe(manifest: Manifest, root: Path) -> list[dict]:
    rows = []
    for item in manifest.instances:
        paths = manifest.layout(root, item.instance_id)
        rows.append({
            **item.model_dump(), "environment": item.environment,
            "ledger": str(paths.ledger) if paths.ledger else None, "state": str(paths.state),
        })
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="离线部署检查，不连接 QMT，不授予委托权限")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--root", type=Path, required=True, help="用于预览的交易数据根目录")
    parser.add_argument("--check-host", action="store_true", help="同时检查当前 Linux 虚拟机平台")
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
    except (OSError, ValueError) as exc:
        parser.error(f"部署清单不可用: {exc}")
    checks = platform_checks() if args.check_host else None
    print(json.dumps({
        "offline": True, "host_checks": checks,
        "bindings": {"sim": manifest.sim.model_dump(), "live": manifest.live.model_dump()},
        "instances": describe(manifest, args.root),
    }, ensure_ascii=False, indent=2))
    return 1 if checks and not all(checks.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
