"""Local persistence area (Phase 2 Task 1).

``LocalStore`` provides a minimal, Git-ignored ``{state_root}/local/`` store
with atomic writes, cross-process advisory locking, a monotonic revision, and
repository-relative path safety.
"""

from __future__ import annotations

from asgs.local_store.locking import LocalStoreLockTimeout, local_store_lock
from asgs.local_store.store import CorruptLocalDataError, LocalStore, LocalStoreError

__all__ = [
    "CorruptLocalDataError",
    "LocalStore",
    "LocalStoreError",
    "LocalStoreLockTimeout",
    "local_store_lock",
]
