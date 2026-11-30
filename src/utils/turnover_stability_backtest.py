"""Shared data, backtest and CSV export for the turnover-stability research."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import frame_exists, frame_paths, read_frame, write_frame
from src.strategy.turnover_stability import (
    ALL_FACTOR_NAMES,
    FACTOR_NAMES,
    TurnoverStabilityParams,
    backtest_weights,
    compute_cross_section_factors,
    evaluate_factor_monthly,
    month_end_dates,
    performance,
    precompute_pct_turn_base,
    select_equal_weight,
    summarize_factor,
    yearly_factor_table,
)
from src.strategy_evaluation import summarize_research_returns
from src.utils.free_cash_flow_data import industry_asof

DAILY_DIR = Path("data") / "micro_cap_timing_plus" / "raw"
REF_DIR = Path("data") / "free_cash_flow" / "reference"
CACHE_DIR = Path("data") / "turnover_stability" / "cache"
OUTPUT_DIR = Path("examples") / "turnover_stability"

IN_SAMPLE_START = "2013-01-01"
IN_SAMPLE_END = "2021-10-31"
OOS_START = "2021-11-01"
OOS_END = "2026-10-30"

BENCHMARKS = {
    "中证全指": "000985.CSI",
    "沪深300全收益": "H00300.CSI",
    "中证500全收益": "H00905.CSI",
}

PARAM_K_GRID = (10, 20, 30, 40, 60)
PARAM_X_GRID = (20, 30, 40, 50, 60)


# ---------------------------------------------------------------------------
# 数据加载（复用本地缓存 + DataHub 扩展查询缓存）
# ---------------------------------------------------------------------------


def _load_daily_table(api: str, columns: list[str], start: str) -> pd.DataFrame:
    start_key = start.replace("-", "")
    files = [path for path in frame_paths(DAILY_DIR / api) if path.stem >= start_key]
    if not files:
        raise FileNotFoundError(f"未找到本地日频缓存: {DAILY_DIR / api}")
    frames = [read_frame(path, columns=columns) for path in files]
    frame = pd.concat([f for f in frames if not f.empty], ignore_index=True)
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    return frame


def load_market_panels(data_start: str) -> dict[str, pd.DataFrame]:
    daily = _load_daily_table("daily", ["ts_code", "trade_date", "pct_chg"], data_start)
    basic = _load_daily_table(
        "daily_basic",
        ["ts_code", "trade_date", "turnover_rate", "total_mv", "pb", "pe_ttm"],
        data_start,
    )
    st = _load_daily_table("stock_st", ["ts_code", "trade_date"], data_start)

    def pivot(frame: pd.DataFrame, col: str) -> pd.DataFrame:
        return frame.pivot_table(index="trade_date", columns="ts_code", values=col, aggfunc="last").sort_index()

    returns = pivot(daily, "pct_chg") / 100.0
    idx = returns.index
    cols = returns.columns
    st["flag"] = 1.0

    return {
        "returns": returns,
        "turnover": pivot(basic, "turnover_rate").reindex(index=idx, columns=cols),
        "total_mv": pivot(basic, "total_mv").reindex(index=idx, columns=cols) * 1e4,  # 万元 -> 元
        "pb": pivot(basic, "pb").reindex(index=idx, columns=cols),
        "pe_ttm": pivot(basic, "pe_ttm").reindex(index=idx, columns=cols),
        "is_st": pivot(st, "flag").reindex(index=idx, columns=cols).notna(),
    }


def load_reference() -> tuple[pd.Series, pd.DataFrame]:
    basic = read_frame(REF_DIR / "stock_basic.duckdb").drop_duplicates("ts_code").set_index("ts_code")
    list_date = pd.to_datetime(basic["list_date"], errors="coerce")
    members = read_frame(REF_DIR / "citic_member.duckdb")
    members["in_date"] = pd.to_datetime(members["in_date"], errors="coerce").fillna(pd.Timestamp("1990-01-01"))
    members["out_date"] = pd.to_datetime(members["out_date"], errors="coerce").fillna(pd.Timestamp("2099-12-31"))
    return list_date, members


def load_benchmark_returns(trading_days: pd.DatetimeIndex) -> pd.DataFrame:
    series = {}
    for name, code in BENCHMARKS.items():
        frame = read_frame(REF_DIR / f"index_{code}.duckdb")
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        close = frame.set_index("trade_date")["close"].sort_index()
        series[name] = close.reindex(trading_days).pct_change(fill_method=None)
    return pd.DataFrame(series, index=trading_days)


def load_index_weights(index_code: str, start_year: int = 2012, end_year: int = 2026) -> pd.DataFrame:
    """读取/拉取指数历史成分权重（严格经 DataHub，按半年分片避免单次行数截断）。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / f"index_weight_{index_code}.duckdb"
    if frame_exists(path):
        df = read_frame(path)
        df["trade_date"] = pd.to_datetime(df["trade_date"])
        return df

    from src.utils.datahub_client import DataHubClient

    chunks: list[pd.DataFrame] = []
    with closing(DataHubClient(token=os.environ.get("TUSHARE_TOKEN"))) as client:
        for year in range(start_year, end_year + 1):
            for start_suffix, end_suffix in (("0101", "0630"), ("0701", "1231")):
                part = client.query(
                    "index_weight",
                    index_code=index_code,
                    start_date=f"{year}{start_suffix}",
                    end_date=f"{year}{end_suffix}",
                )
                if part is not None and not part.empty:
                    chunks.append(part[["index_code", "con_code", "trade_date", "weight"]])
    if not chunks:
        raise RuntimeError(f"DataHub 未返回 {index_code} 历史成分权重")
    df = pd.concat(chunks, ignore_index=True).drop_duplicates(["con_code", "trade_date"])
    write_frame(path, df)
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    return df


def index_constituents_asof(weights: pd.DataFrame, date: pd.Timestamp) -> list[str]:
    """返回 ``<= date`` 最近一期公布的指数成分股代码列表（无前视偏差）。"""
    avail = weights[weights["trade_date"] <= date]
    if avail.empty:
        return []
    snap_date = avail["trade_date"].max()
    return avail.loc[avail["trade_date"] == snap_date, "con_code"].dropna().unique().tolist()


# ---------------------------------------------------------------------------
# 回测与评估主流程
# ---------------------------------------------------------------------------


def slice_factor_summary(ev: dict[str, object], start: str, end: str) -> dict[str, float]:
    ic = ev["ic_series"].loc[start:end]
    ric = ev["rank_ic_series"].loc[start:end]
    dm = ev["decile_monthly"].loc[start:end]
    return summarize_factor(ic, ric, dm, g1_turnover=ev["summary"].get("多头月均单边换手", np.nan))


def run_universe_factors(
    rebalance_days: list[pd.Timestamp],
    panels: dict[str, pd.DataFrame],
    list_date: pd.Series,
    members: pd.DataFrame,
    params: TurnoverStabilityParams,
    *,
    universe_fn=None,
    include_pure_scr: bool = False,
) -> dict[str, dict[pd.Timestamp, pd.Series]]:
    names = ALL_FACTOR_NAMES if include_pure_scr else FACTOR_NAMES
    factors: dict[str, dict[pd.Timestamp, pd.Series]] = {name: {} for name in names}
    precomp = precompute_pct_turn_base(
        panels["turnover"],
        x_window=params.x_window,
        min_base_ratio=params.min_base_ratio,
    )
    for day in rebalance_days:
        codes = universe_fn(day) if universe_fn is not None else None
        ind = industry_asof(members, day) if include_pure_scr else None
        cs = compute_cross_section_factors(
            day,
            turnover=panels["turnover"],
            total_mv=panels["total_mv"].loc[day],
            is_st=panels["is_st"].loc[day],
            list_date=list_date,
            params=params,
            universe_codes=codes,
            pct_turn_base_mean=precomp,
            returns=panels["returns"] if include_pure_scr else None,
            pb=panels["pb"].loc[day] if include_pure_scr else None,
            pe_ttm=panels["pe_ttm"].loc[day] if include_pure_scr else None,
            industry=ind,
            include_pure_scr=include_pure_scr,
        )
        if cs.empty:
            continue
        for name in names:
            if name in cs:
                factors[name][day] = cs[name].dropna()
    return factors


def run_param_sensitivity(
    rebalance_days: list[pd.Timestamp],
    panels: dict[str, pd.DataFrame],
    list_date: pd.Series,
    base_params: TurnoverStabilityParams,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """复现研报表 9：不同 (K, X) 参数组合下 SCR 因子 10 分组多空信息比率（样本内 & 发表后样本外）。"""
    from src.strategy.turnover_stability import (
        decile_groups,
        eligible_universe,
        neutralize_by_size,
        period_forward_returns,
    )

    grid_is = pd.DataFrame(index=PARAM_K_GRID, columns=PARAM_X_GRID, dtype=float)
    grid_oos = pd.DataFrame(index=PARAM_K_GRID, columns=PARAM_X_GRID, dtype=float)
    grid_is.index.name = grid_oos.index.name = "K"

    clean_turn = panels["turnover"].astype(float).where(lambda df: df > 0)
    # 预先按月底截面计算有效股票池与下月收益，避免在 25 组参数网格中重复计算
    pools = {
        day: eligible_universe(
            day,
            turnover_today=panels["turnover"].loc[day],
            total_mv=panels["total_mv"].loc[day],
            is_st=panels["is_st"].loc[day],
            list_date=list_date,
            params=base_params,
        )
        for day in rebalance_days
    }
    fwd_by_pair = {
        (rebalance_days[i], rebalance_days[i + 1]): period_forward_returns(
            panels["returns"], rebalance_days[i], rebalance_days[i + 1]
        )
        for i in range(len(rebalance_days) - 1)
    }

    # 预计算不同窗口的日度滚动标准差与有效天数
    roll_std: dict[int, pd.DataFrame] = {}
    for w in sorted(set(PARAM_K_GRID) | set(PARAM_X_GRID)):
        min_obs = max(2, int(np.ceil(w * base_params.min_cur_ratio)))
        roll_std[w] = clean_turn.rolling(w, min_periods=min_obs).std(ddof=1)

    for k_win in PARAM_K_GRID:
        cur_std_all = roll_std[k_win]
        for x_win in PARAM_X_GRID:
            base_std_all = roll_std[x_win].shift(k_win)
            scr_panel = (cur_std_all / base_std_all.where(base_std_all > 0) - 1.0).loc[rebalance_days]

            ls_rows: dict[pd.Timestamp, float] = {}
            for i in range(len(rebalance_days) - 1):
                day, next_day = rebalance_days[i], rebalance_days[i + 1]
                pool = pools[day]
                if len(pool) < base_params.deciles:
                    continue
                score = neutralize_by_size(
                    scr_panel.loc[day].reindex(pool),
                    panels["total_mv"].loc[day].reindex(pool),
                    mad_scale=base_params.mad_scale,
                ).dropna()
                if len(score) < base_params.deciles:
                    continue
                groups = decile_groups(score, groups=base_params.deciles, ascending=True)
                fwd = fwd_by_pair[(day, next_day)]
                g1 = float(fwd.reindex(groups[0]).dropna().mean())
                g10 = float(fwd.reindex(groups[-1]).dropna().mean())
                if np.isfinite(g1) and np.isfinite(g10) and (1.0 + g10) > 0:
                    ls_rows[next_day] = (1.0 + g1) / (1.0 + g10) - 1.0

            ls_series = pd.Series(ls_rows, dtype=float).sort_index()
            grid_is.loc[k_win, x_win] = performance(ls_series.loc[IN_SAMPLE_START:IN_SAMPLE_END], periods=12)["夏普比率"]
            grid_oos.loc[k_win, x_win] = performance(ls_series.loc[OOS_START:OOS_END], periods=12)["夏普比率"]
    return grid_is, grid_oos


@dataclass
class TurnoverStabilityResult:
    tables: dict[str, pd.DataFrame | pd.Series]
    factor_evaluations: dict[str, dict[str, object]]
    long_daily: pd.DataFrame
    csi300_daily: pd.DataFrame | None
    targets: dict[str, dict[pd.Timestamp, pd.Series]]
    metadata: dict[str, object]

    def report_tables(self) -> Iterator[tuple[str, pd.DataFrame | pd.Series, bool]]:
        omit_index = {"factor_summary", "performance_metrics", "index_universe_summary"}
        optional = {"index_universe_summary", "param_sensitivity_is", "param_sensitivity_oos"}
        for name, table in self.tables.items():
            if name not in optional or not table.empty:
                yield name, table, name not in omit_index

    def export_metadata(self, summary_fields: dict[str, object]) -> dict[str, object]:
        metadata = dict(self.metadata)
        latest_signal_date = metadata.pop("latest_signal_date")
        metadata.update(summary_fields, latest_signal_date=latest_signal_date)
        return metadata


def _portfolio_metrics(
    daily: pd.DataFrame,
    backtests: dict[str, dict[str, pd.Series]],
    periods: tuple[tuple[str, str, str], ...],
) -> list[dict[str, object]]:
    perf_rows: list[dict[str, object]] = []
    for period_name, p_start, p_end in periods:
        sub = daily.loc[p_start:p_end]
        for col in sub.columns:
            metrics_row = summarize_research_returns(sub[col].dropna())
            turn = np.nan
            if col in backtests:
                t_s = backtests[col]["turnover"].loc[p_start:p_end]
                pos = t_s[t_s > 0]
                turn = float(pos.mean() / 2.0) if not pos.empty else 0.0
            perf_rows.append({"组合": col, "区间": period_name, **metrics_row, "月均单边换手": turn})
    return perf_rows


def calculate_turnover_stability(
    *,
    data_start: str,
    start_date: str,
    end_date: str,
    params: TurnoverStabilityParams,
    full_period_label: str,
    include_index_universes: bool,
    include_param_grid: bool,
    include_csi300_portfolios: bool = False,
) -> TurnoverStabilityResult:
    """Compute the report from the shared local snapshots and strategy functions."""
    panels = load_market_panels(data_start)
    list_date, members = load_reference()
    trading_days = panels["returns"].index
    bench_ret = load_benchmark_returns(trading_days)

    signal_start = (pd.Timestamp(start_date) - pd.DateOffset(months=1)).strftime("%Y-%m-01")
    rebalance_days = month_end_dates(trading_days, signal_start, end_date)
    all_a_factors = run_universe_factors(
        rebalance_days,
        panels,
        list_date,
        members,
        params,
        include_pure_scr=True,
    )

    periods = (
        (full_period_label, start_date, end_date),
        ("研报重叠(2013-2021.10)", IN_SAMPLE_START, IN_SAMPLE_END),
        ("发表后样本外(2021.11-2026.10)", OOS_START, OOS_END),
    )
    all_a_evals: dict[str, dict[str, object]] = {}
    factor_rows: list[dict[str, object]] = []
    decile_ann_rows: dict[str, dict[str, float]] = {}
    dispersion_rows: dict[str, pd.Series] = {}

    for name in ALL_FACTOR_NAMES:
        ev = evaluate_factor_monthly(all_a_factors[name], panels["returns"], deciles=params.deciles, commission=0.0)
        all_a_evals[name] = ev
        for period_name, p_start, p_end in periods:
            factor_rows.append({"因子": name, "区间": period_name, **slice_factor_summary(ev, p_start, p_end)})
        dm_full = ev["decile_monthly"].loc[start_date:end_date]
        decile_ann_rows[name] = {
            f"G{g}": performance(dm_full[f"G{g}"].dropna(), periods=12)["年化收益"]
            for g in range(1, params.deciles + 1)
        }
        dispersion_rows[name] = ev["group_dispersion"]

    long_targets: dict[str, dict[pd.Timestamp, pd.Series]] = {
        "全A_Turn20_Top10%": {},
        "全A_STR_Top10%": {},
        "全A_SCR_Top10%": {},
        "全A_PureSCR_Top10%": {},
        "全A_STR_Top50": {},
        "全A_SCR_Top50": {},
        "全A_PureSCR_Top50": {},
    }
    for day in rebalance_days:
        for fac, label in (
            ("turn20", "全A_Turn20_Top10%"),
            ("str", "全A_STR_Top10%"),
            ("scr", "全A_SCR_Top10%"),
            ("pure_scr", "全A_PureSCR_Top10%"),
        ):
            if day in all_a_factors[fac]:
                long_targets[label][day] = select_equal_weight(all_a_factors[fac][day], top_fraction=params.top_fraction)
        for fac, label in (
            ("str", "全A_STR_Top50"),
            ("scr", "全A_SCR_Top50"),
            ("pure_scr", "全A_PureSCR_Top50"),
        ):
            if day in all_a_factors[fac]:
                long_targets[label][day] = select_equal_weight(all_a_factors[fac][day], top_n=params.top_n)

    long_bt = {
        name: backtest_weights(panels["returns"], tgt, commission=params.commission)
        for name, tgt in long_targets.items()
    }
    long_daily = pd.DataFrame({name: r["return"] for name, r in long_bt.items()}).loc[start_date:end_date]
    long_daily = long_daily.join(bench_ret.reindex(long_daily.index))

    perf_rows = _portfolio_metrics(long_daily, long_bt, periods)

    index_summary_rows: list[dict[str, object]] = []
    csi300_daily = None
    csi300_targets: dict[str, dict[pd.Timestamp, pd.Series]] = {}
    if include_index_universes:
        for idx_label, idx_code in (("沪深300", "000300.SH"), ("中证500", "000905.SH")):
            w_df = load_index_weights(idx_code)
            u_factors = run_universe_factors(
                rebalance_days,
                panels,
                list_date,
                members,
                params,
                universe_fn=lambda d, w=w_df: index_constituents_asof(w, d),
                include_pure_scr=False,
            )
            for fac in ("turn20", "str", "scr"):
                ev = evaluate_factor_monthly(u_factors[fac], panels["returns"], deciles=params.deciles, commission=0.0)
                for period_name, p_start, p_end in periods:
                    index_summary_rows.append(
                        {"样本空间": idx_label, "因子": fac, "区间": period_name, **slice_factor_summary(ev, p_start, p_end)}
                    )

            if include_csi300_portfolios and idx_label == "沪深300":
                for fac, label in (
                    ("turn20", "沪深300_Turn20_Top10%"),
                    ("str", "沪深300_STR_Top10%"),
                    ("scr", "沪深300_SCR_Top10%"),
                ):
                    csi300_targets[label] = {
                        day: select_equal_weight(u_factors[fac][day], top_fraction=params.top_fraction)
                        for day in rebalance_days
                        if day in u_factors[fac]
                    }
                csi300_bt = {
                    name: backtest_weights(panels["returns"], tgt, commission=params.commission)
                    for name, tgt in csi300_targets.items()
                }
                csi300_daily = pd.DataFrame({name: r["return"] for name, r in csi300_bt.items()}).loc[start_date:end_date]
                csi300_daily = csi300_daily.join(bench_ret[["沪深300全收益"]].reindex(csi300_daily.index))
                perf_rows.extend(_portfolio_metrics(csi300_daily.drop(columns="沪深300全收益"), csi300_bt, periods))

    param_is_df, param_oos_df = (
        run_param_sensitivity(rebalance_days, panels, list_date, params)
        if include_param_grid
        else (pd.DataFrame(), pd.DataFrame())
    )

    latest_day = max(all_a_factors["scr"])
    latest_scr = all_a_factors["scr"][latest_day].sort_values(ascending=True).head(params.top_n)
    tables = {
        "factor_summary": pd.DataFrame(factor_rows),
        "performance_metrics": pd.DataFrame(perf_rows),
        "decile_annual_returns": pd.DataFrame(decile_ann_rows).T,
        "group_dispersion": pd.DataFrame(dispersion_rows).T,
        "yearly_str": yearly_factor_table(all_a_evals["str"]["decile_monthly"].loc[start_date:end_date]),
        "yearly_scr": yearly_factor_table(all_a_evals["scr"]["decile_monthly"].loc[start_date:end_date]),
        "yearly_pure_scr": yearly_factor_table(all_a_evals["pure_scr"]["decile_monthly"].loc[start_date:end_date]),
        "cumulative_returns": (1.0 + long_daily.fillna(0.0)).cumprod(),
        "index_universe_summary": pd.DataFrame(index_summary_rows),
        "param_sensitivity_is": param_is_df,
        "param_sensitivity_oos": param_oos_df,
        "latest_scr_top50": latest_scr.rename("scr_zscore"),
    }
    metadata = {
        "data_range": {"start": str(trading_days[0].date()), "end": str(trading_days[-1].date())},
        "rebalance_months": len(rebalance_days),
        "commission": params.commission,
        "latest_signal_date": str(latest_day.date()),
    }
    return TurnoverStabilityResult(tables, all_a_evals, long_daily, csi300_daily, long_targets | csi300_targets, metadata)


def write_turnover_stability_results(
    result: TurnoverStabilityResult,
    output_dir: Path,
    *,
    encoding: str,
    summary_fields: dict[str, object],
) -> None:
    metadata = result.export_metadata(summary_fields)
    tables = list(result.report_tables())
    with atomic_file_batch(output_dir) as batch:
        for name, table, include_index in tables:
            if name != "performance_metrics":
                table.to_csv(batch.path(f"{name}.csv"), index=include_index, encoding=encoding)
        for name, table, include_index in tables:
            if name == "performance_metrics":
                table.to_csv(batch.path(f"{name}.csv"), index=include_index, encoding=encoding)
        batch.path("summary.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
