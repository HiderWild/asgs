"""Per-plan local ExtremePreparation objects with a revision CAS.

``ExtremePreparationStore`` is the only writer of
``{state_root}/local/extreme/`` — ``preparations/{preparation_id}.yaml`` and
``mocks/{mock_digest}.yaml``.  It composes ``LocalStore``'s atomic,
self-checked YAML persistence with one extra contract: every
``put_preparation`` validates ``expected_revision`` against the stored
object's own revision (0 for a fresh preparation) and raises
``REVISION_CONFLICT`` on any mismatch.  Every write self-checks after the
atomic write: the document reads back byte-equal, a mock's ``digest`` field
matches its filename, and a preparation's ``mock_digests[]`` references all
resolve to readable mock artifacts.  ``get_preparation`` and ``get_mock``
read inside ``local_store_lock`` so the CAS comparison in ``put_*`` always
observes a committed, non-torn document.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re

from asgs.errors import ErrorCode
from asgs.extreme.models import (
    CorruptExtremePreparationError,
    ExtremePreparationError,
    MockArtifact,
    PreparationView,
)
from asgs.local_store.locking import local_store_lock
from asgs.local_store.store import LocalStore
from asgs.paths import normalize_repo_path

#: The mock digest is ``sha256(canonical_yaml)`` — 64 lowercase hex chars,
#: which doubles as a portable, path-safe filename stem.
_MOCK_DIGEST = re.compile(r"^[0-9a-f]{64}$")


def _require_preparation_id(preparation_id: str) -> str:
    """Validate a preparation id and return its portable path-safe form."""
    if type(preparation_id) is not str or not preparation_id:
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            "preparation_id must be a non-empty string.",
            details={"preparation_id": preparation_id},
        )
    return normalize_repo_path(preparation_id)


def _preparation_rel(preparation_id: str) -> str:
    """Return the local-store rel for one preparation document."""
    return f"extreme/preparations/{_require_preparation_id(preparation_id)}.yaml"


def _require_mock_digest(mock_digest: str) -> str:
    """Validate a mock digest before it becomes a filename stem."""
    if type(mock_digest) is not str or not _MOCK_DIGEST.fullmatch(mock_digest):
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            "mock digest must be a 64-character lowercase hex SHA-256.",
            details={"mock_digest": mock_digest},
        )
    return mock_digest


def _mock_rel(mock_digest: str) -> str:
    """Return the local-store rel for one mock artifact document."""
    return f"extreme/mocks/{_require_mock_digest(mock_digest)}.yaml"


class ExtremePreparationStore:
    """The only writer of the local extreme area with a revision CAS.

    The read-CAS-write runs under one ``local_store_lock`` scope; the atomic
    write and the post-write self-check happen inside the same scope
    (mirroring ``LocalStore.write_yaml``), so concurrent store-level writers
    cannot interleave between the revision check and the write.  Writers
    additionally hold the workspace write lock (workspace → local order)
    before touching this store, so extreme writes never race the v3 record
    writer.
    """

    def __init__(self, local_store: LocalStore, state_root: Path) -> None:
        if type(local_store) is not LocalStore:
            raise TypeError("local_store must be an exact LocalStore")
        if not isinstance(state_root, Path):
            raise TypeError("state_root must be a Path")
        self._store = local_store
        self._root = state_root

    def get_preparation(self, preparation_id: str) -> PreparationView | None:
        """Return the stored preparation for one id, or None if absent."""
        rel = _preparation_rel(preparation_id)
        with local_store_lock(self._root):
            return self._read_preparation_unlocked(rel)

    def put_preparation(self, preparation: PreparationView, *, expected_revision: int) -> None:
        """Persist ``preparation`` only if the stored revision still matches.

        A fresh preparation accepts only ``expected_revision == 0``; an
        existing preparation must carry its exact stored revision.  Any
        mismatch raises ``REVISION_CONFLICT`` and nothing is written.  The
        post-write self-check also verifies that every digest in
        ``mock_digests[]`` resolves to a readable mock artifact, so a
        preparation can never reference a missing mock.
        """
        if type(preparation) is not PreparationView:
            raise TypeError("preparation must be an exact PreparationView")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a non-negative integer")
        rel = _preparation_rel(preparation.preparation_id)
        with local_store_lock(self._root):
            current = self._read_preparation_unlocked(rel)
            actual = current.revision if current is not None else None
            if (current is None and expected_revision != 0) or (
                current is not None and current.revision != expected_revision
            ):
                raise ExtremePreparationError(
                    ErrorCode.REVISION_CONFLICT,
                    "ExtremePreparation revision does not match the expected revision.",
                    details={
                        "preparation_id": preparation.preparation_id,
                        "expected": expected_revision,
                        "actual": actual,
                    },
                )
            payload = preparation.to_data()
            target = self._store._resolve_target(rel)
            # The write must stay inside this one lock scope: re-entering via
            # ``LocalStore.write_yaml`` would self-deadlock on the same
            # non-reentrant local lock.  Reuse its atomic primitives with the
            # identical post-write self-check and revision bump.
            self._store._atomic_write(target, payload)
            if self._store.read_yaml(rel) != payload:
                raise ExtremePreparationError(
                    ErrorCode.INVALID_RECORD,
                    "ExtremePreparation write failed its post-write self-check.",
                    details={"rel": rel},
                )
            self._verify_mock_references_unlocked(preparation)
            self._bump_revision_unlocked()

    def get_mock(self, mock_digest: str) -> MockArtifact | None:
        """Return the stored mock artifact for one digest, or None if absent."""
        rel = _mock_rel(mock_digest)
        with local_store_lock(self._root):
            return self._read_mock_unlocked(rel)

    def put_mock(self, artifact: MockArtifact) -> None:
        """Persist one mock artifact addressed by its own digest.

        The digest is content-derived (``sha256(canonical_yaml)``), so the
        same payload may back several consumer-local bindings; the artifact
        is written once and a second write of the same digest is a no-op
        (write-once, no revision bump).  The post-write self-check verifies
        the document reads back byte-equal and that the stored ``digest``
        field matches the filename stem.
        """
        if type(artifact) is not MockArtifact:
            raise TypeError("artifact must be an exact MockArtifact")
        rel = _mock_rel(artifact.digest)
        with local_store_lock(self._root):
            if self._store.read_yaml(rel) is not None:
                return
            target = self._store._resolve_target(rel)
            payload = artifact.to_data()
            self._store._atomic_write(target, payload)
            if self._store.read_yaml(rel) != payload:
                raise ExtremePreparationError(
                    ErrorCode.INVALID_RECORD,
                    "Mock artifact write failed its post-write self-check.",
                    details={"rel": rel},
                )
            self._bump_revision_unlocked()

    # -- internals -------------------------------------------------------

    def _verify_mock_references_unlocked(self, preparation: PreparationView) -> None:
        """Reject a preparation whose ``mock_digests[]`` reference is broken."""
        for digest in preparation.mock_digests:
            if self._read_mock_unlocked(_mock_rel(digest)) is None:
                raise CorruptExtremePreparationError(
                    ErrorCode.INVALID_RECORD,
                    "ExtremePreparation references a missing mock artifact.",
                    details={
                        "preparation_id": preparation.preparation_id,
                        "mock_digest": digest,
                    },
                )

    def _bump_revision_unlocked(self) -> None:
        state = self._store.read_state_document()
        revision = state["revision"]
        if not isinstance(revision, int):
            raise ExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Local state revision is malformed.",
                details={"rel": "state.yaml"},
            )
        self._store._write_state(revision + 1)

    def _read_preparation_unlocked(self, rel: str) -> PreparationView | None:
        data = self._store.read_yaml(rel)
        if data is None:
            return None
        if not isinstance(data, Mapping):
            raise CorruptExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Local extreme preparation data is missing or malformed.",
                details={"rel": rel},
            )
        try:
            return PreparationView.from_data(data)
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise CorruptExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Local extreme preparation data is malformed.",
                details={"rel": rel},
            ) from None

    def _read_mock_unlocked(self, rel: str) -> MockArtifact | None:
        data = self._store.read_yaml(rel)
        if data is None:
            return None
        if not isinstance(data, Mapping):
            raise CorruptExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Local extreme mock data is missing or malformed.",
                details={"rel": rel},
            )
        try:
            artifact = MockArtifact.from_data(data)
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise CorruptExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Local extreme mock data is malformed.",
                details={"rel": rel},
            ) from None
        # Self-check: a mock's digest must equal its filename stem, so a
        # document copied under the wrong name can never masquerade as the
        # artifact its digest promises.
        if artifact.digest != Path(rel).stem:
            raise CorruptExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Local extreme mock digest does not match its filename.",
                details={"rel": rel, "digest": artifact.digest},
            )
        return artifact


__all__ = ["ExtremePreparationStore"]
