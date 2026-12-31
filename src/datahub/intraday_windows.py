"""Batch reads of non-adjusted local minute bars for historical execution research."""

from pathlib import Path

import duckdb
import pandas as pd


def _minute_files(root: Path, year: int) -> list[Path]:
    directory = root / f"year={year}"
    # Ignore backup directories and duplicate downloads such as YYYYMMDD(1).parquet.
    files = []
    for partition in sorted(directory.glob("month=[0-9][0-9]/day=[0-9][0-9]")):
        path = partition / f"{year}{partition.parent.name[-2:]}{partition.name[-2:]}.parquet"
        if path.is_file():
            files.append(path)
    annual = directory / f"{year}.parquet"
    if annual.is_file():
        if files:
            raise ValueError(f"Overlapping minute archives in {year}")
        files = [annual]
    return files


def execution_bars(root: Path, year: int, requested: pd.DataFrame) -> pd.DataFrame:
    """Read the requested instrument-days for a causal minute participation replay."""
    files = _minute_files(root, year)
    keys = requested[["date", "ts_code"]].drop_duplicates()
    with duckdb.connect(config={"threads": 6, "memory_limit": "6GB"}) as db:
        db.execute("PRAGMA disable_progress_bar")
        db.register("wanted", keys)
        bars = db.execute(
            """
            SELECT w.date, w.ts_code, substr(b.trade_time::varchar, 12, 5) AS clock,
                   b.close, b.vol, b.amount
            FROM read_parquet(?, hive_partitioning=false) b
            JOIN wanted w ON b.ts_code=w.ts_code AND b.trade_time::date=w.date
            WHERE clock BETWEEN '09:31' AND '11:29' OR clock BETWEEN '13:01' AND '14:50'
            ORDER BY w.date, w.ts_code, clock
        """,
            [[str(p) for p in files]],
        ).df()
    if bars.duplicated(["date", "ts_code", "clock"]).any() or not bars.date.dt.year.eq(year).all():
        raise ValueError(f"Unexpected execution bars in {year}")
    return bars


def execution_windows(root: Path, year: int) -> pd.DataFrame:
    """Aggregate two disjoint participation windows after a 10:00 decision."""
    files = _minute_files(root, year)
    with duckdb.connect(config={"threads": 6, "memory_limit": "8GB"}) as db:
        db.execute("PRAGMA disable_progress_bar")
        frame = db.execute(
            """
            WITH bars AS (
                SELECT ts_code, substr(trade_time::varchar, 1, 10)::date AS date,
                       substr(trade_time::varchar, 12, 5) AS clock, close, low, amount, vol
                FROM read_parquet(?, hive_partitioning=false)
                WHERE clock IN ('09:30', '09:31', '10:00') OR clock BETWEEN '10:02' AND '11:29'
                   OR clock BETWEEN '13:01' AND '14:50'
            )
            SELECT ts_code, date, max(close) FILTER (clock='10:00') AS ten,
                   min(low) FILTER (clock < '10:00' AND vol > 0 AND low > 0) AS early_low,
                   sum(vol) FILTER (clock < '10:00') AS early_volume,
                   sum(amount) FILTER (clock BETWEEN '10:02' AND '11:29') AS am_amount,
                   sum(vol) FILTER (clock BETWEEN '10:02' AND '11:29') AS am_vol,
                   sum(amount) FILTER (clock >= '13:01') AS pm_amount,
                   sum(vol) FILTER (clock >= '13:01') AS pm_vol,
                   count(*) AS bars
            FROM bars GROUP BY ts_code, date
        """,
            [[str(p) for p in files]],
        ).df()
    if frame.bars.gt(201).any() or not frame.date.dt.year.eq(year).all():
        raise ValueError(f"Unexpected minute coverage in {year}")
    return frame
