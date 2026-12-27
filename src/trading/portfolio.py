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
from datetime import date, datetime
from pathlib import Path

from src.broker_contracts import BrokerEvent, OrderRequest, TERMINAL
from src.datahub.ticker import TickerMapper
from src.execution_targets import iso_day
from src.trading.allocation import UNALLOCATED, AllocationBook, manual_match, manual_pending, protection
from src.trading.models import positive
from src.trading.ownership import (
    AccountReconciliationBlocked, account_buying_power, check_cancel, check_dispatch, classify, needs_review, order_report,
)
from src.trading.risk import risk_transaction
from src.utils.commission import ChinaStockCommission


def order_request(row: dict) -> OrderRequest:
    return OrderRequest(row["client_id"], row["account"], row["strategy"], row["batch_id"],
                        row["symbol"], row["side"], row["quantity"], row["limit_price"], row["trade_date"])


@dataclass(frozen=True)
class LedgerSnapshot:
    wallet: dict
    positions: dict[str, dict]
    batches: list[dict]
    orders: list[dict]
    latest_rebalance_payload: dict
    capital: dict


@dataclass(frozen=True)
class LedgerTable:
    columns: tuple[str, ...]
    rows: list[tuple]

    @classmethod
    def from_cursor(cls, cursor: sqlite3.Cursor) -> LedgerTable:
        return cls(tuple(column[0] for column in cursor.description or ()), [tuple(row) for row in cursor])


class AccountExecutionBusy(RuntimeError):
    """Another process is executing an account command. No new intent has been reserved."""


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
    @classmethod
    @contextmanager
    def query_snapshot(cls, path: Path):
        """Avoid creating WAL sidecars on a closed database. Never ignore a live WAL."""
        wal, shm = Path(f"{path}-wal"), Path(f"{path}-shm")
        before = path.stat()
        active = wal.exists()
        if active != shm.exists():
            raise RuntimeError("ledger changing, retry query")
        ledger = cls(path, read_only=True, _immutable=not active)
        try:
            with ledger.transaction(write=False):
                yield ledger
            if not active and (wal.exists() or shm.exists() or path.stat().st_ctime_ns != before.st_ctime_ns):
                raise RuntimeError("ledger changed during query")
        finally:
            ledger.close()

    def __init__(self, path: str | Path, *, read_only: bool = False, rebuildable: bool = False,
                 require_risk: bool = False, existing_only: bool = False, _immutable: bool = False):
        """Use reduced SQLite sync only when the caller can rebuild the ledger."""
        path = Path(path)
        self._path = path.resolve()
        self._require_risk = require_risk
        self._read_only = read_only
        if not read_only and not existing_only:
            path.parent.mkdir(parents=True, exist_ok=True)
        uri = read_only or existing_only
        target = f"{self._path.as_uri()}?mode={'ro' if read_only else 'rw'}" if uri else str(path)
        if read_only and _immutable:
            target += "&immutable=1"
        self._db = sqlite3.connect(target, uri=uri, timeout=30, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.commission = ChinaStockCommission()
        if not read_only and not existing_only:
            try:
                self._initialize_storage(rebuildable)
            except BaseException:
                self.close()
                raise

    @property
    def risk_required(self):
        # Registration can finish after a connection opens. Offline replays have no registry.
        if not self._require_risk and self._path.name == "portfolios.sqlite":
            registry = self._path.with_name("bindings.json")
            self._require_risk = registry.exists() or registry.is_symlink()
        return self._require_risk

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
    def account_command(self, account):
        """One local command at a time, including RPCs, without holding a SQLite write lock."""
        import fcntl

        if self._read_only:
            raise RuntimeError("read-only ledger cannot dispatch orders")
        identity = hashlib.sha256(account.encode()).hexdigest()[:24]
        path = self._path.with_name(f".{self._path.name}.{identity}.execution.lock")
        # Keep the inode stable. Closing the descriptor also releases a crashed process's lock.
        with path.open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise AccountExecutionBusy("account command already in progress") from exc
            yield

    @contextmanager
    def transaction(self, *, write: bool = True):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with self._db:
                yield

    def fee(self, notional: float) -> float:
        return self.commission.getcommission(1, notional) if notional > 0 else 0.

    def allocations(self, account: str) -> AllocationBook:
        return AllocationBook(self, account)

    def _require_legacy_account(self, account):
        if self.allocations(account).state() is not None:
            raise ValueError("mixed account requires an explicit allocation posting")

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
            self._require_legacy_account(account)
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
                self.allocations(account).capital(strategy),
            )

    def read_activity(self) -> tuple[LedgerTable, LedgerTable]:
        """Return the fills and adjustment journal rows with their export columns."""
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
        return cash - sum(self.reserved_cash(r) for r in self._pending_orders(account, strategy))

    def reserved_cash(self, row):
        remaining = self.pending(row)
        if row["side"] != "buy" or not remaining:
            return 0.
        amount = remaining * row["limit_price"]
        return amount + max(0., self.fee(row["notional"] + amount) - row["fee"])

    def available_shares(self, account, strategy, symbol):
        position = self.positions(account, strategy).get(symbol, {})
        pending = sum(self.pending(r) for r in self._pending_orders(account, strategy)
                      if r["symbol"] == symbol and r["side"] == "sell")
        return max(0, position.get("sellable", 0) - pending)

    def unresolved(self, account, strategy):
        return self._pending_orders(account, strategy)

    def _pending_orders(self, account, strategy=None):
        query = """SELECT * FROM orders WHERE account=? AND
                   (status NOT IN ('filled','canceled','rejected') OR reported>filled)"""
        args = [account]
        if strategy is not None:
            query += " AND strategy=?"
            args.append(strategy)
        return [dict(r) for r in self._db.execute(query, args)]

    def account_unresolved(self, account):
        """Include terminal reports awaiting trades, even for a different strategy."""
        return self._pending_orders(account)

    def has_unresolved_cancellation(self, account: str) -> bool:
        """Check cancellation evidence separately from terminal order and fill status."""
        return self._db.execute(
            "SELECT 1 FROM cancel_requests c JOIN orders o ON o.client_id=c.client_id "
            "WHERE o.account=? AND c.state IN ('sending','unknown') LIMIT 1", (account,)
        ).fetchone() is not None

    def _check_account_day(self, account, day, pending, state):
        prior = [r for r in pending if r["trade_date"] < day]
        if state:
            for key, order in state.get("manual_orders", {}).items():
                trade_date = key.split(":", 1)[0]
                if trade_date < day and manual_pending(order):
                    prior.append(dict(order, trade_date=trade_date, strategy="@manual"))
            for event in self.unattributed_events(account):
                if event.timestamp.date().isoformat() < day:
                    prior.append(dict(strategy="@unknown", client_id=event.client_id, broker_id=event.broker_id,
                                      trade_date=event.timestamp.date().isoformat(), status="unknown",
                                      reported=event.filled_quantity, filled=0))
        if prior:
            raise UnresolvedRollover(min(r["trade_date"] for r in prior), prior)
        latest = self._db.execute("SELECT MAX(day) FROM wallets WHERE account=?", (account,)).fetchone()[0]
        if latest and latest > day:
            raise ValueError("account time cannot go backwards")

    def advance_day(self, account, strategy, day):
        day = iso_day(day)
        with self.transaction():
            old = self.wallet(account, strategy)["day"]
            if day < old:
                raise ValueError("portfolio time cannot go backwards")
            self._check_account_day(account, day, self.account_unresolved(account), self.allocations(account).state())
            if day > old:
                self._db.execute("UPDATE positions SET sellable=quantity WHERE account=? AND strategy=?", (account, strategy))
                self._db.execute("UPDATE wallets SET day=? WHERE account=? AND strategy=?", (day, account, strategy))

    def seed_position(self, account, strategy, symbol, quantity, sellable, cost):
        """Explicit migration only; never infer strategy ownership from a snapshot."""
        symbol = TickerMapper.normalize(symbol)
        if not isinstance(quantity, int) or not 0 <= sellable <= quantity or quantity <= 0:
            raise ValueError("invalid seed quantity")
        positive(cost, "position cost")
        with self.transaction():
            self._require_legacy_account(account)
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

    def _check_conflicts(self, order, pending, dispatch, async_peers):
        for row in pending:
            cancel = self.cancellation(row["client_id"]) if row["status"] == "cancel_pending" else None
            sibling = row["strategy"] == order.strategy_id and row["client_id"] in async_peers
            if (row["status"] == "unknown" or (dispatch and row["status"] == "sending" and not sibling)
                    or (cancel and cancel["state"] in {"sending", "unknown"})):
                raise AccountReconciliationBlocked({"blocked": "unresolved account dispatch or cancellation"})
            if row["symbol"] == order.symbol and row["side"] != order.side:
                raise AccountReconciliationBlocked({"blocked": "opposing account order", "symbol": order.symbol})

    def check_batch(self, account, strategy, orders, snapshot):
        """Reject known conflicts and excess strategy demand before the first RPC."""
        with risk_transaction(self, account, write=False) as risk:
            pending = self.account_unresolved(account)
            state = self.allocations(account).state()
            report = self.reconciliation(account, snapshot) if snapshot is not None else {}
            required = 0.
            eligible = []
            for order in orders:
                if (order.account_id, order.strategy_id) != (account, strategy):
                    raise ValueError("batch wallet mismatch")
                self._check_conflicts(order, pending, True, ())
                if state and (protection(state, order.symbol) == "full"
                              or order.symbol in report["manual_blocked_symbols"]):
                    continue  # The per-order check returns skipped_protected.
                eligible.append(order)
                if order.side == "buy":
                    amount = order.quantity * order.limit_price
                    required += amount + self.fee(amount)
                elif order.quantity > self.available_shares(account, strategy, order.symbol):
                    raise ValueError("insufficient settled strategy shares for batch")
            if risk:
                risk.check(eligible, snapshot, preflight=True)
            if required > self.available_cash(account, strategy) + 1e-7:
                raise ValueError("insufficient strategy cash for batch")
            if (required and report.get("ok") and
                    required > account_buying_power(self, state, snapshot, pending) + 1e-7):
                raise AccountReconciliationBlocked({"blocked": "insufficient account cash for batch"})

    def reserve(self, order: OrderRequest, *, snapshot=None, dispatch=False, async_peers=()):
        """Return False for an existing identity; never send it again after restart."""
        if order.side not in {"buy", "sell"} or type(order.quantity) is not int or order.quantity <= 0:
            raise ValueError("invalid order")
        positive(order.limit_price, "limit price")
        with risk_transaction(self, order.account_id) as risk:
            existing = self.order(order.client_id)
            if existing:
                self.validate_identity(order, existing)
                return False
            if TickerMapper.normalize(order.symbol) != order.symbol:
                raise ValueError("canonical symbol required")
            state = self.allocations(order.account_id).state()
            pending = self.account_unresolved(order.account_id)
            self._check_account_day(order.account_id, order.trade_date, pending, state)
            self._check_conflicts(order, pending, dispatch, async_peers)
            if snapshot is not None:
                check_dispatch(self, order, state, snapshot, pending)
            if state:
                if dispatch and not isinstance(snapshot, dict):
                    raise ValueError("mixed dispatch requires an account snapshot")
                if snapshot is None and protection(state, order.symbol) == "full":
                    raise ValueError("protected non-strategy holding")
                for row in state.get("manual_orders", {}).values():
                    if row["client_id"] and row["client_id"] == order.client_id:
                        raise ValueError("manual order remark cannot be reused")
                    if row["symbol"] == order.symbol and manual_pending(row):
                        raise ValueError("conflicting manual order")
            if self.wallet(order.account_id, order.strategy_id)["day"] != order.trade_date:
                raise ValueError("order date differs from portfolio date")
            if order.side == "buy":
                required = order.quantity * order.limit_price + self.fee(order.quantity * order.limit_price)
                if required > self.available_cash(order.account_id, order.strategy_id) + 1e-7:
                    raise ValueError("insufficient strategy cash")
            elif order.quantity > self.available_shares(order.account_id, order.strategy_id, order.symbol):
                raise ValueError("insufficient settled strategy shares")
            if risk:
                risk.check([order], snapshot)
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

    def claim_cancel(self, client_id, account, strategy, *, snapshot=None):
        """Durably claim one cancellation before making any remote request."""
        with risk_transaction(self, account) as risk:
            row = self.order(client_id)
            if not row or row["account"] != account or row["strategy"] != strategy:
                raise ValueError("order is not owned by this strategy")
            if row["status"] in TERMINAL or self.cancellation(client_id):
                return False
            if not row["broker_id"]:
                raise RuntimeError("unknown broker id; reconcile rather than cancel blindly")
            self._check_contract(row, row["broker_id"])
            state = self.allocations(account).state()
            if state or snapshot is not None or risk:
                if not isinstance(snapshot, dict):
                    raise ValueError("missing account snapshot for cancellation")
                check_cancel(self, row, state or {}, snapshot)
            if risk:
                risk.check([order_request(row)], snapshot, cancel=True)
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
            self._update_status(client_id, status, broker_id, reported, detail)

    def _update_status(self, client_id, status, broker_id="", reported=0, detail=""):
        row = self.order(client_id)
        if row is None:
            return
        if type(reported) is not int or not 0 <= reported <= row["quantity"]:
            raise ValueError("invalid reported fill quantity")
        if status == "filled":
            reported = row["quantity"]  # The terminal report may omit the cumulative quantity.
        if status == "sending" and row["status"] != "sending":
            status = row["status"]  # A callback can beat the asynchronous submit return.
        if broker_id:
            self._check_contract(row, broker_id)
        if row["broker_id"] and broker_id and broker_id != row["broker_id"]:
            raise ValueError("conflicting broker identity")
        if row["status"] in TERMINAL and status != "filled":
            status = row["status"]
        elif row["status"] == "cancel_pending" and status not in TERMINAL:
            status = "cancel_pending"
        elif row["status"] == "partial" and status == "submitted":
            status = row["status"]  # A delayed acknowledgement cannot undo progress.
        if row["filled"] == row["quantity"]:
            status = "filled"
        self._db.execute("UPDATE orders SET status=?,broker_id=?,reported=?,detail=? WHERE client_id=?",
                        (status, broker_id or row["broker_id"], max(reported, row["reported"], row["filled"]),
                         detail or row["detail"], client_id))

    def contract_orders(self, account, day, broker_id):
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM orders WHERE account=? AND trade_date=? AND broker_id=?", (account, day, broker_id))]

    def _check_contract(self, row, broker_id):
        state = self.allocations(row["account"]).state()
        if (state and f"{row['trade_date']}:{broker_id}" in state.get("manual_orders", {})) or any(
                match["client_id"] != row["client_id"] for match in
                self.contract_orders(row["account"], row["trade_date"], broker_id)):
            raise ValueError("broker identity already bound")

    def resolve_event(self, event: BrokerEvent):
        row = self.order(event.client_id) if event.client_id else None
        if not event.client_id and event.broker_id:
            # Broker order ids may repeat across days: constrain by event day.
            rows = self.contract_orders(event.account_id, event.timestamp.date().isoformat(), event.broker_id)
            row = rows[0] if len(rows) == 1 else None
        if row and (row["account"] != event.account_id or
                    (event.symbol and row["symbol"] != event.symbol) or
                    (event.side and row["side"] != event.side) or
                    (row["broker_id"] and event.broker_id and row["broker_id"] != event.broker_id) or
                    row["trade_date"] != event.timestamp.date().isoformat()):
            raise ValueError("event identity differs from durable order")
        if row and event.broker_id:
            self._check_contract(row, event.broker_id)
        return row

    def record_event(self, event: BrokerEvent):
        with self.transaction():
            return self._observe_event(event)

    def _observe_event(self, event):
        book = self.allocations(event.account_id)
        state = book.state()
        if not state or event.kind not in {"order", "trade"}:
            self._record_event(event)
            return
        owner = classify(self, event.account_id, state, event)
        # A lost callback must not become permission to dispatch on restart.
        hold = owner == "unknown" and needs_review(state, event)
        key = self._record_event(event, unmatched=hold)
        if owner == "manual":
            book._observe_manual(state, manual_match(state, event), event, key)
        return owner

    def ingest_event(self, event: BrokerEvent, strategy: str):
        """Persist evidence and apply its effects to the bound wallet in one commit."""
        with self.transaction():
            owner = self._observe_event(event)
            if owner not in {"manual", "unknown"}:
                self._route_strategy_event(event, strategy)

    def _route_strategy_event(self, event, strategy):
        row = self.resolve_event(event)
        # Legacy portfolios consume their own poll. Mixed accounts route all known
        # strategy reports, even when the originating instance is offline.
        if not row or (row["strategy"] != strategy and not self.allocations(event.account_id).state()):
            return
        client_id = row["client_id"]
        if event.kind == "trade":
            self._apply_fill(event, client_id)
        elif event.kind == "order":
            self._update_status(client_id, event.status, event.broker_id, event.filled_quantity, event.detail)
        elif event.kind == "order_error":
            status = "rejected" if event.status == "rejected" and event.broker_id else "unknown"
            self._update_status(client_id, status, event.broker_id, detail=event.detail)
        elif event.kind == "cancel_error":
            self._update_status(client_id, row["status"], detail=event.detail)

    def replay_identified_events(self, account, strategy):
        """Resolve early, remark-less callbacks after later reports bind their contract."""
        if not self.allocations(account).state():
            return
        for key, event in list(self._held_events(account)):
            with self.transaction():
                owner = self._observe_event(event)
                if owner == "unknown":
                    continue
                if owner == "strategy":
                    self._route_strategy_event(event, strategy)
                # The canonical event now exists, retire just the pending copy.
                self._db.execute("DELETE FROM events WHERE id=?", (key,))

    def unattributed_events(self, account):
        for _, event in self._held_events(account):
            yield event

    def _held_events(self, account):
        for key, payload in self._db.execute("SELECT id,payload FROM events WHERE id GLOB 'unmatched:*' ORDER BY rowid"):
            data = json.loads(payload)
            if data["account_id"] == account:
                data["timestamp"] = datetime.fromisoformat(data["timestamp"])
                yield key, BrokerEvent(**data)

    def _record_event(self, event: BrokerEvent, *, key: str | None = None, unmatched=False):
        payload = json.dumps(asdict(event), sort_keys=True, default=str, allow_nan=False)
        key = key or hashlib.sha256(payload.encode()).hexdigest()
        if unmatched:
            key = "unmatched:" + key
        self._db.execute("INSERT OR IGNORE INTO events VALUES(?,?)", (key, payload))
        return key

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

        with self.account_command(event.account_id), self.transaction():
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
            if event.broker_id:
                self._check_contract(order, event.broker_id)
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
        row = self.order(client_id)
        if (row is None or event.kind != "trade" or row["account"] != event.account_id or row["trade_date"] != day
                or row["symbol"] != event.symbol or row["side"] != event.side
                or (event.client_id and event.client_id != client_id)
                or (not event.client_id and (not event.broker_id or row["broker_id"] != event.broker_id))
                or (row["broker_id"] and event.broker_id and row["broker_id"] != event.broker_id)):
            raise ValueError("fill has no matching order/date or broker identity")
        if event.broker_id:
            self._check_contract(row, event.broker_id)
        existing = self._db.execute("SELECT * FROM fills WHERE account=? AND trade_date=? AND symbol=? AND trade_id=?",
                                   (event.account_id, day, event.symbol, event.trade_id)).fetchone()
        if existing:
            if existing["client_id"] != client_id or existing["quantity"] != event.quantity or existing["price"] != event.price:
                raise ValueError("same trade id has conflicting fill payload")
            return False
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
        status = row["status"] if row["status"] in TERMINAL or row["status"] == "cancel_pending" else "partial"
        if filled == row["quantity"]:
            status = "filled"
        self._db.execute("""UPDATE orders SET filled=?,reported=MAX(reported,?),notional=notional+?,
                        fee=fee+?,status=?,broker_id=? WHERE client_id=?""",
                         (filled, filled, amount, fee, status, event.broker_id or row["broker_id"], client_id))
        self._db.execute("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?)", (account, day, event.trade_id, client_id, qty, px, fee, symbol))
        return True

    def corporate_action_proxy(self, account, strategy, day, ratios: dict[str, tuple[float, float]]):
        """Research-only value preserving share conversion, never applied to QMT.

        ratios maps symbol to (last raw close, today's pre_close). Remainders
        become simulated cash. This is NOT a real dividend/corporate-action book.
        """
        day = iso_day(day)
        with self.transaction():
            self._require_legacy_account(account)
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
        state = self.allocations(account).state()
        if (not math.isfinite(snapshot["cash"]) or snapshot["cash"] < 0
                or not math.isfinite(snapshot.get("frozen_cash", 0.)) or snapshot.get("frozen_cash", 0.) < 0):
            raise ValueError("invalid broker cash")
        if state and (not {"cash", "frozen_cash", "positions", "orders"} <= snapshot.keys()
                      or not isinstance(snapshot["orders"], list) or not isinstance(snapshot["positions"], list)):
            raise ValueError("incomplete mixed-account snapshot")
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
        mixed = order_report(self, account, state, snapshot) if state else None
        unknown = mixed["unmanaged_open_orders"] if mixed else sum(
            o["status"] not in TERMINAL and not self.resolve_event(o["event"]) for o in snapshot.get("orders", []))
        report = {
            "ok": not shortage and not sellable_shortage and allocated_cash <= capacity + .02 and not unknown,
            "position_shortages": shortage, "unallocated_positions": extra,
            "sellable_shortages": sellable_shortage,
            "allocated_cash": allocated_cash, "broker_cash_and_frozen": capacity,
            "unmanaged_open_orders": unknown,
        }

        if state:
            report.update(mixed)
            if any(type(p["sellable"]) is not int or type(p["quantity"]) is not int
                   or not 0 <= p["sellable"] <= p["quantity"] for p in actual.values()):
                raise ValueError("invalid broker balances")
            if len(actual) != len(snapshot["positions"]):
                raise ValueError("duplicate broker position")
            expected = dict(allocated)
            expected_cash = allocated_cash
            for bucket in state["passive"].values():
                expected_cash += bucket["cash"]
                for symbol, qty in bucket["positions"].items():
                    expected[symbol] = expected.get(symbol, 0) + qty
            differences = {}
            for symbol in sorted(set(expected) | set(actual)):
                delta = actual.get(symbol, {}).get("quantity", 0) - expected.get(symbol, 0)
                if delta:
                    differences[symbol] = delta
            cash_delta = capacity - expected_cash
            report["passive"] = state["passive"]
            report["unallocated_positions"] = state["passive"][UNALLOCATED]["positions"]
            report["unallocated_cash"] = state["passive"][UNALLOCATED]["cash"]
            report["pending_review"] = {"positions": differences, "cash": cash_delta if abs(cash_delta) > .02 else 0.}
            report["ok"] = (report["ok"] and not differences and abs(cash_delta) <= .02
                            and not mixed["unattributed_reports"] and not mixed["manual_share_shortages"]
                            and mixed["manual_cash_shortage"] <= 1e-7)
        return report

    def non_strategy_holdings(self, account, strategy, snapshot):
        if snapshot.get("account_id") != account:
            raise ValueError("broker account mismatch")
        return positions_outside_strategy(snapshot, self.positions(account, strategy))

    def close(self):
        self._db.close()
