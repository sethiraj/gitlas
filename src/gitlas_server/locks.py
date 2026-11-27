"""The single-writer lock on the vault.

The vault is SQLite plus graph files; WAL lets many readers coexist with one writer, but
two writers rebuilding the same graph directory would corrupt it. The worker therefore
holds an exclusive OS lock on ``<vault>/.writer.lock`` for its whole life. A second
worker fails to start rather than queueing behind the first, which makes a mistaken
``replicas: 2`` loud. The OS releases the lock when the process dies, so a crash never
leaves a stale lock behind.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

__all__ = ["WriterLockHeld", "writer_lock"]


class WriterLockHeld(RuntimeError):
    """Another process is already writing this vault."""


@contextmanager
def writer_lock(vault_home: Path) -> Iterator[Path]:
    vault_home.mkdir(parents=True, exist_ok=True)
    path = vault_home / ".writer.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            _lock(fd)
        except OSError as exc:
            raise WriterLockHeld(
                f"another worker holds {path}; run exactly one worker per vault"
            ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
        try:
            yield path
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


if os.name == "nt":  # pragma: no cover - platform branch
    import msvcrt

    def _lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:  # pragma: no cover - platform branch
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
