"""Re-run stratified training tickets through the portfolio engine with isolated cash."""

from functools import partial
from types import SimpleNamespace

import numpy as np
import pandas as pd

from scripts.attack_husky.r17_exit import ExtendedMinuteBook
from scripts.attack_husky.r23_batch import RATE, add_paths, schedule
from scripts.attack_husky.r34_route import OUT, market
from scripts.attack_husky.r37_capacity import DEST, proposals
from scripts.attack_husky_execution import simulate
from scripts.attack_husky_panel import KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame


def sample_year(y):
    data = read_frame(DEST / f"labels{y}.duckdb")
    data["status"] = np.select(
        [data.qty.eq(0), data.qty.gt(data.sold)], ["missed", "carry"], default="closed"
    )
    group = ["budget", "status", "star"]
    rows = data.sample(frac=1, random_state=42).groupby(group).head(3)
    exits, _ = market([y])
    _, _, (forecasts, _) = proposals([y], "57")
    keys = pd.MultiIndex.from_arrays([rows.end_date, rows.ts_code])
    book = SimpleNamespace(paths={})
    bars = read_frame(OUT / f"extra_bars{y}.duckdb")
    add_paths(book, bars.loc[pd.MultiIndex.from_frame(bars[KEY]).isin(keys)])
    checks = []
    for i, row in rows.iterrows():
        picks = rows.loc[[i]].assign(budget_fraction=1.0, budget_cap=np.inf)
        idx = pd.Series([1.0, 1.0], index=[row.date, row.end_date])
        plan = ExtendedMinuteBook.plan(
            book, partial(schedule, batch="fee"), picks, idx, forecasts=forecasts, strict=True
        )
        quote = exits.reindex(pd.MultiIndex.from_arrays([[row.end_date], [row.ts_code]], names=KEY))
        equity, log = simulate(
            picks, quote, idx, capital=2 * row.budget, weighted=True, sell_plan=plan, commission_rate=RATE
        )
        buy = log.iloc[0]
        sales = log.iloc[1:]
        if buy.shares != row.qty or sales.shares.sum() != row.sold or plan.missing_keys:
            raise ValueError("Mismatched ticket quantities")
        mark = equity.nav.iloc[-1] - equity.cash.iloc[-1]
        net = equity.nav.iloc[-1] - 2 * row.budget - 0.01 * mark
        error = np.clip(net / row.budget, -0.15, 0.15) - row.reward
        np.testing.assert_allclose([error, sales.fees.sum() - row.sell_costs], [0, 0], atol=1e-8, rtol=0)
        checks.append(
            {
                "date": row.date,
                "ts_code": row.ts_code,
                "budget": row.budget,
                "star": row.star,
                "status": row.status,
                "error": error,
            }
        )
    return checks


if __name__ == "__main__":
    result = pd.DataFrame([row for y in range(2021, 2026) for row in sample_year(y)])
    with atomic_file_batch(DEST) as batch:
        result.to_csv(batch.path("audit.csv"), index=False)
    print(len(result), result.error.abs().max(), result.status.value_counts().to_dict())
