"""Post-lock diagnostics on the disclosed December stocks, without model selection."""

import json

import lightgbm as lgb
import pandas as pd

from scripts.attack_husky.r12_path import extract
from scripts.archive.attack_husky.r29_examples import examples
from scripts.attack_husky.r34_route import route
from scripts.attack_husky.r35_history import (
    OUT,
    R32,
    TARGETS,
    predict,
    prior,
    quote_panel,
    shortlist,
)
from scripts.attack_husky.r35_seat import choice, features, replace
from scripts.attack_husky_milestone_1 import select_orders
from scripts.attack_husky_panel import KEY, daily_signals
from scripts.attack_husky_paper_book import shortlist as core
from scripts.attack_husky_year_data import decision_inputs, market_history
from src.atomic_file import atomic_file_batch
from src.utils.attack_husky_live import load_frozen_models


def evaluate():
    winner = json.loads((OUT / "seat.json").read_text())["chosen"]
    history, index, ticks = market_history(R32 / "evidence", 2026, "2026-12-28", lookback=65)
    main = history[history.index.get_level_values("ts_code").str.startswith(("00", "30", "60", "688"))]
    signals = prior(main, ticks.max57, index.index, 2026).loc["2026-12-15":]
    data = quote_panel(signals, ticks, 57, index.index[-65:]).reset_index()
    models = {n: lgb.Booster(model_file=str(R32 / "models" / "2026" / f"{n}.txt")) for n in TARGETS}
    scores = predict(data, models)
    for n in (15, 18, 20):
        scores[f"rank{n}"] = (
            scores.expected.where(scores.available.ge(n))
            .groupby(scores.date)
            .rank(ascending=False, method="min")
        )
    old = decision_inputs(daily_signals(history, index, 2026, volume_study=True).loc["2026-12-15":], ticks)
    edge = lgb.Booster(model_file=str(OUT / "edge2026.txt"))
    models = load_frozen_models()
    rows = []
    for date, sample in examples().groupby("date"):
        subset = old[old.date.eq(date)]
        pool = core(subset, ticks.loc[date].reset_index(), extract((date, tuple(subset.ts_code))), models)
        base = route(select_orders(pool.assign(ceiling_bid=pool.limit)), choice(), "57")
        daily = scores[scores.date.eq(date)]
        top = shortlist(daily, base)
        top["edge"] = edge.predict(features(top)) - edge.predict(features(base[base.position.eq(5)]))[0]
        picks = replace(base, top, winner)
        result = sample.merge(
            daily[KEY + ["available", "expected", "rank20", "rank18", "rank15", "limit"]], on=KEY, how="left"
        )
        result["new_order"] = result.ts_code.isin(picks.ts_code)
        result["order_limit"] = result.ts_code.map(picks.set_index("ts_code").limit)
        result["indicative"] = result.ts_code.map(daily.set_index("ts_code").indicative)
        result["open"] = result.ts_code.map(ticks.loc[date].auction)
        result["passes_limit"] = result.order_limit.gt(result.open)
        rows.append(result)
    out = pd.concat(rows, ignore_index=True)
    with atomic_file_batch(OUT) as batch:
        out.to_csv(batch.path("examples.csv"), index=False)
    print(
        out[["name", "available", "expected", "rank18", "rank15", "new_order"]]
        .round(4)
        .to_string(index=False)
    )


if __name__ == "__main__":
    evaluate()
