"""Materialize historical auction, daily and execution snapshots through DataHub."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path

import pandas as pd
import pyarrow as pa

from src.datahub import DataRequest, create_repository_service
from src.datahub.auction_tick_repository import AuctionTickRepository
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import read_frame, write_frame
from src.datahub.intraday_windows import execution_windows
from src.datahub.models import DataKind
from src.datahub.providers.tushare import TushareProvider
from src.utils.datahub_client import DataHubClient

CACHE = Path("data/attack_husky")
SOURCE = Path("data/micro_cap_timing_plus")


def daily(day):
    def load(api):
        frame = read_frame(SOURCE / "raw" / api / f"{day}.duckdb")
        if not frame.trade_date.eq(day).all():
            raise ValueError(f"Invalid {api} date {day}")
        return frame.set_index("ts_code", verify_integrity=True)

    df = load("daily")[["open", "high", "low", "close", "pre_close", "amount"]].copy()
    df["st"] = df.index.isin(load("stock_st").index)
    df[["turnover_rate", "circ_mv"]] = load("daily_basic")[["turnover_rate", "circ_mv"]]
    flow = load("moneyflow")
    df["large"] = (flow.buy_lg_amount + flow.buy_elg_amount - flow.sell_lg_amount - flow.sell_elg_amount) * 10
    df["net"] = flow.net_mf_amount * 10
    df["date"] = pd.Timestamp(day)
    return df.reset_index()


def snapshots(ticks):
    ordered = ticks.sort_values("md_time", kind="stable")
    final = ordered.loc[(ordered.md_time >= 92500000) & (ordered.open > 0)]
    prices = final.drop_duplicates("security_id").set_index("security_id")
    out = prices[["open", "total_volume_trade", "total_value_trade"]].rename(
        columns={"open": "auction", "total_volume_trade": "lots", "total_value_trade": "value"}
    )
    for suffix, cutoff, earliest in [
        ("base", 92400000, 92330000),
        ("54", 92454000, 92439000),
        ("57", 92457000, 92442000),
    ]:
        latest = ordered.loc[ordered.md_time.between(earliest, cutoff)].drop_duplicates(
            "security_id", keep="last"
        )
        valid = latest.loc[
            (latest.bid1 == latest.ask1)
            & (latest.bid1 == latest["last"])
            & latest["last"].between(latest["min"], latest["max"])
            & (latest["min"] > 0)
            & (latest.bid_size1 == latest.ask_size1)
            & (latest.bid_size1 > 0)
            & (latest.pre_close > 0)
        ].set_index("security_id")
        cols = ["last", "bid_size1", "bid_size2", "ask_size2", "pre_close", "min", "max", "md_time"]
        if suffix == "base":
            cols = cols[:2]
        out = out.join(valid[cols].add_suffix(suffix), how="outer")
    return out.rename_axis("ts_code").reset_index()


def auction(day, previous):
    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    repo = (
        AuctionTickRepository("data/tick_auction_parquet", storage="parquet")
        if day <= "20261030"
        else AuctionTickRepository()
    )
    # Raw November files contain conflicting Beijing quotes. Request only the
    # Shanghai/Shenzhen universe known at the preceding close.
    symbols = ()
    if repo.storage == "csv":
        codes = read_frame(SOURCE / "raw/daily" / f"{previous}.duckdb").ts_code
        symbols = tuple(codes[codes.str.endswith((".SH", ".SZ"))])
    with closing(create_repository_service(repo)) as service:
        ticks = service.get_cached(
            DataKind.TICK, DataRequest(symbols=symbols, start=day, end=day, frequency="tick", adjust="none")
        )
    if ticks is None or ticks.empty:
        raise ValueError(f"Missing auction {day}")
    if day == "20260731" and ticks["max"].isna().all():
        # Both vendor formats store the upper bound in min on this day.
        path = CACHE / f"limits{day}.duckdb"
        if not path.exists():
            token = resolve_tushare_token(dotenv_path=Path(".env"))
            with closing(TushareProvider(token=token)) as provider:
                limits = provider._call("stk_limit", trade_date=day)
            if limits.empty or not limits.trade_date.eq(day).all():
                raise ValueError("Missing Tushare price limits")
            write_frame(path, limits)
        limits = read_frame(path).set_index("ts_code", verify_integrity=True)
        upper = ticks.security_id.map(limits.up_limit)
        lower = ticks.security_id.map(limits.down_limit)
        if not (upper.eq(ticks["min"]) & lower.lt(upper)).all():
            raise ValueError("Price limit cross-check failed")
        ticks = ticks.assign(min=lower, max=upper)
    frame = snapshots(ticks)
    if frame.last57.count() == 0:
        raise ValueError(f"No valid indicative quotes on {day}")
    frame["date"] = pd.Timestamp(day)
    return frame


def prepare(kind, workers, refresh):
    benchmark = read_frame(SOURCE / "reference/index_000905.SH.duckdb")
    days = sorted(benchmark.trade_date.astype(str).loc[lambda d: d.between("20190701", "20261130")])
    if kind == "daily" and (refresh or not (CACHE / "index.duckdb").exists()):
        token = resolve_tushare_token(dotenv_path=Path(".env"))
        with closing(DataHubClient(token=token)) as client:
            online = client.query("index_daily", ts_code="000905.SH", start_date=days[0], end_date=days[-1])
        if sorted(pd.to_datetime(online.trade_date).dt.strftime("%Y%m%d")) != days:
            raise ValueError("Tushare calendar mismatch")
        write_frame(CACHE / "index.duckdb", online)
    with ProcessPoolExecutor(workers) as pool:
        for year in range(2019 if kind == "daily" else 2020, 2027):
            path = CACHE / f"{kind}{year}.duckdb"
            if path.exists() and not refresh:
                continue
            if kind == "minute":
                frame = execution_windows(Path("data/tick_1m_parquet"), year)
            else:
                dates = [d for d in days if d.startswith(str(year))]
                if kind == "daily":
                    parts = pool.map(daily, dates)
                else:
                    previous = dict(zip(days[1:], days))
                    parts = pool.map(auction, dates, [previous[d] for d in dates])
                frame = pd.concat(parts, ignore_index=True)
            print(year, kind, len(frame), flush=True)
            write_frame(path, frame)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=["daily", "auction", "minute"])
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    prepare(args.kind, args.workers, args.refresh)
