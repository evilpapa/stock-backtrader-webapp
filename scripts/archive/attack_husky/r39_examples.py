"""December disclosure diagnostic after locking both choices."""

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
from scripts.attack_husky.r36_jump import DEEP, features
from scripts.attack_husky.r36_jump import TARGETS as JUMPS
from scripts.attack_husky.r36_quote import quote
from scripts.attack_husky.r37_capacity import price_choice
from scripts.attack_husky.r38_replay import DEST, PRIOR, orders, score, selected
from scripts.attack_husky.r39_calibrate import adjusted, calibrate
from scripts.attack_husky_milestone_1 import select_orders
from scripts.attack_husky_panel import KEY, daily_signals
from scripts.attack_husky_paper_book import shortlist as core
from scripts.attack_husky_year_data import decision_inputs, market_history
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame
from src.utils.attack_husky_live import load_frozen_models


def december(ticks, index):
    previous = read_frame(DEST / "calibration57.duckdb")
    dates = index.index[index.index <= previous.date.max()][-60:]
    f = ticks.loc["2026-12-01":].reset_index()
    low = f[
        (f.last57 / f.pre_close57 - 1).lt(DEEP)
        & f.last57.gt(0)
        & f.ts_code.str.startswith(("00", "30", "60", "688"))
    ]
    x = features(low, "57")
    pred = low[KEY].assign(price=x.price, gap=x.gap, jump=low.auction.where(low.auction.gt(0)) / x.price - 1)
    for n in JUMPS:
        model = lgb.Booster(model_file=str(PRIOR / "models/2026_57" / f"{n}.txt"))
        pred[n] = model.predict(x, validate_features=True, num_threads=4)
    panel = pd.concat([previous[previous.date.isin(dates)], pred], ignore_index=True)
    forecast = calibrate(panel, index.index[index.index >= dates[0]]).set_index(KEY, verify_integrity=True)
    return forecast[["price", *JUMPS]].rename(columns={"price": "jump_price"}), forecast[
        ["price", "prob_cal", "upper_cal"]
    ].rename(columns={"price": "cal_price"})


def evaluate():
    cases = examples()
    history, index, ticks = market_history(R32 / "evidence", 2026, "2026-12-28", lookback=65)
    main = history[history.index.get_level_values("ts_code").str.startswith(("00", "30", "60", "688"))]
    signals = prior(main, ticks.max57, index.index, 2026).loc["2026-12-15":]
    data = quote_panel(signals, ticks, 57, index.index[-65:]).reset_index()
    models = {n: lgb.Booster(model_file=str(R32 / "models" / "2026" / f"{n}.txt")) for n in TARGETS}
    scores = predict(data, models)
    old = decision_inputs(daily_signals(history, index, 2026, volume_study=True).loc["2026-12-15":], ticks)
    pred, cal = december(ticks, index)
    core_models = load_frozen_models()
    base_rows = []
    alt_rows = []
    for date in cases.date.unique():
        subset = old[old.date.eq(date)]
        pool = core(
            subset, ticks.loc[date].reset_index(), extract((date, tuple(subset.ts_code))), core_models
        )
        base = select_orders(pool.assign(ceiling_bid=pool.limit))
        top = shortlist(scores[scores.date.eq(date)], base)
        base_rows.append(quote(base, pred, price_choice()))
        alt_rows.append(quote(top[top.required.eq(18)], pred, price_choice()))
    base = pd.concat(base_rows, ignore_index=True)
    scored = score(base, pd.concat(alt_rows, ignore_index=True), "57")
    picks = orders(base, scored, selected("r38"))
    final = adjusted(picks, cal, selected("r39"))
    candidate = adjusted(scored, cal, selected("r39"))
    out = cases.join(pred, on=KEY).join(cal, on=KEY).join(ticks[["auction"]], on=KEY)
    out = out.join(
        candidate.set_index(KEY)[["pooled", "limit"]].rename(columns={"limit": "hypothetical_bid"}), on=KEY
    )
    for name, rows in [("r37", orders(base, scored, "r37")), ("r38", picks), ("r39", final)]:
        out = out.join(rows.set_index(KEY).limit.rename(name), on=KEY)
        out[name + "_passes"] = out[name].gt(out.auction)
    archived = pd.read_csv(PRIOR / "examples.csv", parse_dates=["date"])
    pd.testing.assert_frame_equal(
        out[KEY + ["r37"]].reset_index(drop=True), archived[KEY + ["r37"]], check_dtype=False
    )
    with atomic_file_batch(DEST) as batch:
        out.to_csv(batch.path("examples.csv"), index=False)
    print(
        out[["name", "prob_jump", "prob_cal", "pooled", "hypothetical_bid", "auction", "r39"]]
        .round(4)
        .to_string(index=False)
    )


if __name__ == "__main__":
    evaluate()
