"""Small Cap V3 小市值选股策略回测示例。

支持两种运行模式：
1. ``--mode backtrader``（默认）：通过 DataHub 获取快照与日线并运行 Backtrader 冒烟回测：

    uv run python examples/small_cap.py

2. ``--mode panel``：在本地全市场日频面板（``data/micro_cap_timing_plus/`` + DataHub 缓存日经 ETF）
   上运行完整 Small Cap V3 五份错峰、五道风控、恐慌层与个股止盈回测及消融实验：

    uv run python examples/small_cap.py --mode panel --start-date 2019-06-25 --ablation

本脚本仅查询行情与基础信息、执行本地回测，不会下单。
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from src.strategy import SmallCapStrategy
from src.strategy.small_cap import SmallCapParams, small_cap_v3_1_params
from src.utils.small_cap_backtest import (
    DEFAULT_CODES,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_START_DATE,
    DEFAULT_V3_START_DATE,
    load_small_cap_inputs,
    run_small_cap_v3_1_vol_low_research,
    run_small_cap_v3_full_market_backtest,
    run_small_cap_v4_timing_research,
    run_small_cap_v5_shenwan_research,
    run_small_cap_backtest,
)
from src.utils.small_cap_panel import DEFAULT_NIKKEI_CODE, SmallCapV3CostConfig
from src.utils.small_cap_execution_timing import (
    DEFAULT_AUCTION_DIR,
    DEFAULT_MINUTE_DIR,
    run_small_cap_v5_execution_timing_research,
)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """解析 Small Cap V3 回测模式、区间、数据源和策略参数。"""
    parser = argparse.ArgumentParser(description="运行 Small Cap V3 小市值策略回测")
    parser.add_argument(
        "--mode",
        choices=("backtrader", "panel", "v31-research", "v4-research", "v5-research", "v51-execution"),
        default="backtrader",
        help="回测引擎模式",
    )
    parser.add_argument("--start-date", default=None, help="回测开始日期 YYYY-MM-DD")
    parser.add_argument(
        "--end-date",
        default=None,
        help="回测结束日期 YYYY-MM-DD（panel 模式默认数据末日，backtrader 模式默认昨日）",
    )
    parser.add_argument("--initial-cash", type=float, default=1_000_000.0, help="初始资金")
    parser.add_argument("--codes", nargs="+", default=DEFAULT_CODES, help="backtrader 模式受限股票池代码")
    parser.add_argument("--full-universe", action="store_true", help="backtrader 模式使用沪深 A 股完整股票池")
    parser.add_argument("--sector", default="沪深A股", help="全市场模式使用的标的分组")
    parser.add_argument("--tranche-count", type=int, default=5, help="错峰份数（V3 默认 5）")
    parser.add_argument("--stock-num", type=int, default=None, help="每份入选股票数（panel 默认 30，backtrader 默认 3）")
    parser.add_argument("--pool-num", type=int, default=100, help="候选股票池数量上限")
    parser.add_argument("--rebalance-days", type=int, default=1, help="backtrader 模式调仓间隔（交易日）")
    parser.add_argument("--min-cap", type=float, default=5.0, help="总市值下限（亿元）")
    parser.add_argument("--max-cap", type=float, default=None, help="总市值上限（panel 默认 100，backtrader 默认 5000）")
    parser.add_argument("--nikkei-code", default=DEFAULT_NIKKEI_CODE, help="日经闸门 ETF 代码")
    parser.add_argument("--no-nikkei", action="store_true", help="跳过日经 ETF 取数并关闭日经闸门")
    parser.add_argument("--no-panic", action="store_true", help="关闭恐慌层")
    parser.add_argument("--panic-pos", type=float, default=1.0, help="恐慌层目标仓位（默认 1.0，可设 0.5）")
    parser.add_argument("--slippage-rate", type=float, default=0.0010, help="panel 模式单边滑点比例")
    parser.add_argument("--stamp-duty-rate", type=float, default=0.0005, help="panel 模式卖方印花税比例")
    parser.add_argument("--idle-cash-rate", type=float, default=0.0, help="panel 模式闲置资金逆回购年化收益率")
    parser.add_argument("--ablation", action="store_true", help="panel 模式运行 V3 消融对照实验")
    parser.add_argument("--v31", action="store_true", help="启用 V3.1 放量低位二阶段筛选（30只里留24只）")
    parser.add_argument("--split-date", default="2024-01-01", help="研究模式 Dev/OOS 样本外切分日期 YYYY-MM-DD")
    parser.add_argument("--market-factors", type=Path, help="可选市场因子 CSV，需含 date、nhnl、limit_up_count 列")
    parser.add_argument("--output-dir", type=Path, default=None, help="结果输出目录")
    parser.add_argument("--targets-s1", type=Path, help="V5 S1 目标 CSV（v51-execution 模式）")
    parser.add_argument("--targets-s4", type=Path, help="V5 S4 目标 CSV（v51-execution 模式）")
    parser.add_argument("--reference-dir", type=Path, default=Path("data") / "micro_cap_timing_plus", help="日线缓存根目录")
    parser.add_argument("--minute-dir", type=Path, default=DEFAULT_MINUTE_DIR, help="1 分钟行情缓存根目录")
    parser.add_argument("--auction-dir", type=Path, default=DEFAULT_AUCTION_DIR, help="集合竞价 Tick 缓存根目录")
    parser.add_argument("--tushare-token", default=os.getenv("TUSHARE_TOKEN", ""), help="Tushare Pro Token")
    parser.add_argument(
        "--tushare-timeout",
        type=float,
        default=float(os.getenv("TUSHARE_TIMEOUT_SECONDS", "30")),
        help="Tushare 请求超时秒数",
    )
    return parser.parse_args(argv)


def load_market_factors(path: Path | None) -> pd.DataFrame | None:
    """读取可选的市场风控因子 CSV；未提供时关闭 Small Cap 市场门控。"""
    if path is None:
        return None
    frame = pd.read_csv(path, parse_dates=["date"])
    required = {"date", "nhnl", "limit_up_count"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"市场因子文件缺少列: {', '.join(sorted(missing))}")
    return frame.set_index("date")


def main(argv: Sequence[str] | None = None) -> SmallCapStrategy | object:
    """按所选模式运行 Small Cap V3 全市场面板回测或 Backtrader 冒烟回测。"""
    args = parse_args(argv)
    if args.mode == "v51-execution":
        targets_s1 = args.targets_s1 or (
            DEFAULT_OUTPUT_DIR / "v5_panel" / "replay_audit" / "targets_v5_s1.csv"
        )
        targets_s4 = args.targets_s4 or (
            DEFAULT_OUTPUT_DIR / "v5_panel" / "replay_audit" / "targets_v5_s4.csv"
        )
        missing = [str(path) for path in (targets_s1, targets_s4) if not path.is_file()]
        if missing:
            raise SystemExit(
                "v51-execution 缺少目标文件，请先导出 V5 S1/S4 目标或传入 --targets-s1/--targets-s4: "
                + ", ".join(missing)
            )
        output_dir = args.output_dir or (DEFAULT_OUTPUT_DIR / "v5_execution_timing")
        bundle = run_small_cap_v5_execution_timing_research(
            targets_by_sleeve={"V5_S1": targets_s1, "V5_S4": targets_s4},
            reference_dir=args.reference_dir,
            output_dir=output_dir,
            start_date=args.start_date or "2024-01-01",
            end_date=args.end_date or datetime.now().date().isoformat(),
            initial_cash=args.initial_cash,
            minute_dir=args.minute_dir,
            auction_dir=args.auction_dir,
        )
        print("\n=== V5 集合竞价 vs 09:30 首分钟成交 ===")
        print(bundle.comparison.to_string(index=False))
        print("\n=== 09:30 相对集合竞价差异 ===")
        print(bundle.execution_delta.to_string(index=False))
        print(f"\n结果已保存到: {output_dir}")
        return bundle

    if args.mode == "v31-research":
        start_date = args.start_date or DEFAULT_V3_START_DATE
        output_dir = args.output_dir or (DEFAULT_OUTPUT_DIR / "v31_panel")
        params = SmallCapParams(
            tranche_count=int(args.tranche_count),
            stock_num=int(args.stock_num if args.stock_num is not None else 30),
            pool_num=int(args.pool_num),
            min_cap=float(args.min_cap),
            max_cap=float(args.max_cap if args.max_cap is not None else 100.0),
            nikkei_guard=not args.no_nikkei,
            panic_enabled=not args.no_panic,
            panic_pos=float(args.panic_pos),
        )
        costs = SmallCapV3CostConfig(
            stamp_duty_rate=float(args.stamp_duty_rate),
            slippage_rate=float(args.slippage_rate),
            idle_cash_annual_rate=float(args.idle_cash_rate),
        )
        bundle, frozen_diag = run_small_cap_v3_1_vol_low_research(
            start_date=start_date,
            end_date=args.end_date,
            split_date=args.split_date,
            initial_cash=args.initial_cash,
            base_params=params,
            cost_config=costs,
            nikkei_code=args.nikkei_code,
            fetch_nikkei=not args.no_nikkei,
            output_dir=output_dir,
        )
        print(f"V3.1 放量低位二筛横跨 V3/V4/V5 对比区间: {bundle.daily_returns.index.min().date()} ~ {bundle.daily_returns.index.max().date()} ({len(bundle.daily_returns)} 交易日)")
        print("\n=== 冻结名单直接验证（保留24 vs 剔除6）===")
        print(frozen_diag.to_string(index=False))
        print("\n=== 全区间对照 ===")
        print(bundle.comparison.to_string(index=False))
        print("\n=== Dev / OOS 切分对照 ===")
        print(bundle.split_metrics.to_string(index=False))
        print("\n=== 逐年收益对照 ===")
        print(bundle.yearly_returns.to_string(index=False))
        print(f"\n结果已保存到: {output_dir}")
        return bundle

    if args.mode == "v5-research":
        start_date = args.start_date or DEFAULT_V3_START_DATE
        output_dir = args.output_dir or (DEFAULT_OUTPUT_DIR / "v5_panel")
        params = SmallCapParams(
            tranche_count=int(args.tranche_count),
            stock_num=int(args.stock_num if args.stock_num is not None else 30),
            pool_num=int(args.pool_num),
            min_cap=float(args.min_cap),
            max_cap=float(args.max_cap if args.max_cap is not None else 100.0),
            nikkei_guard=not args.no_nikkei,
            panic_enabled=not args.no_panic,
            panic_pos=float(args.panic_pos),
        )
        if args.v31:
            params = small_cap_v3_1_params(params)
        costs = SmallCapV3CostConfig(
            stamp_duty_rate=float(args.stamp_duty_rate),
            slippage_rate=float(args.slippage_rate),
            idle_cash_annual_rate=float(args.idle_cash_rate),
        )
        bundle = run_small_cap_v5_shenwan_research(
            start_date=start_date,
            end_date=args.end_date,
            split_date=args.split_date,
            initial_cash=args.initial_cash,
            base_params=params,
            cost_config=costs,
            nikkei_code=args.nikkei_code,
            fetch_nikkei=not args.no_nikkei,
            output_dir=output_dir,
        )
        print(f"V5 申万宏源质量/价值/红利增强研究区间: {bundle.daily_returns.index.min().date()} ~ {bundle.daily_returns.index.max().date()} ({len(bundle.daily_returns)} 交易日)")
        print("\n=== 全区间对照 ===")
        print(bundle.comparison.to_string(index=False))
        print("\n=== Dev / OOS 切分对照 ===")
        print(bundle.split_metrics.to_string(index=False))
        print("\n=== 逐年收益对照 ===")
        print(bundle.yearly_returns.to_string(index=False))
        print(f"\n结果已保存到: {output_dir}")
        return bundle

    if args.mode == "v4-research":
        start_date = args.start_date or DEFAULT_V3_START_DATE
        output_dir = args.output_dir or (DEFAULT_OUTPUT_DIR / "v4_panel")
        params = SmallCapParams(
            tranche_count=int(args.tranche_count),
            stock_num=int(args.stock_num if args.stock_num is not None else 30),
            pool_num=int(args.pool_num),
            min_cap=float(args.min_cap),
            max_cap=float(args.max_cap if args.max_cap is not None else 100.0),
            nikkei_guard=not args.no_nikkei,
            panic_enabled=not args.no_panic,
            panic_pos=float(args.panic_pos),
        )
        if args.v31:
            params = small_cap_v3_1_params(params)
        costs = SmallCapV3CostConfig(
            stamp_duty_rate=float(args.stamp_duty_rate),
            slippage_rate=float(args.slippage_rate),
            idle_cash_annual_rate=float(args.idle_cash_rate),
        )
        bundle = run_small_cap_v4_timing_research(
            start_date=start_date,
            end_date=args.end_date,
            split_date=args.split_date,
            initial_cash=args.initial_cash,
            base_params=params,
            cost_config=costs,
            nikkei_code=args.nikkei_code,
            fetch_nikkei=not args.no_nikkei,
            output_dir=output_dir,
        )
        print(f"V4 微盘择时研究区间: {bundle.daily_returns.index.min().date()} ~ {bundle.daily_returns.index.max().date()} ({len(bundle.daily_returns)} 交易日)")
        print("\n=== 全区间对照 ===")
        print(bundle.comparison.to_string(index=False))
        print("\n=== Dev / OOS 切分对照 ===")
        print(bundle.split_metrics.to_string(index=False))
        print("\n=== 逐年收益对照 ===")
        print(bundle.yearly_returns.to_string(index=False))
        print(f"\n结果已保存到: {output_dir}")
        return bundle

    if args.mode == "panel":
        start_date = args.start_date or DEFAULT_V3_START_DATE
        output_dir = args.output_dir or (DEFAULT_OUTPUT_DIR / "v3_panel")
        params = SmallCapParams(
            tranche_count=int(args.tranche_count),
            stock_num=int(args.stock_num if args.stock_num is not None else 30),
            pool_num=int(args.pool_num),
            min_cap=float(args.min_cap),
            max_cap=float(args.max_cap if args.max_cap is not None else 100.0),
            nikkei_guard=not args.no_nikkei,
            panic_enabled=not args.no_panic,
            panic_pos=float(args.panic_pos),
        )
        if args.v31:
            params = small_cap_v3_1_params(params)
        costs = SmallCapV3CostConfig(
            stamp_duty_rate=float(args.stamp_duty_rate),
            slippage_rate=float(args.slippage_rate),
            idle_cash_annual_rate=float(args.idle_cash_rate),
        )
        result, ablation_df = run_small_cap_v3_full_market_backtest(
            start_date=start_date,
            end_date=args.end_date,
            initial_cash=args.initial_cash,
            params=params,
            cost_config=costs,
            nikkei_code=args.nikkei_code,
            fetch_nikkei=not args.no_nikkei,
            output_dir=output_dir,
            include_ablation=bool(args.ablation),
        )
        print(f"回测区间: {result.daily_returns.index.min().date()} ~ {result.daily_returns.index.max().date()} ({len(result.daily_returns)} 交易日)")
        print(f"期末资产: {result.final_equity:,.2f} | 恐慌触发: {result.panic_trigger_dates} ({result.panic_active_days} 天) | 止盈次数: {result.take_profit_count}")
        print(ablation_df.to_string(index=False))
        print(f"结果已保存到: {output_dir}")
        return result

    if not args.tushare_token:
        raise ValueError("请传入 --tushare-token 或设置 TUSHARE_TOKEN")
    if args.full_universe and args.codes != DEFAULT_CODES:
        raise ValueError("--full-universe 与自定义 --codes 不能同时使用")

    start_date = args.start_date or DEFAULT_START_DATE
    end_date = args.end_date or (datetime.now().astimezone().date() - timedelta(days=1)).isoformat()
    stock_num = int(args.stock_num if args.stock_num is not None else 3)
    max_cap = float(args.max_cap if args.max_cap is not None else 5_000.0)
    output_dir = args.output_dir or DEFAULT_OUTPUT_DIR

    snapshot_codes = None if args.full_universe else args.codes
    snapshot, price_data = load_small_cap_inputs(
        start_date=start_date,
        end_date=end_date,
        sector_name=args.sector,
        codes=snapshot_codes,
        min_cap=args.min_cap,
        max_cap=max_cap,
        token=args.tushare_token,
        timeout=args.tushare_timeout,
    )
    eligible = snapshot.stocks["code"].tolist()
    snapshots = {snapshot.as_of: snapshot}
    market_factors = load_market_factors(args.market_factors)
    strategy = run_small_cap_backtest(
        price_data,
        snapshots,
        args.initial_cash,
        strategy_params={
            "tranche_count": int(args.tranche_count),
            "stock_num": min(stock_num, len(eligible)),
            "pool_num": args.pool_num,
            "min_cap": args.min_cap,
            "max_cap": max_cap,
            "rebalance_days": args.rebalance_days,
            "market_guard": market_factors is not None,
            "turnover_guard": market_factors is not None,
            "drawdown_guard": False,
            "nikkei_guard": False,
            "panic_enabled": not args.no_panic,
            "panic_pos": float(args.panic_pos),
            "avoid_months": (),
        },
        market_factors=market_factors,
        backtest_start_date=start_date,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    metrics = pd.DataFrame([strategy.evaluation.metrics | strategy.evaluation.scoring])
    metrics.to_csv(output_dir / "performance_metrics.csv", index=False, encoding="utf-8-sig")
    snapshot.stocks.to_csv(output_dir / "universe_snapshot.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(strategy.rebalance_history).to_json(
        output_dir / "rebalance_history.json",
        orient="records",
        force_ascii=False,
        indent=2,
    )
    print(f"股票池快照: {len(snapshot.stocks)} 只，合格标的: {len(eligible)} 只")
    print(f"调仓次数: {len(strategy.rebalance_history)}")
    if strategy.rebalance_history:
        print(f"最后一次调仓: {strategy.rebalance_history[-1]}")
    print(f"期末资产: {strategy.broker.getvalue():,.2f}")
    print(metrics.to_string(index=False))
    print(f"结果已保存到: {output_dir}")
    return strategy


if __name__ == "__main__":
    main()
