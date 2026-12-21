"""Compare one deep replacement, overnight tail screening and pre-open risk budgets."""

import json

import numpy as np
import pandas as pd

from scripts.attack_husky.r10_budget import DEV, allocate, attribution, evaluate
from scripts.attack_husky.r12_path import DEST
from scripts.attack_husky.r08_retention import limit_orders
from scripts.attack_husky.r05_sell import MinuteBook, market
from scripts.attack_husky.r02_volume_data import benchmark
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame

PHASES = {
    "deep": ["none", "replace", "replace_q80", "strict", "strict_q80"],
    "night": ["original", "filter", "blend", "blend_filter", "payoff"],
    "budget": ["inverse_vol", "loss", "weak", "loss_weak", "index_vol", "tight", "three"],
}


def read_pool(periods, cutoff):
    return pd.concat([read_frame(DEST / f"picks{p}_{cutoff}.duckdb") for p in periods], ignore_index=True)


def core_order(pool, night):
    core = pool[pool.slot.gt(0)].sort_values(["date", "slot"]).copy()
    ranks = core.groupby("date")[["priority", "payoff", "loss"]].rank(pct=True, method="first")
    if night.startswith("blend"):
        core["priority"] = 0.75 * ranks.priority + 0.25 * ranks.payoff
    if night == "payoff":
        core["priority"] = core.payoff
    if night.endswith("filter"):
        core = core[ranks.loss.le(0.8)]
    core = core.sort_values(["date", "priority", "ts_code"], ascending=[True, False, True])
    core["position"] = core.groupby("date").cumcount() + 1
    return core[core.position.le(5)]


def replace_fifth(core, pool, deep):
    if deep == "none":
        return core
    strict = deep.startswith("strict")
    fifth = core.loc[core.position.eq(5)].set_index("date").payoff
    candidates = pool[pool.slot.eq(-2 if strict else -1)]
    better = candidates.payoff > candidates.date.map(fifth) + (0.005 if strict else 0)
    replacement = candidates[better].assign(position=5)
    keep = ~core.position.eq(5) | ~core.date.isin(replacement.date)
    return pd.concat([core[keep], replacement], ignore_index=True).sort_values(["date", "position"])


def instructions(pool, deep, night, budget):
    chosen = replace_fifth(core_order(pool, night), pool, deep).copy()
    if budget == "three":
        chosen = chosen[chosen.position.le(3)].copy()
    weak = chosen.market_gap.lt(-0.01) | chosen.market_deep.ge(0.15)
    orders = limit_orders(chosen, 0.015)
    if deep.endswith("q80"):
        quote = np.floor(chosen.indicative * (1 + chosen.jump80) * 100 + 1e-7) / 100
        orders.loc[chosen.slot.lt(0), "limit"] = np.minimum(chosen.limit, quote)
    if budget == "tight":
        orders.loc[weak, "limit"] = limit_orders(chosen, 0.005).limit
    sized = allocate(orders, "equal" if budget == "three" else "inverse_vol")
    if budget.startswith("loss"):
        vol = sized.volatility.clip(0.015, 0.1).fillna(0.05)
        raw = 1 / (vol * sized.loss.clip(lower=0.01))
        sized["budget_fraction"] = (raw / raw.groupby(sized.date).transform("sum")).clip(upper=0.34)
    if budget.endswith("weak"):
        sized.loc[weak, "budget_fraction"] *= 0.5
    if budget == "index_vol":
        vol = benchmark().pct_change().rolling(20).std().shift()
        sized["budget_fraction"] *= (0.012 / sized.date.map(vol)).clip(0.4, 1)
    return sized.reset_index(drop=True)


def run_ledger(group, book, exits, index, **options):
    stats, nav, orders, trades = evaluate(group, book, exits, index, **options)
    details = attribution(group, trades, index, exits)
    stats.update(
        retention=details.retained.mean(),
        exit_mean=details.exit.mean(),
        ticket_net=details.net_return.mean(),
        night_crash=details.night.dropna().lt(-0.02).mean(),
        deep_orders=group.slot.lt(0).sum(),
        deep_closed=details.slot.lt(0).sum(),
    )
    return stats, nav, orders, trades, details


def compare():
    book = MinuteBook(DEV, DEST)
    exits, index = market(DEV)
    pool = read_pool(DEV, 57)
    choice = {phase: values[0] for phase, values in PHASES.items()}
    rows = []
    baseline = None
    for phase, values in PHASES.items():
        best_score = -np.inf
        for name in values:
            config = {**choice, phase: name}
            picks = instructions(pool, **config)
            stats, nav, _, _, _ = run_ledger(picks, book, exits, index)
            daily = nav.nav.pct_change().fillna(nav.nav.iloc[0] / 1e6 - 1)
            if baseline is None:
                baseline = daily
            diff = daily - baseline
            t = diff.mean() * np.sqrt(len(diff)) / diff.std() if diff.std() > 0 else 0.0
            calmar = stats["annual"] / abs(stats["drawdown"])
            qualifies = phase != "deep" or name == "none" or (t > 2 and calmar > rows[0]["calmar"])
            rows.append(
                dict(
                    phase=phase,
                    variant=name,
                    **config,
                    **stats,
                    t_vs_base=t,
                    calmar=calmar,
                    qualifies=qualifies,
                )
            )
            if qualifies and stats["score"] > best_score:
                best_score = stats["score"]
                choice[phase] = name
            print(
                phase, name, round(stats["annual"], 4), round(stats["drawdown"], 4), round(t, 2), flush=True
            )
    print(choice)
    with atomic_file_batch(DEST) as batch:
        pd.DataFrame(rows).to_csv(batch.path("development.csv"), index=False)
        batch.path("choice.json").write_text(json.dumps(choice, indent=2))


if __name__ == "__main__":
    compare()
