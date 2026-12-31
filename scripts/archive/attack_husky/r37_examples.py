"""Post-lock checks of jump forecasts, admission and bid passage on December disclosures."""

import json

import lightgbm as lgb
import pandas as pd

from scripts.attack_husky.r12_path import extract
from scripts.archive.attack_husky.r29_examples import examples
from scripts.attack_husky.r35_history import (
    R32,
    TARGETS,
    predict,
    prior,
    quote_panel,
    shortlist,
)
from scripts.attack_husky.r36_jump import DEEP, DEST, features
from scripts.attack_husky.r36_jump import TARGETS as JUMPS
from scripts.attack_husky.r36_quote import quote
from scripts.attack_husky.r37_capacity import price_choice
from scripts.attack_husky.r37_margin import score, select
from scripts.attack_husky_milestone_1 import select_orders
from scripts.attack_husky_panel import KEY, daily_signals
from scripts.attack_husky_paper_book import shortlist as core
from scripts.attack_husky_year_data import decision_inputs, market_history
from src.atomic_file import atomic_file_batch
from src.utils.attack_husky_live import load_frozen_models


def evaluate():
    mode = json.loads((DEST / "margin.json").read_text())["chosen"]
    cases = examples()
    history, index, ticks = market_history(R32 / "evidence", 2026, "2026-12-28", lookback=65)
    main = history[history.index.get_level_values("ts_code").str.startswith(("00", "30", "60", "688"))]
    signals = prior(main, ticks.max57, index.index, 2026).loc["2026-12-15":]
    data = quote_panel(signals, ticks, 57, index.index[-65:]).reset_index()
    models = {n: lgb.Booster(model_file=str(R32 / "models" / "2026" / f"{n}.txt")) for n in TARGETS}
    scores = predict(data, models)
    old = decision_inputs(daily_signals(history, index, 2026, volume_study=True).loc["2026-12-15":], ticks)
    f = ticks.loc["2026-12-15":].reset_index()
    low = f[(f.last57 / f.pre_close57 - 1).lt(DEEP) & f.last57.gt(0)]
    x = features(low, "57")
    pred = low[KEY].assign(jump_price=x.price)
    for n in JUMPS:
        model = lgb.Booster(model_file=str(DEST / "models/2026_57" / f"{n}.txt"))
        pred[n] = model.predict(x, validate_features=True, num_threads=4)
    pred = pred.set_index(KEY, verify_integrity=True)
    core_models = load_frozen_models()
    base_rows = []
    new_rows = []
    for date in cases.date.unique():
        subset = old[old.date.eq(date)]
        pool = core(
            subset, ticks.loc[date].reset_index(), extract((date, tuple(subset.ts_code))), core_models
        )
        base = select_orders(pool.assign(ceiling_bid=pool.limit))
        daily = scores[scores.date.eq(date)]
        top = shortlist(daily, base)
        base_rows.append(quote(base, pred, price_choice()))
        new_rows.append(quote(top[top.required.eq(18)], pred, price_choice()))
    base = pd.concat(base_rows, ignore_index=True)
    new = score(base, pd.concat(new_rows, ignore_index=True))
    picks = select(base, new, mode)
    out = cases.join(pred, on=KEY).join(ticks[["auction"]], on=KEY)
    out = out.join(new.set_index(KEY)[["limit", "mean", "small", "large", "worst", "two"]], on=KEY)
    for name, rows in [("r36", base), ("r37", picks)]:
        out[name] = out.join(rows.set_index(KEY).limit.rename("bid"), on=KEY).bid
        out[name + "_passes"] = out[name].gt(out.auction)
    with atomic_file_batch(DEST) as batch:
        out.to_csv(batch.path("examples.csv"), index=False)
    print(
        out[["name", "prob_jump", "auction", "limit", "r36", "r37", "r37_passes"]]
        .round(4)
        .to_string(index=False)
    )


if __name__ == "__main__":
    evaluate()
