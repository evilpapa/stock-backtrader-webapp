"""Independent multi-budget auction and T+1 execution targets for fifth-seat comparisons."""

import json
import sys
from itertools import pairwise

import numpy as np
import pandas as pd

from scripts.attack_husky.r05_sell import MINUTES, allocate, market
from scripts.attack_husky.r23_batch import RATE, schedule
from scripts.attack_husky.r34_route import OUT, anchor, signals
from scripts.attack_husky.r36_quote import DEST, predictions, quote
from scripts.attack_husky_execution import fees, order_size, quantities
from scripts.attack_husky_panel import KEY
from src.datahub.duckdb_frames import read_frame, write_frame

BUDGETS = (100000, 500000, 2000000)


def price_choice():
    return json.loads((DEST / "quote.json").read_text())["chosen"]


def proposals(years, clock):
    pred = predictions(years, clock)
    mode = price_choice()
    base = quote(anchor(years, clock), pred, mode)
    frames = []
    fc, efc = signals(years, clock) if max(years) >= 2022 else ({}, {})
    for y in years:
        f = read_frame(OUT / f"top{y}_{clock}.duckdb")
        frames.append(f.loc[f.required.eq(18)])
        if y >= 2022:
            extra = read_frame(OUT / f"plus{y}_{clock}.duckdb").set_index(KEY, verify_integrity=True)
            for k, v in extra.forecast.items():
                fc.setdefault(k, v)
    new = quote(pd.concat(frames, ignore_index=True), pred, mode)
    if not new.groupby("date").size().eq(5).all() or set(base.date) != set(new.date):
        raise ValueError("Incomplete seat panel")
    if pd.concat([base[KEY], new[KEY]]).duplicated().any():
        raise ValueError("Duplicate proposals")
    return base, new, (fc, efc)


def exit_value(row, qty, daily, path, score):
    if not daily.close > 0 or not daily.pre_close > 0:
        return qty * row.auction * 0.99, 0, 0
    close, vwap, capacity, avg = path
    target = schedule(
        qty, daily, close, avg, row.star, batch="fee", hold_day=1, forecast=score, early_forecast=None
    )
    fills = allocate(target, capacity, row.star, holding=qty)
    sold = int(fills.sum())
    if sold > qty or (fills > capacity).any() or (fills < 0).any():
        raise ValueError("Invalid minute fills")
    scale = row.close / daily.pre_close
    gross = fills * vwap * scale * 0.9985
    costs = fees(gross, row.end_date, True, RATE).sum()
    return gross.sum() - costs + (qty - sold) * scale * daily.close * 0.99, sold, costs


def minute_arrays(y, keys):
    raw = read_frame(OUT / f"extra_bars{y}.duckdb")
    return arrays_from_bars(raw, keys)


def arrays_from_bars(raw, keys):
    mask = pd.MultiIndex.from_frame(raw.iloc[::MINUTES][KEY]).isin(keys)
    bars = raw.loc[np.repeat(mask, MINUTES)]
    if not np.array_equal(bars.minute, np.tile(np.arange(MINUTES), len(keys))):
        raise ValueError("Missing or corrupt T+1 grids")

    def matrix(field):
        return bars[field].to_numpy().reshape(-1, MINUTES)

    vol = matrix("vol")
    lag = np.zeros_like(vol)
    lag[:, 1:] = vol[:, :-1] // 10000 * 100
    cap = np.minimum(matrix("cap"), lag).astype(np.int64)
    qty = vol[:, :30].sum(1)
    avg = np.divide(matrix("amount")[:, :30].sum(1), qty, out=np.full(len(qty), np.nan), where=qty > 0)
    index = bars.iloc[::MINUTES][KEY].itertuples(index=False, name=None)
    return dict(
        zip(index, zip(matrix("close"), np.nan_to_num(matrix("vwap")), cap, avg, strict=True), strict=True)
    )


def prepare(y):
    base, new, (fc, _) = proposals([y], "57")
    frame = pd.concat([base[base.position.eq(5)], new], ignore_index=True)
    daily, idx = market([y])
    frame["end_date"] = frame.date.map(dict(pairwise(idx.index)))
    keys = pd.MultiIndex.from_arrays([frame.end_date, frame.ts_code], names=KEY)
    if keys.has_duplicates or frame.end_date.isna().any():
        raise ValueError("Invalid ticket timeline")
    paths = minute_arrays(y, keys)
    quotes = list(daily.reindex(keys).itertuples())
    if y >= 2022 and any(not np.isfinite(fc.get(k, np.nan)) for k in keys):
        raise ValueError("Missing prior sell forecast")
    labels = []
    for budget in BUDGETS:
        wanted = order_size(frame.limit, budget, frame.star, RATE)
        qty = quantities(wanted, frame.auction, frame.limit, frame.lots, 0.15, frame.star).astype(int)
        cost = np.where(qty > 0, frame.auction * qty, 0)
        debit = cost + fees(cost, frame.date, False, RATE)
        outcomes = np.zeros((len(frame), 3))
        for i, (r, k) in enumerate(zip(frame.itertuples(), keys, strict=True)):
            if qty[i]:
                outcomes[i] = exit_value(r, int(qty[i]), quotes[i], paths[k], fc.get(k))
        data = frame.assign(
            budget=budget,
            spent=cost,
            qty=qty,
            sold=outcomes[:, 1],
            sell_costs=outcomes[:, 2],
            utilization=cost / budget,
            unit=np.divide(outcomes[:, 0] - debit, cost, out=np.zeros(len(cost)), where=cost > 0).clip(
                -0.15, 0.15
            ),
            reward=((outcomes[:, 0] - debit) / budget).clip(-0.15, 0.15),
        )
        if not np.isfinite(data[["reward", "utilization", "unit"]]).all().all() or (debit > budget).any():
            raise ValueError("Invalid label")
        labels.append(data)
        print(y, budget, len(data), sum(qty > 0), sum(qty > outcomes[:, 1]), flush=True)
    write_frame(DEST / f"labels{y}.duckdb", pd.concat(labels, ignore_index=True))


if __name__ == "__main__":
    for year in sys.argv[1:]:
        prepare(int(year))
