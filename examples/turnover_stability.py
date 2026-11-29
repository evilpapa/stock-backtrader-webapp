"""量稳换手率选股策略复现（东吴证券 2021-12-07《改进 STR——换手率要比别人稳，也要比自己稳》）。

运行示例：

    .venv/bin/python -m examples.turnover_stability

数据说明：
- 全 A 日频行情、日频估值/换手、ST 列表与行业/基础信息复用本地已缓存的 DataHub DuckDB 数据；
- 沪深 300（000300.SH）与中证 500（000905.SH）历史成分股权重通过 DataHub 按半年分片拉取并缓存到
  ``data/turnover_stability/cache/``，后续运行直接读取本地缓存。
- 复现结果保存在 ``examples/turnover_stability/``。本脚本仅执行离线研究与回测，不会下单。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from src.strategy.turnover_stability import TurnoverStabilityParams, performance
from src.trading.strategies import write_native_weights
from src.utils.turnover_stability_backtest import (
    IN_SAMPLE_END,
    IN_SAMPLE_START,
    OOS_END,
    OOS_START,
    OUTPUT_DIR,
    calculate_turnover_stability,
    write_turnover_stability_results,
)


def _plot_results(
    all_a_evals: dict[str, dict[str, object]],
    long_only_daily: pd.DataFrame,
    csi300_daily: pd.DataFrame | None,
    out: Path,
) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.sans-serif"] = [
        "Noto Sans CJK SC",
        "Noto Sans CJK JP",
        "Sarasa Gothic SC",
        "WenQuanYi Micro Hei",
        "SimHei",
        "DejaVu Sans",
    ]
    plt.rcParams["axes.unicode_minus"] = False

    pub_date = pd.Timestamp("2021-12-07")

    # 图 1：多空对冲净值 + 全 A 纯多头组合 + 沪深 300 组合
    n_rows = 3 if csi300_daily is not None else 2
    fig, axes = plt.subplots(n_rows, 1, figsize=(12, 4.2 * n_rows), sharex=False)
    if n_rows == 2:
        axes = list(axes)

    ls_labels = {
        "turn20": ("Turn20 多空", "#6b7280", 1.3),
        "pct_turn20": ("PctTurn20 多空", "#8b5cf6", 1.3),
        "str": ("STR 多空", "#0f766e", 1.8),
        "scr": ("SCR 多空", "#dc2626", 2.0),
        "pure_scr": ("纯净 SCR 多空", "#2563eb", 1.6),
    }
    ax0 = axes[0]
    for key, (label, color, lw) in ls_labels.items():
        if key not in all_a_evals:
            continue
        dm = all_a_evals[key]["decile_monthly"]["ls"].dropna()
        nav = (1.0 + dm).cumprod()
        ax0.plot(nav.index, nav.values, label=label, color=color, linewidth=lw)
    ax0.axvline(pub_date, color="#111827", linestyle="--", linewidth=1.0, label="研报发布日 (2021-12-07)")
    ax0.set_yscale("log")
    ax0.set_title("全 A 换手率因子族 10 分组多空对冲净值（对数坐标，月频）")
    ax0.legend(loc="upper left", ncol=3, frameon=False)
    ax0.grid(alpha=0.3)

    ax1 = axes[1]
    lo_cols = [
        ("全A_STR_Top10%", "#0f766e", 1.8),
        ("全A_SCR_Top10%", "#dc2626", 1.9),
        ("全A_SCR_Top50", "#ea580c", 1.5),
        ("全A_PureSCR_Top10%", "#2563eb", 1.5),
        ("中证全指", "#6b7280", 1.3),
    ]
    for col, color, lw in lo_cols:
        if col in long_only_daily:
            nav = (1.0 + long_only_daily[col].fillna(0.0)).cumprod()
            ax1.plot(nav.index, nav.values, label=col, color=color, linewidth=lw)
    ax1.axvline(pub_date, color="#111827", linestyle="--", linewidth=1.0)
    ax1.set_yscale("log")
    ax1.set_title("全 A 纯多头月频选股组合 vs 中证全指（含万 0.854 佣金，对数坐标）")
    ax1.legend(loc="upper left", ncol=3, frameon=False)
    ax1.grid(alpha=0.3)

    if csi300_daily is not None:
        ax2 = axes[2]
        for col, color, lw in (
            ("沪深300_Turn20_Top10%", "#6b7280", 1.4),
            ("沪深300_STR_Top10%", "#0f766e", 1.7),
            ("沪深300_SCR_Top10%", "#dc2626", 2.0),
            ("沪深300全收益", "#111827", 1.3),
        ):
            if col in csi300_daily:
                nav = (1.0 + csi300_daily[col].fillna(0.0)).cumprod()
                ax2.plot(nav.index, nav.values, label=col, color=color, linewidth=lw)
        ax2.axvline(pub_date, color="#111827", linestyle="--", linewidth=1.0)
        ax2.set_yscale("log")
        ax2.set_title("沪深 300 成分内 Top10% 月频组合 vs 沪深 300 全收益（研报 4.5 节）")
        ax2.legend(loc="upper left", ncol=4, frameon=False)
        ax2.grid(alpha=0.3)

    fig.tight_layout()
    fig.savefig(out / "nav.png", dpi=130)
    plt.close(fig)

    # 图 2：10 分组年化收益单调性 + 组内收益标准差对比（对应研报图 3 / 图 9）
    fig, (bx1, bx2) = plt.subplots(1, 2, figsize=(13, 5))
    groups = [f"G{g}" for g in range(1, 11)]
    x = np.arange(len(groups))
    width = 0.25
    for offset, key, label, color in (
        (-width, "turn20", "Turn20", "#6b7280"),
        (0.0, "str", "STR", "#0f766e"),
        (width, "scr", "SCR", "#dc2626"),
    ):
        dm = all_a_evals[key]["decile_monthly"][groups]
        ann = [performance(dm[g].dropna(), periods=12)["年化收益"] * 100 for g in groups]
        bx1.bar(x + offset, ann, width=width, label=label, color=color, alpha=0.9)
        disp = all_a_evals[key]["group_dispersion"][groups].to_numpy() * 100
        bx2.plot(x, disp, marker="o", label=label, color=color, linewidth=1.8)

    bx1.set_xticks(x, groups)
    bx1.set_ylabel("年化收益率 (%)")
    bx1.set_title("全区间 10 分组年化收益（G1 多头 → G10 空头）")
    bx1.legend(frameon=False)
    bx1.grid(axis="y", alpha=0.3)

    bx2.set_xticks(x, groups)
    bx2.set_ylabel("下月组内收益横截面标准差均值 (%)")
    bx2.set_title("10 分组组内收益离散度对比（复现研报图 3 / 图 9）")
    bx2.legend(frameon=False)
    bx2.grid(alpha=0.3)

    fig.tight_layout()
    fig.savefig(out / "deciles.png", dpi=130)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="量稳换手率选股策略复现（东吴证券 STR / SCR）")
    parser.add_argument("--data-start", default="2012-10-01")
    parser.add_argument("--start", default=IN_SAMPLE_START)
    parser.add_argument("--end", default=OOS_END)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    parser.add_argument("--skip-param-grid", action="store_true")
    parser.add_argument("--skip-index-universes", action="store_true")
    args = parser.parse_args()

    out = args.output_dir
    print("加载本地行情并运行量稳换手率回测...")
    result = calculate_turnover_stability(
        data_start=args.data_start,
        start_date=args.start,
        end_date=args.end,
        params=TurnoverStabilityParams(),
        full_period_label="全区间(2013-2026)",
        include_index_universes=not args.skip_index_universes,
        include_param_grid=not args.skip_param_grid,
        include_csi300_portfolios=True,
    )
    print("导出结果文件与图表...")
    write_turnover_stability_results(
        result,
        out,
        encoding="utf-8",
        summary_fields={"in_sample": [IN_SAMPLE_START, IN_SAMPLE_END], "post_publication": [OOS_START, OOS_END]},
    )
    for name in ("全A_SCR_Top50", "全A_STR_Top50", "沪深300_SCR_Top10%"):
        if name in result.targets:
            write_native_weights(result.targets[name], out / "trading" / name / "native_weights.csv")
    _plot_results(result.factor_evaluations, result.long_daily, result.csi300_daily, out)

    factor_summary_df = result.tables["factor_summary"]
    perf_df = result.tables["performance_metrics"]
    idx_df = result.tables["index_universe_summary"]
    yearly_str = result.tables["yearly_str"]
    yearly_scr = result.tables["yearly_scr"]
    param_is_df = result.tables["param_sensitivity_is"]
    param_oos_df = result.tables["param_sensitivity_oos"]

    pd.set_option("display.float_format", "{:.4f}".format)
    pd.set_option("display.width", 220)
    pd.set_option("display.max_columns", 30)

    print("\n=== 全 A 因子汇总（IC / RankIC / 多空对冲） ===")
    show_cols = ["因子", "区间", "月度IC均值", "年化ICIR", "月度RankIC均值", "年化RankICIR", "多空年化收益", "多空年化波动", "多空信息比率", "多空月度胜率", "多空最大回撤"]
    print(factor_summary_df[show_cols].to_string(index=False))

    print("\n=== 纯多头组合回测绩效（含万 0.854 佣金） ===")
    print(perf_df.to_string(index=False))

    if not idx_df.empty:
        print("\n=== 沪深 300 / 中证 500 样本空间多空对冲 ===")
        print(idx_df[["样本空间", "因子", "区间", "多空年化收益", "多空年化波动", "多空信息比率", "多空月度胜率", "多空最大回撤"]].to_string(index=False))

    print("\n=== STR 分年度表现（2013-2026） ===")
    print(yearly_str.to_string())
    print("\n=== SCR 分年度表现（2013-2026） ===")
    print(yearly_scr.to_string())

    if not param_is_df.empty:
        print("\n=== SCR 参数敏感性 IR（研报重叠 2013-2021.10） ===")
        print(param_is_df.to_string())
        print("\n=== SCR 参数敏感性 IR（发表后样本外 2021.11-2026.10） ===")
        print(param_oos_df.to_string())


if __name__ == "__main__":
    main()
