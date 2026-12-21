"""Market inputs shared by the paper premarket and the year-end training window."""

from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.attack_husky import r19_deep as deep
from scripts.attack_husky import r17_exit as sell
from scripts.attack_husky import r12_path as path
from scripts.attack_husky import r08_retention as retention
from scripts.attack_husky import r02_volume_model as volume
from scripts.attack_husky_panel import KEY, daily_signals, execution
from scripts.attack_husky_paper_book import shortlist
from scripts.attack_husky.r02_volume_data import ROOT as VOLUME_ROOT
from scripts.attack_husky.r02_volume_data import extra, quote_panel, records
from scripts.prepare_attack_husky import daily, snapshots
from scripts.attack_husky.r02_volume import eligible_panel
from src.atomic_file import atomic_file
from src.datahub.auction_tick_repository import AuctionTickRepository
from src.datahub.duckdb_frames import read_frame
from src.datahub.intraday_windows import execution_bars, execution_windows
from src.datahub.models import DataKind, DataRequest
from src.utils import attack_husky_live as live


def matching(day, symbols):
    tag = day.replace("-", "")
    request = DataRequest(symbols=tuple(sorted(symbols)), start=tag, end=tag, frequency="tick", adjust="none")
    with closing(AuctionTickRepository()) as repo:
        result = repo.query(DataKind.TICK, request)
        if result is None or result.data.empty:
            raise FileNotFoundError(f"Waiting for auction archive {day}")
        return snapshots(result.data).set_index("ts_code", verify_integrity=True)


def market_history(root, year, previous, lookback=30):
    # Immutable annual research partitions stop in 2026. Later dates come from daily raw partitions.
    index = read_frame(live.DEFAULT_RAW_DATA_DIR / "reference/index_000905.SH.duckdb")
    index = index.set_index(pd.to_datetime(index.trade_date)).close.sort_index().loc[:previous]
    index = pd.concat([index[index.index.year < year].tail(100), index[index.index.year == year]])
    if index.index[-1] != pd.Timestamp(previous) or len(index) < 100:
        raise ValueError("Incomplete prior calendar")
    history = records("daily", 2026, index.index)
    history = history.loc[history.index.get_level_values("date").isin(index.index)]
    extras = pd.concat([read_frame(VOLUME_ROOT / f"extra{y}.duckdb") for y in (2025, 2026)])
    history = history.join(extras.set_index(KEY, verify_integrity=True))
    recent = index.index[-lookback:]
    ticks = records("auction", 2026, recent)
    parts = [ticks.loc[ticks.index.get_level_values("date").isin(recent)]]
    additions = []
    for date in index.index.difference(history.index.get_level_values("date")):
        tag = date.strftime("%Y%m%d")
        cache = root / "daily_history" / f"{tag}.parquet"
        if not cache.exists():
            frame = daily(tag).set_index(KEY).join(extra(tag).set_index(KEY), validate="one_to_one")
            with atomic_file(cache) as staged:
                frame.reset_index().to_parquet(staged, index=False)
        frame = pd.read_parquet(cache).set_index(KEY, verify_integrity=True)
        if frame.empty or not (frame.index.get_level_values("date") == date).all():
            raise ValueError(f"Invalid daily history {tag}")
        additions.append(frame)
    history = pd.concat([history, *additions], verify_integrity=True).sort_index()
    for date in recent.difference(parts[0].index.get_level_values("date")):
        cache = root / "auction_history" / f"{date:%Y%m%d}.parquet"
        if not cache.exists():
            symbols = history.index.get_level_values("ts_code").unique()
            quotes = matching(date.date().isoformat(), symbols[symbols.str.endswith((".SH", ".SZ"))])
            with atomic_file(cache) as staged:
                quotes.reset_index().assign(date=date).to_parquet(staged, index=False)
        parts.append(pd.read_parquet(cache).set_index(KEY))
    ticks = pd.concat(parts, verify_integrity=True).sort_index()
    if list(ticks.index.get_level_values("date").unique()) != list(recent):
        raise ValueError("Auction archive disagrees with the closing calendar")
    growth = history.index.get_level_values("ts_code").str.startswith(("688", "30"))
    fallback = np.floor(history.pre_close * np.where(growth, 120, 110) + 0.500001) / 100
    upper = ticks.max57.reindex(history.index).fillna(fallback)
    history["limit_hit"] = (history.close >= upper - 0.0001).astype(float)
    return history, index, ticks


MINUTES_ROOT = Path("data/tick_1m_parquet")


def decision_inputs(signals, ticks):
    result = signals.reset_index()
    result = result.loc[result.ts_code.str.endswith((".SH", ".SZ"))].copy()
    result["star"] = result.ts_code.str.startswith("688")
    result["hits"] = result[["u1", "u2", "u3"]].sum(axis=1)
    result["old_pool"] = result.hits.gt(0) & result.observations.eq(90)
    result["pool"] = result.hits.gt(0) | result.rotation
    for suffix in ("54", "57"):
        matched = ticks["last" + suffix] * ticks["bid_size1" + suffix] * 100
        table = matched.unstack()
        if result.date.max() > table.index[-1]:
            table.loc[result.date.max()] = np.nan
        prior = table.shift().rolling(20).median().stack(future_stack=True)
        result["prior_matched_" + suffix] = prior.reindex(pd.MultiIndex.from_frame(result[KEY])).to_numpy()
    return result


def sell_rows(premarket, ticks, paths, sales, index, models):
    pools = []
    for day, frame in premarket.groupby("date"):
        pool = shortlist(frame, ticks.loc[day].reset_index(), paths.loc[paths.date.eq(day)], models)
        pools.append(pool.drop_duplicates(KEY))
    prior = (
        pd.concat(pools, ignore_index=True).join(ticks[["auction"]], on=KEY).join(sales[["close"]], on=KEY)
    )
    prior["t1_date"] = prior.date.map(index.index.to_series().shift(-1))
    requested = prior[["t1_date", "ts_code"]].rename(columns={"t1_date": "date"})
    bars = execution_bars(MINUTES_ROOT, index.index[-1].year, requested)
    keys = pd.MultiIndex.from_frame(bars.iloc[:: sell.MINUTES][KEY])
    expected = pd.MultiIndex.from_frame(requested.sort_values(KEY))
    if list(keys) != list(expected) or not bars.groupby(KEY).size().eq(sell.MINUTES).all():
        raise ValueError(
            f"Incomplete training minute coverage {len(bars)} bars for {len(expected)} keys, missing {expected.difference(keys)[:3]}"
        )
    daily = sales.reindex(keys)
    sample = sell.sell_features(bars, daily, prior)
    sample["target_pm_vs_am"] = (daily.pm / daily.am - 1).clip(-0.10, 0.10)
    return sample


def training_tail(root, days, models):
    """Rebuild the pending signal at the previous cache boundary and subsequent complete T+1 labels."""
    year = days[-1].year
    history, index, ticks = market_history(root, year, days[-1], lookback=len(days) + 30)
    if not index.loc[days[0] :].index.equals(days):
        raise ValueError("Training index disagrees with exchange calendar")
    if not ticks.last57.groupby(level="date").count().reindex(days).gt(0).all():
        raise ValueError("Missing auction session")
    minute = execution_windows(MINUTES_ROOT, year).set_index(KEY, verify_integrity=True)
    if not minute.bars.groupby(level="date").max().reindex(days).eq(201).all():
        raise ValueError("Incomplete minute archive")
    sales = execution(history, minute, ticks, year)
    signals = daily_signals(history, index, year, volume_study=True).loc[days[0] : days[-2]]

    def panel(cutoff):
        df = quote_panel(signals, ticks, sales, cutoff).reset_index().replace([np.inf, -np.inf], np.nan)
        return eligible_panel(df.sort_values(KEY).reset_index(drop=True))

    current = volume.candidates(panel(57))
    previous = panel(54)
    trajectory = retention.trajectory(current.copy(), previous)
    paths = pd.concat(
        [path.extract((day, tuple(group.ts_code))) for day, group in current.groupby("date")],
        ignore_index=True,
    )
    full = path.join_path(trajectory, paths)
    if not full.ticks.groupby(full.date).count().reindex(days[:-1]).gt(0).all():
        raise ValueError("Missing auction paths")
    sales.loc[sales.fast, "weight"] = 1.0
    labelled = path.path_labels(full, sales, index)
    premarket = decision_inputs(signals, ticks)
    return {
        "volume": volume.volume_labels(current, sales, index),
        "retention": trajectory[KEY + retention.FIELDS].join(retention.outcomes(trajectory, sales, index)),
        "path": labelled[KEY + path.FEATURES + ["end_date", "payoff", "loss", "jump80"]],
        "deep": deep.deep_labels(full, sales, index),
        "sell10": sell_rows(premarket, ticks, paths, sales, index, models),
    }
