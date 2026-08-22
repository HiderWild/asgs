"""Advisory locking for one local persistence area.

Reuses the cross-platform advisory lock in ``asgs.local_lock`` (POSIX
``fcntl.flock`` / Windows ``msvcrt.locking``) so concurrent Todo and local
operations against the same state root serialize without any new dependency.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from asgs.local_lock import LockTimeoutError, exclusive_lock


class LocalStoreLockTimeout(TimeoutError):
    """Raised when a local area lock cannot be acquired within its timeout."""

    def __init__(self, path: Path, timeout: float) -> None:
        super().__init__(f"Timed out acquiring local store lock: {path}")
        self.path = path
        self.timeout = timeout
        self.message = f"Timed out acquiring local store lock: {path}"
        self.args = (path, timeout)

    def __str__(self) -> str:
        return self.message


@contextmanager
def local_store_lock(root: Path, *, timeout: float = 5.0) -> Iterator[None]:
    """Serialize all writers against one local persistence area (``root``)."""
    lock_path = Path(root) / ".lock"
    try:
        with exclusive_lock(lock_path, timeout=timeout):
            yield
    except LockTimeoutError as error:
        raise LocalStoreLockTimeout(error.path, timeout) from None


__all__ = ["LocalStoreLockTimeout", "local_store_lock"]
