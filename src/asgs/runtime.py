"""Worktree runtime manifest (``{state_root}/runtime.yaml``) discovery.

The runtime manifest is the worktree-local carrier of runtime policy data:
``branch_mode`` (``explore`` | ``plan`` | ``execute``, default ``explore``)
lives here rather than in the committed ``.asgs.yaml`` (write-addressing plan
revision 6).  It is gitignored and never enters the commit history; a missing
file means "no runtime policy declared" (consumers default to ``explore``,
fail-closed), and a present but malformed file is an ``INVALID_PROJECT``
error that consumers isolate per entry (enumerators set
``error="runtime_unreadable"``) or fail closed on (write-plane enforcement).

The manifest moved to ``{state_root}/runtime.yaml`` (layout PRD §8.3; the
canonical layout pins ``state_root: .asgs``, so ``.asgs/runtime.yaml``).  The
legacy root ``.runtime.yaml`` stays readable through the transition period:
``read_runtime_manifest`` probes the new location first and falls back to the
root file, so worktrees created before the relocation keep their runtime
policy (dual-read, mirroring the manifest dual-probe of ``asgs.project``).

Schema ``asgs-runtime/v2`` adds the optional ``todo`` section that carries the
todo/finished deque state (the ordered active-id sequence, head index, owning
branch, pure-append ``finished_ids`` trajectory, and the dump/freeze metadata
the pre-merge guard's ``finished_not_dumped`` gate depends on).  Schema v1
(``branch_mode`` only) stays readable; a v1 file cannot carry a ``todo``
section (closed schema — new fields are added deliberately with a revision
bump).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import yaml  # type: ignore[import-untyped]
from pydantic import (
    BaseModel,
    ConfigDict,
    StrictStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.todo_deque import DumpState
from asgs.serde import safe_load_unique

BranchMode = Literal["explore", "plan", "execute"]

# Legacy root-level runtime file, read only through the transition period.
_RUNTIME_FILE = ".runtime.yaml"
# The canonical runtime file name inside the project ``state_root``.
_RUNTIME_NAME = "runtime.yaml"
# ``state_root`` assumed when the caller does not know the project manifest's
# value (uncontrolled worktrees, direct reads) — the canonical new layout.
_DEFAULT_STATE_ROOT = ".asgs"
# Accepted schema revisions: v1 (``branch_mode`` only) stays readable; v2 adds
# the ``todo`` section carrying the deque state.
_RUNTIME_SCHEMAS = ("asgs-runtime/v1", "asgs-runtime/v2")


class RuntimeTodoSection(BaseModel):
    """The worktree todo/finished deque state carried by runtime.yaml v2.

    Mirrors the deque document of ``asgs.local_store.todo_deque`` (schema
    ``asgs-local-todo-deque/v3``) minus the document ``schema`` key: the
    ordered active-id sequence, the head index, the owning branch, the
    pure-append ``finished_ids`` trajectory, and the dump/freeze metadata the
    merge gate depends on.  ``add_forbidden`` / ``op_forbidden`` freeze the
    deque after a dump; ``dump_state`` / ``dumped_task_id`` pin the dump
    receipt (a dumped deque requires ``dumped_task_id``).
    """

    model_config = ConfigDict(extra="forbid")

    ordered_ids: tuple[str, ...] = ()
    head_index: int = 0
    revision: int = 1
    owner_branch: str | None = None
    finished_ids: tuple[str, ...] = ()
    add_forbidden: bool = False
    op_forbidden: bool = False
    dump_state: DumpState = "none"
    dumped_task_id: str | None = None

    @field_validator("ordered_ids", "finished_ids")
    @classmethod
    def _ids_are_unique_nonempty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(type(item) is not str or not item for item in value):
            raise ValueError("deque ids must be non-empty strings")
        if len(set(value)) != len(value):
            raise ValueError("deque ids must not contain duplicates")
        return value

    @field_validator("head_index")
    @classmethod
    def _head_in_range(cls, value: int, info: ValidationInfo) -> int:
        ordered = info.data.get("ordered_ids", ())
        if not (0 <= value <= len(ordered)):
            raise ValueError("head_index is out of range")
        return value

    @field_validator("revision")
    @classmethod
    def _revision_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("revision must be a positive integer")
        return value

    @field_validator("dumped_task_id")
    @classmethod
    def _dump_invariant(cls, value: str | None, info: ValidationInfo) -> str | None:
        dump_state = info.data.get("dump_state")
        if dump_state == "dumped" and (type(value) is not str or not value):
            raise ValueError("a dumped deque requires dumped_task_id")
        if dump_state == "none" and value is not None:
            raise ValueError("an undumped deque cannot carry dumped_task_id")
        return value


class RuntimeManifest(BaseModel):
    """The worktree-local runtime policy manifest.

    ``branch_mode`` defaults to ``explore`` (weak protection defaults to the
    most restrictive read-only posture when a field is absent — fail-closed).
    Schema v2 adds the optional ``todo`` section carrying the todo/finished
    deque state; a v1 manifest (``branch_mode`` only) stays readable and cannot
    carry a ``todo`` section.
    """

    model_config = ConfigDict(extra="forbid")

    runtime_schema: StrictStr
    branch_mode: BranchMode = "explore"
    todo: RuntimeTodoSection | None = None

    @field_validator("runtime_schema")
    @classmethod
    def _schema_is_current(cls, value: str) -> str:
        if value not in _RUNTIME_SCHEMAS:
            raise ValueError("schema must be asgs-runtime/v1 or asgs-runtime/v2")
        return value

    @model_validator(mode="after")
    def _v1_has_no_todo_section(self) -> RuntimeManifest:
        if self.runtime_schema == "asgs-runtime/v1" and self.todo is not None:
            raise ValueError("schema asgs-runtime/v1 cannot carry a todo section")
        return self


def _invalid_runtime(runtime_path: Path | str) -> AsgsError:
    """Create the public error emitted for all malformed runtime manifests."""
    return AsgsError(
        ErrorCode.INVALID_PROJECT,
        "Invalid ASGS runtime manifest.",
        details={"runtime": str(runtime_path)},
    )


def _runtime_candidates(root: Path, state_root: str | None) -> tuple[Path, ...]:
    """Candidate runtime manifest paths, new layout first (layout PRD §8.3).

    The primary path is ``{state_root}/runtime.yaml`` (defaulting to the
    canonical ``.asgs`` layout when the caller has no manifest); the legacy
    root ``.runtime.yaml`` is the transition-period fallback.
    """
    state_root_name = state_root if state_root else _DEFAULT_STATE_ROOT
    return (root / state_root_name / _RUNTIME_NAME, root / _RUNTIME_FILE)


def parse_runtime_manifest_bytes(raw_bytes: bytes, *, repo_path: str) -> RuntimeManifest:
    """Parse and validate one runtime manifest blob without filesystem access."""
    try:
        loaded = safe_load_unique(raw_bytes.decode("utf-8"), repo_path)
        if not isinstance(loaded, Mapping):
            raise ValueError("runtime manifest must be a mapping")
        return RuntimeManifest.model_validate(loaded)
    except (UnicodeError, ValueError, yaml.YAMLError, ValidationError):
        raise _invalid_runtime(repo_path) from None


def read_runtime_manifest(
    root: Path,
    *,
    state_root: str | None = None,
) -> RuntimeManifest | None:
    """Read and parse the worktree-local runtime manifest of ``root``.

    The manifest lives at ``{state_root}/runtime.yaml`` (the canonical layout
    pins ``state_root: .asgs``, so ``.asgs/runtime.yaml``); when that file is
    absent the legacy root ``.runtime.yaml`` is read instead, so worktrees
    created before the relocation keep their runtime policy (dual-read,
    layout PRD §8.3).  A missing file returns ``None`` (no runtime policy
    declared; consumers default to ``explore``).  A present but unreadable or
    malformed file raises ``AsgsError(INVALID_PROJECT)`` so the caller isolates
    it per entry or fails closed.
    """
    for runtime_path in _runtime_candidates(root, state_root):
        if not runtime_path.is_file():
            continue
        try:
            raw_bytes = runtime_path.read_bytes()
        except OSError:
            raise _invalid_runtime(runtime_path) from None
        return parse_runtime_manifest_bytes(raw_bytes, repo_path=str(runtime_path))
    return None


__all__ = [
    "BranchMode",
    "RuntimeManifest",
    "RuntimeTodoSection",
    "parse_runtime_manifest_bytes",
    "read_runtime_manifest",
]
