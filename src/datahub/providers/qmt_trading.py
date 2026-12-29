"""QMT order Adapter. This is the only new module importing the broker SDK.

Use an independent trader instance (no process-wide configure singleton).
Callbacks enqueue normalized events; polling repairs missed pub/sub messages.
"""
from __future__ import annotations

import inspect
import logging
import math
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from src.broker_contracts import BrokerEvent, OrderDisabled, OrderRequest
from src.datahub.account_assets import AccountAssets, AssetPoint, Holding, holding_symbol
from src.datahub.clock_sync import ClockGuard, guard_enabled, resync_local_clock
from src.datahub.ticker import TickerMapper

logger = logging.getLogger(__name__)

SHANGHAI = ZoneInfo("Asia/Shanghai")
STATUSES = {48: "submitted", 49: "submitted", 50: "submitted", 51: "cancel_pending",
            52: "cancel_pending", 53: "canceled", 54: "canceled", 55: "partial",
            56: "filled", 57: "rejected", 255: "unknown"}
_ASYNC_DISPATCH_STATUSES = frozenset({"SUBMITTED", "ACCEPTED", "DISPATCHED", "PENDING"})
_REJECTED_DISPATCH_STATUSES = frozenset({"REJECTED", "FAILED", "ERROR", "CANCELED", "CANCELLED"})


def _accepts_keyword(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def field(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _first_field(obj, *keys, default=None):
    for key in keys:
        value = field(obj, key)
        if value is not None:
            return value
    return default


def optional_float(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _optional_decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, (int, float)):
        return Decimal(str(value)) if math.isfinite(value) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


class QmtTradingProvider:
    requires_fresh_quotes = True

    def __init__(self, account_id: str | None = None, *, enable_orders=False, trader=None, clock=None,
                 time_guard=None):
        self.clock = clock or (lambda: datetime.now(SHANGHAI))
        self.enable_orders = enable_orders
        if trader is None:
            from bigqmt_signal_trader.xtquant_compat import BigQmtXtTrader
            trader = BigQmtXtTrader()
        self.trader = trader
        # 委托前的时差闸门：本机与 QMT(Windows) 侧相差 1s 以上会被 bridge 拒收/过期。
        self.time_guard = time_guard if time_guard is not None else ClockGuard(self._ping, resync=resync_local_clock)
        configured = str(trader.client.account_id or "")
        if not configured or account_id and account_id != configured:
            raise ValueError("configured QMT account differs from requested account")
        self.account_id = configured
        # StockAccount is only a value object; no SDK calls escape this Adapter.
        self.account = SimpleNamespace(account_id=configured, account_type="STOCK")
        self.callback = None
        self.started = False
        self._notified_position_anomalies: set[tuple[str, int, int]] = set()

    def _report_position_anomalies(self, anomalies: list[dict[str, object]]) -> None:
        fresh = []
        for item in anomalies:
            sig = (str(item["symbol"]), int(item["raw_quantity"]), int(item["raw_sellable"]))
            if sig not in self._notified_position_anomalies:
                self._notified_position_anomalies.add(sig)
                fresh.append(item)
        if not fresh:
            return
        details = ", ".join(
            f"{item['symbol']}({item['name'] or '未知'}) volume={item['raw_quantity']} "
            f"can_use={item['raw_sellable']} -> 已修正为 {item['corrected_quantity']}/{item['corrected_sellable']}"
            for item in fresh
        )
        message = f"账户 {self.account_id} 检测到券商负持仓异常（已自动修正为 0，未阻断策略执行）：{details}"
        logger.warning("%s", message)
        try:
            subprocess.run(
                [
                    "busctl", "--user", "--timeout=3s", "--", "call",
                    "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                    "org.freedesktop.Notifications", "Notify", "susssasa{sv}i",
                    "QMT 持仓异常", "0", "dialog-warning",
                    f"QMT 负持仓异常 · {self.account_id}", details,
                    "0", "1", "urgency", "y", "2", "-1",
                ],
                check=True, capture_output=True, text=True, timeout=4,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("QMT 负持仓桌面通知发送失败（不影响策略继续运行）：%s", exc)

    def _ping(self):
        return self.trader.client.call("ping")

    def clock_skew(self, *, force: bool = True, correct: bool = True):
        """委托前时差检测（只读 RPC）；``correct`` 允许在超差时校时后复测。"""
        self.time_guard.check(force=force, correct=correct)
        return self.time_guard

    def _ensure_clock(self):
        """下单前确认本机时钟与 QMT 侧一致；超差且校不回来就明确拒发。"""
        if not guard_enabled():
            return
        self.time_guard.check()

    def health(self):
        """Read-only deployment check; never enables trading or reloads QMT."""
        result = self.trader.client.call("ping")
        if not isinstance(result, dict) or not result.get("pong"):
            raise RuntimeError("QMT did not return a valid ping")
        if str(result.get("account_id", "")) != self.account_id:
            raise ValueError("QMT ping account mismatch")
        return result

    def deployment_info(self):
        """Read-only location/version diagnostics; does not deploy or reload."""
        return self.trader.client.call("get_deployment_info") or {}

    def _time(self, obj, kind):
        value = field(obj, "traded_time" if kind == "trade" else "order_time", 0)
        if not value and kind == "trade":
            value = field(obj, "traded_at")
        if value:
            try:
                if isinstance(value, (int, float)) or str(value).replace(".", "", 1).isdigit():
                    number = float(value)
                    return datetime.fromtimestamp(number / 1000 if number > 1e11 else number, SHANGHAI)
                parsed = datetime.fromisoformat(str(value))
                return parsed.replace(tzinfo=SHANGHAI) if parsed.tzinfo is None else parsed.astimezone(SHANGHAI)
            except (ValueError, OverflowError, OSError) as exc:
                raise ValueError("invalid broker event time") from exc
        if kind == "trade":
            raise ValueError("trade has no execution time; cannot safely deduplicate by trading day")
        return self.clock()

    def normalize(self, kind, obj):
        account = str(field(obj, "account_id", "") or "")
        if account != self.account_id:
            raise ValueError("broker event account mismatch")
        raw_symbol = field(obj, "stock_code", "") or ""
        symbol = TickerMapper.normalize(raw_symbol) if raw_symbol else ""
        raw_side = field(obj, "order_type")
        if raw_side not in (None, 23, 24):
            raise ValueError("only ordinary cash stock buy/sell are supported")
        side = {23: "buy", 24: "sell"}.get(raw_side, "")
        status = STATUSES.get(int(field(obj, "order_status", field(obj, "status", 255))), "unknown")
        # The compatibility SDK can synthesize order_id from order_remark
        # while the counter has yet to assign a contract number.
        broker_id = str(field(obj, "order_sysid", "") or field(obj, "order_sys_id", "") or "").strip()
        if broker_id in {"0", "-1"}:
            broker_id = ""
        detail = str(field(obj, "error_msg", "") or field(obj, "status_msg", "") or "")
        if (kind == "order_error" or status == "rejected") and (
            not broker_id or "order not found in system" in detail.lower()
        ):
            # The bridge synthesizes status 57 after a settlement lookup timeout.
            # That is not proof the counter rejected it: retain the reservation.
            status = "unknown"
        filled = int(field(obj, "traded_volume", 0) or 0) if kind == "order" else 0
        if kind == "order" and status == "filled":
            filled = max(filled, int(field(obj, "order_volume", 0) or 0))
        return BrokerEvent(
            kind, account, self._time(obj, kind),
            str(field(obj, "order_remark", "") or field(obj, "user_order_id", "") or "").strip(),
            broker_id,
            symbol, side, status,
            int(field(obj, "traded_volume", 0) or 0) if kind == "trade" else 0,
            float(field(obj, "traded_price", 0.) or 0.) if kind == "trade" else 0.,
            str(field(obj, "trade_id", "") or field(obj, "traded_id", "") or ""),
            filled, detail)

    def start(self, callback):
        if self.started:
            raise RuntimeError("adapter already has an event consumer")
        self.callback = callback
        self.trader.client.call("ping")  # Read only; deliberately no auto-sync/connect deployment.
        owner = self

        class Callback:
            def emit(self, kind, value):
                try:
                    callback(owner.normalize(kind, value))
                except Exception as exc:
                    callback(BrokerEvent("adapter_error", owner.account_id, owner.clock(), detail=str(exc)))

            def on_stock_order(self, order): self.emit("order", order)
            def on_stock_trade(self, trade): self.emit("trade", trade)
            def on_order_error(self, error): self.emit("order_error", error)
            def on_cancel_error(self, error): self.emit("cancel_error", error)
            def on_account_status(self, status): pass
            def on_disconnected(self): callback(BrokerEvent("adapter_error", owner.account_id, owner.clock(), detail="broker disconnected"))

        self.trader.register_callback(Callback())
        self.trader.start()
        try:
            self.trader.subscribe(self.account)
        except Exception:
            self.trader.stop()
            raise
        self.started = True

    def submit(self, order: OrderRequest, *, wait_settlement: bool = True) -> str:
        if not self.enable_orders:
            raise OrderDisabled("client order dispatch disabled")
        if order.account_id != self.account_id:
            raise ValueError("order account mismatch")
        if order.side not in {"buy", "sell"} or type(order.quantity) is not int or order.quantity <= 0:
            raise ValueError("invalid cash order side/quantity")
        if not math.isfinite(order.limit_price) or order.limit_price <= 0:
            raise ValueError("invalid limit price")
        self._ensure_clock()
        call_kwargs = {}
        if not wait_settlement and _accepts_keyword(self.trader.order_stock_result, "wait_settlement"):
            call_kwargs["wait_settlement"] = False
        try:
            # Structured result retains the actual broker string id across restart.
            result = self.trader.order_stock_result(
                self.account, TickerMapper.to_xtquant(order.symbol), 23 if order.side == "buy" else 24,
                order.quantity, 11, order.limit_price, order.strategy_id, order.client_id, **call_kwargs)
        except Exception as exc:
            if "ORDER_DISABLED" in str(exc) or "rpc method is not allowed" in str(exc):
                raise OrderDisabled("server order dispatch disabled") from exc
            raise  # Timeout is unknown; never resubmit.
        result = result if isinstance(result, dict) else {}
        status = str(result.get("status") or "").strip().upper()
        detail = str(result.get("message") or "").strip()
        if status in _REJECTED_DISPATCH_STATUSES:
            message = f"QMT rejected order submission (status={status})"
            raise RuntimeError(f"{message}. {detail}" if detail else message)
        broker_id = str(result.get("order_sys_id") or "").strip()
        if broker_id and broker_id not in {"0", "-1"}:
            return broker_id
        if not wait_settlement and status in _ASYNC_DISPATCH_STATUSES:
            return ""
        message = "QMT returned no confirmed broker order id; reconcile by remark"
        raise RuntimeError(f"{message}. {detail}" if detail else message)

    def cancel(self, order, broker_id):
        if not self.enable_orders:
            raise OrderDisabled("client cancel dispatch disabled")
        if order.account_id != self.account_id:
            raise ValueError("cancel account mismatch")
        self._ensure_clock()
        result = self.trader.cancel_order_stock_sysid(self.account, TickerMapper.to_exchange(order.symbol), broker_id)
        if isinstance(result, bool) or result != 0:
            raise RuntimeError("QMT did not acknowledge cancellation")

    def poll(self):
        orders = self.read_orders()
        trades = self.trader.query_stock_trades(self.account, strategy_name="")
        if trades is None:
            raise RuntimeError("incomplete broker query")
        return orders + [self.normalize("trade", t) for t in trades]

    def read_orders(self):
        # QMT's native strategy filter can hide rows before the bridge can
        # restore the caller's strategy name. The ledger resolves ownership.
        orders = self.trader.query_stock_orders(self.account, cancelable_only=False, strategy_name="")
        if orders is None:
            raise RuntimeError("incomplete broker order query")
        return [self.normalize("order", order) for order in orders]

    def snapshot(self):
        asset = self.trader.query_stock_asset(self.account)
        positions = self.trader.query_stock_positions(self.account)
        orders = self.trader.query_stock_orders(self.account, cancelable_only=False, strategy_name="")
        if asset is None or positions is None or orders is None or str(field(asset, "account_id")) != self.account_id:
            raise RuntimeError("incomplete or mismatched account snapshot")
        cash = float(field(asset, "cash"))
        frozen = float(field(asset, "frozen_cash", 0.) or 0.)
        if not math.isfinite(cash) or not math.isfinite(frozen) or cash < 0 or frozen < 0:
            raise ValueError("invalid account cash")
        normalized_positions = []
        position_anomalies = []
        for p in positions:
            if str(field(p, "account_id")) != self.account_id:
                raise ValueError("invalid broker position")
            raw_quantity, raw_sellable = int(field(p, "volume")), int(field(p, "can_use_volume"))
            symbol = TickerMapper.normalize(field(p, "stock_code"))
            name = str(field(p, "stock_name", "") or "")
            market_value = optional_float(field(p, "market_value"))
            if raw_quantity < 0 or raw_sellable < 0:
                quantity = max(raw_quantity, 0)
                sellable = min(max(raw_sellable, 0), quantity)
                if quantity == 0 and market_value is not None and market_value < 0:
                    market_value = 0.0
                position_anomalies.append({
                    "symbol": symbol,
                    "name": name,
                    "raw_quantity": raw_quantity,
                    "raw_sellable": raw_sellable,
                    "corrected_quantity": quantity,
                    "corrected_sellable": sellable,
                })
            else:
                quantity, sellable = raw_quantity, raw_sellable
                if not 0 <= sellable <= quantity:
                    raise ValueError("invalid broker position")
            normalized_positions.append({
                "symbol": symbol,
                "name": name,
                "quantity": quantity,
                "sellable": sellable,
                "cost_price": optional_float(field(p, "cost_price", field(p, "avg_price"))),
                "price": optional_float(field(p, "price")),
                "market_value": market_value,
            })
        if position_anomalies:
            self._report_position_anomalies(position_anomalies)
        result = {"account_id": self.account_id, "cash": cash, "frozen_cash": frozen,
                  "positions": normalized_positions,
                  "orders": [{"status": STATUSES.get(int(field(o, "order_status", 255)), "unknown"),
                              "event": self.normalize("order", o)} for o in orders]}
        if position_anomalies:
            result["position_anomalies"] = position_anomalies
        return result

    def read_test_assets(self) -> AccountAssets:
        account_id = self.account_id
        self.health()
        asset = self.trader.query_stock_asset(self.account)
        positions = self.trader.query_stock_positions(self.account)
        total = _optional_decimal(field(asset, "total_asset"))
        if (
            total is None
            or str(field(asset, "account_id")) != account_id
            or positions is None
        ):
            raise RuntimeError("QMT 测试盘账户资产或持仓响应不完整")

        holdings = []
        position_anomalies = []
        for position in positions:
            if str(field(position, "account_id")) != account_id:
                raise ValueError("QMT 持仓账户与测试盘配置不一致")
            raw_quantity = _optional_decimal(field(position, "volume"))
            if raw_quantity is None:
                raise ValueError("QMT 持仓数量无效")
            raw_sellable = _optional_decimal(field(position, "can_use_volume"))
            symbol = holding_symbol(field(position, "stock_code"))
            name = field(position, "stock_name", "") or ""
            cost = _optional_decimal(_first_field(position, "cost_price", "avg_price"))
            value = _optional_decimal(field(position, "market_value"))
            quantity = raw_quantity
            sellable = raw_sellable
            if raw_quantity < 0 or (raw_sellable is not None and raw_sellable < 0):
                quantity = max(raw_quantity, Decimal(0))
                if raw_sellable is not None:
                    sellable = min(max(raw_sellable, Decimal(0)), quantity)
                if quantity == 0 and value is not None and value < 0:
                    value = Decimal(0)
                position_anomalies.append({
                    "symbol": symbol,
                    "name": name,
                    "raw_quantity": int(raw_quantity),
                    "raw_sellable": int(raw_sellable) if raw_sellable is not None else 0,
                    "corrected_quantity": int(quantity),
                    "corrected_sellable": int(sellable) if sellable is not None else 0,
                })
            invested = cost * quantity if cost is not None else None
            profit = value - invested if invested is not None and invested != 0 and value is not None else None
            return_rate = profit / invested if profit is not None and invested is not None and invested > 0 else None
            holdings.append(Holding(
                symbol=symbol,
                name=name,
                quantity=quantity,
                sellable=sellable,
                price=_optional_decimal(field(position, "price")),
                cost_price=cost,
                market_value=value,
                profit=profit,
                return_rate=return_rate,
            ))
        if position_anomalies:
            self._report_position_anomalies(position_anomalies)
        now = datetime.now(SHANGHAI)
        return AccountAssets(
            source="test",
            account_key=account_id,
            name=f"QMT 测试账户 · {account_id[-4:]}",
            fetched_at=now,
            source_as_of=now,
            total_asset=total,
            net_asset=total,
            cash=_optional_decimal(_first_field(asset, "available_cash", "cash")),
            frozen_cash=_optional_decimal(field(asset, "frozen_cash")),
            market_value=_optional_decimal(field(asset, "market_value")),
            holdings=holdings,
            history=[AssetPoint(day=now.date(), net_asset=total)],
        )

    def close(self):
        self.trader.stop()
        self.started = False


def create_test_account_trader(account_id: str, vk_url: str | None):
    if not account_id:
        raise ValueError("请指定 QMT 测试盘账户")
    from bigqmt_signal_trader.xtquant_compat import BigQmtXtTrader

    config = {"account_cache_fallback": False}
    if vk_url:
        config["url"] = vk_url
    return BigQmtXtTrader(account_id=account_id, timeout_seconds=6, vk_config=config)


@contextmanager
def open_test_account(
    account_id: str, *, vk_url: str | None = None, trader=None,
) -> Iterator[QmtTradingProvider]:
    if not account_id:
        raise ValueError("请指定 QMT 测试盘账户")
    if trader is None:
        trader = create_test_account_trader(account_id, vk_url)
    try:
        yield QmtTradingProvider(account_id, trader=trader)
    finally:
        trader.stop()


def read_test_account_assets(account_id: str, *, vk_url: str | None = None, trader=None) -> AccountAssets:
    with open_test_account(account_id, vk_url=vk_url, trader=trader) as provider:
        return provider.read_test_assets()
