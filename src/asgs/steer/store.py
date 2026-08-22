"""Append-only per-subject steer records with a sequence CAS.

``SteerStore`` is the only writer of ``{state_root}/local/steers/``.  It
composes ``LocalStore``'s atomic, self-checked YAML persistence with one
extra contract: every ``put`` validates ``expected_sequence`` against the
subject's latest stored sequence (0 for a fresh subject) and raises
``REVISION_CONFLICT`` on any mismatch, then appends the next
``{sequence}.yaml``.  ``get_latest`` and ``list`` read inside
``local_store_lock`` so the CAS comparison in ``put`` always observes a
committed, non-torn sequence.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import List, cast

from asgs.errors import ErrorCode
from asgs.local_store.locking import local_store_lock
from asgs.local_store.store import LocalStore
from asgs.paths import normalize_repo_path
from asgs.steer.models import (
    LocalSteer,
    PRIOR_STATES,
    PriorState,
    STEER_DECISIONS,
    SteerDecision,
    SteerError,
    SUBJECT_TYPES,
    SubjectType,
)

_STEER_DIR = "steers"


def _require_subject_key(subject_type: str, subject_id: str) -> tuple[SubjectType, str]:
    """Validate a subject key and return the portable subject id."""
    if type(subject_type) is not str or subject_type not in SUBJECT_TYPES:
        raise SteerError(
            ErrorCode.INVALID_RECORD,
            "Steer subject type is not supported.",
            details={"subject_type": subject_type},
        )
    if type(subject_id) is not str or not subject_id:
        raise SteerError(
            ErrorCode.INVALID_RECORD,
            "Steer subject_id must be a non-empty string.",
            details={"subject_id": subject_id},
        )
    # ``normalize_repo_path`` rejects ``..``, absolute paths, Windows drives,
    # reserved device names, and control characters (``resolve_repo_path``
    # semantics, enforced before the id becomes part of a rel).
    return cast(SubjectType, subject_type), normalize_repo_path(subject_id)


def _require_prior_state(prior_state: object) -> None:
    if type(prior_state) is not str or prior_state not in PRIOR_STATES:
        raise SteerError(
            ErrorCode.INVALID_RECORD,
            "Steer prior_state must be blocked or rework_required.",
            details={"prior_state": prior_state},
        )


def _require_decision(decision: object) -> None:
    if type(decision) is not str or decision not in STEER_DECISIONS:
        raise SteerError(
            ErrorCode.INVALID_RECORD,
            "Steer decision is not supported.",
            details={"decision": decision},
        )


def _require_reason(reason: object) -> None:
    if type(reason) is not str or not reason.strip():
        raise SteerError(
            ErrorCode.INVALID_RECORD,
            "Steer reason must be a non-empty string.",
            details={"reason": reason},
        )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SteerStore:
    """Append-only LocalSteer events with a per-subject sequence CAS.

    The read-CAS-write runs under one ``local_store_lock`` scope; the atomic
    write and the post-write self-check happen inside the same scope
    (mirroring ``LocalStore.write_yaml``), so concurrent store-level writers
    cannot interleave between the sequence check and the write.  Every steer
    writer additionally holds the workspace write lock before touching this
    store (workspace → local order), so steer appends never race the v3
    record writer either.
    """

    def __init__(self, local_store: LocalStore, state_root: Path) -> None:
        if type(local_store) is not LocalStore:
            raise TypeError("local_store must be an exact LocalStore")
        if not isinstance(state_root, Path):
            raise TypeError("state_root must be a Path")
        self._store = local_store
        self._root = state_root

    def put(
        self,
        subject_type: str,
        subject_id: str,
        *,
        prior_state: str,
        decision: str,
        reason: str,
        expected_sequence: int,
    ) -> LocalSteer:
        """Append one steer record with sequence ``latest + 1``.

        A fresh subject accepts only ``expected_sequence == 0``; an existing
        subject must carry its exact latest sequence.  Any mismatch raises
        ``REVISION_CONFLICT`` and nothing is written.  The read-CAS-write
        runs under one ``local_store_lock``, so concurrent store-level
        writers on the same subject serialize: no interleaving can slip a
        sequence between the check and the write.
        """
        typed_type, safe_id = _require_subject_key(subject_type, subject_id)
        _require_prior_state(prior_state)
        _require_decision(decision)
        _require_reason(reason)
        if type(expected_sequence) is not int or expected_sequence < 0:
            raise ValueError("expected_sequence must be a non-negative integer")
        with local_store_lock(self._root):
            latest = self._latest_unlocked(typed_type, safe_id)
            if latest != expected_sequence:
                raise SteerError(
                    ErrorCode.REVISION_CONFLICT,
                    "Steer sequence does not match the expected sequence.",
                    details={
                        "subject_type": subject_type,
                        "subject_id": subject_id,
                        "expected": expected_sequence,
                        "actual": latest,
                    },
                )
            steer = LocalSteer(
                id=f"{typed_type}:{safe_id}:{latest + 1}",
                subject_type=typed_type,
                subject_id=safe_id,
                prior_state=cast(PriorState, prior_state),
                decision=cast(SteerDecision, decision),
                reason=reason,
                sequence=latest + 1,
                created_at=_utc_now(),
            )
            rel = f"{_STEER_DIR}/{typed_type}/{safe_id}/{steer.sequence}.yaml"
            target = self._store._resolve_target(rel)
            payload = steer.to_data()
            # The write must stay inside this one lock scope: re-entering via
            # ``LocalStore.write_yaml`` would self-deadlock on the same
            # non-reentrant local lock.  Reuse its atomic primitives with the
            # identical post-write self-check and revision bump.
            self._store._atomic_write(target, payload)
            if self._store.read_yaml(rel) != payload:
                raise SteerError(
                    ErrorCode.INVALID_RECORD,
                    "Steer write failed its post-write self-check.",
                    details={"rel": rel},
                )
            state = self._store.read_state_document()
            revision = state["revision"]
            if not isinstance(revision, int):
                raise SteerError(
                    ErrorCode.INVALID_RECORD,
                    "Local state revision is malformed.",
                    details={"rel": rel},
                )
            self._store._write_state(revision + 1)
            return steer

    def get_latest(self, subject_type: str, subject_id: str) -> LocalSteer | None:
        """Return the newest stored steer for one subject, or None if absent."""
        typed_type, safe_id = _require_subject_key(subject_type, subject_id)
        with local_store_lock(self._root):
            latest = self._latest_unlocked(typed_type, safe_id)
            if latest == 0:
                return None
            return self._read_unlocked(f"{_STEER_DIR}/{typed_type}/{safe_id}/{latest}.yaml")

    def list(
        self,
        *,
        subject_type: str | None = None,
        subject_id: str | None = None,
    ) -> tuple[LocalSteer, ...]:
        """Return all stored records in stable ``(subject_type, subject_id,
        sequence)`` order, optionally filtered by subject.

        ``subject_id`` narrows one subject's history and requires
        ``subject_type``.  Non-numeric ``*.yaml`` names are ignored so stray
        files cannot corrupt the listing.
        """
        typed_type: str | None = None
        safe_id: str | None = None
        if subject_type is not None:
            if type(subject_type) is not str or subject_type not in SUBJECT_TYPES:
                raise SteerError(
                    ErrorCode.INVALID_RECORD,
                    "Steer subject type is not supported.",
                    details={"subject_type": subject_type},
                )
            typed_type = subject_type
        if subject_id is not None:
            if typed_type is None:
                raise ValueError("subject_id filter requires subject_type")
            if type(subject_id) is not str or not subject_id:
                raise SteerError(
                    ErrorCode.INVALID_RECORD,
                    "Steer subject_id must be a non-empty string.",
                    details={"subject_id": subject_id},
                )
            safe_id = normalize_repo_path(subject_id)
        with local_store_lock(self._root):
            if safe_id is not None:
                assert typed_type is not None
                area = self._store._resolve_target(f"{_STEER_DIR}/{typed_type}/{safe_id}")
                events = self._read_subject_dir(area) if area.is_dir() else []
            elif typed_type is not None:
                events = self._list_type_unlocked(typed_type)
            else:
                events = [
                    event
                    for subject_kind in sorted(SUBJECT_TYPES)
                    for event in self._list_type_unlocked(subject_kind)
                ]
            return tuple(
                sorted(events, key=lambda item: (item.subject_type, item.subject_id, item.sequence))
            )

    # -- internals -------------------------------------------------------

    def _list_type_unlocked(self, subject_type: str) -> List[LocalSteer]:
        area = self._store._resolve_target(f"{_STEER_DIR}/{subject_type}")
        if not area.is_dir():
            return []
        events: List[LocalSteer] = []
        for subject_dir in sorted(area.iterdir()):
            if not subject_dir.is_dir():
                continue
            events.extend(self._read_subject_dir(subject_dir))
        return events

    def _read_subject_dir(self, directory: Path) -> List[LocalSteer]:
        events: List[LocalSteer] = []
        for path in sorted(directory.glob("*.yaml"), key=lambda item: item.stem):
            if not path.stem.isdigit():
                continue
            rel = path.relative_to(self._store._local_dir).as_posix()
            event = self._read_unlocked(rel)
            if event is not None:
                events.append(event)
        return events

    def _latest_unlocked(self, subject_type: str, subject_id: str) -> int:
        directory = self._store._resolve_target(f"{_STEER_DIR}/{subject_type}/{subject_id}")
        if not directory.is_dir():
            return 0
        sequences = [int(path.stem) for path in directory.glob("*.yaml") if path.stem.isdigit()]
        return max(sequences) if sequences else 0

    def _read_unlocked(self, rel: str) -> LocalSteer | None:
        data = self._store.read_yaml(rel)
        if data is None:
            return None
        if not isinstance(data, Mapping):
            raise SteerError(
                ErrorCode.INVALID_RECORD,
                "Local steer data is missing or malformed.",
                details={"rel": rel},
            )
        try:
            return LocalSteer.from_data(data)
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise SteerError(
                ErrorCode.INVALID_RECORD,
                "Local steer data is malformed.",
                details={"rel": rel},
            ) from None


__all__ = ["SteerStore"]
