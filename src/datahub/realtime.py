"""RealtimeDataService：Observer 事件分发和共享底层订阅。"""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any

import pandas as pd

from .exceptions import DataHubError, SubscriptionError
from .models import DataKind, RealtimeEvent
from .provider import Callback, RealtimeProvider
from .ticker import TickerMapper


_SubscriptionKey = tuple[DataKind, str]


@dataclass(frozen=True)
class _LogicalSubscription:
    kind: DataKind
    symbols: tuple[str, ...]
    callback: Callback

    def keys(self) -> tuple[_SubscriptionKey, ...]:
        return tuple((self.kind, symbol) for symbol in self.symbols)


class RealtimeDataService:
    """多个策略共享 per-symbol 底层订阅，并向 Observer 广播统一事件。"""

    def __init__(self, provider: RealtimeProvider, ticker_mapper: TickerMapper | None = None) -> None:
        self.provider = provider
        self.ticker_mapper = ticker_mapper or TickerMapper()
        self._logical: dict[str, _LogicalSubscription] = {}
        self._underlying: dict[_SubscriptionKey, str] = {}
        self._closed = False

    def subscribe_quote(self, symbols: list[str] | tuple[str, ...], callback: Callback) -> str:
        return self._subscribe(DataKind.REALTIME, symbols, callback)

    def subscribe_tick(self, symbols: list[str] | tuple[str, ...], callback: Callback) -> str:
        return self._subscribe(DataKind.TICK, symbols, callback)

    def _subscribe(self, kind: DataKind, symbols: list[str] | tuple[str, ...], callback: Callback) -> str:
        if self._closed:
            raise SubscriptionError("RealtimeDataService 已关闭")
        if not callable(callback):
            raise SubscriptionError("callback 必须可调用")
        normalized = tuple(dict.fromkeys(self.ticker_mapper.normalize(item) for item in symbols))
        if not normalized:
            raise SubscriptionError("订阅列表不能为空")
        logical_id = uuid.uuid4().hex
        subscription = _LogicalSubscription(kind, normalized, callback)
        self._logical[logical_id] = subscription
        keys = subscription.keys()
        try:
            for key in keys:
                if logical_id not in self._logical:
                    break
                if key not in self._underlying:
                    self._open_provider_subscription(key)
        except BaseException as exc:
            self._logical.pop(logical_id, None)
            try:
                self._release_unreferenced(keys)
            except Exception as cleanup_error:
                exc.add_note(f"释放部分订阅失败: {cleanup_error}")
            raise
        if logical_id not in self._logical:
            self._release_unreferenced(keys)
        return logical_id

    def unsubscribe(self, subscription_id: str) -> None:
        subscription = self._logical.pop(subscription_id, None)
        if subscription is not None:
            self._release_unreferenced(subscription.keys())

    def _desired_keys(self) -> dict[_SubscriptionKey, None]:
        return dict.fromkeys(
            key for subscription in self._logical.values() for key in subscription.keys()
        )

    def _open_provider_subscription(self, key: _SubscriptionKey) -> None:
        kind, symbol = key
        subscribe = self.provider.subscribe_quote if kind == DataKind.REALTIME else self.provider.subscribe_tick
        self._underlying[key] = subscribe([symbol], self._on_provider_event)

    def _close_provider_subscription(self, key: _SubscriptionKey) -> None:
        kind, _ = key
        cancel = self.provider.unsubscribe_quote if kind == DataKind.REALTIME else self.provider.unsubscribe_tick
        cancel(self._underlying[key])
        del self._underlying[key]

    def _release_unreferenced(self, keys: tuple[_SubscriptionKey, ...]) -> None:
        desired = self._desired_keys()
        with ExitStack() as cleanup:
            for key in reversed(keys):
                if key in self._underlying and key not in desired:
                    cleanup.callback(self._close_provider_subscription, key)

    def _on_provider_event(self, payload: Any) -> None:
        for event in self._events(payload):
            for logical_id, subscription in tuple(self._logical.items()):
                if event.symbol in subscription.symbols and event.data_kind in {subscription.kind, DataKind.REALTIME, DataKind.TICK}:
                    subscription.callback(RealtimeEvent(event.symbol, event.data_kind, event.datetime, event.payload, event.source, logical_id))

    def _events(self, payload: Any) -> list[RealtimeEvent]:
        values = payload.items() if isinstance(payload, dict) else [(None, payload)]
        events = []
        for symbol, value in values:
            if symbol is None:
                continue
            normalized = self.ticker_mapper.normalize(symbol)
            item = dict(value) if isinstance(value, dict) else {"value": value}
            timestamp = item.get("time") or item.get("datetime") or pd.Timestamp.now(tz="Asia/Shanghai")
            parsed = pd.to_datetime(timestamp, unit="ms", utc=True, errors="coerce") if isinstance(timestamp, (int, float)) else pd.to_datetime(timestamp, errors="coerce")
            if pd.isna(parsed):
                parsed = pd.Timestamp.now(tz="Asia/Shanghai")
            if parsed.tzinfo is None:
                parsed = parsed.tz_localize("Asia/Shanghai")
            else:
                parsed = parsed.tz_convert("Asia/Shanghai")
            kind = DataKind.TICK if "lastPrice" in item or "bidPrice" in item else DataKind.REALTIME
            events.append(RealtimeEvent(normalized, kind, parsed, item, "xtquant"))
        return events

    def reconnect(self) -> None:
        """连接断开后的安全重建：只重建当前仍被引用的底层订阅。"""

        if self._closed:
            return
        for key in tuple(self._underlying):
            try:
                self._close_provider_subscription(key)
            except DataHubError:
                self._underlying.pop(key, None)
        for key in self._desired_keys():
            self._open_provider_subscription(key)

    def close(self) -> None:
        self._closed = True
        self._logical.clear()
        try:
            self._release_unreferenced(tuple(self._underlying))
        finally:
            self.provider.close()
            self._underlying.clear()
