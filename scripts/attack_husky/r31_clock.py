"""Rebuild the early L1 freeze from raw events, never from a later shortlist."""

from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from itertools import pairwise

import pandas as pd
import pyarrow as pa

from scripts.attack_husky.r02_volume_data import benchmark
from scripts.attack_husky.r12_path import snapshot_path
from scripts.attack_husky_panel import CACHE, KEY
from src.datahub import DataRequest
from src.datahub.auction_tick_repository import AuctionTickRepository
from src.datahub.duckdb_frames import read_frame, write_frame

DEST = CACHE / "r29"
CLOCK = 92448000


def frozen(ticks):
    raw = ticks.loc[ticks.md_time.le(CLOCK)]
    latest = (
        raw.loc[raw.md_time.ge(CLOCK - 15000)]
        .sort_values("md_time", kind="stable")
        .drop_duplicates("security_id", keep="last")
    )
    good = latest.loc[
        latest.bid1.eq(latest.ask1)
        & latest.bid1.eq(latest["last"])
        & latest["last"].between(latest["min"], latest["max"])
        & latest["min"].gt(0)
        & latest.bid_size1.eq(latest.ask_size1)
        & latest.bid_size1.gt(0)
        & latest.pre_close.gt(0)
    ]
    cols = ["last", "bid_size1", "bid_size2", "ask_size2", "pre_close", "min", "max", "md_time"]
    quote = good.set_index("security_id")[cols].add_suffix("48").rename_axis("ts_code")
    return quote.join(snapshot_path(raw).set_index("ts_code"), how="outer").reset_index()


def extract(task):
    date, symbols = task
    tag = date.strftime("%Y%m%d")
    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    repo = (
        AuctionTickRepository("data/tick_auction_parquet", storage="parquet")
        if tag <= "20261030"
        else AuctionTickRepository()
    )
    with closing(repo):
        result = repo.query(
            "tick", DataRequest(symbols=symbols, start=tag, end=tag, frequency="tick", adjust="none")
        )
        if result is None or result.data.empty:
            raise ValueError(f"Missing L1 {tag}")
        ticks = result.data
        if tag == "20260731" and ticks["max"].isna().all():
            limits = read_frame(CACHE / "limits20260731.duckdb").set_index("ts_code")
            ticks = ticks.assign(
                min=ticks.security_id.map(limits.down_limit), max=ticks.security_id.map(limits.up_limit)
            )
        data = frozen(ticks)
        if data.last48.count() == 0:
            raise ValueError(f"Invalid L1 {tag}")
        return data.assign(date=date)


def raw_clock():
    days = benchmark().index
    days = days[days <= "2026-11-30"]
    daily = read_frame(CACHE / "daily2026.duckdb", columns=KEY)
    universe = daily[daily.ts_code.str.endswith((".SH", ".SZ"))].groupby("date").ts_code.agg(tuple)
    tasks = [
        (date, universe.loc[prior] if date > pd.Timestamp("2026-10-30") else ())
        for prior, date in pairwise(days)
        if date >= days[days.year == 2025][-20]
    ]
    with ProcessPoolExecutor(5) as workers:
        pieces = []
        for i, frame in enumerate(workers.map(extract, tasks), 1):
            pieces.append(frame)
            if i % 40 == 0:
                print(i, frame.date.iloc[0], len(frame), flush=True)
    data = pd.concat(pieces, ignore_index=True)
    write_frame(DEST / "clock48.duckdb", data)
    print(len(data), data.md_time48.max())


if __name__ == "__main__":
    raw_clock()
