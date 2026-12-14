"""Durable virtual portfolios; broker account positions never imply ownership.

All balances, reservations and fills are changed under SQLite BEGIN IMMEDIATE.
One database must be shared by all strategies trading the same physical account.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from src.broker_contracts import BrokerEvent, OrderRequest, TERMINAL
from src.datahub.ticker import TickerMapper
from src.execution_targets import iso_day
from src.trading.models import positive
from src.utils.commission import ChinaStockCommission


@dataclass(frozen=True)
class LedgerSnapshot:
    wallet: dict
    positions: dict[str, dict]
    batches: list[dict]
    orders: list[dict]
    latest_rebalance_payload: dict


@dataclass(frozen=True)
class LedgerTable:
    columns: tuple[str, ...]
    rows: list[tuple]

    @classmethod
    def from_cursor(cls, cursor: sqlite3.Cursor) -> LedgerTable:
        return cls(tuple(column[0] for column in cursor.description or ()), [tuple(row) for row in cursor])


class UnresolvedRollover(RuntimeError):
    def __init__(self, wallet_day: str, orders: list[dict]):
        super().__init__("previous-day orders unresolved; reconcile before rollover")
        self.wallet_day = wallet_day
        self.orders = orders


def positions_outside_strategy(snapshot: dict, strategy_positions: dict[str, dict]) -> list[dict]:
    """Return broker positions not attributed to one strategy.

    The quantity and sellable residuals are derived from the physical account
    snapshot. Price and market value are broker facts when available; the
    outside market value is an estimate at the broker price per share.
    """
    def optional_metric(value) -> float | None:
        if value is None:
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    actual: dict[str, dict] = {}
    for position in snapshot.get("positions", []):
        symbol = TickerMapper.normalize(str(position.get("symbol", "")))
        quantity = int(position.get("quantity", 0))
        sellable = int(position.get("sellable", 0))
        if quantity < 0 or not 0 <= sellable <= quantity:
            raise ValueError(f"invalid broker position for {symbol}")
        current = actual.setdefault(
            symbol,
            {
                "symbol": symbol,
                "name": "",
                "quantity": 0,
                "sellable": 0,
                "cost_price": None,
                "price": None,
                "market_value": None,
            },
        )
        current["quantity"] += quantity
        current["sellable"] += sellable
        if not current["name"] and position.get("name"):
            current["name"] = str(position["name"])
        for key in ("cost_price", "price"):
            value = optional_metric(position.get(key))
            if current[key] is None and value is not None:
                current[key] = value
        value = optional_metric(position.get("market_value"))
        if value is not None:
            current["market_value"] = float(current["market_value"] or 0.0) + value

    strategy = {
        TickerMapper.normalize(symbol): {
            "quantity": int(position.get("quantity", 0)),
            "sellable": int(position.get("sellable", 0)),
        }
        for symbol, position in strategy_positions.items()
    }
    holdings = []
    for symbol, position in actual.items():
        owned = strategy.get(symbol, {})
        owned_quantity = int(owned.get("quantity", 0))
        owned_sellable = int(owned.get("sellable", 0))
        outside_quantity = max(position["quantity"] - owned_quantity, 0)
        if outside_quantity <= 0:
            continue
        outside_sellable = max(position["sellable"] - owned_sellable, 0)
        market_value = position["market_value"]
        if market_value is None and position["price"] is not None:
            market_value = position["quantity"] * position["price"]
        outside_market_value = None
        if market_value is not None and position["quantity"] > 0:
            outside_market_value = market_value * outside_quantity / position["quantity"]
        holdings.append(
            {
                "symbol": symbol,
                "name": position["name"],
                "broker_quantity": position["quantity"],
                "broker_sellable": position["sellable"],
                "strategy_quantity": owned_quantity,
                "strategy_sellable": owned_sellable,
                "outside_quantity": outside_quantity,
                "outside_sellable": outside_sellable,
                "cost_price": position["cost_price"],
                "price": position["price"],
                "broker_market_value": market_value,
                "outside_market_value": outside_market_value,
            }
        )
    return sorted(
        holdings,
        key=lambda row: (
            row["outside_market_value"] is None,
            -(row["outside_market_value"] or 0.0),
            row["symbol"],
        ),
    )


class PortfolioLedger:
    def __init__(self, path: str | Path, *, read_only: bool = False, rebuildable: bool = False):
        """Use reduced SQLite sync only when the caller can rebuild the ledger."""
        path = Path(path)
        if not read_only:
            path.parent.mkdir(parents=True, exist_ok=True)
        target = f"{path.resolve().as_uri()}?mode=ro" if read_only else str(path)
        self._db = sqlite3.connect(target, uri=read_only, timeout=30, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.commission = ChinaStockCommission()
        if not read_only:
            try:
                self._initialize_storage(rebuildable)
            except BaseException:
                self.close()
                raise

    def _initialize_storage(self, rebuildable: bool) -> None:
        self._db.execute("PRAGMA journal_mode=WAL")
        if rebuildable:
            self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript("""
        CREATE TABLE IF NOT EXISTS wallets(
          account TEXT, strategy TEXT, cash REAL NOT NULL, initial_cash REAL NOT NULL,
          day TEXT NOT NULL, PRIMARY KEY(account,strategy));
        CREATE TABLE IF NOT EXISTS positions(
          account TEXT, strategy TEXT, symbol TEXT, quantity INTEGER NOT NULL,
          sellable INTEGER NOT NULL, cost REAL NOT NULL, PRIMARY KEY(account,strategy,symbol));
        CREATE TABLE IF NOT EXISTS batches(
          id TEXT PRIMARY KEY, account TEXT, strategy TEXT, signal_date TEXT, trade_date TEXT,
          digest TEXT, payload TEXT, UNIQUE(account,strategy,trade_date));
        CREATE TABLE IF NOT EXISTS orders(
          client_id TEXT PRIMARY KEY, account TEXT, strategy TEXT, batch_id TEXT, symbol TEXT,
          side TEXT, quantity INTEGER, limit_price REAL, trade_date TEXT, status TEXT,
          broker_id TEXT DEFAULT '', filled INTEGER DEFAULT 0, reported INTEGER DEFAULT 0,
          notional REAL DEFAULT 0, fee REAL DEFAULT 0, detail TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS fills(
          account TEXT, trade_date TEXT, trade_id TEXT, client_id TEXT, quantity INTEGER,
          price REAL, fee REAL, symbol TEXT, PRIMARY KEY(account,trade_date,symbol,trade_id));
        CREATE TABLE IF NOT EXISTS events(
          id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS adjustments(
          id TEXT PRIMARY KEY, account TEXT, strategy TEXT, day TEXT, detail TEXT);
        CREATE TABLE IF NOT EXISTS cancel_requests(
          client_id TEXT PRIMARY KEY, state TEXT NOT NULL, detail TEXT DEFAULT '');
        """)

    @contextmanager
    def transaction(self, *, write: bool = True):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with self._db:
                yield

    def fee(self, notional: float) -> float:
        return self.commission.getcommission(1, notional) if notional > 0 else 0.

    def create_portfolio(self, account: str, strategy: str, cash: float, day: str):
        positive(cash, "initial_cash")
        if not account or not strategy:
            raise ValueError("account and strategy are required")
        day = iso_day(day)
        with self.transaction():
            existing = self._db.execute("SELECT * FROM wallets WHERE account=? AND strategy=?", (account, strategy)).fetchone()
            if existing:
                if not math.isclose(existing["initial_cash"], cash, abs_tol=1e-8):
                    raise ValueError("existing portfolio capital differs; use a new portfolio")
                return
            self._db.execute("INSERT INTO wallets VALUES(?,?,?,?,?)", (account, strategy, cash, cash, day))

    def wallet(self, account, strategy):
        row = self._db.execute("SELECT * FROM wallets WHERE account=? AND strategy=?", (account, strategy)).fetchone()
        if row is None:
            raise ValueError("portfolio not initialized")
        return dict(row)

    def wallets(self) -> list[dict]:
        return [dict(row) for row in self._db.execute(
            "SELECT * FROM wallets ORDER BY day DESC, account, strategy")]

    def positions(self, account, strategy):
        return {r["symbol"]: dict(r) for r in self._db.execute(
            "SELECT * FROM positions WHERE account=? AND strategy=? AND quantity>0", (account, strategy))}

    def orders(self, account, strategy):
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM orders WHERE account=? AND strategy=? ORDER BY rowid", (account, strategy))]

    def rebalance_history(self, account: str, strategy: str) -> list[dict]:
        return [dict(row) for row in self._db.execute("""
            SELECT id, signal_date, trade_date
            FROM batches WHERE account=? AND strategy=? ORDER BY trade_date DESC
        """, (account, strategy))]

    def latest_rebalance_payload(self, account: str, strategy: str) -> dict:
        row = self._db.execute("""
            SELECT payload FROM batches WHERE account=? AND strategy=? ORDER BY trade_date DESC LIMIT 1
        """, (account, strategy)).fetchone()
        return json.loads(row["payload"]) if row else {}

    def read_snapshot(self, account: str, strategy: str) -> LedgerSnapshot:
        with self.transaction(write=False):
            return LedgerSnapshot(
                self.wallet(account, strategy),
                self.positions(account, strategy),
                self.rebalance_history(account, strategy),
                self.orders(account, strategy),
                self.latest_rebalance_payload(account, strategy),
            )

    def read_activity(self) -> tuple[LedgerTable, LedgerTable]:
        """Return the fills and corporate-action proxy rows with their export columns."""
        with self.transaction(write=False):
            fills = LedgerTable.from_cursor(self._db.execute("SELECT * FROM fills ORDER BY rowid"))
            adjustments = LedgerTable.from_cursor(self._db.execute("SELECT * FROM adjustments ORDER BY rowid"))
            return fills, adjustments

    @staticmethod
    def pending(row):
        # Terminal order pushes can arrive before the matching trade push.
        return max(0, (row["reported"] if row["status"] in TERMINAL else row["quantity"]) - row["filled"])

    def available_cash(self, account, strategy):
        cash = self.wallet(account, strategy)["cash"]
        for r in self._pending_orders(account, strategy):
            remaining = self.pending(r)
            if remaining and r["side"] == "buy":
                amount = remaining * r["limit_price"]
                cash -= amount + max(0., self.fee(r["notional"] + amount) - r["fee"])
        return cash

    def available_shares(self, account, strategy, symbol):
        position = self.positions(account, strategy).get(symbol, {})
        pending = sum(self.pending(r) for r in self._pending_orders(account, strategy)
                      if r["symbol"] == symbol and r["side"] == "sell")
        return max(0, position.get("sellable", 0) - pending)

    def unresolved(self, account, strategy):
        return self._pending_orders(account, strategy)

    def _pending_orders(self, account, strategy):
        return [dict(r) for r in self._db.execute(
            """SELECT * FROM orders WHERE account=? AND strategy=? AND
               (status NOT IN ('filled','canceled','rejected') OR reported>filled)""", (account, strategy))]

    def advance_day(self, account, strategy, day):
        day = iso_day(day)
        with self.transaction():
            old = self.wallet(account, strategy)["day"]
            if day < old:
                raise ValueError("portfolio time cannot go backwards")
            if day > old:
                unresolved = self.unresolved(account, strategy)
                if unresolved:
                    raise UnresolvedRollover(old, unresolved)
                self._db.execute("UPDATE positions SET sellable=quantity WHERE account=? AND strategy=?", (account, strategy))
                self._db.execute("UPDATE wallets SET day=? WHERE account=? AND strategy=?", (day, account, strategy))

    def seed_position(self, account, strategy, symbol, quantity, sellable, cost):
        """Explicit migration only; never infer strategy ownership from a snapshot."""
        symbol = TickerMapper.normalize(symbol)
        if not isinstance(quantity, int) or not 0 <= sellable <= quantity or quantity <= 0:
            raise ValueError("invalid seed quantity")
        positive(cost, "position cost")
        with self.transaction():
            self.wallet(account, strategy)
            self._db.execute("INSERT INTO positions VALUES(?,?,?,?,?,?)",
                            (account, strategy, symbol, quantity, sellable, cost))

    def create_batch(self, account, strategy, signal_date, trade_date, payload):
        signal_date, trade_date = iso_day(signal_date), iso_day(trade_date)
        if signal_date >= trade_date:
            raise ValueError("signal must precede execution date")
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        batch_id = hashlib.sha256(f"{account}|{strategy}|{trade_date}".encode()).hexdigest()[:24]
        with self.transaction():
            self.wallet(account, strategy)
            row = self._db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row and (row["digest"] != digest or row["signal_date"] != signal_date):
                raise ValueError("different rebalance already exists for this strategy/date")
            if not row:
                self._db.execute("INSERT INTO batches VALUES(?,?,?,?,?,?,?)",
                                (batch_id, account, strategy, signal_date, trade_date, digest, encoded))
        return batch_id

    def get_batch(self, account, strategy, trade_date):
        row = self._db.execute("SELECT * FROM batches WHERE account=? AND strategy=? AND trade_date=?",
                              (account, strategy, iso_day(trade_date))).fetchone()
        return dict(row) if row else None

    def reserve(self, order: OrderRequest):
        """Return False for an existing identity; never send it again after restart."""
        if order.side not in {"buy", "sell"} or type(order.quantity) is not int or order.quantity <= 0:
            raise ValueError("invalid order")
        positive(order.limit_price, "limit price")
        with self.transaction():
            existing = self.order(order.client_id)
            if existing:
                self.validate_identity(order, existing)
                return False
            if self.wallet(order.account_id, order.strategy_id)["day"] != order.trade_date:
                raise ValueError("order date differs from portfolio date")
            if order.side == "buy":
                required = order.quantity * order.limit_price + self.fee(order.quantity * order.limit_price)
                if required > self.available_cash(order.account_id, order.strategy_id) + 1e-7:
                    raise ValueError("insufficient strategy cash")
            elif order.quantity > self.available_shares(order.account_id, order.strategy_id, order.symbol):
                raise ValueError("insufficient settled strategy shares")
            self._db.execute("""INSERT INTO orders(client_id,account,strategy,batch_id,symbol,side,quantity,
              limit_price,trade_date,status) VALUES(?,?,?,?,?,?,?,?,?,'sending')""",
              (order.client_id, order.account_id, order.strategy_id, order.batch_id, order.symbol,
               order.side, order.quantity, order.limit_price, order.trade_date))
        return True

    @staticmethod
    def validate_identity(order, existing):
        expected = (order.account_id, order.strategy_id, order.batch_id, order.symbol,
                    order.side, order.quantity, order.limit_price, order.trade_date)
        actual = tuple(existing[k] for k in ("account", "strategy", "batch_id", "symbol",
                                             "side", "quantity", "limit_price", "trade_date"))
        if actual != expected:
            raise ValueError("client_id reused with different order parameters")

    def claim_cancel(self, client_id, account, strategy):
        """Durably claim one cancellation before making any remote request."""
        with self.transaction():
            row = self.order(client_id)
            if not row or row["account"] != account or row["strategy"] != strategy:
                raise ValueError("order is not owned by this strategy")
            if row["status"] in TERMINAL:
                return False
            if not row["broker_id"]:
                raise RuntimeError("unknown broker id; reconcile rather than cancel blindly")
            inserted = self._db.execute(
                "INSERT OR IGNORE INTO cancel_requests(client_id,state) VALUES(?,'sending')",
                (client_id,)).rowcount
            if inserted:
                self._db.execute("UPDATE orders SET status='cancel_pending' WHERE client_id=?", (client_id,))
            return bool(inserted)

    def cancel_result(self, client_id, state, detail=""):
        with self.transaction():
            self._db.execute("UPDATE cancel_requests SET state=?,detail=? WHERE client_id=?",
                            (state, detail, client_id))

    def cancellation(self, client_id):
        row = self._db.execute("SELECT * FROM cancel_requests WHERE client_id=?", (client_id,)).fetchone()
        return dict(row) if row else None

    def order(self, client_id):
        row = self._db.execute("SELECT * FROM orders WHERE client_id=?", (client_id,)).fetchone()
        return dict(row) if row else None

    def update_status(self, client_id, status, broker_id="", reported=0, detail=""):
        with self.transaction():
            row = self.order(client_id)
            if row is None:
                return
            if not 0 <= reported <= row["quantity"]:
                raise ValueError("invalid reported fill quantity")
            if row["broker_id"] and broker_id and broker_id != row["broker_id"]:
                raise ValueError("conflicting broker identity")
            if row["status"] in TERMINAL and status != "filled":
                status = row["status"]
            elif row["status"] in {"partial", "cancel_pending"} and status == "submitted":
                status = row["status"]  # A delayed acknowledgement cannot undo progress.
            if row["filled"] == row["quantity"]:
                status = "filled"
            self._db.execute("UPDATE orders SET status=?,broker_id=?,reported=?,detail=? WHERE client_id=?",
                            (status, broker_id or row["broker_id"], max(reported, row["reported"], row["filled"]),
                             detail or row["detail"], client_id))

    def resolve_event(self, event: BrokerEvent):
        row = self.order(event.client_id) if event.client_id else None
        if not event.client_id and event.broker_id:
            # Broker order ids may repeat across days: constrain by event day.
            rows = list(self._db.execute("SELECT * FROM orders WHERE account=? AND broker_id=? AND trade_date=?",
                        (event.account_id, event.broker_id, event.timestamp.date().isoformat())))
            row = dict(rows[0]) if len(rows) == 1 else None
        if row and (row["account"] != event.account_id or
                    (event.symbol and row["symbol"] != event.symbol) or
                    (event.side and row["side"] != event.side) or
                    (row["broker_id"] and event.broker_id and row["broker_id"] != event.broker_id) or
                    row["trade_date"] != event.timestamp.date().isoformat()):
            raise ValueError("event identity differs from durable order")
        return row

    def record_event(self, event: BrokerEvent):
        with self.transaction():
            self._record_event(event)

    def _record_event(self, event: BrokerEvent, *, key: str | None = None):
        payload = json.dumps(asdict(event), sort_keys=True, default=str, allow_nan=False)
        key = key or hashlib.sha256(payload.encode()).hexdigest()
        self._db.execute("INSERT OR IGNORE INTO events VALUES(?,?)", (key, payload))

    def has_verified_non_dispatch(self, order):
        if order["status"] != "rejected" or order["broker_id"] or order["reported"] or order["filled"]:
            return False
        return self._db.execute("SELECT 1 FROM events WHERE id=?",
                                (f"verified_non_dispatch:{order['client_id']}",)).fetchone() is not None

    def reconcile_terminal_order(self, strategy: str, event: BrokerEvent, fills: list[BrokerEvent]):
        """Apply an operator-verified counter record and its complete set of fills."""
        if event.kind not in {"verified_settlement", "verified_non_dispatch"} or event.status not in TERMINAL or not event.detail.strip():
            raise ValueError("verified counter evidence and a terminal status are required")
        if not event.client_id or event.timestamp.utcoffset() is None:
            raise ValueError("original order remark and trading date are required")
        if event.broker_id in {"0", "-1", event.client_id} or (not event.broker_id and event.status != "rejected"):
            raise ValueError("a genuine counter order id is required unless explicitly rejected")

        with self.transaction():
            order = self.order(event.client_id)
            day = event.timestamp.date().isoformat()
            if order is None or (order["account"], order["strategy"], order["trade_date"], order["symbol"], order["side"]) != (
                event.account_id, strategy, day, event.symbol, event.side,
            ):
                raise ValueError("counter evidence differs from the original order identity")
            if event.kind == "verified_non_dispatch" and (
                order["status"] not in {"sending", "unknown", "rejected"}
                or event.status != "rejected" or event.broker_id or event.filled_quantity or fills
            ):
                raise ValueError("non-dispatch evidence requires an unacknowledged, zero-fill rejection")
            if order["broker_id"] and order["broker_id"] != event.broker_id:
                raise ValueError("conflicting broker identity")
            if event.broker_id and self._db.execute(
                "SELECT 1 FROM orders WHERE account=? AND trade_date=? AND broker_id=? AND client_id<>?",
                (event.account_id, day, event.broker_id, event.client_id),
            ).fetchone():
                raise ValueError("counter order id already belongs to another order")
            if order["status"] in TERMINAL and order["status"] != event.status:
                raise ValueError("counter evidence conflicts with a recorded terminal status")
            reported = event.filled_quantity
            if (type(reported) is not int or not order["reported"] <= reported <= order["quantity"]
                    or (event.status == "filled") != (reported == order["quantity"])
                    or event.status == "rejected" and reported != 0):
                raise ValueError("counter terminal status and filled quantity disagree")
            if len({fill.trade_id for fill in fills}) != len(fills) or sum(fill.quantity for fill in fills) != reported:
                raise ValueError("the complete, nonduplicated counter fill records are required")
            for fill in fills:
                if (fill.kind != "trade" or fill.timestamp.utcoffset() is None or fill.timestamp.date().isoformat() != day
                        or (fill.account_id, fill.client_id, fill.broker_id, fill.symbol, fill.side)
                        != (event.account_id, event.client_id, event.broker_id, event.symbol, event.side)):
                    raise ValueError("counter fill identity differs from original order")
                self._apply_fill(fill, event.client_id)
                self._record_event(fill)
            if self.order(event.client_id)["filled"] != reported:
                raise ValueError("counter fills disagree with fills already booked")
            self._db.execute("UPDATE orders SET status=?,broker_id=?,reported=?,detail=? WHERE client_id=?",
                             (event.status, event.broker_id, reported, event.detail, event.client_id))
            self._record_event(event, key=f"verified_non_dispatch:{event.client_id}"
                               if event.kind == "verified_non_dispatch" else None)
            return self.order(event.client_id)

    def apply_fill(self, event: BrokerEvent, client_id: str):
        with self.transaction():
            return self._apply_fill(event, client_id)

    def _apply_fill(self, event: BrokerEvent, client_id: str):
        if not event.trade_id or type(event.quantity) is not int or event.quantity <= 0:
            raise ValueError("fill needs a stable trade id and positive integer quantity")
        positive(event.price, "fill price")
        day = event.timestamp.date().isoformat()
        existing = self._db.execute("SELECT * FROM fills WHERE account=? AND trade_date=? AND symbol=? AND trade_id=?",
                                   (event.account_id, day, event.symbol, event.trade_id)).fetchone()
        if existing:
            if existing["client_id"] != client_id or existing["quantity"] != event.quantity or existing["price"] != event.price:
                raise ValueError("same trade id has conflicting fill payload")
            return False
        row = self.order(client_id)
        if (row is None or row["account"] != event.account_id or row["trade_date"] != day
                or row["symbol"] != event.symbol or row["side"] != event.side):
            raise ValueError("fill has no matching order/date")
        if self.wallet(row["account"], row["strategy"])["day"] != day:
            raise RuntimeError("late fill after rollover; explicit reconciliation required")
        qty, px = event.quantity, event.price
        if row["filled"] + qty > row["quantity"]:
            raise ValueError("overfill")
        if (row["side"] == "buy" and px > row["limit_price"] + 1e-7 or
                row["side"] == "sell" and px < row["limit_price"] - 1e-7):
            raise ValueError("fill violates limit price")
        amount = qty * px
        fee = self.fee(row["notional"] + amount) - row["fee"]
        account, strategy, symbol = row["account"], row["strategy"], row["symbol"]
        p = self.positions(account, strategy).get(symbol, {"quantity": 0, "sellable": 0, "cost": 0.})
        cash_delta = -amount - fee if row["side"] == "buy" else amount - fee
        if self.wallet(account, strategy)["cash"] + cash_delta < -1e-7:
            raise ValueError("fill would create negative cash")
        if row["side"] == "buy":
            cost = (p["cost"] * p["quantity"] + amount + fee) / (p["quantity"] + qty)
            new_qty, sellable = p["quantity"] + qty, p["sellable"]
        else:
            if qty > p["sellable"]:
                raise ValueError("fill exceeds settled strategy ownership")
            new_qty, sellable, cost = p["quantity"] - qty, p["sellable"] - qty, p["cost"]
        self._db.execute("INSERT OR REPLACE INTO positions VALUES(?,?,?,?,?,?)",
                        (account, strategy, symbol, new_qty, sellable, cost))
        self._db.execute("UPDATE wallets SET cash=cash+? WHERE account=? AND strategy=?", (cash_delta, account, strategy))
        filled = row["filled"] + qty
        status = "filled" if filled == row["quantity"] else (row["status"] if row["status"] in TERMINAL else "partial")
        self._db.execute("""UPDATE orders SET filled=?,reported=MAX(reported,?),notional=notional+?,
                        fee=fee+?,status=? WHERE client_id=?""", (filled, filled, amount, fee, status, client_id))
        self._db.execute("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?)", (account, day, event.trade_id, client_id, qty, px, fee, symbol))
        return True

    def corporate_action_proxy(self, account, strategy, day, ratios: dict[str, tuple[float, float]]):
        """Research-only value preserving share conversion, never applied to QMT.

        ratios maps symbol to (last raw close, today's pre_close). Remainders
        become simulated cash. This is NOT a real dividend/corporate-action book.
        """
        day = iso_day(day)
        with self.transaction():
            if self.unresolved(account, strategy):
                raise RuntimeError("cannot adjust positions with pending orders")
            for symbol, (previous, reference) in ratios.items():
                positive(previous, "previous close"); positive(reference, "pre close")
                key = f"proxy:{account}:{strategy}:{day}:{symbol}"
                if abs(previous - reference) <= .0051 or self._db.execute("SELECT 1 FROM adjustments WHERE id=?", (key,)).fetchone():
                    continue
                p = self.positions(account, strategy).get(symbol)
                if not p:
                    continue
                exact = p["quantity"] * previous / reference
                quantity = math.floor(exact + 1e-9)
                cash_delta = (exact - quantity) * reference
                self._db.execute("UPDATE positions SET quantity=?,sellable=?,cost=? WHERE account=? AND strategy=? AND symbol=?",
                                (quantity, quantity, p["cost"] * p["quantity"] / max(quantity, 1), account, strategy, symbol))
                self._db.execute("UPDATE wallets SET cash=cash+? WHERE account=? AND strategy=?", (cash_delta, account, strategy))
                self._db.execute("INSERT INTO adjustments VALUES(?,?,?,?,?)",
                                (key, account, strategy, day, json.dumps({"ratio": previous/reference, "cash": cash_delta})))

    def reconciliation(self, account, snapshot):
        if snapshot.get("account_id") != account:
            raise ValueError("broker account mismatch")
        allocated_cash = self._db.execute("SELECT COALESCE(SUM(cash),0) FROM wallets WHERE account=?", (account,)).fetchone()[0]
        actual = {p["symbol"]: p for p in snapshot["positions"]}
        allocated = {r["symbol"]: int(r["quantity"]) for r in self._db.execute(
            "SELECT symbol,SUM(quantity) AS quantity FROM positions WHERE account=? GROUP BY symbol", (account,))}
        shortage = {s: qty - actual.get(s, {}).get("quantity", 0) for s, qty in allocated.items()
                    if qty > actual.get(s, {}).get("quantity", 0)}
        extra = {s: p["quantity"] - allocated.get(s, 0) for s, p in actual.items() if p["quantity"] > allocated.get(s, 0)}
        available = {}
        for r in self._db.execute("SELECT DISTINCT strategy FROM wallets WHERE account=?", (account,)):
            for symbol in self.positions(account, r["strategy"]):
                available[symbol] = available.get(symbol, 0) + self.available_shares(account, r["strategy"], symbol)
        sellable_shortage = {s: qty - actual.get(s, {}).get("sellable", 0) for s, qty in available.items()
                            if qty > actual.get(s, {}).get("sellable", 0)}
        capacity = snapshot["cash"] + snapshot.get("frozen_cash", 0.)
        unknown = [o for o in snapshot.get("orders", []) if o["status"] not in TERMINAL and not self.resolve_event(o["event"])]
        return {"ok": not shortage and not sellable_shortage and allocated_cash <= capacity + .02 and not unknown,
                "position_shortages": shortage, "unallocated_positions": extra,
                "sellable_shortages": sellable_shortage,
                "allocated_cash": allocated_cash, "broker_cash_and_frozen": capacity,
                "unmanaged_open_orders": len(unknown)}

    def non_strategy_holdings(self, account, strategy, snapshot):
        if snapshot.get("account_id") != account:
            raise ValueError("broker account mismatch")
        return positions_outside_strategy(snapshot, self.positions(account, strategy))

    def close(self):
        self._db.close()
