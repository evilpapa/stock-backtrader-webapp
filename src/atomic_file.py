"""Stage a file next to its destination and publish it on success."""

import errno
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory


class StagedFiles:
    """Stage multiple sibling files under one directory and publish them in registration order."""

    def __init__(self, destination: Path, staging_dir: Path) -> None:
        self._destination = destination
        self._staging_dir = staging_dir
        self._entries: list[tuple[Path, Path]] = []
        self._targets: set[Path] = set()
        self._committed = False

    def path(self, filename: str) -> Path:
        relative = Path(filename)
        if not filename or relative.is_absolute() or len(relative.parts) != 1 or relative.name != filename or relative.name in {".", ".."}:
            raise ValueError(f"staged filename must be a single name: {filename!r}")
        target = self._destination / relative.name
        if target in self._targets:
            raise ValueError(f"duplicate staged target: {relative.name}")
        staged = self._staging_dir / relative.name
        self._targets.add(target)
        self._entries.append((staged, target))
        return staged

    def commit(self) -> None:
        if self._committed:
            return
        for staged, _ in self._entries:
            if not staged.is_file():
                raise FileNotFoundError(f"staged file was not written: {staged.name}")
        for staged, target in self._entries:
            staged.replace(target)
        self._committed = True


@contextmanager
def atomic_file_batch(directory: Path) -> Iterator[StagedFiles]:
    """Stage all files in one sibling temp directory and replace targets in registration order."""
    destination = Path(directory)
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".publish-", dir=destination) as staging:
        batch = StagedFiles(destination, Path(staging))
        yield batch
        batch.commit()


@contextmanager
def atomic_file(path: Path, *, replace: bool = True, exist_ok: bool = True) -> Iterator[Path]:
    """Yield a staging path and publish it, optionally keeping the first writer or raising if present."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f".{path.stem}-", dir=path.parent) as directory:
        staged = Path(directory) / f"artifact{path.suffix}"
        yield staged
        if replace:
            staged.replace(path)
        elif exist_ok:
            with suppress(FileExistsError):
                os.link(staged, path)
        else:
            os.link(staged, path)


@contextmanager
def exclusive_file(path: Path):
    """Hold a nonblocking exclusive local file lock until close or process exit."""
    # Never unlink the file. Closing the descriptor releases the OS lock on exit.
    with path.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt

            # Windows allows a range beyond EOF. Always lock the same first byte.
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                raise BlockingIOError('local lock busy') from exc
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
