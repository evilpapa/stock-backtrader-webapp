"""Delayed reattempts for read-only DataHub queries."""

import time
from collections.abc import Callable, Iterable
from typing import TypeVar

from .exceptions import RETRYABLE_PROVIDER_ERRORS

Result = TypeVar("Result")


def retry_provider_query(query: Callable[[], Result], delays: Iterable[float]) -> Result:
    """Retry a query after transient provider errors, with one delay per reattempt."""
    for delay in delays:
        try:
            return query()
        except RETRYABLE_PROVIDER_ERRORS:
            time.sleep(delay)
    return query()
