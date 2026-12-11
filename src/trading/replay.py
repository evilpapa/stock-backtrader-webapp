"""Replay historical target weights using the SAME order/portfolio machinery."""
from __future__ import annotations

import hashlib
import json
import math
from contextlib import ExitStack, closing
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from src.atomic_file import atomic_file_batch
from src.datahub import DataRequest, create_repository_service
from src.datahub.duckdb_frames import frame_paths
from src.datahub.models import DataKind
from src.datahub.research_daily_repository import ResearchDailyRepository
from src.datahub.ticker import TickerMapper
from src.execution_targets import target_weights, validate_targets
from src.strategy_evaluation import evaluate_returns
from .execution import ExecutionEngine
from .market import stock_lot
from .models import Quote
from .paper import PaperBroker
from .portfolio import PortfolioLedger

SHANGHAI = ZoneInfo("Asia/Shanghai")


def read_targets(path):
    return validate_targets(pd.read_csv(path, dtype={"symbol": str}))


def _execution_price_lookup(execution_prices: pd.DataFrame | None) -> dict[tuple[str, str], float]:
    if execution_prices is None:
        return {}
    required = {"trade_date", "symbol", "price"}
    missing = required.difference(execution_prices.columns)
    if missing:
        raise ValueError(f"execution price table missing columns: {sorted(missing)}")
    frame = execution_prices.loc[:, ["trade_date", "symbol", "price"]].copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="raise").dt.strftime("%Y-%m-%d")
    frame["symbol"] = frame["symbol"].astype(str)
    frame["price"] = pd.to_numeric(frame["price"], errors="raise")
    if frame.duplicated(["trade_date", "symbol"]).any():
        raise ValueError("execution price table contains duplicate trade_date/symbol rows")
    if not frame["price"].map(lambda value: math.isfinite(value) and value > 0).all():
        raise ValueError("execution prices must be finite and positive")
    return {
        (row.trade_date, row.symbol): float(row.price)
        for row in frame.itertuples(index=False)
    }


def run_replay(target_path, reference_dir, output_dir, *, initial_cash=1_000_000.,
               strategy_id="intraday46", start=None, end=None,
               execution_prices: pd.DataFrame | None = None,
               execution_price_source: str = "research_daily_open",
               execution_time: time = time(9, 30)):
    """Replay saved targets with an optional audited execution-price table.

    ``execution_prices`` contains ``trade_date``, ``symbol`` and ``price``.
    Without it the existing daily-open behaviour is preserved. Explicit prices
    let research compare opening-auction fills with prices available after the
    09:30 continuous session starts while keeping the same order lifecycle.
    """
    targets = read_targets(target_path)
    if "strategy_id" in targets and set(targets.strategy_id) != {strategy_id}:
        raise ValueError("target strategy_id differs from replay portfolio")
    if start:
        targets = targets[targets.trade_date.ge(start)]
    if end:
        targets = targets[targets.trade_date.le(end)]
    if targets.empty:
        raise ValueError("no target dates in requested range")
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    execution_price_map = _execution_price_lookup(execution_prices)
    if not (positive_source := execution_price_source.strip()):
        raise ValueError("execution_price_source must not be empty")
    ledger_path = output / "portfolio.sqlite"
    if ledger_path.exists():
        raise ValueError("replay output already has a ledger; use a new output directory")
    start, end = targets.trade_date.min(), end or targets.trade_date.max()
    source = Path(reference_dir) / "raw/daily"
    days = [path for path in frame_paths(source) if path.stem.isdigit()
            and start.replace("-", "") <= path.stem <= end.replace("-", "")]
    if not days:
        raise ValueError("no cached daily prices")
    schedules = {day: group for day, group in targets.groupby("trade_date", sort=True)}
    symbols = tuple(sorted(s for s in targets.symbol.unique() if s))
    with ExitStack() as resources:
        service = resources.enter_context(closing(
            create_repository_service(ResearchDailyRepository(reference_dir)),
        ))
        ledger = resources.enter_context(closing(PortfolioLedger(ledger_path, rebuildable=True)))
        ledger.create_portfolio("backtest", strategy_id, initial_cash, start)
        broker = PaperBroker("backtest")
        engine = resources.enter_context(closing(ExecutionEngine(ledger, broker, strategy_id)))
        nav, provenance, batches = [], [], []
        last_close = {}
        last_quotes = {}
        price_audit = []
        print(f"replaying {len(days)} days, {len(schedules)} target portfolios", flush=True)
        for i, path in enumerate(days):
            day = datetime.strptime(path.stem, "%Y%m%d").date().isoformat()
            now = datetime.combine(datetime.fromisoformat(day).date(), execution_time, SHANGHAI)
            ledger.advance_day("backtest", strategy_id, day)
            raw = service.get_cached(DataKind.DAILY_BULK, DataRequest(
                symbols=symbols, start=day, end=day, adjust="none"))
            if raw is None or raw.ts_code.duplicated().any():
                raise ValueError(f"missing/duplicate daily input: {day}")
            provenance.append({"date": day, "source": raw.attrs["source"], "frequency": "1d",
                               "adjust": "none", "data_version": raw.attrs["data_version"]})
            daily = raw.set_index("ts_code")
            owned = ledger.positions("backtest", strategy_id)
            ratios = {s: (last_close[s], float(daily.loc[s, "pre_close"]))
                      for s in owned if s in daily.index and s in last_close
                      and pd.notna(daily.loc[s, "pre_close"]) and daily.loc[s, "pre_close"] > 0}
            ledger.corporate_action_proxy("backtest", strategy_id, day, ratios)
            quotes = {}
            group = schedules.get(day)
            required = set(owned) | (set(group.symbol) - {""} if group is not None else set())
            day_prices = {
                symbol: execution_price_map[(day, symbol)]
                for symbol in required
                if (day, symbol) in execution_price_map
            }
            if execution_price_map:
                audit_prices = pd.Series(day_prices, dtype=float)
                comparable = pd.Series(dtype=bool)
                if not audit_prices.empty:
                    audit_daily_open = daily.reindex(audit_prices.index)["open"].astype(float)
                    comparable = audit_prices.notna() & audit_daily_open.notna() & audit_daily_open.gt(0)
                price_audit.append({
                    "date": day,
                    "requested": len(required),
                    "available": len(day_prices),
                    "daily_open_compared": int(comparable.sum()),
                    "max_abs_vs_daily_open": (
                        float((audit_prices[comparable] - audit_daily_open[comparable]).abs().max())
                        if comparable.any() else None
                    ),
                })
            for symbol in required:
                row = daily.loc[symbol] if symbol in daily.index else None
                daily_open = float(row.open) if row is not None and pd.notna(row.open) else 0.
                explicit_price = day_prices.get(symbol)
                price = explicit_price if explicit_price is not None else daily_open
                tradable = (
                    math.isfinite(price) and price > 0
                    and math.isfinite(daily_open) and daily_open > 0
                )
                if not tradable:
                    price = last_close.get(symbol, 0.)
                if price <= 0:
                    # A missing target price is observable; exclude it from
                    # today's plan rather than introducing a future quote.
                    continue
                pre = float(row.pre_close) if row is not None and pd.notna(row.pre_close) else 0.
                band = .20 if symbol.startswith(("688", "300", "301")) else .30 if TickerMapper.to_exchange(symbol) == "BJ" else .10
                upper, lower = (round(pre * (1 + band) + 1e-9, 2), round(pre * (1 - band) + 1e-9, 2)) if pre > 0 else (None, None)
                lot, step = stock_lot(symbol)
                quotes[symbol] = Quote(symbol, price, now, positive_source, lot, step,
                                       .01, upper, lower, tradable)
            if set(ledger.positions("backtest", strategy_id)) - set(quotes):
                raise ValueError(f"no mark for owned position on {day}")
            broker.set_quotes(quotes)
            if group is not None:
                weights = {s: w for s, w in target_weights(group).items() if s in quotes}
                result = engine.rebalance(weights, quotes, signal_date=group.signal_date.iloc[0], trade_date=day, now=now)
                batches.append({"date": day, **result, "missing_target_prices": int((group.symbol.ne("") & ~group.symbol.isin(quotes)).sum())})
                # DAY orders expire in this daily-bar simulator, with a real
                # cancel event; a request acknowledgement alone never releases.
                for order in ledger.unresolved("backtest", strategy_id):
                    engine.cancel(order["client_id"])
                if ledger.unresolved("backtest", strategy_id):
                    raise RuntimeError("paper DAY orders failed to reach a terminal state")
            state = engine.snapshot(quotes)
            nav.append({"date": day, "cash": state["cash"], "equity": state["equity"],
                        "positions": len(state["positions"]), "rebalance": group is not None,
                        "stale_positions": sum(not quotes[s].tradable for s in ledger.positions("backtest", strategy_id))})
            for symbol, row in daily.iterrows():
                if pd.notna(row.close) and row.close > 0:
                    last_close[symbol] = float(row.close)
            last_quotes = quotes
            if (i + 1) % 200 == 0:
                print(f"replayed {i + 1}/{len(days)} days, equity={state['equity']:.2f}", flush=True)
        frame = pd.DataFrame(nav)
        frame["nav"] = frame.equity / initial_cash
        returns = frame.nav.pct_change(fill_method=None)
        returns.iloc[0] = frame.nav.iloc[0] - 1
        evaluation = evaluate_returns(returns)
        final = engine.snapshot(last_quotes)
        orders = ledger.orders("backtest", strategy_id)
        fills, adjustments = ledger.read_activity()
        metrics = {
            "mode": "historical_paper_execution", "strategy": strategy_id,
            "execution_price_source": positive_source,
            "execution_time": execution_time.isoformat(),
            "first_trade_date": frame.date.iloc[0], "end_date": frame.date.iloc[-1],
            "rebalance_count": len(batches), "initial_cash": initial_cash, "final_equity": final["equity"],
            "total_commission": sum(r["fee"] for r in orders), "orders": len(orders),
            "fills": len(fills.rows),
            "final_holdings": len(final["positions"]), "final_cash": final["cash"],
            "unresolved_orders": len(ledger.unresolved("backtest", strategy_id)),
            "targets_sha256": hashlib.sha256(Path(target_path).read_bytes()).hexdigest(),
            "execution_code_sha256": {
                name: hashlib.sha256(Path(name).read_bytes()).hexdigest()
                for name in ("src/trading/models.py", "src/trading/portfolio.py",
                             "src/trading/execution.py", "src/trading/paper.py", "src/trading/replay.py")},
            "limitations": "Replays saved point-in-time targets, not a new factor fit. Raw open valuation; "
            "cash A-share lots/T+1; immediate full limit fills assumed; board price bands approximate, "
            "not official historical limits; no slippage, stamp duty or transfer fees. "
            "Company actions use a value-preserving pre-close proxy, not actual dividends. "
            "Fees use ChinaStockCommission, minimum once per order across partial fills. "
            "Missing target marks omitted without renormalizing remaining weights."
        } | evaluation.metrics | evaluation.scoring
        with atomic_file_batch(output) as batch:
            pd.DataFrame(orders).to_csv(batch.path("orders.csv"), index=False)
            pd.DataFrame.from_records(fills.rows, columns=fills.columns).to_csv(batch.path("fills.csv"), index=False)
            pd.DataFrame.from_records(adjustments.rows, columns=adjustments.columns).to_csv(
                batch.path("corporate_action_proxies.csv"), index=False,
            )
            pd.DataFrame(final["positions"]).to_csv(batch.path("latest_holdings.csv"), index=False)
            pd.DataFrame(batches).to_csv(batch.path("rebalances.csv"), index=False)
            frame.to_csv(batch.path("nav.csv"), index=False)
            batch.path("data_versions.json").write_text(
                json.dumps(provenance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
            pd.DataFrame(price_audit).to_csv(batch.path("execution_price_audit.csv"), index=False)
            batch.path("metrics.json").write_text(
                json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
        return metrics
