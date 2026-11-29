"""Stage a file next to its destination and publish it on success."""

import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory


@contextmanager
def atomic_file(path: Path, *, replace: bool = True) -> Iterator[Path]:
    """Yield a staging path and publish it, optionally keeping the first writer."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f".{path.stem}-", dir=path.parent) as directory:
        staged = Path(directory) / f"artifact{path.suffix}"
        yield staged
        if replace:
            staged.replace(path)
        else:
            with suppress(FileExistsError):
                os.link(staged, path)
