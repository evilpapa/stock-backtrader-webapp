"""Ex-post coverage of disclosed anecdotes, deliberately separate from training and choice."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.attack_husky.r12_path import extract
from scripts.attack_husky.r29_repair import DEST, features, rerank
from scripts.attack_husky_panel import KEY, daily_signals
from scripts.attack_husky_paper_book import shortlist
from scripts.attack_husky_year_data import decision_inputs, market_history
from src.atomic_file import atomic_file_batch
from src.utils.attack_husky_live import load_frozen_models

SOURCE = Path("docs/strategies/attack_husky/exports/qmt_husky/2026-12-17_28")


def examples():
    rows = pd.read_csv(SOURCE / "samples.csv", dtype={"证券代码": str})
    items = []
    for code, name, when in rows.iloc[:, :3].itertuples(index=False, name=None):
        date = "2026-12-15" if code == "002045" else "2026-12-17" if code == "000721" else when[:10]
        note = (
            "direction_unknown"
            if code in ("688137", "000710")
            else "date_inferred"
            if code == "002045"
            else "buy_clue"
        )
        items.append((date, name, code, note))
    items.append(("2026-12-18", "三未信安", "688489", "self_report"))
    df = pd.DataFrame(items, columns=["date", "name", "ts_code", "evidence"])
    df["ts_code"] += np.where(df.ts_code.str.startswith("6"), ".SH", ".SZ")
    df["date"] = pd.to_datetime(df.date)
    return df.sort_values(KEY)


def evaluate():
    cases = examples()
    hist, index, ticks = market_history(DEST / "evidence", 2026, "2026-12-28", lookback=42)
    prior = daily_signals(hist, index, 2026, volume_study=True)
    prior = decision_inputs(prior.loc["2026-12-15":], ticks)
    models = load_frozen_models()
    chosen = json.loads((DEST / "choice.json").read_text())["variant"]
    upper = ticks.max57.reindex(hist.index)
    fallback = (
        np.floor(
            hist.pre_close
            * np.where(hist.index.get_level_values("ts_code").str.startswith(("688", "30")), 120, 110)
            + 0.500001
        )
        / 100
    )
    upper = upper.fillna(fallback)
    diagnostics = []
    for date, group in cases.groupby("date"):
        signals = prior.loc[prior.date.eq(date)]
        day = ticks.loc[date].reset_index()
        path = extract((date, tuple(sorted(set(signals.ts_code) | set(group.ts_code)))))
        pool = shortlist(signals, day, path, models)
        tagged = features(
            pool.drop(columns=["worst_gap", "increment", "repair", "board"], errors="ignore"),
            hist,
            upper,
            path,
            ticks,
        )
        selected = {k: rerank(tagged, k).set_index("ts_code") for k in ("base", chosen)}
        raw = group.merge(day, on="ts_code", validate="one_to_one").merge(
            hist.reset_index()[KEY + ["open", "close", "low", "high"]], on=KEY, validate="one_to_one"
        )
        raw["matched"] = raw.last57 * raw.bid_size157 * 100
        raw["gap"] = raw.last57 / raw.pre_close57 - 1
        raw["slope"] = raw.last57 / raw.lastbase - 1
        table = (ticks.last57 * ticks.bid_size157 * 100).unstack()
        raw["ratio"] = raw.matched / raw.ts_code.map(table.loc[table.index < date].tail(20).median())
        raw = features(raw, hist, upper, path, ticks)
        raw["prior_pool"] = raw.ts_code.isin(signals.loc[signals.pool, "ts_code"])
        raw["shortlist"] = raw.ts_code.isin(pool.ts_code)
        for key, picks in selected.items():
            raw[key] = raw.ts_code.isin(picks.index)
            raw[key + "_limit"] = raw.ts_code.map(picks.limit)
        raw["entity"] = raw.close / raw.open - 1
        raw["matched_lots"] = raw.bid_size157
        diagnostics.append(raw)
    result = pd.concat(diagnostics)
    if len(result) != len(cases) or not np.allclose(result.auction, result.open, atol=0.005):
        raise ValueError("Missing examples or mismatched auction prints")
    fields = KEY + [
        "name",
        "evidence",
        "pre_close57",
        "last57",
        "auction",
        "open",
        "low",
        "high",
        "close",
        "entity",
        "matched_lots",
        "gap",
        "slope",
        "repair",
        "ratio",
        "recency",
        "fade",
        "breaks",
        "prior_pool",
        "shortlist",
        "base",
        "base_limit",
        chosen,
        chosen + "_limit",
    ]
    with atomic_file_batch(DEST) as batch:
        result[fields].to_csv(batch.path("examples.csv"), index=False)
    print(
        result[
            ["date", "name", "gap", "repair", "ratio", "recency", "prior_pool", "shortlist", "base", chosen]
        ]
        .round(4)
        .to_string(index=False)
    )


if __name__ == "__main__":
    evaluate()
