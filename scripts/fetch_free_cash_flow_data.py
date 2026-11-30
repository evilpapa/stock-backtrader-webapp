"""拉取自由现金流策略复现所需的 Tushare 数据（全部经 DataHub，可断点续传）。

- 日频 daily / daily_basic / stock_st：与微盘择时共用 ``data/micro_cap_timing_plus/raw``，只补缺失交易日；
- 财务三表：按报告期全市场拉取，保存到 ``data/free_cash_flow/financial/{table}/{period}.duckdb``；
- 参考数据：中信行业成分（含历史）、股票基础信息、对照指数日线。

    uv run python -m scripts.fetch_free_cash_flow_data --start 2012-10-01 --end 2026-10-30
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pandas as pd

from scripts.fetch_micro_cap_data import BULK_QUERY_RETRY_DELAYS, fetch_daily_dates, fetch_one
from scripts.fetch_micro_cap_data import RAW_DIR as DAILY_RAW_DIR
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import frame_exists, promote_frame, read_frame, write_frame
from src.datahub.retry import retry_provider_query
from src.utils.datahub_client import DataHubClient

DATA_DIR = Path("data") / "free_cash_flow"
DAILY_APIS = ["daily", "daily_basic", "stock_st"]
KEYS = ["ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "update_flag"]
FIN_FIELDS = {
    "income": KEYS + ["operate_profit", "total_profit", "income_tax", "fin_exp", "int_exp", "ebit", "ebitda", "n_income_attr_p"],
    "cashflow": KEYS + [
        "n_cashflow_act", "c_pay_acq_const_fiolta", "n_recp_disp_fiolta", "depr_fa_coga_dpba",
        "amort_intang_assets", "lt_amort_deferred_exp", "use_right_asset_dep", "free_cashflow",
    ],
    "balancesheet": KEYS + [
        "total_assets", "total_liab", "money_cap", "trad_asset", "total_cur_assets", "inventories", "accounts_receiv",
        "total_hldr_eqy_exc_min_int", "total_hldr_eqy_inc_min_int", "st_borr", "lt_borr", "bond_payable",
        "lease_liab", "non_cur_liab_due_1y",
    ],
}
INDEX_CODES = [
    "932365.CSI", "932365CNY010.CSI", "932366.CSI", "932367.CSI", "H00922.CSI",
    "H00016.CSI", "H00300.CSI", "H00905.CSI", "399606.SZ", "000985.CSI",
]


def fetch_financials(client: DataHubClient, first_period: str, last_period: str) -> None:
    periods = pd.date_range(first_period, last_period, freq="QE").strftime("%Y%m%d")
    for table, fields in FIN_FIELDS.items():
        out = DATA_DIR / "financial" / table
        out.mkdir(parents=True, exist_ok=True)
        for period in periods:
            path = out / f"{period}.duckdb"
            if frame_exists(path):
                promote_frame(path)
                continue
            frame = retry_provider_query(
                lambda: client.financial_period(table, period, fields=fields), BULK_QUERY_RETRY_DELAYS,
            )
            write_frame(path, frame)
            print(table, period, len(frame), flush=True)


def _paged(client: DataHubClient, api: str, **kwargs) -> pd.DataFrame:
    pages, offset = [], 0
    while True:
        page = retry_provider_query(
            lambda: client.query(api, offset=offset, limit=3000, **kwargs), BULK_QUERY_RETRY_DELAYS,
        )
        pages.append(page)
        offset += len(page)
        if len(page) < 3000:
            return pd.concat(pages, ignore_index=True)


def fetch_reference(client: DataHubClient, start: str, end: str) -> None:
    ref = DATA_DIR / "reference"
    ref.mkdir(parents=True, exist_ok=True)
    industry = pd.concat([_paged(client, "ci_index_member", is_new=flag) for flag in "YN"], ignore_index=True)
    write_frame(ref / "citic_member.duckdb", industry)
    # stock_basic 复用微盘择时已缓存的版本（当前 Tushare 退市列表含 T600018 这类无法映射的代码）。
    basic_path = DAILY_RAW_DIR.parent / "reference" / "stock_basic.duckdb"
    if not frame_exists(basic_path):
        basics = [client.query("stock_basic", list_status=s, fields="ts_code,name,list_date,delist_date,market,exchange") for s in "L"]
        basic_path.parent.mkdir(parents=True, exist_ok=True)
        write_frame(basic_path, pd.concat(basics))
    write_frame(ref / "stock_basic.duckdb", read_frame(basic_path))
    for code in INDEX_CODES:
        frame = retry_provider_query(
            lambda: client.query(
                "index_daily", ts_code=code, start_date=start.replace("-", ""), end_date=end.replace("-", ""),
            ),
            BULK_QUERY_RETRY_DELAYS,
        )
        write_frame(ref / f"index_{code}.duckdb", frame)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2012-10-01")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--first-period", default="2006-12-31", help="最早报告期（需覆盖回测起点前 5 个年报）")
    parser.add_argument("--last-period", default="2026-09-30")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    token = resolve_tushare_token(dotenv_path=Path(".env"))
    if not token:
        raise ValueError("请设置 TUSHARE_TOKEN 环境变量或在 .env 中配置 TUSHARE_TOKEN")
    with closing(DataHubClient(token=token)) as client:
        fetch_reference(client, args.start, args.end)
        fetch_financials(client, args.first_period, args.last_period)
        dates = fetch_daily_dates(client, args.start, args.end)
        jobs = [(api, d) for d in dates for api in DAILY_APIS if not frame_exists(DAILY_RAW_DIR / api / f"{d}.duckdb")]
        print("daily jobs", len(jobs), flush=True)
        with ThreadPoolExecutor(args.workers) as pool:
            for i, _ in enumerate(pool.map(lambda j: fetch_one(client, *j), jobs)):
                if i % 300 == 0:
                    print(f"{i}/{len(jobs)}", flush=True)
        print("DONE")


if __name__ == "__main__":
    main()
