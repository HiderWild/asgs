"""Local CancellationAction persistence with revision CAS.

``CancellationActionStore`` is the only writer of
``{state_root}/local/cancellations/``.  It composes ``LocalStore``'s atomic,
self-checked YAML persistence with one extra contract: every ``put`` validates
``expected_revision`` against the stored object's own revision (or against a
fresh area for the first object) and raises ``REVISION_CONFLICT`` on any
mismatch.  ``get`` and ``list`` read inside ``local_store_lock`` so the CAS
comparison in ``put`` always observes a committed, non-torn revision.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from asgs.cancellation.models import (
    CancellationAction,
    CancellationError,
    CorruptCancellationError,
)
from asgs.errors import ErrorCode
from asgs.local_store.locking import local_store_lock
from asgs.local_store.store import LocalStore
from asgs.paths import normalize_repo_path


def _action_rel(action_id: str) -> str:
    """Return the local-store rel for one action, path-safely."""
    # ``normalize_repo_path`` rejects ``..``, absolute paths, Windows drives,
    # reserved device names, and control characters (``resolve_repo_path``
    # semantics, enforced before the id becomes part of a rel).
    return f"cancellations/{normalize_repo_path(action_id)}.yaml"


class CancellationActionStore:
    """One CancellationAction per request_id with a per-object revision CAS.

    The CAS read-modify-write is guarded by ``local_store_lock``; the atomic
    write and the post-write self-check happen inside the same lock scope
    (mirroring ``LocalStore.write_yaml``), so concurrent store-level writers
    cannot interleave between the revision check and the write.  Every
    cancellation writer additionally holds the workspace write lock before
    touching this store (workspace → local order), so action updates never
    race the v3 record writer either.
    """

    def __init__(self, local_store: LocalStore, state_root: Path) -> None:
        if type(local_store) is not LocalStore:
            raise TypeError("local_store must be an exact LocalStore")
        if not isinstance(state_root, Path):
            raise TypeError("state_root must be a Path")
        self._store = local_store
        self._root = state_root

    def get(self, action_id: str) -> CancellationAction | None:
        """Return the stored action, or None if absent."""
        rel = _action_rel(action_id)
        with local_store_lock(self._root):
            return self._read_unlocked(rel)

    def list(self) -> tuple[CancellationAction, ...]:
        """Return every stored action in stable action_id order."""
        directory = self._root / "local" / "cancellations"
        try:
            paths = tuple(sorted(directory.glob("*.yaml")))
        except FileNotFoundError:
            return ()
        actions: list[CancellationAction] = []
        for path in paths:
            current = self._read_unlocked(f"cancellations/{path.name}")
            if current is not None:
                actions.append(current)
        return tuple(actions)

    def put(self, action: CancellationAction, *, expected_revision: int) -> None:
        """Persist ``action`` only if the stored revision still matches.

        A fresh action accepts only ``expected_revision == 0``; an existing
        action must carry the exact stored revision.  Any mismatch raises
        ``REVISION_CONFLICT`` and nothing is written.  The read-CAS-write runs
        under one ``local_store_lock``, so concurrent store-level writers on
        the same action serialize: no interleaving can slip a revision between
        the check and the write.
        """
        if type(action) is not CancellationAction:
            raise TypeError("action must be an exact CancellationAction")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a non-negative integer")
        rel = _action_rel(action.action_id)
        with local_store_lock(self._root):
            current = self._read_unlocked(rel)
            actual = current.revision if current is not None else None
            if (current is None and expected_revision != 0) or (
                current is not None and current.revision != expected_revision
            ):
                raise CancellationError(
                    ErrorCode.REVISION_CONFLICT,
                    "Cancellation action revision does not match the expected revision.",
                    details={
                        "action_id": action.action_id,
                        "expected": expected_revision,
                        "actual": actual,
                    },
                )
            payload = action.to_data()
            target = self._store._resolve_target(rel)
            # The write must stay inside this one lock scope: re-entering via
            # ``LocalStore.write_yaml`` would self-deadlock on the same
            # non-reentrant local lock.  Reuse its atomic primitives with the
            # identical post-write self-check and revision bump.
            self._store._atomic_write(target, payload)
            if self._store.read_yaml(rel) != payload:
                raise CancellationError(
                    ErrorCode.INVALID_RECORD,
                    "Cancellation action write failed its post-write self-check.",
                    details={"rel": rel},
                )
            state = self._store.read_state_document()
            revision = state["revision"]
            if not isinstance(revision, int):
                raise CancellationError(
                    ErrorCode.INVALID_RECORD,
                    "Local state revision is malformed.",
                    details={"rel": rel},
                )
            self._store._write_state(revision + 1)

    def _read_unlocked(self, rel: str) -> CancellationAction | None:
        data = self._store.read_yaml(rel)
        if data is None:
            return None
        if not isinstance(data, Mapping):
            raise CorruptCancellationError(
                ErrorCode.INVALID_RECORD,
                "Local CancellationAction data is missing or malformed.",
                details={"rel": rel},
            )
        try:
            return CancellationAction.from_data(data)
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise CorruptCancellationError(
                ErrorCode.INVALID_RECORD,
                "Local CancellationAction data is malformed.",
                details={"rel": rel},
            ) from None


__all__ = ["CancellationActionStore"]
