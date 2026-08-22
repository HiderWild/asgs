"""Small cross-process exclusive locks for machine-local ASGS files."""

from __future__ import annotations

import errno
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator

if sys.platform == "win32":
    import msvcrt
else:  # pragma: no cover - exercised by the POSIX test matrix.
    import fcntl


class LockTimeoutError(TimeoutError):
    """Raised when a local exclusive lock cannot be acquired in time."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.path = path
        self.args = (path,)


@contextmanager
def exclusive_lock(
    path: Path, *, timeout: float = 5.0, retry_interval: float = 0.01
) -> Iterator[None]:
    """Hold an exclusive cross-process lock for the duration of the context."""
    if timeout < 0:
        raise ValueError("timeout must be non-negative")
    if retry_interval <= 0:
        raise ValueError("retry_interval must be positive")

    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        deadline = time.monotonic() + timeout
        acquired = False
        try:
            while not acquired:
                acquired = _try_lock(handle)
                if acquired:
                    break
                now = time.monotonic()
                if now >= deadline:
                    raise LockTimeoutError(lock_path)
                time.sleep(min(retry_interval, deadline - now))
            _ensure_lock_byte(handle)
            yield
        finally:
            if acquired:
                _unlock(handle)


def _ensure_lock_byte(handle: BinaryIO) -> None:
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    handle.seek(0)


def _try_lock(handle: BinaryIO) -> bool:
    try:
        if sys.platform == "win32":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:  # pragma: no cover - exercised by the POSIX test matrix.
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        busy_errors = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}
        if error.errno in busy_errors:
            return False
        raise
    return True


def _unlock(handle: BinaryIO) -> None:
    if sys.platform == "win32":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:  # pragma: no cover - exercised by the POSIX test matrix.
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
