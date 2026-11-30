"""Resource cleanup during DataHub construction and shutdown."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Protocol


class Closable(Protocol):
    def close(self) -> None: ...


def close_resources(resources: Iterable[Closable | None]) -> None:
    """Attempt each distinct resource before propagating the first close failure."""
    attempted = set()
    first_error: BaseException | None = None
    for resource in tuple(resources):
        if resource is None or id(resource) in attempted:
            continue
        attempted.add(id(resource))
        try:
            resource.close()
        except BaseException as error:
            if first_error is None:
                first_error = error
            else:
                first_error.add_note(f"{type(resource).__name__}.close(): {error!r}")
    if first_error is not None:
        raise first_error


@contextmanager
def close_on_error(resources: Iterable[Closable | None]) -> Iterator[None]:
    """Release resources on construction failure, keeping the original exception."""
    try:
        yield
    except BaseException as error:
        try:
            close_resources(resources)
        except BaseException as cleanup_error:
            error.add_note(f"DataHub cleanup failed: {cleanup_error!r}")
            for note in tuple(getattr(cleanup_error, "__notes__", ())):
                error.add_note(note)
        raise
