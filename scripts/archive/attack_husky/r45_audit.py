"""Audit the locked early-exit predicate and budget-dependent veto from source inputs."""

from itertools import pairwise

import numpy as np
import pandas as pd

from scripts.attack_husky.r35_review import YEARS
from scripts.attack_husky.r37_capacity import BUDGETS, proposals
from scripts.attack_husky.r38_replay import history_book, market, orders, score
from scripts.archive.attack_husky.r40_develop import nav_at
from scripts.attack_husky.r42_repair import state, tilt
from scripts.attack_husky.r44_models import CLOCKS, DEST, KEY, PRIOR
from scripts.attack_husky.r45_budget import values
from scripts.archive.attack_husky.r45_review import STAGES, choice
from src.atomic_file import atomic_file_batch


def first_minutes():
    """Use raw T+1 quote and minute paths, independently of the cached wait predictions."""
    if choice("r44") != "failed":
        raise ValueError("Expected the failed repair rule")
    source = pd.read_csv(PRIOR / "full/r42/picks.csv", parse_dates=["date"])
    buys = pd.read_csv(PRIOR / "full/r42/orders.csv", parse_dates=["date"])
    f = source.merge(buys.loc[buys.side.eq("buy") & buys.shares.gt(0), KEY], on=KEY, validate="one_to_one")
    frames = []
    for year, g in f.groupby(f.date.dt.year):
        daily, idx = market([year])
        t1 = g.date.map(dict(pairwise(idx.index)))
        keys = pd.MultiIndex.from_arrays([t1, g.ts_code], names=KEY)
        book = history_book([year], "57", DEST / "recovery/full")
        q = daily.reindex(keys)
        out = g[KEY].assign(
            sale_day=t1,
            gap=(q.open / q.pre_close - 1).to_numpy(),
            opening=q.open.to_numpy(),
            first=[book.paths[k][0][0] for k in keys],
            fifth=[book.paths[k][0][4] for k in keys],
        )
        out["trigger"] = (
            (year >= 2022)
            & out.gap.lt(-0.015)
            & out.fifth.gt(0)
            & out.fifth.lt(out.opening)
            & out.fifth.lt(out["first"])
        )
        frames.append(out)
        del book
    return pd.concat(frames, ignore_index=True)


def opening_budget(stage, arm):
    nav = nav_at(DEST / stage / arm)
    return np.minimum(nav.cash, nav.nav / 2).shift(1, fill_value=2500000 if stage == "capital5m" else 500000)


def checks():
    if choice("r45") != "margin25":
        raise ValueError("Expected the budget margin rule")
    results = []
    for c in CLOCKS:
        base, top, _ = proposals(YEARS, c)
        alt = orders(base, score(base, top, c), "r37")
        pair = []
        for frame in (alt, base):
            t = tilt(frame, state(c), "liquid")
            pair.append(t.loc[t.position.eq(5)].set_index("date"))
        changed = pair[0].ts_code.ne(pair[1].ts_code)
        offers = [f.loc[changed].reset_index() for f in pair]
        forecasts = values(pd.concat([base[base.position.eq(5)], top], ignore_index=True), c)
        offers = [f.join(forecasts, on=KEY, validate="one_to_one").set_index("date") for f in offers]
        for stage, clock in STAGES.items():
            if c != clock:
                continue
            for arm in ("r45", "joint"):
                batch = opening_budget(stage, arm)
                chosen = pd.read_csv(DEST / stage / arm / "picks.csv", parse_dates=["date"])
                selected = chosen[chosen.position.eq(5)].set_index("date")
                out = pd.DataFrame(index=offers[0].index.intersection(batch.index))
                for name, f in zip(("alt", "old"), offers, strict=True):
                    t = f.loc[out.index]
                    out[name] = t.ts_code
                    amount = batch.loc[out.index] * t.budget_fraction
                    out[name + "_budget"] = amount
                    a, b, d = BUDGETS
                    small = ((amount - a) / (b - a)).clip(0, 1)
                    large = ((amount - b) / (d - b)).clip(0, 1)
                    out[name + "_value"] = t[a] * (1 - small) + t[b] * (small - large) + t[d] * large
                out["edge_bp"] = (out.alt_value - out.old_value) * 10000
                out["veto"] = out.edge_bp.lt(-25)
                expected = pair[0].loc[selected.index, "ts_code"].copy()
                expected.loc[out.index] = out.alt.where(~out.veto, out.old)
                pd.testing.assert_series_equal(expected, selected.ts_code)
                results.append(out.assign(stage=stage, arm=arm).reset_index())
    return pd.concat(results, ignore_index=True)


if __name__ == "__main__":
    with atomic_file_batch(DEST) as files:
        first_minutes().to_csv(files.path("first_minutes.csv"), index=False)
    print("Rebuilt first minutes", flush=True)
