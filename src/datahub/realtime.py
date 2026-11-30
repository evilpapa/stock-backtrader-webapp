"""RealtimeDataService：Observer 事件分发和共享底层订阅。"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import partial
from threading import Lock, Thread, local
from typing import Any

import pandas as pd

from .exceptions import DataHubError, SubscriptionError
from .models import DataKind, RealtimeEvent
from .provider import Callback, RealtimeProvider
from .ticker import TickerMapper


logger = logging.getLogger(__name__)
_SubscriptionKey = tuple[DataKind, str]
_ProviderHandle = tuple[DataKind, str]


@dataclass
class _LogicalSubscription:
    kind: DataKind
    symbols: tuple[str, ...]
    callback: Callback
    provisional_keys: set[_SubscriptionKey] = field(default_factory=set)

    def keys(self) -> tuple[_SubscriptionKey, ...]:
        return tuple((self.kind, symbol) for symbol in self.symbols)


@dataclass
class _ProviderSubscription:
    opened: Future[bool]
    handle: str | None = None


@dataclass
class _Shutdown:
    completion: Future[None]
    handles: list[_ProviderHandle] | None


class RealtimeDataService:
    """多个策略共享 per-symbol 底层订阅，并向 Observer 广播统一事件。"""

    def __init__(self, provider: RealtimeProvider, ticker_mapper: TickerMapper | None = None) -> None:
        self.provider = provider
        self.ticker_mapper = ticker_mapper or TickerMapper()
        self._logical: dict[str, _LogicalSubscription] = {}
        self._underlying: dict[_SubscriptionKey, _ProviderSubscription] = {}
        self._lock = Lock()
        self._callback_context = local()
        self._active_operations = 0
        self._shutdown: _Shutdown | None = None

    def subscribe_quote(self, symbols: list[str] | tuple[str, ...], callback: Callback) -> str:
        return self._subscribe(DataKind.REALTIME, symbols, callback)

    def subscribe_tick(self, symbols: list[str] | tuple[str, ...], callback: Callback) -> str:
        return self._subscribe(DataKind.TICK, symbols, callback)

    def _subscribe(self, kind: DataKind, symbols: list[str] | tuple[str, ...], callback: Callback) -> str:
        with self._lock:
            if self._shutdown is not None:
                raise SubscriptionError("RealtimeDataService 已关闭")
        if not callable(callback):
            raise SubscriptionError("callback 必须可调用")
        normalized = tuple(dict.fromkeys(self.ticker_mapper.normalize(item) for item in symbols))
        if not normalized:
            raise SubscriptionError("订阅列表不能为空")
        logical_id = uuid.uuid4().hex
        subscription = _LogicalSubscription(kind, normalized, callback)
        with self._operation():
            with self._lock:
                if self._shutdown is not None:
                    raise SubscriptionError("RealtimeDataService 已关闭")
                self._logical[logical_id] = subscription
            try:
                self._ensure_all(logical_id)
            except BaseException as exc:
                try:
                    self._remove_subscription(logical_id)
                except Exception as cleanup_error:
                    exc.add_note(f"释放部分订阅失败: {cleanup_error}")
                raise
        return logical_id

    def _ensure_all(self, logical_id: str | None = None) -> None:
        while True:
            with self._lock:
                if logical_id is None:
                    keys = tuple(self._desired_keys())
                else:
                    subscription = self._logical.get(logical_id)
                    if subscription is None:
                        return
                    keys = subscription.keys()
                missing = tuple(
                    key for key in keys
                    if (connection := self._underlying.get(key)) is None or connection.handle is None
                )
            if not missing:
                return
            for key in missing:
                self._ensure_provider_subscription(key, logical_id)
            if self._in_callback():
                return

    def unsubscribe(self, subscription_id: str) -> None:
        with self._operation():
            self._remove_subscription(subscription_id)

    def _remove_subscription(self, logical_id: str) -> None:
        with self._lock:
            subscription = self._logical.pop(logical_id, None)
            if subscription is None:
                return
            handles = self._detach_unreferenced(subscription.keys())
        self._release_handles(handles)

    def _desired_keys(self) -> dict[_SubscriptionKey, None]:
        return dict.fromkeys(
            key for subscription in self._logical.values() for key in subscription.keys()
        )

    def _ensure_provider_subscription(self, key: _SubscriptionKey, logical_id: str | None = None) -> None:
        while True:
            with self._lock:
                observer = self._logical.get(logical_id) if logical_id is not None else None
                if observer is None and (logical_id is not None or next(self._observers(key), None) is None):
                    return
                connection = self._underlying.get(key)
                starts_open = connection is None
                if connection is None:
                    connection = _ProviderSubscription(Future())
                    self._underlying[key] = connection
                elif connection.handle is not None:
                    return
                elif self._in_callback():
                    if observer is not None:
                        observer.provisional_keys.add(key)
                    return
            if starts_open:
                self._open_provider_subscription(key, connection)
            if connection.opened.result():
                return

    def _open_provider_subscription(self, key: _SubscriptionKey, connection: _ProviderSubscription) -> None:
        kind, symbol = key
        subscribe = self.provider.subscribe_quote if kind == DataKind.REALTIME else self.provider.subscribe_tick
        try:
            handle = subscribe([symbol], partial(self._on_provider_event, key, connection))
        except BaseException as exc:
            with self._lock:
                if self._underlying.get(key) is not connection:
                    raise
                del self._underlying[key]
                affected = [
                    self._logical.pop(logical_id)
                    for logical_id, subscription in tuple(self._observers(key))
                    if key in subscription.provisional_keys
                ]
                orphaned = tuple(dict.fromkeys(key for subscription in affected for key in subscription.keys()))
                handles = self._detach_unreferenced(orphaned)
            try:
                self._release_handles(handles)
            except Exception as cleanup_error:
                exc.add_note(f"释放部分订阅失败: {cleanup_error}")
            finally:
                connection.opened.set_exception(exc)
            raise
        with self._lock:
            if self._underlying.get(key) is connection:
                connection.handle = handle
                for _, subscription in self._observers(key):
                    subscription.provisional_keys.discard(key)
                connection.opened.set_result(True)
                return
        self._cancel_provider_handle(kind, handle)

    def _detach_provider_subscription(self, key: _SubscriptionKey) -> _ProviderHandle | None:
        connection = self._underlying.pop(key)
        if connection.handle is None:
            connection.opened.set_result(False)
            return None
        return key[0], connection.handle

    def _cancel_provider_handle(self, kind: DataKind, handle: str) -> None:
        cancel = self.provider.unsubscribe_quote if kind == DataKind.REALTIME else self.provider.unsubscribe_tick
        cancel(handle)

    def _detach_unreferenced(self, keys: tuple[_SubscriptionKey, ...]) -> list[_ProviderHandle]:
        desired = self._desired_keys()
        return [
            handle for key in keys if key not in desired and key in self._underlying
            if (handle := self._detach_provider_subscription(key)) is not None
        ]

    def _release_handles(self, handles: list[_ProviderHandle], *, reconnecting: bool = False) -> None:
        def release(kind: DataKind, handle: str) -> None:
            try:
                self._cancel_provider_handle(kind, handle)
            except DataHubError:
                if not reconnecting:
                    raise

        with ExitStack() as cleanup:
            for kind, handle in reversed(handles):
                cleanup.callback(release, kind, handle)

    def _observers(self, key: _SubscriptionKey) -> Iterator[tuple[str, _LogicalSubscription]]:
        kind, symbol = key
        return (
            (logical_id, subscription)
            for logical_id, subscription in self._logical.items()
            if subscription.kind == kind and symbol in subscription.symbols
        )

    def _on_provider_event(self, key: _SubscriptionKey, connection: _ProviderSubscription, payload: Any) -> None:
        with self._lock:
            if self._underlying.get(key) is not connection:
                return
        was_in_callback = self._in_callback()
        self._callback_context.active = True
        try:
            self._dispatch(key, connection, payload)
        finally:
            self._callback_context.active = was_in_callback

    def _in_callback(self) -> bool:
        return getattr(self._callback_context, "active", False)

    def _dispatch(self, key: _SubscriptionKey, connection: _ProviderSubscription, payload: Any) -> None:
        for event in self._events(payload):
            if event.symbol != key[1]:
                continue
            with self._lock:
                if self._underlying.get(key) is not connection:
                    return
                observers = tuple(self._observers(key))
            for logical_id, subscription in observers:
                with self._lock:
                    if self._underlying.get(key) is not connection:
                        return
                    if logical_id not in self._logical:
                        continue
                observer_event = RealtimeEvent(
                    event.symbol, event.data_kind, event.datetime, event.payload, event.source, logical_id,
                )
                try:
                    subscription.callback(observer_event)
                except Exception:
                    logger.exception(
                        "实时行情观察者失败: subscription_id=%s data_kind=%s symbol=%s",
                        logical_id, key[0].value, key[1],
                    )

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

        with self._operation():
            with self._lock:
                handles = self._detach_all()
            self._release_handles(handles, reconnecting=True)
            self._ensure_all()

    def _detach_all(self) -> list[_ProviderHandle]:
        return [
            handle for key in tuple(self._underlying)
            if (handle := self._detach_provider_subscription(key)) is not None
        ]

    @contextmanager
    def _operation(self) -> Iterator[None]:
        with self._lock:
            admitted = self._shutdown is None
            if admitted:
                self._active_operations += 1
        try:
            yield
        finally:
            if admitted:
                with self._lock:
                    self._active_operations -= 1
                    shutdown = self._take_shutdown()
                if shutdown is not None:
                    self._complete_shutdown(*shutdown, deferred=True)

    def close(self) -> None:
        with self._lock:
            if self._shutdown is None:
                self._logical.clear()
                self._shutdown = _Shutdown(Future(), self._detach_all())
            elif self._shutdown.completion.done():
                self._shutdown = _Shutdown(Future(), self._shutdown.handles or [])
            completion = self._shutdown.completion
            shutdown = self._take_shutdown()
        if shutdown is not None:
            self._complete_shutdown(*shutdown)
        if not self._in_callback():
            completion.result()

    def _take_shutdown(self) -> tuple[Future[None], list[_ProviderHandle]] | None:
        if self._active_operations or self._shutdown is None or self._shutdown.handles is None:
            return None
        handles = self._shutdown.handles
        self._shutdown.handles = None
        return self._shutdown.completion, handles

    def _complete_shutdown(
        self, completion: Future[None], handles: list[_ProviderHandle], *, deferred: bool = False,
    ) -> None:
        if not self._in_callback():
            self._finish_shutdown(completion, handles, deferred=deferred)
            return
        try:
            Thread(
                target=self._finish_shutdown, args=(completion, handles), kwargs={"deferred": True},
                name="datahub-realtime-close", daemon=False,
            ).start()
        except Exception as exc:
            with self._lock:
                assert self._shutdown is not None and self._shutdown.completion is completion
                self._shutdown.handles = handles
                completion.set_exception(exc)
            raise

    def _finish_shutdown(
        self, completion: Future[None], handles: list[_ProviderHandle], *, deferred: bool = False,
    ) -> None:
        try:
            try:
                self._release_handles(handles)
            finally:
                self.provider.close()
        except BaseException as exc:
            completion.set_exception(exc)
            if deferred:
                if not isinstance(exc, Exception):
                    raise
                logger.exception("实时行情服务延迟关闭失败")
        else:
            completion.set_result(None)
