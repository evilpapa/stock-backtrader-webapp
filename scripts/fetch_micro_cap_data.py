"""拉取微盘股择时复现所需的 Tushare 全市场日频数据，按接口/交易日缓存为 DuckDB（可断点续传）。

    uv run python scripts/fetch_micro_cap_data.py --start 2015-10-01 --end 2026-10-23
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pandas as pd

from src.atomic_file import atomic_file
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import frame_exists, promote_frame, write_frame
from src.datahub.retry import retry_provider_query
from src.utils.datahub_client import DataHubClient

RAW_DIR = Path("data") / "micro_cap_timing_plus" / "raw"
APIS = ["daily", "daily_basic", "moneyflow", "stock_st"]
BULK_QUERY_RETRY_DELAYS = (2, 5, 8, 11, 14)


def fetch_one(client: DataHubClient, api: str, date: str) -> None:
    path = RAW_DIR / api / f"{date}.duckdb"
    if frame_exists(path):
        promote_frame(path)
        return
    try:
        frame = retry_provider_query(
            lambda: client.query(api, trade_date=date), BULK_QUERY_RETRY_DELAYS,
        )
    except Exception:
        print("FAILED", api, date, flush=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_frame(path, frame)


INDEX_CODES = ["000300.SH", "000852.SH", "932000.CSI", "399303.SZ", "000985.CSI", "000905.SH"]


def fetch_daily_dates(client: DataHubClient, start: str, end: str) -> list[str]:
    """Return sorted open dates in the daily partition's YYYYMMDD format."""
    calendar = client.query(
        "trade_cal", exchange="SSE", start_date=start.replace("-", ""),
        end_date=end.replace("-", ""), is_open="1",
    )
    open_dates = calendar.loc[calendar["is_open"].eq(1), "trade_date"].dropna()
    return sorted(open_dates.dt.strftime("%Y%m%d").unique())


def fetch_reference(client: DataHubClient, start: str, end: str) -> None:
    """股票基础信息（上市/退市日期）与对照指数日线。"""
    ref = RAW_DIR.parent / "reference"
    ref.mkdir(parents=True, exist_ok=True)
    basics = [client.query("stock_basic", list_status=s, fields="ts_code,name,list_date,delist_date,market,exchange") for s in "LDP"]
    write_frame(ref / "stock_basic.duckdb", pd.concat(basics))
    for code in INDEX_CODES:
        frame = client.query("index_daily", ts_code=code, start_date=start.replace("-", ""), end_date=end.replace("-", ""))
        write_frame(ref / f"index_{code}.duckdb", frame)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2015-10-01")
    parser.add_argument("--end", default="2026-10-23")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    token = resolve_tushare_token(dotenv_path=Path(".env"))
    if not token:
        raise ValueError("请设置 TUSHARE_TOKEN 环境变量或在 .env 中配置 TUSHARE_TOKEN")
    with closing(DataHubClient(token=token)) as client:
        dates = fetch_daily_dates(client, args.start, args.end)
        with atomic_file(RAW_DIR.parent / "trade_cal.csv") as staged:
            staged.write_text("\n".join(dates), encoding="utf-8")
        fetch_reference(client, args.start, args.end)
        jobs = [(api, d) for d in dates for api in APIS]
        with ThreadPoolExecutor(args.workers) as pool:
            for i, _ in enumerate(pool.map(lambda j: fetch_one(client, *j), jobs)):
                if i % 400 == 0:
                    print(f"{i}/{len(jobs)}", flush=True)
        print("DONE")


if __name__ == "__main__":
    main()
