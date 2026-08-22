"""Minimal local persistence area (LocalStore).

Phase 2 Task 1: ``{state_root}/local/`` is a Git-ignored local persistence
area with atomic writes, cross-process advisory locking, a monotonic
revision, and repository-relative path safety.  No Git dependency: the local
area is fully decoupled from the v3 transaction bundles and only closed
services write through this class.

Layout::

    {state_root}/local/state.yaml        # schema: asgs-local-state/v1 + revision
    {state_root}/local/todos/{id}.yaml
    {state_root}/local/approvals/        # follow-up: approval pending list
"""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import tempfile

import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.locking import local_store_lock
from asgs.paths import resolve_repo_path
from asgs.serde import safe_load_unique

_STATE_SCHEMA = "asgs-local-state/v1"
_STATE_FILE = "state.yaml"


class LocalStoreError(AsgsError):
    """A local persistence operation failed."""


class CorruptLocalDataError(LocalStoreError):
    """A stored YAML document cannot be parsed as valid YAML."""


def _corrupt(rel: str, message: str) -> CorruptLocalDataError:
    """Create the stable error surfaced for unreadable local YAML."""
    return CorruptLocalDataError(
        ErrorCode.INVALID_RECORD,
        message,
        details={"rel": rel},
    )


class LocalStore:
    """A minimal, Git-ignored, atomic local persistence area.

    ``state_root`` names the ASGS state root; all local data lives beneath
    ``{state_root}/local/``.  Every rel is validated as a portable
    repository-relative path and confined to that area.  All mutations are
    serialized by the cross-process advisory lock in ``asgs.local_lock`` so
    concurrent Todo and local operations against one state root never tear.
    """

    def __init__(self, state_root: Path) -> None:
        self._state_root = Path(state_root)
        self._local_dir = self._state_root / "local"
        self._state_path = self._local_dir / _STATE_FILE

    def revision(self) -> int:
        """Return the current monotonic revision (0 for a fresh area)."""
        return self._read_revision()

    def bump_revision(self) -> int:
        """Advance the monotonic revision by one and return the new value."""
        with local_store_lock(self._state_root):
            next_revision = self._read_revision() + 1
            self._write_state(next_revision)
            return next_revision

    def read_state_document(self) -> Mapping[str, object]:
        """Return the full local state document (schema, revision, and extras)."""
        return self._read_state_document()

    def write_state_field(self, field: str, value: object) -> None:
        """Persist one extra field in the local state document and bump revision.

        Extra state fields (for example ``migration``) live beside ``schema``
        and ``revision`` in ``state.yaml`` and survive every later mutation.
        """
        if type(field) is not str or not field:
            raise TypeError("state field must be a non-empty string")
        with local_store_lock(self._state_root):
            state = self._read_state_document()
            revision = state["revision"]
            if not isinstance(revision, int):
                raise _corrupt(_STATE_FILE, "Malformed local state document.")
            state[field] = value
            self._write_state(revision + 1, state)
            if self._read_state_document().get(field) != value:
                raise LocalStoreError(
                    ErrorCode.INVALID_RECORD,
                    "Local state field write failed its post-write self-check.",
                    details={"field": field},
                )

    def read_yaml(self, rel: str) -> object:
        """Return the parsed YAML document at ``rel``, or None if absent."""
        target = self._resolve_target(rel)
        return self._load_document(target, rel)

    def write_yaml(self, rel: str, data: Mapping[str, object]) -> None:
        """Atomically persist ``data`` at ``rel`` and advance the revision."""
        target = self._resolve_target(rel)
        with local_store_lock(self._state_root):
            self._atomic_write(target, data)
            if self._load_document(target, rel) != data:
                raise LocalStoreError(
                    ErrorCode.INVALID_RECORD,
                    "Local write failed its post-write self-check.",
                    details={"rel": rel},
                )
            self._write_state(self._read_revision() + 1)

    def delete(self, rel: str) -> None:
        """Remove ``rel`` if present; deleting an absent rel is a no-op."""
        target = self._resolve_target(rel)
        with local_store_lock(self._state_root):
            if not target.exists():
                return
            target.unlink()
            self._write_state(self._read_revision() + 1)

    # -- internals -------------------------------------------------------

    def _resolve_target(self, rel: str) -> Path:
        """Validate ``rel`` and resolve it inside the local area."""
        return resolve_repo_path(self._local_dir, rel)

    def _read_revision(self) -> int:
        revision = self._read_state_document()["revision"]
        assert isinstance(revision, int)
        return revision

    def _read_state_document(self) -> dict[str, object]:
        """Parse the full local state document, defaulting to a fresh area."""
        try:
            raw = self._state_path.read_bytes()
        except FileNotFoundError:
            return {"schema": _STATE_SCHEMA, "revision": 0}
        if not raw:
            return {"schema": _STATE_SCHEMA, "revision": 0}
        document = self._load_yaml(raw, _STATE_FILE)
        if not isinstance(document, Mapping):
            raise _corrupt(_STATE_FILE, "Malformed local state document.")
        revision = document.get("revision")
        if not isinstance(revision, int):
            raise _corrupt(_STATE_FILE, "Malformed local state document.")
        state = dict(document)
        state["schema"] = _STATE_SCHEMA
        state["revision"] = revision
        return state

    def _write_state(
        self,
        revision: int,
        state: Mapping[str, object] | None = None,
    ) -> None:
        document = dict(state) if state is not None else self._read_state_document()
        document["schema"] = _STATE_SCHEMA
        document["revision"] = revision
        self._atomic_write(self._state_path, document)

    def _atomic_write(self, target: Path, data: object) -> None:
        """Write ``data`` to ``target`` via a same-directory temp file."""
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = yaml.safe_dump(data, allow_unicode=True, sort_keys=True).encode("utf-8")
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                delete=False,
                prefix=f".{target.name}.",
                suffix=".tmp",
            ) as handle:
                temporary = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except BaseException:
            if temporary is not None:
                try:
                    temporary.unlink()
                except OSError:
                    pass
            raise

    def _load_document(self, target: Path, rel: str) -> object:
        try:
            raw = target.read_bytes()
        except FileNotFoundError:
            return None
        if not raw:
            return None
        return self._load_yaml(raw, rel)

    def _load_yaml(self, raw: bytes, rel: str) -> object:
        try:
            return safe_load_unique(raw.decode("utf-8"), rel)
        except (UnicodeError, yaml.YAMLError) as error:
            raise _corrupt(rel, "Corrupt local YAML document.") from error
