"""R33 candidate expansion and sell coverage. Original shortlist and clocks stay frozen."""

import argparse
import json
from itertools import pairwise

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from scripts.attack_husky.r04_repair_bars import minute_paths
from scripts.attack_husky.r05_sell import MINUTES, market
from scripts.attack_husky.r10_budget import allocate
from scripts.attack_husky.r17_exit import AUDIT_DIR, load_sell_signals, sell_features
from scripts.attack_husky.r23_batch import add_paths
from scripts.attack_husky.r29_repair import read_pool
from scripts.attack_husky.r32_price import (
    DEST,
    DEV,
    baseline,
    book_for,
    cents,
    lock,
    price,
    run,
)
from scripts.attack_husky_panel import KEY
from src.datahub.duckdb_frames import read_frame, write_frame

GROUPS = ("all", "deep", "floor", "outside")


def choice(stage="price", field="chosen"):
    return json.loads((DEST / f"{stage}.json").read_text())[field]


def select_challengers(f, core, original):
    active = ~pd.MultiIndex.from_frame(f[KEY]).isin(pd.MultiIndex.from_frame(core[KEY]))
    f = (
        f.loc[active & f.expected.gt(0.01)]
        .sort_values(["date", "expected", "ts_code"], ascending=[True, False, True])
        .copy()
    )
    outside = ~pd.MultiIndex.from_frame(f[KEY]).isin(pd.MultiIndex.from_frame(original[KEY]))
    f["slot"] = -21
    f["position"] = 5
    f["payoff"] = f.expected
    f["loss"] = f.risk
    groups = [f, f[f.gap.lt(-0.03000001)], f[f.gap.lt(-0.03000001) & f.gap_floor.le(0.01)], f[outside]]
    return pd.concat(
        [part.groupby("date").head(1).assign(group=key) for key, part in zip(GROUPS, groups, strict=True)],
        ignore_index=True,
    )


def replace_ticket(base, entries, name):
    group, kind = name.split("_")
    new = entries.loc[entries.group.eq(group) & entries.date.isin(base.date)].copy()
    if kind not in ("fixed", "dynamic") or group not in GROUPS:
        raise ValueError(name)
    padding = 0.02 if kind == "fixed" else (new.jump + 0.005).clip(0.02, 0.06)
    new["limit"] = np.minimum(new.ceiling_bid, cents(new.indicative * (1 + padding)))
    keep = ~(base.position.eq(5) & base.date.isin(new.date))
    merged = (
        pd.concat([base.loc[keep], new], ignore_index=True)
        .sort_values(["date", "position"])
        .reset_index(drop=True)
    )
    if len(merged) != len(base) or merged.duplicated(KEY).any():
        raise ValueError("Replacement changed the order count or duplicated an instrument")
    return allocate(merged, "inverse_vol")


def sales(day0, dates, bars, daily, year):
    prior = day0.drop_duplicates(KEY).copy()
    prior["t1_date"] = prior.date.map(dict(pairwise(dates)))
    idx = pd.MultiIndex.from_frame(
        prior[["t1_date", "ts_code"]].rename(columns={"t1_date": "date"})
    ).sort_values()
    prefixes = bars[bars.minute.lt(30)].set_index(KEY)
    prefixes = prefixes.loc[idx].reset_index().sort_values(KEY + ["minute"])
    if not np.array_equal(prefixes.minute, np.tile(np.arange(30), len(idx))):
        raise ValueError("Missing sell10 inputs")
    data = sell_features(prefixes, daily.reindex(idx), prior)
    model = lgb.Booster(model_file=str(AUDIT_DIR / f"sell10_{year}.txt"))
    output = model.predict(data[model.feature_name()], num_threads=3)
    if not np.isfinite(output).all():
        raise ValueError("Invalid sell signals")
    return pd.DataFrame({"forecast": output}, index=idx).reset_index()


def prepare(year):
    dates = benchmark().loc[f"{year}-01-01" : min(f"{year}-12-31", "2026-11-30")].index
    sets = {}
    for cutoff in (54, 57):
        pool = read_pool([year], cutoff)
        core = baseline([year], cutoff)
        f = read_frame(DEST / f"scored{year}_{cutoff}.duckdb")
        entries = select_challengers(f, core, pool)
        write_frame(DEST / f"entries{year}_{cutoff}.duckdb", entries)
        # Frozen rows take precedence for T+1 scoring. Include every branch's new candidate.
        sets[cutoff] = pd.concat([pool, entries], ignore_index=True).drop_duplicates(KEY)
        print(year, cutoff, entries.groupby("group").size().to_dict(), flush=True)
    wanted = pd.concat([part[KEY] for part in sets.values()]).drop_duplicates()
    new = pd.concat(
        [read_frame(DEST / f"entries{year}_{c}.duckdb", columns=KEY) for c in (54, 57)]
    ).drop_duplicates()
    requests = []
    for shift in range(1, 6):
        frame = (wanted if shift == 1 else new).copy()
        frame.date = frame.date.map(dict(zip(dates[:-shift], dates[shift:], strict=True)))
        requests.append(frame.dropna())
    keys = pd.concat(requests).drop_duplicates()
    bars = minute_paths(year, keys).sort_values(KEY + ["minute"])
    if bars.groupby(KEY).size().ne(MINUTES).any():
        raise ValueError("Incomplete minute grid")
    daily = read_frame(ROOT / f"exits{year}.duckdb").set_index(KEY)
    missing = pd.MultiIndex.from_frame(keys).difference(pd.MultiIndex.from_frame(bars[KEY]))
    if len(missing.intersection(daily.index)):
        raise ValueError(f"Unexpected tradable missing paths {missing[:3]}")
    print(year, len(keys), len(missing), "suspended", flush=True)
    write_frame(DEST / f"bars{year}.duckdb", bars)
    if year >= 2022:
        for cutoff, part in sets.items():
            scores = sales(part, dates, bars, daily, year)
            write_frame(DEST / f"sell{year}_{cutoff}.duckdb", scores)


def extended_book(years):
    book = book_for(years)
    for year in years:
        bars = read_frame(DEST / f"bars{year}.duckdb")
        mask = ~pd.MultiIndex.from_frame(bars.iloc[::MINUTES][KEY]).isin(book.paths.keys())
        add_paths(book, bars.loc[np.repeat(mask, MINUTES)])
    return book


def inputs(years, cutoff):
    entries = pd.concat(
        [read_frame(DEST / f"entries{year}_{cutoff}.duckdb") for year in years], ignore_index=True
    )
    fc, efc = load_sell_signals(cutoff=cutoff)
    for year in years:
        if year >= 2022:
            for key, value in (
                read_frame(DEST / f"sell{year}_{cutoff}.duckdb").set_index(KEY).forecast.items()
            ):
                fc.setdefault(key, value)
    return entries, (fc, efc)


def develop():
    book = extended_book(DEV)
    mkt = market(DEV)
    entries, signals = inputs(DEV, 57)
    base = price(baseline(DEV, 57), choice())
    rows = [run(book, base, mkt, signals, "expand", choice())[0]]
    for group in GROUPS:
        for kind in ("fixed", "dynamic"):
            name = f"{group}_{kind}"
            picks = replace_ticket(base, entries, name)
            rows.append(run(book, picks, mkt, signals, "expand", name)[0])
    lock("expand", rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("years", type=int, nargs="*")
    args = parser.parse_args()
    if args.years:
        for y in args.years:
            prepare(y)
    else:
        develop()
