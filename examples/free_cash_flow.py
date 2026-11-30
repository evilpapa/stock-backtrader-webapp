"""增强型自由现金流策略复现（国泰海通 2026-10-17 研报）。

先缓存数据（Tushare，经 DataHub）：

    uv run python -m scripts.fetch_free_cash_flow_data
    uv run python -m examples.free_cash_flow

结果保存在 examples/free_cash_flow/。官方指数成分缓存缺失时通过 DataHub 获取，本脚本不会下单。
"""

from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd

from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import frame_exists, read_frame, write_frame
from src.strategy.free_cash_flow import (
    FACTORS,
    FreeCashFlowParams,
    backtest_weights,
    candidate_pool,
    performance,
    quantile_groups,
    rebalance_dates,
    select,
    selection_cutoff,
)
from src.strategy_evaluation import drawdown_from_nav
from src.utils.free_cash_flow_data import (
    BENCHMARKS,
    DATA_DIR,
    industry_asof,
    load_financials,
    load_index,
    load_panels,
    load_stock_basic,
    market_snapshot,
)

OUTPUT_DIR = Path("examples") / "free_cash_flow"


def index_members(code: str) -> pd.DataFrame:
    """中证自由现金流官方成分（Tushare 仅 2024-12 起），缓存到本地。"""
    path = DATA_DIR / "reference" / f"index_weight_{code}.duckdb"
    if not frame_exists(path):
        from src.utils.datahub_client import DataHubClient

        with closing(DataHubClient(token=resolve_tushare_token(dotenv_path=Path(".env")))) as client:
            members = client.query("index_weight", index_code=code, start_date="20130101", end_date="20261231")
        write_frame(path, members)
    frame = read_frame(path)
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    return frame


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="增强型自由现金流策略复现")
    parser.add_argument("--data-start", default="2012-10-01")
    parser.add_argument("--start", default="2014-01-01", help="绩效统计起点")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    args = parser.parse_args()
    params = FreeCashFlowParams()

    panels = load_panels(args.data_start)
    fundamentals, annual = load_financials()
    basic = load_stock_basic()
    members = read_frame(DATA_DIR / "reference" / "citic_member.duckdb")

    trading_days = panels["returns"].index
    dates = [d for d in rebalance_dates(trading_days, "2012-12-01", args.end) if d >= pd.Timestamp("2012-12-01")]
    targets: dict[str, dict[pd.Timestamp, pd.Series]] = {k: {} for k in ("复现指数", "增强-FCF加权", "增强-等权")}
    group_targets: dict[str, dict[pd.Timestamp, pd.Series]] = {}
    holdings_log, pool_sizes = [], {}
    for day in dates:
        # 用上月末数据定样，第二个周五收盘按目标权重调仓（下一交易日起计收益）。
        cutoff = selection_cutoff(trading_days, day)
        market = market_snapshot(panels, basic, cutoff, industry_asof(members, cutoff))
        pool = candidate_pool(cutoff, market, fundamentals, annual, params)
        pool_sizes[day] = len(pool)
        targets["复现指数"][day] = select(pool, "fcf_yield", size=params.size, weighting="fcf", cap=params.weight_cap)
        enhanced = select(pool, "composite", size=params.size, weighting="fcf", cap=params.weight_cap)
        targets["增强-FCF加权"][day] = enhanced
        targets["增强-等权"][day] = select(pool, "composite", size=params.size, weighting="equal", cap=1.0)
        holdings_log.append(pd.DataFrame({
            "date": day, "symbol": enhanced.index, "weight": enhanced.values,
            "industry": pool.loc[enhanced.index, "industry"].values,
        }))
        # 单因子与复合因子 5 组等数量分组（组内等权）；复合因子另做“首组固定 100、剩余四等分”
        for factor in ("fcf_yield", *FACTORS, "composite"):
            for g, idx in enumerate(quantile_groups(pool, factor), start=1):
                group_targets.setdefault(f"{factor}|G{g}", {})[day] = pd.Series(1 / len(idx), index=idx) if len(idx) else pd.Series(dtype=float)
        for g, idx in enumerate(quantile_groups(pool, "composite", first_size=params.size), start=1):
            group_targets.setdefault(f"composite_fixed100|G{g}", {})[day] = pd.Series(1 / len(idx), index=idx) if len(idx) else pd.Series(dtype=float)

    returns = panels["returns"]
    period = slice(args.start, args.end)
    strat = {name: backtest_weights(returns, t, params.commission) for name, t in targets.items()}
    daily = pd.DataFrame({name: r["return"] for name, r in strat.items()}).loc[period]
    bench = pd.DataFrame({name: load_index(code) for name, code in BENCHMARKS.items()}).reindex(daily.index).pct_change(fill_method=None)
    bench.iloc[0] = np.nan
    daily = daily.join(bench)
    daily = daily.loc[daily.index[1]:]  # 首日为基准对齐
    metrics = pd.DataFrame({name: performance(daily[name].dropna()) for name in daily}).T
    metrics["平均单边换手/季"] = pd.Series({name: r["turnover"].loc[period][r["turnover"].loc[period] > 0].mean() / 2 for name, r in strat.items()})
    excess = {
        f"增强-FCF加权 vs {name}": (1 + daily["增强-FCF加权"]).prod() ** (252 / len(daily)) - (1 + daily[name].fillna(0)).prod() ** (252 / len(daily))
        for name in BENCHMARKS
    }
    te = (daily["复现指数"] - daily["中证现金流全收益"]).std() * np.sqrt(252)

    yearly = (1 + daily).groupby(daily.index.year).prod() - 1
    group_rows = {}
    for key, t in group_targets.items():
        factor, g = key.split("|")
        group_rows.setdefault(factor, {})[g] = performance(backtest_weights(returns, t, params.commission)["return"].loc["2013-01-01":args.end])["年化收益"]
    groups = pd.DataFrame(group_rows).T

    # 与官方成分重合度（2024-12 起）
    official = index_members("932365.CSI")
    overlap = {}
    for day, w in targets["复现指数"].items():
        snap = official[(official["trade_date"] > day) & (official["trade_date"] <= day + pd.Timedelta(days=40))]
        if snap.empty:
            continue
        first = snap[snap["trade_date"] == snap["trade_date"].min()]
        overlap[day.date()] = len(set(first["con_code"]) & set(w.index)) / len(first)

    out = args.output_dir
    out.mkdir(parents=True, exist_ok=True)
    from src.trading.strategies import write_native_weights
    for name, native_weights in targets.items():
        write_native_weights(native_weights, out / "trading" / name / "native_weights.csv")
    metrics.to_csv(out / "performance_metrics.csv")
    yearly.to_csv(out / "yearly_returns.csv")
    groups.to_csv(out / "group_annual_returns.csv")
    (1 + daily.fillna(0)).cumprod().to_csv(out / "cumulative_returns.csv")
    pd.concat(holdings_log).to_csv(out / "enhanced_holdings.csv", index=False)
    pd.Series(pool_sizes, name="pool_size").to_csv(out / "pool_size.csv")
    pd.Series(overlap, name="overlap").to_csv(out / "official_overlap.csv")
    _plot(daily, out)

    pd.set_option("display.float_format", "{:.4f}".format)
    pd.set_option("display.width", 200)
    print(metrics)
    print("\n超额年化:", {k: round(v, 4) for k, v in excess.items()})
    print(f"复现指数 vs 中证现金流全收益 跟踪误差: {te:.4f}")
    print("与官方成分重合度:", {str(k): round(v, 2) for k, v in overlap.items()})
    print("\n分组年化（2013 起，组内等权）:\n", groups)
    print("\n年度收益:\n", yearly[["复现指数", "增强-FCF加权", "增强-等权", "中证现金流全收益", "中证红利全收益", "沪深300全收益"]])
    print("\n候选池规模:", {str(k.date()): v for k, v in list(pool_sizes.items())[::8]})


def _plot(daily: pd.DataFrame, out: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.sans-serif"] = ["Noto Sans CJK SC", "Noto Sans CJK JP", "Sarasa Gothic SC", "WenQuanYi Micro Hei", "SimHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    cols = ["增强-FCF加权", "复现指数", "中证现金流全收益", "中证红利全收益", "沪深300全收益"]
    nav = (1 + daily[cols].fillna(0)).cumprod()
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12, 8), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    for col in cols:
        ax1.plot(nav.index, nav[col], label=col, linewidth=2.0 if col == "增强-FCF加权" else 1.2)
    ax1.set_yscale("log")
    ax1.set_title("增强型自由现金流策略 vs 基准（对数坐标）")
    ax1.legend(loc="upper left")
    ax1.grid(alpha=0.3)
    main = nav["增强-FCF加权"]
    ax2.fill_between(main.index, drawdown_from_nav(main), 0, color="tab:red", alpha=0.4)
    ax2.set_title("增强策略回撤")
    ax2.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(out / "nav.png", dpi=120)
    plt.close(fig)


if __name__ == "__main__":
    main()
