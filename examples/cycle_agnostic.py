"""周期无关全天候多资产配置策略回测与消融实验示例。

运行::

    uv run python examples/cycle_agnostic.py --synthetic --mode backtest
    uv run python examples/cycle_agnostic.py --synthetic --mode ablation
    uv run python examples/cycle_agnostic.py --no-synthetic --data-source cache --mode backtest

离线 ``--synthetic`` 模式默认启用，不发起任何网络请求，也不依赖 matplotlib。
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any, Sequence

import pandas as pd
from tabulate import tabulate

from src.risk.cli import add_risk_arguments, risk_config_from_args
from src.utils.cycle_agnostic_backtest import (
    DEFAULT_CYCLE_AGNOSTIC_ASSETS,
    DEFAULT_CYCLE_DAYS,
    DEFAULT_CYCLE_SEED,
    DEFAULT_END_DATE,
    DEFAULT_INITIAL_CASH,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_START_DATE,
    export_cycle_agnostic_targets,
    make_synthetic_cycle_data,
    run_cycle_agnostic_ablation,
    run_cycle_agnostic_backtest,
    slice_price_data,
)
from src.utils.schemas import DataSourceParams


_PERCENT_KEYWORDS = ("收益率", "年化收益", "年化波动", "最大回撤", "胜率", "换手")
_RATIO_KEYWORDS = ("比率", "score")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="运行周期无关全天候多资产配置策略回测与消融实验")
    parser.add_argument(
        "--synthetic",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="使用离线合成多宏观周期行情（默认开启；--no-synthetic 走 DataHub 在线数据源）",
    )
    parser.add_argument("--days", type=int, default=DEFAULT_CYCLE_DAYS, help="合成行情交易日数")
    parser.add_argument("--seed", type=int, default=DEFAULT_CYCLE_SEED, help="合成行情随机种子")
    parser.add_argument(
        "--data-source",
        choices=("tushare", "qmt", "cache"),
        default=os.getenv("DATAHUB_DATA_SOURCE", "tushare"),
        help="通过 DataHub 选择数据源：Tushare、QMT/XtQuant 或本地 DuckDB cache",
    )
    parser.add_argument(
        "--cache-path",
        default=os.getenv("DATAHUB_CACHE_PATH", "data/etf.duckdb"),
        help="cache 模式使用的本地 DuckDB 文件",
    )
    parser.add_argument(
        "--dividend-type",
        choices=("none", "front", "back", "qfq", "hfq"),
        default=os.getenv("DATAHUB_DIVIDEND_TYPE", "front"),
        help="复权口径；cache 模式请使用 none",
    )
    parser.add_argument("--start", default="", help="回测开始日期 YYYY-MM-DD；留空使用默认起点")
    parser.add_argument("--end", default="", help="回测结束日期 YYYY-MM-DD；留空使用默认终点")
    parser.add_argument(
        "--mode",
        choices=("backtest", "ablation", "targets"),
        default="backtest",
        help="backtest=主策略与两类对照；ablation=预登记 9 组消融矩阵；targets=导出标准 execution_targets.csv",
    )
    parser.add_argument(
        "--latest-only",
        action="store_true",
        help="targets 模式下仅导出最近一期调仓目标（适合模拟盘接力）",
    )
    parser.add_argument(
        "--allocator",
        choices=("fixed", "inv_vol", "risk_budget", "hrp"),
        default="risk_budget",
        help="主策略配置器",
    )
    parser.add_argument(
        "--cov-method",
        choices=("sample", "ewma", "ledoit_wolf_cc"),
        default="ledoit_wolf_cc",
        help="主策略协方差估计方法",
    )
    parser.add_argument("--target-vol", type=float, default=0.07, help="组合目标年化波动；<=0 关闭")
    parser.add_argument("--band", type=float, default=0.40, help="相对漂移阈值带（0 < band < 1）")
    parser.add_argument(
        "--trigger-scope",
        choices=("bucket", "asset"),
        default="bucket",
        help="漂移带判定范围：bucket=风险桶级，asset=单标的级",
    )
    parser.add_argument(
        "--rebalance-mode",
        choices=("band", "periodic", "monthly_target_plus_band"),
        default="monthly_target_plus_band",
        help="调仓触发模式",
    )
    parser.add_argument("--lookback-days", type=int, default=126, help="协方差与风险估计回看窗口")
    parser.add_argument("--initial-cash", type=float, default=DEFAULT_INITIAL_CASH, help="初始资金")
    parser.add_argument("--output-dir", default="", help="结果目录；默认按数据源/合成模式分目录保存")
    parser.add_argument("--tushare-token", default=os.getenv("TUSHARE_TOKEN", ""))
    parser.add_argument("--tushare-timeout", type=float, default=float(os.getenv("TUSHARE_TIMEOUT_SECONDS", "30")))
    parser.add_argument("--bigqmt-account-id", default=str(os.getenv("BIGQMT_ACCOUNT_ID", "")), help=argparse.SUPPRESS)
    parser.add_argument("--bigqmt-timeout", type=float, default=None, help=argparse.SUPPRESS)
    add_risk_arguments(parser)
    return parser


def _format_value(column: str, value: Any) -> Any:
    """把指标值转换为控制台友好的展示形式。"""
    if value is None:
        return "-"
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        numeric = float(value)
        if pd.isna(numeric):
            return "-"
        if any(keyword in column for keyword in _PERCENT_KEYWORDS):
            return f"{numeric * 100:.2f}%"
        if any(keyword in column for keyword in _RATIO_KEYWORDS):
            return f"{numeric:.2f}"
        if isinstance(value, float):
            return f"{numeric:.4f}"
        return value
    return value


def _print_table(frame: pd.DataFrame | None, title: str) -> None:
    """打印带中文字段名的绩效/消融表格。"""
    if frame is None or frame.empty:
        print(f"\n{title}: 无数据")
        return
    records = frame.to_dict("records")
    formatted = [
        {column: _format_value(column, record.get(column)) for column in frame.columns}
        for record in records
    ]
    print(f"\n{title}:")
    print(tabulate(formatted, headers="keys", tablefmt="grid", showindex=False))


def parse_data_source_params(args: argparse.Namespace) -> DataSourceParams:
    """把命令行参数转换为 DataHub 数据源参数。"""
    timeout = args.tushare_timeout if args.bigqmt_timeout is None else args.bigqmt_timeout
    return DataSourceParams(
        data_source=args.data_source,
        cache_path=args.cache_path,
        dividend_type=args.dividend_type,
        tushare_token=args.tushare_token,
        tushare_timeout=timeout,
        bigqmt_account_id=args.bigqmt_account_id,
        bigqmt_timeout=timeout,
    )


def run(argv: Sequence[str] | None = None) -> int:
    """执行命令行流程并返回退出码。"""
    args = _build_parser().parse_args(argv)
    risk_config = risk_config_from_args(args)
    data_source_params = parse_data_source_params(args)
    start_date = args.start or DEFAULT_START_DATE
    end_date = args.end or DEFAULT_END_DATE

    if args.synthetic:
        price_data: dict[str, pd.DataFrame] | None = make_synthetic_cycle_data(
            days=int(args.days), seed=int(args.seed), start_date=start_date
        )
        if args.end:
            price_data = slice_price_data(price_data, start_date=None, end_date=end_date)
        first_frame = next(iter(price_data.values()))
        print(
            f"已生成离线合成多周期行情: {len(price_data)} 只 ETF × {len(first_frame)} 交易日 "
            f"({first_frame.index[0].date()} ~ {first_frame.index[-1].date()})"
        )
        active_source_params = None
        source_label = "离线合成多周期行情"
    else:
        price_data = None
        active_source_params = data_source_params
        source_label = f"DataHub/{args.data_source}"
        print(f"行情数据源: {source_label} ({start_date} ~ {end_date})")

    output_dir = (
        Path(args.output_dir)
        if args.output_dir
        else DEFAULT_OUTPUT_DIR / ("synthetic" if args.synthetic else args.data_source)
    )

    if args.mode == "targets":
        target_path = output_dir / "execution_targets.csv"
        targets_df = export_cycle_agnostic_targets(
            target_path,
            assets=DEFAULT_CYCLE_AGNOSTIC_ASSETS,
            start_date=start_date,
            end_date=end_date,
            initial_cash=float(args.initial_cash),
            price_data=price_data,
            data_source_params=active_source_params,
            risk_config=risk_config,
            strategy_kwargs={
                "rebalance_mode": args.rebalance_mode,
                "lookback_days": int(args.lookback_days),
            },
            allocator=args.allocator,
            cov_method=args.cov_method,
            target_vol=args.target_vol if args.target_vol > 0 else None,
            band=float(args.band),
            trigger_scope=args.trigger_scope,
            latest_only=bool(args.latest_only),
        )
        _print_table(targets_df.tail(16), "统一执行目标（最近记录预览）")
        print(f"\n数据源: {source_label}")
        print(f"已导出 {len(targets_df)} 行执行目标至: {target_path}")
        return 0

    if args.mode == "ablation":
        comparison = run_cycle_agnostic_ablation(
            price_data=price_data,
            assets=DEFAULT_CYCLE_AGNOSTIC_ASSETS,
            initial_cash=float(args.initial_cash),
            output_dir=output_dir,
            risk_config=risk_config,
            start_date=start_date,
            end_date=end_date,
            data_source_params=active_source_params,
        )
        _print_table(comparison, "预登记 9 组消融实验对比")
        print(f"\n数据源: {source_label}")
        print(f"结果已保存到: {output_dir}")
        return 0

    strategy_kwargs: dict[str, Any] = {
        "rebalance_mode": args.rebalance_mode,
        "lookback_days": int(args.lookback_days),
    }
    frames = run_cycle_agnostic_backtest(
        assets=DEFAULT_CYCLE_AGNOSTIC_ASSETS,
        start_date=start_date,
        end_date=end_date,
        initial_cash=float(args.initial_cash),
        output_dir=output_dir,
        price_data=price_data,
        data_source_params=active_source_params,
        risk_config=risk_config,
        strategy_kwargs=strategy_kwargs,
        allocator=args.allocator,
        cov_method=args.cov_method,
        target_vol=args.target_vol if args.target_vol > 0 else None,
        band=float(args.band),
        trigger_scope=args.trigger_scope,
    )

    _print_table(frames.metrics, "绩效指标（主策略 / 六类等权持有 / qb 复现）")
    _print_table(frames.segment_metrics, "连续无重置三段切片指标（主策略）")
    if frames.rebalance_history is not None and not frames.rebalance_history.empty:
        print(f"\n调仓次数: {len(frames.rebalance_history)}，成交笔数: {len(frames.trades)}")
    if frames.risk_summary is not None and not frames.risk_summary.empty:
        _print_table(frames.risk_summary, "风控统计")
    if frames.risk_events is not None and not frames.risk_events.empty:
        print(f"\n风控事件 {len(frames.risk_events)} 条，明细见 {output_dir / 'risk_events.csv'}")
    print(f"\n数据源: {source_label}")
    print(f"结果已保存到: {output_dir}")
    return 0


def main() -> None:
    """示例脚本入口。"""
    raise SystemExit(run())


if __name__ == "__main__":
    main()
