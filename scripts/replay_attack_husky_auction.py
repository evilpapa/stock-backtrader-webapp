"""Attack Husky 集合竞价仿真回放 CLI（零真实下单、零污染生产账本）。

用法示例：
  # 仅回放 milestone-2（自动使用最新已录制竞价 CSV，或指定 --date 2026-12-30）
  uv run python -m scripts.replay_attack_husky_auction --variant milestone-2 --date 2026-12-30

  # 同账户 M2 + M1 联合回放（验证共享缓存 0 RPC 复用、ah2/ah 前缀隔离与全流程撮合对账）
  uv run python -m scripts.replay_attack_husky_auction --variant both --date 2026-12-30

  # 输出完整 JSON 并保留沙盒目录以便核对 picks/shortlist/lots/account
  uv run python -m scripts.replay_attack_husky_auction --variant both --date 2026-12-30 --json --output-dir /tmp/husky_replay
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.utils.attack_husky_live import (
    DEFAULT_CACHE_DIR,
    DEFAULT_RAW_DATA_DIR,
    DEFAULT_SIM_ACCOUNT_ID,
    DEFAULT_SIM_CAPITAL,
)
from src.utils.auction_replay import DEFAULT_AUCTION_OUTPUT_DIR, run_auction_replay


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Attack Husky 集合竞价全链路仿真回放工具（完全隔离，不发真实委托）")
    parser.add_argument(
        "--variant",
        choices=("milestone-1", "milestone-2", "k5_ens20_pos345", "both"),
        default="both",
        help="回放策略版本；both 按生产顺序先跑 milestone-2 再跑 milestone-1 验证共享缓存与同账户隔离",
    )
    parser.add_argument("--date", default=None, help="回放交易日 YYYY-MM-DD（默认最新已录制竞价 CSV 日期）")
    parser.add_argument("--csv", type=Path, default=None, help="显式指定竞价 CSV 路径（需配合 --date）")
    parser.add_argument("--auction-dir", type=Path, default=DEFAULT_AUCTION_OUTPUT_DIR, help="竞价 CSV 根目录")
    parser.add_argument("--raw-data-dir", type=Path, default=DEFAULT_RAW_DATA_DIR, help="日频 DuckDB 缓存目录")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="冻结 LightGBM 模型目录")
    parser.add_argument("--capital", type=float, default=DEFAULT_SIM_CAPITAL, help="单策略仿真初始资金（默认 100 万）")
    parser.add_argument("--account", default=DEFAULT_SIM_ACCOUNT_ID, help="仿真账户 ID（仅隔离沙盒内使用）")
    parser.add_argument("--output-dir", type=Path, default=None, help="可选：保留沙盒产物目录（不填则自动清理）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出结构化 JSON 报告")
    return parser.parse_args(argv)


def _format_summary(report: dict) -> str:
    lines = [
        f"=== Attack Husky 集合竞价仿真回放 | trade_date={report['trade_date']} ===",
        f"CSV: {report['csv_path']} ({report['csv_symbols']} 只 / {report['csv_stream_rows']} 行, 加载 {report['feed_load_ms']} ms)",
        f"总判定: {'PASS ✅' if report['passed'] else 'FAIL ❌'} | "
        f"client_id 唯一: {report['client_id_unique']} | "
        f"合计合约预加载 RPC: {report['total_instrument_detail_rpcs']} 次 "
        f"(估算实盘耗时 {report['estimated_combined_preload_s']} s)",
    ]
    for item in report["results"]:
        rpc = item["rpc_stats"]
        exe = item["execution"]
        tim = item["timings"]
        lines.append(
            f"\n[{item['variant']}] {'PASS ✅' if item['passed'] else 'FAIL ❌'} "
            f"exit={item['exit_code']} ({item['outcome']})"
        )
        lines.append(
            f"  预加载: requested={rpc['preload_requested_symbols']} "
            f"rpc={rpc['instrument_detail_calls']} (估算实盘 {rpc['estimated_live_preload_s']}s) "
            f"fallback_tick_rpc={rpc['full_tick_fallback_calls']}"
        )
        lines.append(
            f"  耗时: dispatch={tim['dispatch_ms']}ms | total={tim['total_wall_ms']}ms | "
            f"stream={item['stream_stats']['pushed_batches']}批/{item['stream_stats']['pushed_ticks']}条"
        )
        lines.append(
            f"  成交与对账: {exe['filled_orders']}/{exe['planned_orders']} 笔成交 "
            f"总额 ¥{exe['filled_notional']:,.2f} 佣金 ¥{exe['total_fee']:.2f} | "
            f"lots={exe['lots_count']} | reconciliation_ok={exe['reconciliation_ok']} unresolved={exe['unresolved_count']}"
        )
        for o in exe["orders"]:
            lines.append(
                f"    - {o['client_id']} {o['symbol']} qty={o['quantity']} "
                f"limit={o['limit_price']:.2f} -> {o['status']} fill_px={o['fill_price']:.2f} "
                f"¥{o['notional']:,.2f}"
            )
    if report.get("sandbox_dir"):
        lines.append(f"\n沙盒产物目录: {report['sandbox_dir']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    variants = ("milestone-2", "milestone-1") if args.variant == "both" else (args.variant,)
    report = run_auction_replay(
        variants=variants,
        trade_date=args.date,
        csv_path=args.csv,
        auction_dir=args.auction_dir,
        raw_data_dir=args.raw_data_dir,
        cache_dir=args.cache_dir,
        capital=args.capital,
        account_id=args.account,
        output_dir=args.output_dir,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    else:
        print(_format_summary(report), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
