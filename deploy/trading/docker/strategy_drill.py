"""Deterministic offline strategy decisions and fills. No adapter or private inputs."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import lightgbm as lgb
import numpy as np
import pandas as pd

from src.strategy.small_cap import SmallCapParams
from src.trading import ExecutionEngine, PaperBroker, PortfolioLedger, Quote
from src.trading.deployment import HUSKY, SMALL
from src.utils import attack_husky_live as husky
from src.utils.small_cap_live import generate_v5_blend50_daily_signal
from .synthetic_market import auction_market, daily_market

ACCOUNT = "synthetic"
DAY = "2026-12-18"
CAPITAL = 1_000_000


def fixture_model():
    # A single small stand-in for the frozen model slots. Never load the user's model directory.
    gap = np.linspace(-0.08, 0.03, 240)
    data = lgb.Dataset(pd.DataFrame({"gap": gap}), label=0.01 - gap / 2)
    booster = lgb.train(dict(verbosity=-1, num_threads=1, deterministic=True, force_col_wise=True,
                             num_leaves=5, learning_rate=0.2), data, num_boost_round=6)
    return booster.model_to_string()


def small_signal():
    start = pd.bdate_range(end=DAY, periods=57)[0]
    data = daily_market(start=start, n_days=57)
    args = dict(tranche_count=5, stock_num=6, pool_num=12, turnover_top_n=4,
                value_w=0.25, industry_max_pct=0.35)
    return generate_v5_blend50_daily_signal(
        data, signal_date=data.close.index[-2], trade_date=DAY,
        launch_date=data.close.index[45], warmup_start=data.close.index[25],
        params_s1=SmallCapParams(**args, avoid_months=(1, 4), panic_dd_days=20),
        params_s4=SmallCapParams(**args, market_guard=False, turnover_guard=False,
                                 drawdown_guard=False, nikkei_guard=False, avoid_months=(),
                                 panic_enabled=False, micro_timing_enabled=True,
                                 micro_timing_off_pos=0., micro_bottom_bypass_ramp=True),
        micro_size=10, micro_min_listed_days=10)


def _fills(ledger, broker, strategy):
    orders = ledger.orders(ACCOUNT, strategy)
    if not orders or len(orders) != len(broker.requests) or ledger.account_unresolved(ACCOUNT):
        raise RuntimeError("missing or unresolved paper submission")
    for row in orders:
        if (row["status"] != "filled" or row["quantity"] != row["filled"]
                or row["filled"] != broker.filled[row["client_id"]]):
            raise RuntimeError("paper execution mismatch")
    return [vars(request) for request in broker.requests.values()]


def replay(ledger, model, timings=None):
    start = perf_counter()
    signal = small_signal()
    small_ready = perf_counter()
    result = {"model_sha256": hashlib.sha256(model.encode()).hexdigest(), "trade_date": DAY}
    if ledger.wallets():
        raise ValueError("paper replay requires a new ledger")
    for strategy in (HUSKY, SMALL):
        ledger.create_portfolio(ACCOUNT, strategy, CAPITAL, DAY)
    with TemporaryDirectory() as folder:
        for pattern in husky.MODEL_SPECS.values():
            path = Path(folder) / pattern.format(year=2026)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(model)
        models = husky.load_frozen_models(Path(folder), 2026)
    loaded = perf_counter()
    picks, ranking = husky.score_milestone_1_candidates(*auction_market(), models)
    planned = husky.plan_auction_buy_orders(picks, trade_date=DAY, prev_nav=CAPITAL,
                                          available_cash=CAPITAL, fee_fn=ledger.fee)
    if len(planned) != 5:
        raise RuntimeError("auction must yield five orders")
    planned_at = perf_counter()
    now = datetime.fromisoformat(DAY + "T09:24:57+08:00")
    broker = PaperBroker(ACCOUNT)
    quotes = {p.symbol: Quote(p.symbol, p.t0_meta["indicative"], now, "mock") for p in planned}
    orders = [dict(client_id=p.client_id, symbol=p.symbol, side="buy", quantity=p.quantity,
                   limit_price=p.limit_price) for p in planned]
    with closing(ExecutionEngine(ledger, broker, HUSKY)) as engine:
        with patch.object(husky, "datetime") as clock:
            clock.now.return_value = now.replace(minute=25, second=0)
            late = husky.execute_auction_buy_orders(engine, planned, quotes, now=now)
        if (len(late) != 5 or any(item["status"] != "skipped_deadline" for item in late)
                or broker.requests or ledger.orders(ACCOUNT, HUSKY)):
            raise RuntimeError("expired auction was not blocked")
        engine.submit_order_batch(orders, quotes, now=now, allow_call_auction=True)
        engine.sync()
        result[HUSKY] = dict(skipped_deadline=len(late), ranking=ranking.ts_code.tolist(), scores=ranking.payoff.tolist(),
                             weights={p.symbol: p.budget_fraction for p in planned},
                             orders=_fills(ledger, broker, HUSKY))
    filled_at = perf_counter()
    now = now.replace(hour=10, minute=0, second=0)
    broker = PaperBroker(ACCOUNT)
    quotes = {symbol: Quote(symbol, 10., now, "mock") for symbol in signal.target_weights}
    with closing(ExecutionEngine(ledger, broker, SMALL)) as engine:
        status = engine.rebalance(signal.target_weights, quotes, signal_date=signal.signal_date,
                                  trade_date=DAY, now=now)
        if status["status"] != "completed":
            raise RuntimeError("paper rebalance incomplete")
        result[SMALL] = dict(ranking=signal.selected_top30, weights=signal.target_weights,
                             orders=_fills(ledger, broker, SMALL))
    if timings is not None:
        timings.append(dict(small_signal_ms=round((small_ready-start)*1000, 3),
                            auction_plan_ms=round((planned_at-loaded)*1000, 3),
                            auction_paper_ms=round((filled_at-loaded)*1000, 3)))
    return result


def compare(expected, actual):
    for key in ("trade_date", "model_sha256"):
        if actual[key] != expected[key]:
            raise ValueError(key)
    for strategy in (HUSKY, SMALL):
        left, right = expected[strategy], actual[strategy]
        if (not left["orders"] or left["orders"] != right["orders"] or left["ranking"] != right["ranking"]
                or left["weights"].keys() != right["weights"].keys()):
            raise ValueError("decision mismatch")
        pairs = [(v, right["weights"][k]) for k, v in left["weights"].items()]
        if strategy == HUSKY:
            if left["skipped_deadline"] != 5 or right["skipped_deadline"] != 5:
                raise ValueError("deadline mismatch")
            pairs.extend(zip(left["scores"], right["scores"], strict=True))
        if not pairs or any(not math.isfinite(a-b) or abs(a-b) > 1e-10 for a, b in pairs):
            raise ValueError("numeric mismatch")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp, closing(PortfolioLedger(Path(tmp) / "paper.sqlite")) as db:
        print(json.dumps(replay(db, fixture_model()), allow_nan=False))
