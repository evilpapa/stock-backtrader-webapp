"""Extract minute execution paths for the union of all scheduled T+1 sales."""

import argparse
from itertools import pairwise
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.attack_husky_panel import CACHE, KEY
from scripts.attack_husky.r04_repair import OUT
from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from src.datahub.duckdb_frames import read_frame, write_frame
from src.datahub.intraday_windows import execution_bars


def prepare(year, directory=OUT):
    periods = [year, "2026dec"] if year == 2026 else [year]
    picks = pd.concat(
        [
            read_frame(directory / f"picks{period}_{cutoff}.duckdb", columns=KEY)
            for period in periods
            for cutoff in (54, 57)
        ]
    ).drop_duplicates()
    picks["date"] = picks.date.map(dict(pairwise(benchmark().index)))
    if picks.date.isna().any():
        raise ValueError("Missing scheduled exit day")
    data = minute_paths(year, picks)
    count = data.groupby(KEY).size()
    write_frame(
        directory / f"bars{year}.duckdb", data[KEY + ["minute", "close", "vwap", "cap", "vol", "amount"]]
    )
    print(year, len(picks), len(count), len(data), int(count.eq(229).sum()), flush=True)


def minute_paths(year, picks):
    data = execution_bars(Path("data/tick_1m_parquet"), year, picks)
    ticks = [CACHE / f"auction{year}.duckdb"]
    if year == 2026:
        ticks.append(ROOT / "auction_dec.duckdb")
    floor = (
        pd.concat([read_frame(path, columns=KEY + ["min57"]) for path in ticks])
        .set_index(KEY, verify_integrity=True)
        .min57
    )
    daily = read_frame(ROOT / f"exits{year}.duckdb", columns=KEY + ["pre_close"]).set_index(KEY)
    code = daily.index.get_level_values("ts_code")
    fallback = (
        np.floor(daily.pre_close * np.where(code.str.startswith(("688", "30")), 80, 90) + 0.500001) / 100
    )
    daily["floor"] = floor.reindex(daily.index).fillna(fallback)
    return price_minutes(data, daily)


def price_minutes(data, daily):
    data = data.join(daily, on=KEY)
    data["vwap"] = data.amount / data.vol.where(data.vol > 0)
    valid = data.vwap.gt(data.floor + 0.0001) & np.isfinite(data.vwap)
    data["cap"] = (data.vol.where(valid, 0) // 10000).astype("int32") * 100
    times = pd.date_range("09:31", "11:29", freq="min").append(pd.date_range("13:01", "14:50", freq="min"))
    data["minute"] = data.clock.map(
        dict(zip(times.strftime("%H:%M"), range(len(times)), strict=True))
    ).astype("int16")
    return data[KEY + ["minute", "close", "vwap", "cap", "vol", "amount"]]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("years", type=int, nargs="+")
    for year in parser.parse_args().years:
        prepare(year)
