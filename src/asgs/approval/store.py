"""Per-subject local Approval objects with revision CAS.

``ApprovalStore`` is the only writer of ``{state_root}/local/approvals/``.
It composes ``LocalStore``'s atomic, self-checked YAML persistence with one
extra contract: every ``put`` validates ``expected_revision`` against the
stored object's own revision (or against a fresh area for the first object)
and raises ``REVISION_CONFLICT`` on any mismatch.  ``get`` reads inside
``local_store_lock`` so the CAS comparison in ``put`` always observes a
committed, non-torn revision.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from asgs.approval.models import (
    ApprovalError,
    CorruptApprovalError,
    LocalApproval,
    SUBJECT_TYPES,
)
from asgs.errors import ErrorCode
from asgs.local_store.locking import local_store_lock
from asgs.local_store.store import LocalStore
from asgs.paths import normalize_repo_path


def _subject_rel(subject_type: str, subject_id: str) -> str:
    """Return the local-store rel for one approval subject, path-safely."""
    if type(subject_type) is not str or subject_type not in SUBJECT_TYPES:
        raise ApprovalError(
            ErrorCode.INVALID_RECORD,
            "Approval subject type is not supported (public_publish is deferred).",
            details={"subject_type": subject_type},
        )
    # ``normalize_repo_path`` rejects ``..``, absolute paths, Windows drives,
    # reserved device names, and control characters (``resolve_repo_path``
    # semantics, enforced before the id becomes part of a rel).
    return f"approvals/{subject_type}/{normalize_repo_path(subject_id)}.yaml"


class ApprovalStore:
    """One current Approval per subject with a per-object revision CAS.

    The CAS read-modify-write is guarded by ``local_store_lock``; the atomic
    write and the post-write self-check happen inside the same lock scope
    (mirroring ``LocalStore.write_yaml``), so concurrent store-level writers
    cannot interleave between the revision check and the write.  Every
    approval writer additionally holds the workspace write lock before
    touching this store (workspace → local order), so approval updates never
    race the v3 record writer either.
    """

    def __init__(self, local_store: LocalStore, state_root: Path) -> None:
        if type(local_store) is not LocalStore:
            raise TypeError("local_store must be an exact LocalStore")
        if not isinstance(state_root, Path):
            raise TypeError("state_root must be a Path")
        self._store = local_store
        self._root = state_root

    def get(self, subject_type: str, subject_id: str) -> LocalApproval | None:
        """Return the current Approval for one subject, or None if absent."""
        rel = _subject_rel(subject_type, subject_id)
        with local_store_lock(self._root):
            return self._read_unlocked(rel)

    def put(self, approval: LocalApproval, *, expected_revision: int) -> None:
        """Persist ``approval`` only if the stored revision still matches.

        A fresh subject accepts only ``expected_revision == 0``; an existing
        subject must carry the exact stored revision.  Any mismatch raises
        ``REVISION_CONFLICT`` and nothing is written.  The read-CAS-write runs
        under one ``local_store_lock``, so concurrent store-level writers on
        the same subject serialize: no interleaving can slip a revision
        between the check and the write.
        """
        if type(approval) is not LocalApproval:
            raise TypeError("approval must be an exact LocalApproval")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a non-negative integer")
        rel = _subject_rel(approval.subject_type, approval.subject_id)
        with local_store_lock(self._root):
            current = self._read_unlocked(rel)
            actual = current.revision if current is not None else None
            if (current is None and expected_revision != 0) or (
                current is not None and current.revision != expected_revision
            ):
                raise ApprovalError(
                    ErrorCode.REVISION_CONFLICT,
                    "Approval revision does not match the expected revision.",
                    details={
                        "subject": approval.id,
                        "expected": expected_revision,
                        "actual": actual,
                    },
                )
            payload = approval.to_data()
            target = self._store._resolve_target(rel)
            # The write must stay inside this one lock scope: re-entering via
            # ``LocalStore.write_yaml`` would self-deadlock on the same
            # non-reentrant local lock.  Reuse its atomic primitives with the
            # identical post-write self-check and revision bump.
            self._store._atomic_write(target, payload)
            if self._store.read_yaml(rel) != payload:
                raise ApprovalError(
                    ErrorCode.INVALID_RECORD,
                    "Approval write failed its post-write self-check.",
                    details={"rel": rel},
                )
            state = self._store.read_state_document()
            revision = state["revision"]
            if not isinstance(revision, int):
                raise ApprovalError(
                    ErrorCode.INVALID_RECORD,
                    "Local state revision is malformed.",
                    details={"rel": rel},
                )
            self._store._write_state(revision + 1)

    def _read_unlocked(self, rel: str) -> LocalApproval | None:
        data = self._store.read_yaml(rel)
        if data is None:
            return None
        if not isinstance(data, Mapping):
            raise CorruptApprovalError(
                ErrorCode.INVALID_RECORD,
                "Local Approval data is missing or malformed.",
                details={"rel": rel},
            )
        try:
            return LocalApproval.from_data(data)
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise CorruptApprovalError(
                ErrorCode.INVALID_RECORD,
                "Local Approval data is malformed.",
                details={"rel": rel},
            ) from None


__all__ = ["ApprovalStore"]
