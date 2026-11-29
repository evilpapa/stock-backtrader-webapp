"""Broker requests, events and protocol shared across execution and adapters."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Protocol


TERMINAL = frozenset({"filled", "canceled", "rejected"})


@dataclass(frozen=True)
class OrderRequest:
    client_id: str
    account_id: str
    strategy_id: str
    batch_id: str
    symbol: str
    side: str
    quantity: int
    limit_price: float
    trade_date: str


@dataclass(frozen=True)
class BrokerEvent:
    kind: str
    account_id: str
    timestamp: datetime
    client_id: str = ""
    broker_id: str = ""
    symbol: str = ""
    side: str = ""
    status: str = ""
    quantity: int = 0
    price: float = 0.
    trade_id: str = ""
    filled_quantity: int = 0
    detail: str = ""


class OrderDisabled(RuntimeError):
    """A definite refusal before dispatch, not an ambiguous network failure."""


class Broker(Protocol):
    account_id: str
    requires_fresh_quotes: bool

    def start(self, callback: Callable[[BrokerEvent], None]) -> None: ...
    def submit(self, order: OrderRequest) -> str: ...
    def cancel(self, order: OrderRequest, broker_id: str) -> None: ...
    def poll(self) -> list[BrokerEvent]: ...
    def snapshot(self) -> dict: ...
    def close(self) -> None: ...
