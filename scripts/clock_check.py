"""下单前时差体检：量本机与 QMT(Windows) 侧的时钟偏差，超差时按需校时。

只读 RPC（ping），不下单、不改 QMT 部署；``--fix`` 会调用本机 NTP 立即步进一次时钟。

    .venv/bin/python scripts/clock_check.py            # 只体检
    .venv/bin/python scripts/clock_check.py --fix      # 超差则校时并复测
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) in sys.path:
    sys.path.remove(str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.datahub.clock_sync import (  # noqa: E402
    ClockSkewError, guard_enabled, server_timezone, tolerance_seconds,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--account", default=None, help="QMT 账户 ID（默认取部署配置）")
    parser.add_argument("--fix", action="store_true", help="超差时校时后复测；否则只报告")
    parser.add_argument("--samples", type=int, default=3, help="ping 采样次数（默认 3）")
    args = parser.parse_args()

    from src.datahub.providers.qmt_trading import QmtTradingProvider

    provider = QmtTradingProvider(args.account, enable_orders=False)
    provider.time_guard.samples = args.samples
    try:
        guard = provider.clock_skew(force=True, correct=args.fix)
    except ClockSkewError as exc:
        print(json.dumps({"ok": False, "error": "时钟偏差超限", "detail": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    reading = guard.reading
    if reading is None:
        print(json.dumps({"ok": False, "error": "时差检测失败", "detail": guard.last_error}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({
        "ok": True,
        "enabled": guard_enabled(),
        "tolerance_seconds": tolerance_seconds(),
        "server_timezone": str(server_timezone()),
        "correction": guard.correction,
        "reading": reading.as_dict(),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
