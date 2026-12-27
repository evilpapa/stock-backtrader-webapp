"""Target-weight rebalance engine, independent of signals and broker SDKs."""
from __future__ import annotations

import hashlib
import inspect
import json
import math
from datetime import datetime, time, timedelta
from functools import wraps
from queue import Empty, SimpleQueue
from time import monotonic
from zoneinfo import ZoneInfo

from src.broker_contracts import (
    TERMINAL,
    Broker,
    OrderDisabled,
    OrderRequest,
)
from src.datahub.ticker import TickerMapper
from src.execution_targets import iso_day

from .models import Quote, positive
from .ownership import AccountReconciliationBlocked, SymbolBlocked
from .portfolio import PortfolioLedger, order_request

SHANGHAI = ZoneInfo("Asia/Shanghai")


def rebalance_client_id(batch_id, side, symbol):
    return hashlib.sha256(f"{batch_id}:{side}:{symbol}".encode()).hexdigest()[:24]


def _accepts_keyword(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _submit_to_broker(broker, request: OrderRequest, *, wait_settlement: bool = True) -> str:
    if not wait_settlement and _accepts_keyword(broker.submit, "wait_settlement"):
        return broker.submit(request, wait_settlement=False)
    return broker.submit(request)


def _account_command(method):
    @wraps(method)
    def run(engine, *args, **kwargs):
        with engine.ledger.account_command(engine.account_id):
            return method(engine, *args, **kwargs)
    return run


class ExecutionEngine:
    def __init__(self, ledger: PortfolioLedger, broker: Broker, strategy_id: str):
        self.ledger, self.broker, self.strategy_id = ledger, broker, strategy_id
        self.account_id = broker.account_id
        self.queue = SimpleQueue()
        broker.start(self.queue.put)

    def sync(self):
        events = list(self.broker.poll())
        while True:
            try:
                events.append(self.queue.get_nowait())
            except Empty:
                break
        for event in events:
            if event.account_id != self.account_id:
                raise ValueError("broker event account identity mismatch")
            self.ledger.ingest_event(event, self.strategy_id)
            if event.kind == "adapter_error":
                raise RuntimeError(f"broker event normalization/connection error: {event.detail}")
        self.ledger.replay_identified_events(self.account_id, self.strategy_id)
        return len(events)

    def _validate_live(self, quotes, signal_date, trade_date, now, *, allow_call_auction: bool = False):
        if not self.broker.requires_fresh_quotes:
            return
        local = now.astimezone(SHANGHAI)
        if local.date().isoformat() != trade_date or signal_date is not None and not 0 < (local.date() - datetime.fromisoformat(signal_date).date()).days <= 7:
            raise ValueError("live execution requires today's date and a signal within 7 days")
        clock = local.time().replace(tzinfo=None)
        in_continuous = time(9, 30) <= clock <= time(11, 30) or time(13) <= clock < time(14, 57)
        in_call_auction = allow_call_auction and time(9, 15) <= clock < time(9, 25)
        if local.weekday() >= 5 or not (in_continuous or in_call_auction):
            raise ValueError("outside continuous trading session")
        for quote in quotes.values():
            age = (local - quote.timestamp.astimezone(SHANGHAI)).total_seconds()
            if not -2 <= age <= 30 or quote.source != "xtquant":
                raise ValueError(f"stale/unverified live quote: {quote.symbol}")
            if quote.upper_limit is None or quote.lower_limit is None:
                raise ValueError(f"missing exchange price limits: {quote.symbol}")
        if self.ledger.allocations(self.account_id).state():
            return  # Mixed accounts recheck the specific side at every dispatch.
        snapshot = self.broker.snapshot()
        reconciliation = self.ledger.reconciliation(self.account_id, snapshot)
        if not reconciliation["ok"]:
            raise AccountReconciliationBlocked(reconciliation)
        return snapshot

    def _dispatch(self, request, *, snapshot=None, deadline=None, wait_settlement: bool = True, async_peers=None):
        """Reserve once, commit locally, then dispatch once; never retry a write."""
        if snapshot is None and (self.ledger.risk_required or self.ledger.allocations(self.account_id).state()):
            snapshot = self.broker.snapshot()
        if not self.ledger.reserve(request, snapshot=snapshot, dispatch=True, async_peers=async_peers or ()):
            return
        try:
            if deadline is not None and datetime.now(SHANGHAI) >= deadline:
                raise OrderDisabled("order dispatch deadline expired")
            broker_id = _submit_to_broker(self.broker, request, wait_settlement=wait_settlement)
            if broker_id and str(broker_id) not in {"-1", "0"}:
                self.ledger.update_status(request.client_id, "submitted", str(broker_id))
            elif not wait_settlement and broker_id == "":
                self.ledger.update_status(
                    request.client_id, "sending", detail="dispatched awaiting broker order id"
                )
                if async_peers is not None:
                    async_peers.add(request.client_id)
            else:
                raise RuntimeError("broker returned no confirmed order identity")
        except OrderDisabled as exc:
            self.ledger.update_status(request.client_id, "rejected", detail=str(exc))
        except Exception as exc:
            self.ledger.update_status(request.client_id, "unknown", detail=str(exc))

    @_account_command
    def submit_order(self, *, client_id: str, symbol: str, side: str, quantity: int,
                     limit_price: float, quote: Quote, now: datetime,
                     allow_call_auction: bool = False, allow_concurrent_same_day: bool = False,
                     deadline: datetime | None = None):
        """Strategy-neutral explicit limit order with a caller's durable identity.

        Rebalance and explicit orders share reservation, dispatch, fills and cancel.
        A repeated identity is a read/recovery operation, never a second submit.
        """
        if now.tzinfo is None:
            raise ValueError("now must be timezone aware")
        if not client_id or len(client_id) > 24 or not client_id.isascii() or not client_id.isalnum():
            raise ValueError("client_id must be 1..24 ASCII letters/digits")
        symbol = TickerMapper.normalize(symbol)
        day = now.astimezone(SHANGHAI).date().isoformat()
        request = OrderRequest(client_id, self.account_id, self.strategy_id, "explicit",
                               symbol, side, quantity, positive(limit_price, "limit price"), day)
        self.sync()
        existing = self.ledger.order(client_id)
        if existing:
            self.ledger.validate_identity(request, existing)
            return self.order_status(client_id)
        if side not in {"buy", "sell"} or type(quantity) is not int or quantity <= 0:
            raise ValueError("invalid side/quantity")
        if quote.symbol != symbol or not quote.tradable:
            raise ValueError("instrument is not tradable or quote symbol differs")
        ticks = limit_price / quote.price_tick
        if not math.isclose(ticks, round(ticks), rel_tol=0, abs_tol=1e-7):
            raise ValueError("limit price violates exchange tick")
        if quote.lower_limit is not None and limit_price < quote.lower_limit - 1e-8 or quote.upper_limit is not None and limit_price > quote.upper_limit + 1e-8:
            raise ValueError("limit price outside exchange limits")
        if side == "buy" and quote.buy_quantity(quantity) != quantity:
            raise ValueError("buy quantity violates exchange lot")
        unresolved = self.ledger.unresolved(self.account_id, self.strategy_id)
        if unresolved:
            if not allow_concurrent_same_day:
                raise RuntimeError("strategy has unresolved orders; reconcile before another submission")
            blocking = [
                r for r in unresolved
                if r["trade_date"] != day
                or r["status"] in {"sending", "unknown"}
                or (r["symbol"] == symbol and r["side"] == side)
            ]
            if blocking:
                raise RuntimeError("strategy has blocking unresolved orders; reconcile before another submission")
        self.ledger.advance_day(self.account_id, self.strategy_id, day)
        snapshot = self._validate_live({symbol: quote}, None, day, now, allow_call_auction=allow_call_auction)
        if hasattr(self.broker, "set_quotes"):
            self.broker.set_quotes({symbol: quote})
        self._dispatch(request, deadline=deadline, snapshot=snapshot)
        return self.order_status(client_id)

    @_account_command
    def submit_order_batch(
        self,
        orders: list[dict],
        quotes: dict[str, Quote],
        *,
        now: datetime,
        allow_call_auction: bool = False,
        allow_concurrent_same_day: bool = False,
        deadline: datetime | None = None,
        wait_settlement: bool = True,
    ) -> list[dict]:
        """Validate once and dispatch a batch of explicit limit orders under a tight auction deadline."""
        if now.tzinfo is None:
            raise ValueError("now must be timezone aware")
        if not orders:
            return []
        day = now.astimezone(SHANGHAI).date().isoformat()
        self.sync()
        batch_quotes = {}
        prepared = []
        seen_client_ids: set[str] = set()
        seen_new_pairs: set[tuple[str, str]] = set()
        for item in orders:
            client_id = item["client_id"]
            if not client_id or len(client_id) > 24 or not client_id.isascii() or not client_id.isalnum():
                raise ValueError("client_id must be 1..24 ASCII letters/digits")
            if client_id in seen_client_ids:
                raise ValueError(f"duplicate client_id in batch: {client_id}")
            seen_client_ids.add(client_id)
            symbol = TickerMapper.normalize(item["symbol"])
            side = item["side"]
            quantity = item["quantity"]
            limit_price = item["limit_price"]
            request = OrderRequest(
                client_id, self.account_id, self.strategy_id, "explicit",
                symbol, side, quantity, positive(limit_price, "limit price"), day,
            )
            # 先解析已有订单身份（幂等恢复/只读查询不得被行情缺失或未结闸门阻断）
            existing = self.ledger.order(client_id)
            if existing:
                self.ledger.validate_identity(request, existing)
                prepared.append((item, None, self.order_status(client_id)))
                continue
            if side not in {"buy", "sell"} or type(quantity) is not int or quantity <= 0:
                raise ValueError("invalid side/quantity")
            pair = (symbol, side)
            if pair in seen_new_pairs:
                raise ValueError(f"duplicate (symbol, side) in batch: {symbol}/{side}")
            if (symbol, "sell" if side == "buy" else "buy") in seen_new_pairs:
                raise ValueError("opposing orders in batch")
            seen_new_pairs.add(pair)
            quote = quotes.get(symbol)
            if quote is None or quote.symbol != symbol or not quote.tradable:
                prepared.append((item, None, {"client_id": client_id, "symbol": symbol, "status": "skipped_missing_quote"}))
                continue
            ticks = limit_price / quote.price_tick
            if not math.isclose(ticks, round(ticks), rel_tol=0, abs_tol=1e-7):
                raise ValueError("limit price violates exchange tick")
            if quote.lower_limit is not None and limit_price < quote.lower_limit - 1e-8 or quote.upper_limit is not None and limit_price > quote.upper_limit + 1e-8:
                raise ValueError("limit price outside exchange limits")
            if side == "buy" and quote.buy_quantity(quantity) != quantity:
                raise ValueError("buy quantity violates exchange lot")
            batch_quotes[symbol] = quote
            prepared.append((item, request, None))

        new_requests = [req for _, req, _ in prepared if req is not None]
        snapshot = None
        mixed = False
        if new_requests:
            unresolved = self.ledger.unresolved(self.account_id, self.strategy_id)
            if unresolved:
                if not allow_concurrent_same_day:
                    raise RuntimeError("strategy has unresolved orders; reconcile before another submission")
                batch_pairs = {(req.symbol, req.side) for req in new_requests}
                blocking = [
                    r for r in unresolved
                    if r["trade_date"] != day
                    or r["status"] in {"sending", "unknown"}
                    or (r["symbol"], r["side"]) in batch_pairs
                ]
                if blocking:
                    raise RuntimeError("strategy has blocking unresolved orders; reconcile before another submission")
            self.ledger.advance_day(self.account_id, self.strategy_id, day)
            snapshot = self._validate_live(batch_quotes, None, day, now, allow_call_auction=allow_call_auction)
            mixed = self.ledger.allocations(self.account_id).state() is not None
            if mixed:
                snapshot = self.broker.snapshot()
                if not isinstance(snapshot, dict):
                    raise ValueError("missing account snapshot for batch")
            self.ledger.check_batch(self.account_id, self.strategy_id, new_requests, snapshot)
            if hasattr(self.broker, "set_quotes"):
                self.broker.set_quotes(batch_quotes)

        results = []
        async_peers = set()
        halted_reason: str | None = None
        for item, request, preset in prepared:
            if preset is not None:
                results.append(preset)
                continue
            if halted_reason is not None:
                results.append({
                    "client_id": request.client_id,
                    "symbol": request.symbol,
                    "status": "skipped_unresolved",
                    "detail": halted_reason,
                })
                continue
            if deadline is not None and datetime.now(SHANGHAI) >= deadline:
                results.append({"client_id": request.client_id, "symbol": request.symbol, "status": "skipped_deadline"})
                continue
            try:
                # The preflight snapshot covers the first mixed-account or risk-managed request only.
                current = snapshot
                if mixed or self.ledger.risk_required:
                    snapshot = None
                self._dispatch(request, snapshot=current, deadline=deadline, wait_settlement=wait_settlement,
                               async_peers=async_peers)
                status_row = self.order_status(request.client_id)
                results.append(status_row)
                # 仅显式确认异步入柜台（sending）或已确认/已拒单可继续后续新单；
                # 一旦前序兄弟单因超时/异常落入 unknown，立即停止后续新单避免资金与仓位状态发散。
                if status_row.get("status") == "unknown":
                    halted_reason = f"halted after unknown order {request.client_id}"
            except SymbolBlocked as exc:
                results.append({"client_id": request.client_id, "symbol": request.symbol,
                                "status": "skipped_protected", "detail": exc.reconciliation["blocked"]})
            except Exception as exc:  # noqa: BLE001 - expose each failed submission for reconciliation
                results.append({"client_id": request.client_id, "symbol": request.symbol, "status": "error", "detail": str(exc)})
                halted_reason = f"halted after dispatch error on {request.client_id}: {exc}"
        return results

    def order_status(self, client_id: str, *, refresh=False):
        if refresh:
            self.sync()
        row = self.ledger.order(client_id)
        if not row or row["account"] != self.account_id or row["strategy"] != self.strategy_id:
            raise ValueError("order is not owned by this strategy")
        settled = row["status"] in TERMINAL and not self.ledger.pending(row)
        outcome = ("filled" if settled and row["filled"] == row["quantity"] else
                   "partially_filled_canceled" if settled and row["status"] == "canceled" and row["filled"] else
                   row["status"] if settled else "awaiting_trades" if row["status"] in TERMINAL else
                   "unknown" if row["status"] in {"sending", "unknown"} else "pending")
        return {**row, "accepted": bool(row["broker_id"]) and row["status"] != "rejected",
                "settled": settled, "success": settled and row["filled"] == row["quantity"],
                "failed": settled and row["status"] == "rejected",
                "outcome": outcome, "cancellation": self.ledger.cancellation(client_id)}

    @_account_command
    def rebalance(self, targets: dict[str, float], quotes: dict[str, Quote], *,
                  signal_date: str, trade_date: str, now: datetime):
        if now.tzinfo is None:
            raise ValueError("now must be timezone aware")
        started = monotonic()
        signal_date, trade_date = iso_day(signal_date), iso_day(trade_date)
        normalized = {TickerMapper.normalize(s): float(w) for s, w in targets.items()}
        if len(normalized) != len(targets) or any(not math.isfinite(w) or w < 0 for w in normalized.values()) or sum(normalized.values()) > 1 + 1e-8:
            raise ValueError("invalid/duplicate target weights")
        self.sync()
        self.ledger.advance_day(self.account_id, self.strategy_id, trade_date)
        positions = self.ledger.positions(self.account_id, self.strategy_id)
        required = set(normalized) | set(positions)
        if required - set(quotes):
            raise ValueError(f"missing quotes/marks: {sorted(required - set(quotes))}")
        for symbol in required:
            if quotes[symbol].symbol != symbol:
                raise ValueError("quote symbol mismatch")
        self._validate_live({s: quotes[s] for s in required}, signal_date, trade_date, now)
        if hasattr(self.broker, "set_quotes"):
            self.broker.set_quotes(quotes)
        # Recover the original fixed target share counts after a process restart.
        batch = self.ledger.get_batch(self.account_id, self.strategy_id, trade_date)
        if batch:
            payload = json.loads(batch["payload"])
            if payload["weights"] != normalized or batch["signal_date"] != signal_date:
                raise ValueError("rebalance input changed after durable plan creation")
            batch_id = batch["id"]
        else:
            if self.ledger.unresolved(self.account_id, self.strategy_id):
                raise RuntimeError("previous rebalance has unresolved orders")
            equity = self.ledger.wallet(self.account_id, self.strategy_id)["cash"] + sum(
                p["quantity"] * quotes[s].price for s, p in positions.items())
            desired = {s: quotes[s].buy_quantity(equity * normalized.get(s, 0.) / quotes[s].price) for s in required}
            payload = {"weights": normalized, "desired": desired, "planning_equity": equity,
                       "price_sources": {s: {"price": quotes[s].price, "source": quotes[s].source,
                                             "timestamp": quotes[s].timestamp.isoformat()} for s in required}}
            batch_id = self.ledger.create_batch(self.account_id, self.strategy_id, signal_date, trade_date, payload)
        orders = self.ledger.orders(self.account_id, self.strategy_id)
        if any(r["status"] in {"sending", "unknown"} for r in orders):
            return {"batch_id": batch_id, "status": "unknown"}
        replacements = {
            row["client_id"]: hashlib.sha256(f"{row['client_id']}:replacement".encode()).hexdigest()[:24]
            for row in orders if row["batch_id"] == batch_id
            and row["client_id"] == rebalance_client_id(batch_id, row["side"], row["symbol"])
            and self.ledger.has_verified_non_dispatch(row)
        }

        def active_batch_orders():
            rows = {row["client_id"]: row for row in self.ledger.orders(self.account_id, self.strategy_id)
                    if row["batch_id"] == batch_id}
            return [row for client_id, row in rows.items() if replacements.get(client_id) not in rows]

        for side in ("sell", "buy"):
            if side == "buy":
                if any(r["side"] == "sell" and (r["status"] != "filled" or r["filled"] != r["quantity"])
                       for r in active_batch_orders()):
                    return {"batch_id": batch_id, "status": "waiting_sells"}
            for symbol in sorted(payload["desired"]):
                p = self.ledger.positions(self.account_id, self.strategy_id).get(symbol, {})
                current, desired = p.get("quantity", 0), payload["desired"][symbol]
                diff = desired - current
                if (side == "sell" and diff >= 0) or (side == "buy" and diff <= 0):
                    continue
                quote = quotes[symbol]
                if not quote.tradable:
                    continue
                original_id = rebalance_client_id(batch_id, side, symbol)
                client_id = replacements.get(original_id, original_id)
                if self.ledger.order(client_id):
                    continue
                price = round(round(quote.price / quote.price_tick) * quote.price_tick, 8)
                if quote.upper_limit is not None and price >= quote.upper_limit - 1e-8 and side == "buy":
                    continue
                if quote.lower_limit is not None and price <= quote.lower_limit + 1e-8 and side == "sell":
                    continue
                if side == "sell":
                    available = self.ledger.available_shares(self.account_id, self.strategy_id, symbol)
                    quantity = min(-diff, available) if desired == 0 else quote.buy_quantity(min(-diff, available))
                else:
                    available = self.ledger.available_cash(self.account_id, self.strategy_id)
                    quantity = quote.buy_quantity(diff)
                    while quantity > 0 and quantity * price + self.ledger.fee(quantity * price) > available + 1e-7:
                        quantity = quote.buy_quantity(quantity - quote.buy_step)
                if quantity <= 0:
                    continue
                # A long sequence of broker acknowledgements can outlive the
                # quote TTL. Recheck at dispatch, including physical balances
                # after the preceding fills, rather than only at batch entry.
                snapshot = self._validate_live({symbol: quote}, signal_date, trade_date,
                                               now + timedelta(seconds=monotonic() - started))
                request = OrderRequest(client_id, self.account_id, self.strategy_id, batch_id,
                                       symbol, side, quantity, price, trade_date)
                self._dispatch(request, snapshot=snapshot)
                dispatch_status = self.ledger.order(client_id)["status"]
                if dispatch_status == "rejected":
                    return {"batch_id": batch_id, "status": "rejected"}
                if dispatch_status in {"sending", "unknown"}:
                    return {"batch_id": batch_id, "status": "unknown"}
            self.sync()
        orders = active_batch_orders()
        unresolved = [r for r in orders if r["status"] not in TERMINAL or self.ledger.pending(r)]
        failed = [r for r in orders if r["status"] in {"rejected", "canceled"}]
        owned = self.ledger.positions(self.account_id, self.strategy_id)
        deviations = {s: {"target": qty, "actual": owned.get(s, {}).get("quantity", 0)}
                      for s, qty in payload["desired"].items() if qty != owned.get(s, {}).get("quantity", 0)}
        status = ("pending" if unresolved else "incomplete" if failed
                  else "completed_with_deviation" if deviations else "completed")
        return {"batch_id": batch_id, "status": status, "quantity_deviations": deviations}

    @_account_command
    def cancel(self, client_id: str):
        self.sync()
        row = self.ledger.order(client_id)
        if not row or row["account"] != self.account_id or row["strategy"] != self.strategy_id:
            raise ValueError("order is not owned by this strategy")
        snapshot = None
        if (row["status"] not in TERMINAL and not self.ledger.cancellation(client_id)
                and (self.broker.requires_fresh_quotes or self.ledger.allocations(self.account_id).state())):
            snapshot = self.broker.snapshot()
            if not isinstance(snapshot, dict):
                raise ValueError("missing account snapshot for cancellation")
        if not self.ledger.claim_cancel(client_id, self.account_id, self.strategy_id, snapshot=snapshot):
            return self.order_status(client_id)
        try:
            self.broker.cancel(order_request(row), row["broker_id"])
        except Exception as exc:
            self.ledger.cancel_result(client_id, "unknown", str(exc))
            self.ledger.update_status(client_id, "cancel_pending", detail=f"cancel outcome unknown: {exc}")
            raise
        # A cancel acknowledgement is not a canceled order: wait for push/poll.
        self.ledger.cancel_result(client_id, "acknowledged")
        self.sync()
        return self.order_status(client_id)

    def snapshot(self, quotes: dict[str, Quote]):
        positions = self.ledger.positions(self.account_id, self.strategy_id)
        if set(positions) - set(quotes):
            raise ValueError("missing position valuation")
        cash = self.ledger.wallet(self.account_id, self.strategy_id)["cash"]
        equity = cash + sum(p["quantity"] * quotes[s].price for s, p in positions.items())
        return {"cash": cash, "available_cash": self.ledger.available_cash(self.account_id, self.strategy_id),
                "equity": equity, "positions": [
                    {**p, "price": quotes[s].price, "market_value": p["quantity"] * quotes[s].price,
                     "weight": p["quantity"] * quotes[s].price / equity if equity else 0.,
                     "available": self.ledger.available_shares(self.account_id, self.strategy_id, s)}
                    for s, p in sorted(positions.items())]}

    def close(self):
        self.broker.close()
