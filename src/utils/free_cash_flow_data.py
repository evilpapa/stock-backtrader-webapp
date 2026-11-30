"""自由现金流研究使用的日频行情、财报和参考数据。"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from src.datahub.duckdb_frames import frame_paths, read_frame
from src.strategy.free_cash_flow import build_fundamentals


DATA_DIR = Path("data") / "free_cash_flow"
DAILY_DIR = Path("data") / "micro_cap_timing_plus" / "raw"
BENCHMARKS = {
    "中证现金流全收益": "932365CNY010.CSI",
    "中证现金流": "932365.CSI",
    "300现金流": "932366.CSI",
    "500现金流": "932367.CSI",
    "中证红利全收益": "H00922.CSI",
    "上证50全收益": "H00016.CSI",
    "沪深300全收益": "H00300.CSI",
    "中证500全收益": "H00905.CSI",
    "创业板指全收益": "399606.SZ",
}


def load_daily_table(
    api: str, columns: list[str], start: str, *, daily_dir: Path | None = None,
) -> pd.DataFrame:
    base_dir = DAILY_DIR if daily_dir is None else daily_dir
    start_key = start.replace("-", "")
    files = [path for path in frame_paths(base_dir / api) if path.stem >= start_key]
    if not files:
        raise FileNotFoundError(f"未找到本地日频缓存: {base_dir / api}")
    frames = [read_frame(path, columns=columns) for path in files]
    frame = pd.concat([frame for frame in frames if not frame.empty], ignore_index=True)
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    return frame


def load_panels(start: str) -> dict[str, pd.DataFrame]:
    daily = load_daily_table("daily", ["ts_code", "trade_date", "pct_chg", "amount"], start)
    basic = load_daily_table("daily_basic", ["ts_code", "trade_date", "total_mv", "pb"], start)
    st = load_daily_table("stock_st", ["ts_code", "trade_date"], start)

    def pivot(frame: pd.DataFrame, column: str) -> pd.DataFrame:
        return frame.pivot_table(index="trade_date", columns="ts_code", values=column, aggfunc="last").sort_index()

    returns = pivot(daily, "pct_chg") / 100
    amount = pivot(daily, "amount").reindex(returns.index)
    st["flag"] = 1.0
    return {
        "returns": returns,
        "avg_amount": amount.fillna(0.0).rolling(252, min_periods=20).mean(),
        "total_mv": pivot(basic, "total_mv").reindex(returns.index) * 1e4,
        "pb": pivot(basic, "pb").reindex(returns.index),
        "is_st": pivot(st, "flag").reindex(index=returns.index).notna(),
    }


def load_stock_basic() -> pd.DataFrame:
    basic = read_frame(DATA_DIR / "reference" / "stock_basic.duckdb").drop_duplicates("ts_code").set_index("ts_code")
    basic["list_date"] = pd.to_datetime(basic["list_date"], errors="coerce")
    return basic


def _load_financial_tables() -> dict[str, pd.DataFrame]:
    tables = {}
    for table in ("income", "cashflow", "balancesheet"):
        files = frame_paths(DATA_DIR / "financial" / table)
        tables[table] = pd.concat([read_frame(path) for path in files], ignore_index=True)
    return tables


def load_financials() -> tuple[pd.DataFrame, pd.DataFrame]:
    tables = _load_financial_tables()
    return build_fundamentals(tables["income"], tables["cashflow"], tables["balancesheet"])


def load_financial_report_history() -> dict[str, pd.DataFrame]:
    """保留财报原始披露版本，并统一公告和报告日期。"""
    tables = _load_financial_tables()
    for frame in tables.values():
        for column in ("ann_date", "f_ann_date", "end_date"):
            values = pd.to_datetime(frame[column], errors="coerce")
            frame[column] = values.dt.tz_localize(None) if values.dt.tz is not None else values
    return tables


def financials_as_of(tables: dict[str, pd.DataFrame], cutoff: pd.Timestamp) -> tuple[pd.DataFrame, pd.DataFrame]:
    """先按公告时间选取可见版本，再计算 TTM 和年度数据。"""
    available = {}
    for name, frame in tables.items():
        announcement = frame["ann_date"].fillna(frame["f_ann_date"])
        available[name] = frame[
            announcement.notna() & (announcement <= cutoff)
            & frame["f_ann_date"].notna() & (frame["f_ann_date"] <= cutoff)
        ]
    return build_fundamentals(available["income"], available["cashflow"], available["balancesheet"])


def industry_asof(members: pd.DataFrame, date: pd.Timestamp) -> pd.Series:
    """中信一级行业 point-in-time：in_date <= date < out_date；历史缺失时回退到最新分类。"""
    if (
        pd.api.types.is_datetime64_any_dtype(members["in_date"])
        and pd.api.types.is_datetime64_any_dtype(members["out_date"])
        and members["in_date"].notna().all()
        and members["out_date"].notna().all()
    ):
        normalized = members
    else:
        normalized = members.copy()
        normalized["in_date"] = pd.to_datetime(normalized["in_date"], errors="coerce").fillna(pd.Timestamp("1990-01-01"))
        normalized["out_date"] = pd.to_datetime(normalized["out_date"], errors="coerce").fillna(pd.Timestamp("2099-12-31"))
    active = normalized[
        (normalized["in_date"] <= date) & (normalized["out_date"] > date)
    ].sort_values("in_date").drop_duplicates("ts_code", keep="last")
    latest = normalized.sort_values("in_date").drop_duplicates("ts_code", keep="last")
    return active.set_index("ts_code")["l1_name"].combine_first(latest.set_index("ts_code")["l1_name"])


def market_snapshot(
    panels: dict[str, pd.DataFrame], basic: pd.DataFrame, date: pd.Timestamp, industry: pd.Series,
) -> pd.DataFrame:
    codes = panels["total_mv"].columns
    frame = pd.DataFrame({
        "total_mv": panels["total_mv"].loc[date],
        "pb": panels["pb"].loc[date],
        "avg_amount": panels["avg_amount"].loc[date].reindex(codes),
        "is_st": panels["is_st"].loc[date].reindex(codes, fill_value=False).astype(bool),
    })
    frame = frame[frame["total_mv"].notna()]
    frame["list_date"] = basic.reindex(frame.index)["list_date"]
    frame["industry"] = industry.reindex(frame.index)
    return frame


def load_index(code: str) -> pd.Series:
    frame = read_frame(DATA_DIR / "reference" / f"index_{code}.duckdb")
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    return frame.set_index("trade_date")["close"].sort_index()
