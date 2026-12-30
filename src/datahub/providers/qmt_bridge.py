"""Instance-scoped, read-only by default, QMT RPC and execution quotes. No default SDK routes."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
import math
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from ..exceptions import DataValidationError, ProviderPermissionError, ProviderUnavailable
from ..models import DataKind
from .qmt_trading import QmtTradingProvider, SHANGHAI
from .xtquant import MARKET_TOKENS, XtQuantProvider


class BridgeProfile(BaseModel):
    """Private settings supplied by the local host, independent of the public manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)
    environment: Literal["sim", "live"]
    account_alias: str = Field(min_length=1)
    account_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$", repr=False, exclude=True)
    qmt_host: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    valkey_port: int = Field(ge=1, le=65535)
    valkey_db: int = Field(ge=0)
    username: str = Field(pattern=r"^[A-Za-z0-9_.-]+$", repr=False, exclude=True)
    password: SecretStr = Field(repr=False, exclude=True)

    @field_validator("password")
    @classmethod
    def nonblank(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("missing Valkey password")
        return value

    def identity(self) -> dict[str, str]:
        return {"environment": self.environment, "qmt_host": self.qmt_host, "channel": self.channel}


def _connect(profile: BridgeProfile):
    from bigqmt_signal_trader.adapters.vk_common import build_vk_client

    return build_vk_client({
        "host": "127.0.0.1", "port": profile.valkey_port, "db": profile.valkey_db,
        "username": profile.username, "password": profile.password.get_secret_value(), "protocol": 2,
    }, environ={})


class SimulationDispatch(BaseModel):
    """Additional capability granted for one stable simulation stage only."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    strategy_id: str = Field(min_length=1)
    stage: Literal["execute", "resume", "auction", "sell", "cleanup"]


class _BoundRpc:
    """Use the adapter's queue codec directly so the response envelope remains verifiable."""

    transport_name = "valkey"
    _methods = frozenset({
        "ping", "get_deployment_info", "get_full_tick", "get_instrument_detail", "get_trading_calendar",
        "query_stock_asset", "query_stock_positions", "query_stock_orders", "query_stock_trades",
        "subscribe_whole_quote", "unsubscribe_whole_quote", "quote_keepalive",
    })

    def __init__(self, profile: BridgeProfile, connection, dispatch: SimulationDispatch | None):
        self.dispatch = dispatch
        self.profile = profile
        self.account_id = profile.account_id
        self.connection = connection
        self.closed = False

    def _vk(self):
        if self.closed:
            raise ProviderUnavailable("QMT session closed")
        return self.connection

    def close(self):
        self.closed = True  # ExitStack owns the connection.

    def _check_account(self, method, data):
        if method == "ping":
            if (not isinstance(data, dict) or data.get("pong") is not True
                    or data.get("account_id") != self.account_id or data.get("account_type") != "STOCK"):
                return False
            if self.dispatch is not None:
                return data.get("allow_order_methods") is True
            # sim_enabled identifies the adapter's built-in matcher, not a broker simulation account.
            return self.profile.environment == "sim" or (
                data.get("allow_order_methods") is False and data.get("sim_enabled") is False
            )
        if not method.startswith("query_stock_"):
            return True
        # The SDK may relabel a row with the requested account during conversion.
        if method == "query_stock_asset":
            rows = [data]
        elif method == "query_stock_positions" and isinstance(data, dict):
            rows = data.values()
        elif isinstance(data, list):
            rows = data
        else:
            return False
        return all(isinstance(row, dict) and all(
            row.get(key, self.account_id) == self.account_id
            for key in ("account_id", "accountID", "m_strAccountID")
        ) for row in rows)

    def call(self, method, params=None, account_id=None, timeout_seconds=None):
        from bigqmt_signal_trader.rpc_service import call_rpc

        params = params or {}
        if account_id not in (None, self.account_id):
            raise ProviderPermissionError("QMT method or account not permitted")
        if params.get("account_id", self.account_id) != self.account_id or "account" in params:
            raise ProviderPermissionError("QMT account override refused")
        if method not in self._methods:
            grant = self.dispatch
            if grant is None or method not in {"order_stock", "cancel_order_stock_sysid"}:
                raise ProviderPermissionError("QMT method not permitted")
            if method == "order_stock":
                sides = {"execute": (23, 24), "resume": (23, 24), "auction": (23,), "sell": (24,)}
                if (params.get("strategy_name") != grant.strategy_id
                        or params.get("order_type") not in sides.get(grant.stage, ())):
                    raise ProviderPermissionError("QMT strategy or side not permitted")
            # An unpatched server must never interpret this as an ordinary order.
            method = "sim_" + method
            params = {**params, "account_id": self.account_id, "expected_bridge": self.profile.identity()}
        request_id = uuid4().hex
        try:
            reply = call_rpc(self._vk(), account_id=self.account_id, method=method, params=params,
                             request_id=request_id, timeout_seconds=timeout_seconds or 6)
        except Exception:
            raise ProviderUnavailable("QMT RPC unavailable") from None
        if (not isinstance(reply, dict) or reply.get("request_id") != request_id
                or reply.get("method") != method or reply.get("account_id") != self.account_id
                or reply.get("bridge_identity") != self.profile.identity()
                or (self.dispatch is not None and reply.get("sim_dispatch_v1") is not True)):
            self.close()
            raise ProviderPermissionError("QMT response identity mismatch")
        if reply.get("ok") is not True or reply.get("server_error") or reply.get("data") is None:
            raise ProviderUnavailable("QMT RPC failed or returned no data")
        data = reply["data"]
        if not self._check_account(method, data):
            self.close()
            raise ProviderPermissionError("QMT account or bridge permissions mismatch")
        return data


class _Market:
    """Expose only execution reads and whole-quote subscriptions on the bound RPC."""

    def __init__(self, api, rpc, clock):
        self.api = api
        self.rpc = rpc
        self.clock = clock

    def get_instrument_detail(self, code):
        return self.api.get_instrument_detail(code)

    def get_trading_calendar(self, *args):
        return self.api.get_trading_calendar(*args)

    def _fresh(self, payload, targets):
        if self.rpc.closed or not isinstance(payload, dict):
            return {}
        now = self.clock()
        if now.utcoffset() is None:
            raise DataValidationError("QMT clock must be timezone-aware")
        now_ms = int(now.timestamp() * 1000)
        valid = {}
        for symbol, row in payload.items():
            if not isinstance(symbol, str) or not isinstance(row, dict):
                continue
            if symbol not in targets and symbol.rsplit(".", 1)[-1] not in targets:
                continue
            stamp = row.get("time")
            if (type(stamp) is int and -2000 <= now_ms - stamp <= 30000
                    and "datetime" not in row and row.get("symbol", symbol) == symbol):
                valid[symbol] = row
        return valid

    def get_full_tick(self, codes, timeout_seconds=None, types=None):
        payload = self.api.get_full_tick(codes, types=types, timeout_seconds=timeout_seconds,
                                         market_fallback=False)
        targets = set(codes)
        fresh = self._fresh(payload, targets)
        if not fresh or not (targets - MARKET_TOKENS).issubset(fresh):
            raise DataValidationError("stale, missing or invalid QMT tick")
        return fresh

    def subscribe_whole_quote(self, codes, callback):
        targets = set(codes)

        def deliver(payload):
            fresh = self._fresh(payload, targets)
            if fresh:
                callback(fresh)

        return self.api.subscribe_whole_quote(codes, callback=deliver)

    def unsubscribe_quote(self, handle):
        return self.api.unsubscribe_quote(handle)

    def close(self):
        session = getattr(self.api, "_quote_session", None)
        if session is not None:
            session.stop()


def production_probe(profile: BridgeProfile, *, snapshot: bool = False) -> dict:
    """One verified handshake, optionally followed by three fixed, redacted account reads."""
    if (profile.environment != "live" or profile.qmt_host != "192.168.0.200"
            or profile.channel != "live-vk" or (profile.valkey_port, profile.valkey_db) != (6380, 5)
            or type(snapshot) is not bool):
        raise ProviderPermissionError("dedicated production channel required")
    with closing(_connect(profile)) as vk:
        return _probe(profile, vk, snapshot)


def _probe(profile, vk, snapshot):
    with closing(_BoundRpc(profile, vk, None)) as rpc:
        rpc.call("ping")
        result = {"identity_verified": True, "remote_orders": False}
        if snapshot:
            params = {"account_id": profile.account_id, "account_type": "STOCK"}
            asset = rpc.call("query_stock_asset", params)
            positions = rpc.call("query_stock_positions", params)
            orders = rpc.call("query_stock_orders", {**params, "cancelable_only": False, "strategy_name": ""})
            if (not isinstance(asset, dict) or not isinstance(positions, (dict, list)) or not isinstance(orders, list)
                    or any(type(asset.get(k)) not in (int, float) or not math.isfinite(asset[k]) or asset[k] < 0
                           for k in ("cash", "frozen_cash"))):
                raise DataValidationError("invalid account snapshot")
            result.update(asset_checked=True, position_rows=len(positions), order_rows=len(orders))
        return result


class _ExecutionQuotes(XtQuantProvider):
    _supported = {DataKind.REALTIME, DataKind.INSTRUMENT, DataKind.TRADE_CALENDAR}

    def _api(self):
        if self.xtdata is None:
            raise ProviderUnavailable("explicit QMT client required")
        return self.xtdata


@contextmanager
def bridge_providers(profile: BridgeProfile, *, clock=None, dispatch: SimulationDispatch | None = None):
    """One connection for both adapters. Close subscriptions before the RPC and Valkey."""
    from bigqmt_signal_trader.compat.xtdata import BigQmtXtData
    from bigqmt_signal_trader.compat.xttrader import BigQmtXtTrader

    if dispatch is not None and (profile.environment != "sim" or profile.qmt_host != "192.168.0.100"):
        raise ProviderPermissionError("dispatch requires the simulation terminal")
    with ExitStack() as stack:
        vk = stack.enter_context(closing(_connect(profile)))
        rpc = _BoundRpc(profile, vk, dispatch)
        stack.callback(rpc.close)
        rpc.call("ping")

        class BoundTrader(BigQmtXtTrader):
            _load_client_config = staticmethod(lambda: {})
            _default_client_cls = staticmethod(lambda **kwargs: rpc)

        class BoundQuotes(BigQmtXtData):
            def get_full_tick(self, code_list, timeout_seconds=None, types=None, market_fallback=False):
                # The SDK also calls this internally to prime a whole-quote subscription.
                return super().get_full_tick(code_list, timeout_seconds, types, market_fallback=False)

        trader = BoundTrader(account_id=profile.account_id, vk_config={"account_cache_fallback": False})
        stack.callback(trader.stop)
        api = BoundQuotes(rpc)
        if trader.client is not rpc or trader.account_cache_fallback or api.client is not rpc:
            raise ProviderPermissionError("SDK ignored explicit QMT binding")

        class BoundBroker(QmtTradingProvider):
            def cancel(self, order, broker_id):
                if dispatch is not None and order.strategy_id != dispatch.strategy_id:
                    raise ProviderPermissionError("QMT cancel strategy mismatch")
                return super().cancel(order, broker_id)

        broker = BoundBroker(profile.account_id, trader=trader, enable_orders=dispatch is not None, clock=clock)
        market = _Market(api, rpc, clock or (lambda: datetime.now(SHANGHAI)))
        stack.callback(market.close)
        provider = _ExecutionQuotes(xtdata_client=market)
        stack.callback(provider.close)
        yield broker, provider
