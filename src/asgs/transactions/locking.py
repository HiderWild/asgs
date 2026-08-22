"""Workspace write locking and optimistic record revision checks."""

from __future__ import annotations

from collections.abc import Mapping
import math
from pathlib import Path
from types import TracebackType
from typing import IO, Literal

import portalocker

from asgs.errors import AsgsError, ErrorCode


_MISSING = object()


class WorkspaceWriteLock:
    """Hold the exclusive transaction write lock for one workspace state root."""

    def __init__(self, lock_path: Path, timeout: float = 5.0) -> None:
        if type(timeout) not in (int, float):
            raise TypeError("timeout must be a number")
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("timeout must be finite and non-negative")

        self.lock_path = Path(lock_path)
        self.timeout = timeout
        self._lock: portalocker.Lock | None = None
        self._handle: IO[str] | None = None

    def __enter__(self) -> IO[str]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = portalocker.Lock(
            self.lock_path,
            mode="a+",
            timeout=self.timeout,
            flags=portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING,
            encoding="utf-8",
        )
        try:
            handle = lock.acquire()
        except portalocker.exceptions.AlreadyLocked:
            raise AsgsError(
                ErrorCode.WRITE_LOCKED,
                "Workspace is locked by another writer.",
                details={"path": str(self.lock_path), "timeout": self.timeout},
            ) from None
        self._lock = lock
        self._handle = handle
        return handle

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        lock = self._lock
        handle = self._handle
        self._lock = None
        self._handle = None
        if lock is not None:
            try:
                lock.release()
            except BaseException:
                if handle is not None:
                    try:
                        handle.close()
                    except BaseException:
                        pass
                if exc_type is None:
                    raise
        return False


def _invalid_record_revision() -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Invalid stored record revision.",
        details={"field": "_meta.revision"},
    )


def record_revision(data: Mapping[str, object]) -> int:
    """Return a stored record revision, defaulting only absent metadata to zero."""
    metadata = data.get("_meta", _MISSING)
    if metadata is _MISSING:
        return 0
    if not isinstance(metadata, Mapping):
        raise _invalid_record_revision()

    revision = metadata.get("revision", _MISSING)
    if type(revision) is not int or revision < 0:
        raise _invalid_record_revision()
    return revision


def require_revision(data: Mapping[str, object], expected: int) -> None:
    """Reject a record whose stored revision differs from the expected revision."""
    if type(expected) is not int:
        raise TypeError("expected revision must be an integer")
    if expected < 0:
        raise ValueError("expected revision must be non-negative")

    actual = record_revision(data)
    if actual != expected:
        raise AsgsError(
            ErrorCode.REVISION_CONFLICT,
            "Record revision does not match the expected revision.",
            details={"expected": expected, "actual": actual},
        )


__all__ = ["WorkspaceWriteLock", "record_revision", "require_revision"]
