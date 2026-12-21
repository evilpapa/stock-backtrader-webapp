"""Second-pass auction panels and a separate ex-post popularity dataset."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import prepare_attack_husky as prior
from scripts.attack_husky_panel import (
    CACHE,
    KEY,
    add_quote,
    daily_signals,
    execution,
    history,
)
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import read_frame, write_frame
from src.strategy.sector_rotation_dual.tushare_loader import TushareSectorRotationLoader
from src.utils.datahub_client import DataHubClient

ROOT = CACHE / "volume"


def benchmark():
    df = read_frame(prior.SOURCE / "reference/index_000905.SH.duckdb")
    df.index = pd.to_datetime(df.trade_date)
    return df.close.sort_index().loc["2019-07-01":"2026-12-16"]


def extra(day):
    def load(api, columns):
        path = prior.SOURCE / "raw" / api / f"{day}.duckdb"
        return read_frame(path, columns=["ts_code", *columns]).set_index("ts_code", verify_integrity=True)

    frame = load("daily", ["vol"]).join(load("daily_basic", ["free_share", "turnover_rate_f", "pe_ttm"]))
    frame["date"] = pd.Timestamp(day)
    return frame.reset_index()


def prepare():
    days = benchmark().index.strftime("%Y%m%d")
    with ProcessPoolExecutor(4) as workers:
        for year in range(2019, 2027):
            out = ROOT / f"extra{year}.duckdb"
            if not out.exists():
                parts = workers.map(extra, [d for d in days if d.startswith(str(year))])
                frame = pd.concat(parts, ignore_index=True)
                write_frame(out, frame)
                print(year, len(frame), flush=True)
        december = [d for d in days if d.startswith("202612")]
        previous = dict(zip(days[1:], days))
        daily = pd.concat(workers.map(prior.daily, december), ignore_index=True)
        auction = pd.concat(
            workers.map(prior.auction, december, [previous[d] for d in december]), ignore_index=True
        )
        write_frame(ROOT / "daily_dec.duckdb", daily)
        write_frame(ROOT / "auction_dec.duckdb", auction)
        print("December coverage", auction.groupby("date")[["auction", "last57", "lastbase"]].count())


def hot_history():
    token = resolve_tushare_token(dotenv_path=Path(".env"))
    with closing(DataHubClient(token=token)) as client:
        loader = TushareSectorRotationLoader(client=client, cache_dir="data/sector_rotation_dual", retries=3)
        hot = loader.hot_rank("ths_hot", "热股", "20230801", "20261216")
    hot["date"] = pd.to_datetime(hot.trade_date)
    hot = hot.loc[hot["rank"].between(1, 100), KEY + ["rank"]].drop_duplicates(KEY)
    print(hot.groupby(hot.date.dt.year).size(), hot.groupby("date").size().describe())
    write_frame(ROOT / "hot.duckdb", hot)


def records(kind, year, days):
    existing = days[days < "2026-12-01"]
    frame = history(kind, year, existing)
    if year == 2026:
        dec = read_frame(ROOT / f"{kind}_dec.duckdb").set_index(KEY, verify_integrity=True)
        frame = pd.concat([frame, dec]).sort_index()
    return frame


def build(year):
    index = benchmark()
    index = pd.concat([index[index.index.year < year].tail(100), index[index.index.year == year]])
    daily = records("daily", year, index.index)
    ticks = records("auction", year, index.index)
    more = pd.concat([read_frame(ROOT / f"extra{y}.duckdb") for y in (year - 1, year)])
    daily = daily.join(more.set_index(KEY, verify_integrity=True))
    # For the pre-auction warm-up, infer the regular board threshold only on historic days.
    codes = daily.index.get_level_values("ts_code")
    dates = daily.index.get_level_values("date")
    growth = codes.str.startswith("688") | (codes.str.startswith("30") & (dates >= "2020-08-24"))
    fallback = np.floor(daily.pre_close * np.where(growth, 120, 110) + 0.500001) / 100
    upper = ticks.max57.reindex(daily.index).fillna(fallback)
    daily["limit_hit"] = (daily.close >= upper - 0.0001).astype(float)
    signals = daily_signals(daily, index, year, volume_study=True)
    minute = history("minute", year, index.index)
    sales = execution(daily, minute, ticks, year)
    write_frame(ROOT / f"exits{year}.duckdb", sales.reset_index())
    for cutoff in [57, 54]:
        data = quote_panel(signals, ticks, sales, cutoff)
        if ((data.auction - data.open).abs() > 0.005).any():
            print("check auction mismatches", year, ((data.auction - data.open).abs() > 0.005).sum())
        # Final opening and volume remain outcomes only. Keep missing executions for replay.
        write_frame(
            ROOT / f"panel{year}_{cutoff}.duckdb", data.reset_index().replace([np.inf, -np.inf], np.nan)
        )
        print(year, cutoff, len(data), data.ratio.count(), flush=True)


def quote_panel(signals, ticks, sales, cutoff):
    suffix = str(cutoff)
    data = add_quote(signals, ticks, cutoff)
    quote = ticks.reindex(data.index)
    data["reference"] = quote["pre_close" + suffix]
    data["ceiling"] = quote["max" + suffix]
    data["matched"] = quote["bid_size1" + suffix] * data.indicative * 100
    data["increase"] = data.matched - quote.lastbase * quote.bid_size1base * 100
    data["base_gap"] = quote.lastbase / data.reference - 1
    data["free_intensity"] = data.matched / (data.free_cap * 10000)
    data["typical_intensity"] = data.matched / (data.amount20 * 1000)
    data["gap_floor"] = data.indicative / data.floor - 1
    data["demand"] = data.matched * data.pressure
    data["buy_recovery"] = data.slope * data.intensity
    data["hits"] = data[["u1", "u2", "u3"]].sum(axis=1)
    data = data.join(quote[["auction", "lots"]]).join(sales[["close", "open"]])
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=["prepare", "panel", "hot"])
    parser.add_argument("years", nargs="*", type=int)
    args = parser.parse_args()
    if args.step == "prepare":
        prepare()
    elif args.step == "hot":
        hot_history()
    else:
        for year in args.years or range(2020, 2027):
            build(year)
