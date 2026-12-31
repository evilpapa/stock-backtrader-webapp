"""R35 bounded missing-history recovery for the R33 limit-touch screen."""

import sys

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r02_volume_data import ROOT
from scripts.attack_husky.r04_repair_bars import minute_paths
from scripts.attack_husky.r32_price import DEST as R32
from scripts.attack_husky.r32_price import cents
from scripts.attack_husky.r33_expand import sales
from scripts.attack_husky.r33_universe import FIELDS, TARGETS, prior
from scripts.attack_husky.r34_clock import CLOCKS, OUT, combine
from scripts.attack_husky.r34_route import anchor, dates_for, pool_for
from scripts.attack_husky_panel import KEY, add_quote, history, index_prices
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame


def medians(values, days):
    if not np.array_equal(values.index.get_level_values("date").unique().sort_values(), days):
        raise ValueError("Incomplete auction calendar")
    matrix = values.unstack().reindex(days).shift()
    return matrix.rolling(20, min_periods=15).median(), matrix.rolling(20, min_periods=1).count()


def quote_panel(signals, ticks, cutoff, days):
    f = add_quote(signals, ticks, cutoff)
    q = ticks.reindex(f.index)
    suffix = str(cutoff)
    amounts = ticks["last" + suffix] * ticks["bid_size1" + suffix] * 100
    median, count = medians(amounts, days)
    f["available"] = count.stack(future_stack=True).reindex(f.index)
    f["ratio"] = amounts.reindex(f.index) / median.stack(future_stack=True).reindex(f.index)
    f["reference"] = q["pre_close" + suffix]
    f["matched"] = f.indicative * q["bid_size1" + suffix] * 100
    f["increase"] = f.matched - q.lastbase * q.bid_size1base * 100
    f["gap_floor"] = f.indicative / f.floor - 1
    f["ceiling_bid"] = np.minimum(q["max" + suffix], np.floor(f.reference * 103 + 1e-7) / 100)
    f["direction"] = (-f.gap).clip(lower=0) * f.slope * np.log1p(f.ratio)
    f["hot_gap"] = f.touches * f.gap
    f["sell_pressure"] = f.sell_depth * f.fade
    f["board_sz"] = f.index.get_level_values("ts_code").str.endswith(".SZ")
    f["star"] = f.index.get_level_values("ts_code").str.startswith("688")
    f["limit"] = f.ceiling_bid
    f = f.replace([np.inf, -np.inf], np.nan)
    return f.loc[f.ratio.notna() & f.slope.notna() & f.gap.le(0.03000001) & f.limit.gt(0)].copy()


def predict(data, models):
    data = data.copy()
    for name, booster in models.items():
        data[name] = booster.predict(data[FIELDS], num_threads=3)
    if not np.isfinite(data[list(TARGETS)]).all().all():
        raise ValueError("Nonfinite score")
    data["limit"] = np.minimum(
        data.ceiling_bid, cents(data.indicative * (1 + (data.jump + 0.005).clip(0.02, 0.06)))
    )
    data["payoff"] = data.expected
    data["loss"] = data.risk
    data["slot"] = -35
    return data


def shortlist(data, existing):
    available = data[
        ~pd.MultiIndex.from_frame(data[KEY]).isin(pd.MultiIndex.from_frame(existing[KEY]))
    ].copy()
    ranked = available.sort_values(["date", "expected", "ts_code"], ascending=[True, False, True])
    return pd.concat(
        [ranked[ranked.available.ge(n)].groupby("date").head(5).assign(required=n) for n in (20, 18, 15)],
        ignore_index=True,
    )


def clock_panel(panels, signals, ticks, clock):
    if clock == "mix":
        # gap_relative must use all premarket candidates before validity filtering.
        idx = signals.index
        mixed = combine(panels[57], panels[54], clock)
        gap = pd.Series(index=idx, dtype=float)
        for c, venue in [(54, ".SZ"), (57, ".SH")]:
            t = ticks.reindex(idx[idx.get_level_values("ts_code").str.endswith(venue)])
            gap.loc[t.index] = t["last" + str(c)] / t["pre_close" + str(c)] - 1
        mixed["gap_relative"] = mixed.gap - mixed.date.map(gap.groupby(level="date").median())
        frame = mixed
    else:
        frame = panels[int(clock)]
    return frame


def prepare(year):
    days = index_prices().index
    days = days[(days.year == year) | (days.isin(days[days.year < year][-100:]))]
    dates = dates_for(year)
    daily = history("daily", year, days)
    ticks = history("auction", year, days)
    signals = prior(daily, ticks.max57, days, year).loc[: dates[-2]]
    daily = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY)
    panels = {c: quote_panel(signals, ticks, c, days).reset_index() for c in (54, 57)}
    models = {n: lgb.Booster(model_file=str(R32 / "models" / str(year) / f"{n}.txt")) for n in TARGETS}
    coverage = []
    short = {}
    for clock in CLOCKS:
        frame = clock_panel(panels, signals, ticks, clock)
        f = predict(frame, models)
        if clock != "mix":
            frozen = read_frame(R32 / f"scored{year}_{clock}.duckdb", columns=KEY + list(TARGETS))
            strict = f[f.available.eq(20)]
            pd.testing.assert_frame_equal(
                strict[frozen.columns].reset_index(drop=True), frozen, check_dtype=False, rtol=0, atol=1e-12
            )
        coverage.append(
            pd.DataFrame(
                {
                    "admitted": signals.groupby(level="date").size(),
                    **{f"n{n}": f[f.available.ge(n)].groupby("date").size() for n in (20, 18, 15)},
                }
            )
            .fillna(0)
            .assign(clock=clock)
        )
        entries = shortlist(f, anchor([year], clock))
        entries = entries.join(ticks[["auction", "lots"]], on=KEY).join(daily[["close"]], on=KEY)
        write_frame(OUT / f"top{year}_{clock}.duckdb", entries)
        short[clock] = entries.drop_duplicates(KEY)
        print(year, clock, len(f), len(entries), flush=True)
    with atomic_file_batch(OUT) as batch:
        pd.concat(coverage).to_csv(batch.path(f"coverage{year}.csv"))
    collect_bars(year, dates, short, daily)


def collect_bars(year, dates, short, daily):
    new = pd.concat([f[KEY] for f in short.values()]).drop_duplicates()
    pools = {
        c: pd.concat([pool_for([year], c), f], ignore_index=True).drop_duplicates(KEY)
        for c, f in short.items()
    }
    all_rows = pd.concat([p[KEY] for p in pools.values()]).drop_duplicates()
    parts = []
    for step in range(1, 5):
        req = (all_rows if step == 1 else new).copy()
        req.date = req.date.map(dict(zip(dates[:-step], dates[step:], strict=True)))
        parts.append(req.dropna())
    req = pd.concat(parts).drop_duplicates()
    bars = minute_paths(year, req).sort_values(KEY + ["minute"])
    if not np.array_equal(bars.minute, np.tile(np.arange(229), len(bars) // 229)):
        raise ValueError("Inconsistent grid")
    write_frame(OUT / f"extra_bars{year}.duckdb", bars)
    if year >= 2022:
        for clock, pool in pools.items():
            scores = sales(pool, dates, bars, daily, year)
            write_frame(OUT / f"plus{year}_{clock}.duckdb", scores)
    print(year, "coverage", len(bars) // 229, len(req), flush=True)


if __name__ == "__main__":
    for year_arg in sys.argv[1:]:
        prepare(int(year_arg))
