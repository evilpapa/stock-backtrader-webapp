"""R5. Compare causal minute schedules on identical T+1 lots before reinvesting."""

import argparse
import json
from itertools import pairwise

import numpy as np
import pandas as pd

from scripts.attack_husky_execution import fees, simulate, split
from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r04_repair import OUT, tickets
from scripts.attack_husky.r02_volume_audit import YEARS
from scripts.attack_husky.r02_volume_data import ROOT, benchmark
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

# Index 0 is 09:31, 29 is 10:00, 31 is 10:02, 118 is 11:29, 119 is 13:01.
AM_END = 119
MINUTES = 229
METHODS = ("historical", "rate14", "morning", "early", "route", "take", "early_take")


def schedule(method, qty, quote, close, vwap30, star, forecast=None):
    start = 31
    finish = AM_END
    accelerated = quote.fast
    weight = quote.weight
    if method == "rate14":
        weight = 88 * 1.4 / (88 * 1.4 + 110)
        accelerated = False
    if method in ("route", "take", "buffer", "learned"):
        # 10:00 decision using only the first 30 completed minutes.
        accelerated = (quote.open >= quote.pre_close * 1.02 and close[29] < quote.open) or (
            close[29] < vwap30 and close[29] < quote.open
        )
        weight = 0.35 if close[29] > vwap30 else 0.6
    if method == "learned" and forecast is not None:
        accelerated = forecast < 0
        weight = 0.20
    if method in ("early", "early_take"):
        start, finish = 1, 16
        accelerated = True
    if method == "morning":
        accelerated = True
    morning = qty if accelerated else int(split(qty, weight, star))
    # Submit a cumulative target in board lots. Any backlog remains eligible.
    target = np.zeros(MINUTES, dtype=np.int64)
    target[start:finish] = np.arange(1, finish - start + 1) * (morning // 100) // (finish - start) * 100
    target[finish:AM_END] = morning
    duration = 100 if method in ("buffer", "learned") else 110
    target[AM_END:] = (
        morning + np.minimum(np.arange(1, 111), duration) * ((qty - morning) // 100) // duration * 100
    )
    if method in ("take", "early_take", "buffer", "learned"):
        trigger = np.flatnonzero(close > quote.pre_close * (1.18 if quote.board20 else 1.09))
        if len(trigger):
            target[trigger[0] + 2 :] = qty
    return target


def allocate(target, capacity, star, *, holding=None):
    # Cure a backlog at most up to the volume actually available in this minute.
    used = np.cumsum(capacity)
    complete = used + np.minimum.accumulate(np.minimum(0, target - used))
    fills = np.diff(complete, prepend=0)
    if star:
        # An individual STAR child order and any remaining balance need 200 shares.
        total = target[-1] if holding is None else holding
        sold = 0
        for i in range(len(target)):
            available = min(target[i] - sold, capacity[i])
            if 0 < total - sold - available < 200:
                available = total - sold - 200
            if available < 200:
                available = 0
            fills[i] = available
            sold += available
    return fills


class MinuteBook:
    def __init__(self, years, directory=OUT):
        self.paths = {}
        for year in years:
            bars = read_frame(directory / f"bars{year}.duckdb").sort_values(KEY + ["minute"])
            first = bars.iloc[::MINUTES]
            if not (bars.minute.to_numpy().reshape(-1, MINUTES) == np.arange(MINUTES)).all():
                raise ValueError("Minute grid incomplete")
            if (
                not bars.iloc[MINUTES - 1 :: MINUTES][KEY]
                .reset_index(drop=True)
                .equals(first[KEY].reset_index(drop=True))
            ):
                raise ValueError("Minute grid crossed instrument boundary")

            def matrix(field, frame=bars):
                return frame[field].to_numpy(copy=True).reshape(-1, MINUTES)

            volume = matrix("vol")[:, :30].sum(axis=1)
            amount = matrix("amount")[:, :30].sum(axis=1)
            avg = np.divide(amount, volume, out=np.full(len(volume), np.nan), where=volume > 0)
            paths = zip(matrix("close"), np.nan_to_num(matrix("vwap")), matrix("cap"), avg, strict=True)
            self.paths.update(zip(first[KEY].itertuples(index=False, name=None), paths, strict=True))

    def plan(self, method, picks, index, forecasts=None):
        dates = picks.date.map(dict(pairwise(index.index)))
        scheduled = set(zip(dates, picks.ts_code, strict=True))
        missing = scheduled - self.paths.keys()
        if missing:
            raise ValueError(f"Missing {len(missing)} scheduled paths")
        balances = {}

        def execute(date, lot, quote):
            key = (date, lot.code)
            if key not in scheduled:
                # Unscheduled retry days retain the original two-window exit.
                return None
            close, price, cap, avg = self.paths[key]
            remaining, sold = balances.setdefault(key, (cap.copy(), [0, 0]))
            star = lot.code.startswith("688")
            forecast = forecasts.get(key) if forecasts is not None else None
            target = schedule(method, lot.qty, quote, close, avg, star, forecast)
            fills = allocate(target, remaining, star)
            remaining -= fills
            windows = []
            for side, section in enumerate((slice(0, AM_END), slice(AM_END, None))):
                qty = int(fills[section].sum())
                sold[side] += qty
                vwap = float(fills[section] @ price[section] / qty) if qty else 0.0
                wanted = int(target[AM_END - 1]) if side == 0 else None
                windows.append((("am", "pm")[side], wanted, sold[side], vwap))
            return windows

        return execute


def market(years, dec=False):
    index = benchmark()
    index = index[index.index.year.isin(years)]
    index = index.loc["2026-12-01":] if dec else index.loc[:"2026-11-30"]
    quotes = pd.concat([read_frame(ROOT / f"exits{year}.duckdb") for year in years], ignore_index=True)
    quotes["board20"] = quotes.ts_code.str.startswith(("30", "688"))
    return quotes.set_index(KEY, verify_integrity=True), index


def pick_set(periods, variant, cutoff=57):
    frame = pd.concat(
        [read_frame(OUT / f"picks{period}_{cutoff}.duckdb") for period in periods], ignore_index=True
    )
    return frame.loc[frame.variant.eq(variant)].reset_index(drop=True)


def paired(year):
    from scripts.attack_husky.r02_volume import transactions

    book = MinuteBook([year])
    exits, index = market([year])
    choice = json.loads((OUT / "choice.json").read_text())
    rows = []
    for name in dict.fromkeys([choice["main"], choice["deep"], "blend"]):
        picks = pick_set([year], name)
        _, log = simulate(picks, exits, index, dynamic=True, stale_days=20, count=tickets(name))
        buys = transactions(log)
        buys["date"] = buys.entry.map(dict(pairwise(index.index)))
        buys = buys.join(picks.set_index(KEY).close.rename("mark"), on=["entry", "ts_code"])
        # Paired comparisons measure T+1 recoveries only. No credit for unliquidated stock.
        reference = log[log.side.isin(["am", "pm"])].copy()
        reference["net"] = reference.gross - reference.fees
        net = reference.groupby(["date", "ts_code", "entry"]).net.sum()
        buys = buys.join(net, on=["date", "ts_code", "entry"])
        buys["old"] = buys.net.fillna(0)
        quotes = exits.reindex(pd.MultiIndex.from_frame(buys[KEY])).reset_index(drop=True)
        for method in METHODS:
            proceeds = []
            for lot, quote in zip(buys.itertuples(), quotes.itertuples(), strict=True):
                if not quote.pre_close > 0:
                    proceeds.append((0, 0, lot.shares))
                    continue
                close, price, capacity, avg = book.paths[lot.date, lot.ts_code]
                star = lot.ts_code.startswith("688")
                target = schedule(method, int(lot.shares), quote, close, avg, star)
                filled = allocate(target, capacity, star)
                gross = filled * price * (lot.mark / quote.pre_close) * 0.9985
                proceeds.append((gross[:AM_END].sum(), gross[AM_END:].sum(), lot.shares - filled.sum()))
            sales = pd.DataFrame(proceeds, columns=["am", "pm", "left"])
            total = sales.am + sales.pm - fees(sales.am, buys.date, True) - fees(sales.pm, buys.date, True)
            rows.append(
                {
                    "year": year,
                    "variant": name,
                    "method": method,
                    "filled": len(buys),
                    "increment": ((total - buys.old) / (buys.gross + buys.fees)).mean(),
                    "remaining": int(sales.left.gt(0).sum()),
                    "proceeds": total.sum(),
                    "old": buys.old.sum(),
                }
            )
    with atomic_file_batch(OUT) as batch:
        pd.DataFrame(rows).to_csv(batch.path(f"paired{year}.csv"), index=False)
    print(year, flush=True)


def freeze():
    choice = json.loads((OUT / "choice.json").read_text())
    scores = pd.concat([pd.read_csv(OUT / f"paired{year}.csv") for year in YEARS])
    dev = scores[scores.year.between(2022, 2025)].copy()
    dev["gain"] = dev.increment * dev.filled
    totals = dev.groupby(["variant", "method"])[["gain", "filled"]].sum()
    ranking = (totals.gain / totals.filled).unstack()
    print((ranking * 10000).round(2).to_string())
    choice["sell"] = ranking.loc[choice["main"]].idxmax()
    with atomic_file_batch(OUT) as batch:
        batch.path("frozen.json").write_text(json.dumps(choice))
        scores.to_csv(batch.path("paired.csv"), index=False)
        ranking.to_csv(batch.path("exit_ranking.csv"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["paired", "freeze"])
    parser.add_argument("years", type=int, nargs="*")
    args = parser.parse_args()
    if args.stage == "freeze":
        freeze()
    else:
        for year in args.years or YEARS:
            paired(year)
