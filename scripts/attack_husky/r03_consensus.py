"""Post-audit comparison of dual-snapshot rankings with one locked challenger."""

import argparse
import json

import pandas as pd

from scripts.attack_husky_panel import KEY
from scripts.attack_husky.r02_volume_audit import (
    YEARS,
    comparison,
    reconcile,
    selection,
    winner_scores,
)
from scripts.attack_husky.r01_research import select
from scripts.attack_husky.r02_volume import (
    ROOT,
    load_period,
    report,
    volume_scores,
)
from src.atomic_file import atomic_file_batch

OUT = ROOT / "consensus"


def dual_rank(late, early):
    shared = late.merge(early[KEY + ["score"]], on=KEY, validate="one_to_one", suffixes=("", "_early"))
    shared["score"] = (shared.score + shared.score_early) / 2
    return shared


def variants(pool):
    liquid = pool[pool.price >= 2]
    mild = liquid.gap >= -0.03000001
    recovery = (liquid.slope > 0) & (liquid.imbalance > 0)
    classic = volume_scores(liquid[mild & liquid.old_pool])
    classic["blend"] = classic.groupby("date")[["score", "mix"]].rank(pct=True).mean(axis=1)
    return {
        "both": select(liquid, "score"),
        "mild": select(liquid[mild], "score"),
        "recovery": select(liquid[mild | recovery], "score"),
        "blend": select(classic, "blend"),
    }


def inputs(period):
    choice = json.loads((ROOT / "frozen.json").read_text())
    early = winner_scores(load_period(period, 54)[0], period, choice)
    panel, exits, index = load_period(period)
    late = winner_scores(panel, period, choice)
    picks = variants(dual_rank(late, early))
    return picks, variants(early), exits.loc[exits.index.get_level_values("date").isin(index.index)], index


def evaluate(period, names, data, destination):
    picks, prior, exits, index = data
    rows = []
    for name in names:
        for scenario, chosen, options in [
            ("main", picks[name], {}),
            ("combined", prior[name], {"slip": 30, "buy_impact": 10, "participation": 0.05}),
        ]:
            stats, equity, log, trades = report(chosen, exits, index, stale_days=20, **options)
            reconcile(log, equity, 1_000_000, trades)
            if period == "continuous":
                stats.update(comparison(equity, index, 1_000_000))
            if period in ("continuous", "2026dec") and scenario == "main":
                with atomic_file_batch(destination) as batch:
                    equity.to_csv(batch.path("ledger.csv"))
                    chosen.to_csv(batch.path("picks.csv"), index=False)
                    log.to_csv(batch.path("orders.csv"), index=False)
                    trades.to_csv(batch.path("trades.csv"), index=False)
            rows.append(dict(year=period, variant=name, scenario=scenario, **stats))
    print(period, [(r["variant"], r["scenario"], round(float(r["net"]), 4)) for r in rows], flush=True)
    return rows


def experiment():
    rows = []
    annual = []
    for year in YEARS:
        data = inputs(year)
        rows.extend(evaluate(year, data[0].keys(), data, OUT))
        annual.append(data)
    summary = pd.DataFrame(rows)
    scores = selection(summary[summary.scenario == "main"])
    print(scores)
    chosen = scores.index[0]
    late, early, exits, indices = zip(*annual)
    combined = (
        {chosen: pd.concat([x[chosen] for x in late])},
        {chosen: pd.concat([x[chosen] for x in early])},
        pd.concat(exits),
        pd.concat(indices),
    )
    rows.extend(evaluate("continuous", [chosen], combined, OUT))
    with atomic_file_batch(OUT) as batch:
        pd.DataFrame(rows).to_csv(batch.path("stress.csv"), index=False)
        scores.to_csv(batch.path("selection.csv"))


def holdout():
    chosen = pd.read_csv(OUT / "selection.csv").variant.iloc[0]
    rows = evaluate("2026dec", [chosen], inputs("2026dec"), OUT / "holdout")
    with atomic_file_batch(OUT / "holdout") as batch:
        pd.DataFrame(rows).to_csv(batch.path("stress.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["experiment", "holdout"])
    if parser.parse_args().stage == "experiment":
        experiment()
    else:
        holdout()
