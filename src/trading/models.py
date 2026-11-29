"""Execution quotes and the existing public broker model imports."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from src.broker_contracts import (
    TERMINAL as TERMINAL,
    Broker as Broker,
    BrokerEvent as BrokerEvent,
    OrderDisabled as OrderDisabled,
    OrderRequest as OrderRequest,
)
from src.datahub.ticker import TickerMapper
from src.execution_targets import iso_day as iso_day


def positive(value: float, name: str) -> float:
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: float
    timestamp: datetime
    source: str
    buy_min: int = 100
    buy_step: int = 100
    price_tick: float = .01
    upper_limit: float | None = None
    lower_limit: float | None = None
    tradable: bool = True

    def __post_init__(self):
        object.__setattr__(self, "symbol", TickerMapper.normalize(self.symbol))
        positive(self.price, "price")
        positive(self.price_tick, "price_tick")
        if self.timestamp.tzinfo is None or self.buy_min <= 0 or self.buy_step <= 0:
            raise ValueError("quote needs an aware timestamp and positive lot rules")

    def buy_quantity(self, quantity: float) -> int:
        if quantity < self.buy_min:
            return 0
        return self.buy_min + int((quantity - self.buy_min + 1e-9) // self.buy_step) * self.buy_step
