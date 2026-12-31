"""Readme-3 price and coverage diagnostic after locking both development choices."""

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky.r12_path import extract
from scripts.archive.attack_husky.r29_examples import examples
from scripts.attack_husky.r32_price import DEST, price
from scripts.attack_husky.r33_expand import choice, replace_ticket, select_challengers
from scripts.attack_husky.r33_universe import FIELDS, TARGETS, prior, quotes
from scripts.attack_husky_milestone_1 import select_orders
from scripts.attack_husky_panel import KEY, daily_signals
from scripts.attack_husky_paper_book import shortlist
from scripts.attack_husky_year_data import decision_inputs, market_history
from src.atomic_file import atomic_file_batch
from src.utils.attack_husky_live import load_frozen_models


def evaluate():
    cases = examples()
    history, index, ticks = market_history(DEST / "evidence", 2026, "2026-12-28", lookback=65)
    prior_history = history[
        history.index.get_level_values("ts_code").str.startswith(("00", "30", "60", "688"))
    ]
    pre = prior(prior_history, ticks.max57, index.index, 2026).loc["2026-12-15":]
    scores = quotes(pre, ticks, 57).reset_index()
    for name in TARGETS:
        model = lgb.Booster(model_file=str(DEST / "models" / "2026" / f"{name}.txt"))
        scores[name] = model.predict(scores[FIELDS], num_threads=4)
    scores["rank"] = scores.groupby("date").expected.rank(ascending=False, method="min")
    old = daily_signals(history, index, 2026, volume_study=True)
    old = decision_inputs(old.loc["2026-12-15":], ticks)
    models = load_frozen_models()
    rows = []
    for date, sample in cases.groupby("date"):
        signals = old[old.date.eq(date)]
        path = extract((date, tuple(signals.ts_code)))
        pool = shortlist(signals, ticks.loc[date].reset_index(), path, models)
        pool["ceiling_bid"] = pool.limit
        base = select_orders(pool)
        priced = price(base, choice())
        data = scores[scores.date.eq(date)]
        candidates = select_challengers(data, base, pool)
        expanded = replace_ticket(priced, candidates, choice("expand", "best"))
        result = sample.merge(
            data[KEY + ["expected", "rank", "jump", "gap", "ratio", "touches", "fade"]], on=KEY, how="left"
        )
        result["admitted"] = result.ts_code.isin(pre.loc[date].index)
        previous = index.index[index.index < date][-20:]
        observed = ticks.last57.unstack().reindex(index=previous, columns=result.ts_code)
        result["valid_prior_57"] = observed.count().to_numpy()
        result["missing_dates"] = [
            ",".join(previous[observed[code].isna()].strftime("%Y%m%d")) for code in result.ts_code
        ]
        for name, f in [("original", base), ("priced", priced), ("expanded", expanded)]:
            result[name] = result.ts_code.map(f.set_index("ts_code").limit)
        result["open"] = result.ts_code.map(ticks.loc[date].auction)
        result["price_pass"] = result.expanded.gt(result.open)
        rows.append(result)
    out = pd.concat(rows, ignore_index=True)
    if not np.isfinite(out.open).all():
        raise ValueError("Missing local print")
    with atomic_file_batch(DEST) as batch:
        out.to_csv(batch.path("examples.csv"), index=False)
    print(out[["name", "admitted", "rank", "expected", "expanded", "open"]].round(4).to_string(index=False))


if __name__ == "__main__":
    evaluate()
