"""Project manifest discovery."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from uuid import UUID

import yaml  # type: ignore[import-untyped]
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

from asgs.errors import AsgsError, ErrorCode
from asgs.serde import safe_load_unique

_SEMVER = r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$"
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
# Manifest candidates probed per directory, new layout first (layout PRD §7 C1).
# ``.asgs/config.yaml`` is the target layout; the root ``.asgs.yaml`` stays
# readable through the transition period (§8.3 dual-read).
_MANIFEST_DIR = ".asgs"
_MANIFEST_NAME = "config.yaml"
_LEGACY_MANIFEST_NAME = ".asgs.yaml"
_MANIFEST_CANDIDATES: tuple[tuple[str, ...], ...] = (
    (_MANIFEST_DIR, _MANIFEST_NAME),
    (_LEGACY_MANIFEST_NAME,),
)


class ProjectManifest(BaseModel):
    """The committed metadata that identifies an ASGS project."""

    model_config = ConfigDict(extra="forbid")

    manifest_schema: StrictStr = Field(alias="schema")
    project_id: UUID
    project_name: StrictStr = Field(min_length=1, max_length=100)
    state_root: StrictStr
    engine_version: StrictStr = Field(pattern=_SEMVER)
    registry_revision: StrictInt = Field(ge=1)
    # Repository-level capability gate for speculative parallel execution
    # (design §2: only repos that opt in are affected). Absent in legacy
    # manifests → False.
    extreme_parallel: StrictBool = False
    # Optional retrieval baseline declaration (onboarding PRD §6, D4): a
    # free-form mapping (provider / version / languages) written by ``asgs init``.
    # Left untyped here so a malformed declaration never invalidates the whole
    # manifest; the prompt reader normalizes it (PRD §6 graceful degradation).
    retrieval_baseline: object | None = None

    @field_validator("manifest_schema")
    @classmethod
    def _schema_is_current(cls, value: str) -> str:
        if value != "asgs-project/v1":
            raise ValueError("schema must be asgs-project/v1")
        return value

    @field_validator("state_root")
    @classmethod
    def _state_root_is_portable_and_relative(cls, value: str) -> str:
        if not value.strip() or value.startswith("/") or "\\" in value:
            raise ValueError("state_root must be a non-empty relative path")
        if _WINDOWS_DRIVE.match(value) or PureWindowsPath(value).is_absolute():
            raise ValueError("state_root must not be a Windows absolute path")
        if ".." in re.split(r"[\\/]", value):
            raise ValueError("state_root must not escape the project root")
        return value


@dataclass(frozen=True)
class ProjectContext:
    """Resolved locations and metadata for an ASGS project."""

    root: Path
    state_root: Path
    manifest_path: Path
    manifest: ProjectManifest


def find_project_manifest_at(root: Path) -> Path | None:
    """Probe the two manifest layouts at exactly ``root`` (no upward walk).

    Used by fixed-root validators (MCP ``ExactRoot``, visualization worktree
    availability, worktree resolver) so both the new ``.asgs/config.yaml`` and
    the legacy root ``.asgs.yaml`` are accepted (layout PRD §8.3 dual-read).
    """
    for parts in _MANIFEST_CANDIDATES:
        manifest_path = Path(root).joinpath(*parts)
        if manifest_path.is_file():
            return manifest_path
    return None


def _find_manifest(start: Path) -> Path | None:
    """Find the nearest project manifest while walking toward the filesystem root.

    Probes the new ``.asgs/config.yaml`` layout first at each directory, then
    falls back to the legacy root ``.asgs.yaml`` before continuing upward.
    """
    directory = start if start.is_dir() else start.parent
    for candidate_root in (directory, *directory.parents):
        manifest_path = find_project_manifest_at(candidate_root)
        if manifest_path is not None:
            return manifest_path
    return None


def _invalid_project(manifest_path: Path | str) -> AsgsError:
    """Create the public error emitted for all malformed project manifests."""
    return AsgsError(
        ErrorCode.INVALID_PROJECT,
        "Invalid ASGS project manifest.",
        details={"manifest": str(manifest_path)},
    )


def parse_project_manifest_bytes(raw_bytes: bytes, *, repo_path: str) -> ProjectManifest:
    """Parse and validate one project manifest blob without filesystem access."""
    try:
        loaded = safe_load_unique(raw_bytes.decode("utf-8"), repo_path)
        if not isinstance(loaded, Mapping):
            raise ValueError("manifest must be a mapping")
        return ProjectManifest.model_validate(loaded)
    except (UnicodeError, ValueError, yaml.YAMLError, ValidationError):
        raise _invalid_project(repo_path) from None


def _project_load_error(
    start: Path, operation: str, manifest_path: Path | None = None
) -> AsgsError:
    """Create the public error emitted for filesystem failures while loading a project."""
    details: dict[str, str] = {"start": str(start), "operation": operation}
    if manifest_path is not None:
        details["manifest_path"] = str(manifest_path)
    return AsgsError(
        ErrorCode.INVALID_PROJECT,
        "Unable to load ASGS project manifest.",
        details=details,
    )


def load_project_context(start: Path) -> ProjectContext:
    """Discover and load the project manifest governing ``start``."""
    try:
        manifest_path = _find_manifest(start.resolve())
    except (OSError, RuntimeError):
        raise _project_load_error(start, "discover_manifest") from None
    if manifest_path is None:
        raise AsgsError(
            ErrorCode.PROJECT_NOT_FOUND,
            "ASGS project manifest not found.",
            details={"start": str(start)},
        )

    try:
        # New layout: the manifest lives at ``<root>/.asgs/config.yaml``, so the
        # project root is the ``.asgs`` parent (repo root). Legacy layout: the
        # manifest directory is the root (layout PRD §7 C2).
        if manifest_path.parent.name == _MANIFEST_DIR and manifest_path.name == _MANIFEST_NAME:
            root = manifest_path.parent.parent
        else:
            root = manifest_path.parent
        root = root.resolve()
    except (OSError, RuntimeError):
        raise _project_load_error(start, "resolve_manifest_root", manifest_path) from None
    try:
        raw_bytes = manifest_path.read_bytes()
    except OSError:
        raise _project_load_error(start, "read_manifest", manifest_path) from None
    manifest = parse_project_manifest_bytes(raw_bytes, repo_path=str(manifest_path))

    try:
        state_root = (root / manifest.state_root).resolve()
    except (OSError, RuntimeError):
        raise _project_load_error(start, "resolve_state_root", manifest_path) from None
    try:
        state_root.relative_to(root)
    except ValueError:
        raise _invalid_project(manifest_path) from None

    try:
        resolved_manifest_path = manifest_path.resolve()
    except (OSError, RuntimeError):
        raise _project_load_error(start, "resolve_manifest_path", manifest_path) from None

    return ProjectContext(
        root=root,
        state_root=state_root,
        manifest_path=resolved_manifest_path,
        manifest=manifest,
    )
