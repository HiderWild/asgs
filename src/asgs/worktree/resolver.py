"""Resolve stable worktree ids and enrich enumerator probes against the catalog.

``project_entries`` maps every probe from the enumerator to a
``WorktreeEntry``: an attached worktree keeps its catalog ``workspace_id``
(UUID text), an unattached one gets a deterministic zero-write derived id
(``wt-`` + the first 16 hex characters of the sha256 of its canonical
absolute path).  Enrichment is read-only: catalog entries are matched by
resolved root and never created here, ``controlled`` is simply
``.asgs.yaml`` existing in the worktree, and the working-tree manifest is
only parsed into a ``ManifestSummary`` when present (a malformed manifest
keeps the worktree controlled and adds ``error="manifest_unreadable"``).

``branch_mode`` is read from the worktree-local runtime manifest
(``{state_root}/runtime.yaml``, canonical ``.asgs/runtime.yaml``, with the
legacy root ``.runtime.yaml`` as the transition fallback): the file readable
→ its ``branch_mode`` value; absent → ``None`` (no runtime policy declared);
malformed/unreadable → ``None`` plus the per-entry ``error="runtime_unreadable"``.
It is independent of ``controlled`` — the manifest existence flag is
information only, never a control basis.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias
from uuid import UUID

from asgs.errors import AsgsError, ErrorCode
from asgs.project import find_project_manifest_at, parse_project_manifest_bytes
from asgs.runtime import read_runtime_manifest
from asgs.visualization.git_snapshot import GitRunner, _run_git
from asgs.workspaces import Workspace
from asgs.worktree.enumeration import WorktreeEnumerator, WorktreeProbe

WorktreeId: TypeAlias = str  # attached -> str(workspace_id); unattached -> wt-<sha256[:16]>


@dataclass(frozen=True)
class ManifestSummary:
    """Project identity read from a controlled worktree's working-tree manifest."""

    project_id: UUID
    project_name: str
    state_root: str
    engine_version: str


@dataclass(frozen=True)
class WorktreeEntry:
    """One enriched worktree probe: the projection input of the list reply."""

    probe: WorktreeProbe
    id: WorktreeId | None  # None when the probe itself failed to parse
    path_abs: str  # absolute path; empty when the probe carries only an error
    path_rel: str | None  # relative to the main worktree root; cross-drive -> None
    catalog: Workspace | None  # attached workspace matched by resolved root
    controlled: bool  # .asgs.yaml exists in the worktree
    manifest_summary: ManifestSummary | None  # parsed working-tree manifest
    branch_mode: str | None  # worktree-local runtime manifest value; None when absent/unreadable
    error: (
        str | None
    )  # per-entry isolation ("manifest_unreadable", "runtime_unreadable", probe error)


def derive_worktree_id(path: Path) -> WorktreeId:
    """Deterministic zero-write id: ``wt-`` + sha256 of the canonical path.

    The id is stable across processes and machines for the same worktree
    path and requires no marker or catalog write; it changes only when the
    worktree is later attached, at which point the catalog UUID wins.
    """
    digest = hashlib.sha256(str(_canonical(path)).encode("utf-8")).hexdigest()
    return f"wt-{digest[:16]}"


def project_entries(
    probes: Sequence[WorktreeProbe],
    catalog_entries: Mapping[Path, Workspace],
    main_root: Path,
) -> tuple[WorktreeEntry, ...]:
    """Enrich every probe into a worktree entry, isolating each item's failure.

    Catalog matching is by resolved root: ``workspace.root.resolve()`` keys
    are compared with the resolved probe path.  Stale entries (roots that
    no enumerated worktree resolves to) simply never match, with no
    filesystem existence check on catalog entries.
    """
    catalog_by_root = {_canonical(root): workspace for root, workspace in catalog_entries.items()}
    return tuple(_entry(probe, catalog_by_root, main_root) for probe in probes)


def resolve_id(
    id_or_none: WorktreeId | None,
    entries: Sequence[WorktreeEntry],
    *,
    bound_id: WorktreeId | None,
) -> WorktreeEntry:
    """Resolve the explicit id, falling back to the bound id, then fail closed."""
    target = id_or_none if id_or_none is not None else bound_id
    if target is None:
        raise _worktree_not_found(None)
    for entry in entries:
        if entry.id == target:
            return entry
    raise _worktree_not_found(target)


def bound_directory(
    root: Path,
    pwd: Path,
    *,
    run_git: GitRunner = _run_git,
    catalog_entries: Mapping[Path, Workspace],
) -> WorktreeId | None:
    """Resolve a declared working directory to the bound worktree id.

    Startup membership validation (Plan C T3): ``pwd`` is a working
    directory of the configured repository exactly when the absolute
    common git dirs of ``pwd`` and ``root`` agree (the same-repository
    invariant of ``--git-common-dir``).  Any probe failure -- not a
    repository, a different repository, a missing path -- returns ``None``
    so the caller fails fast.  On membership the pwd's ``--show-toplevel``
    is matched against the enumerated entries, so the bound id is exactly
    the id the worktree tools resolve later: the catalog UUID when the
    worktree is attached, the derived id otherwise.
    """
    if _common_dir(pwd, run_git) != _common_dir(root, run_git):
        return None
    toplevel = _toplevel(pwd, run_git)
    if toplevel is None:
        return None
    probes = WorktreeEnumerator(run_git=run_git).enumerate(root)
    entries = project_entries(probes, catalog_entries, main_root=root)
    target = _canonical(toplevel)
    for entry in entries:
        if entry.probe.path is not None and _canonical(entry.probe.path) == target:
            return entry.id
    return None


def _git_text(path: Path, run_git: GitRunner, *arguments: str) -> str | None:
    """One bounded git probe's stdout as text, or ``None`` when git fails."""
    try:
        raw = run_git(path, *arguments)
        if type(raw) is not bytes:
            raise TypeError("Git runner must return bytes")
        return raw.decode("utf-8").strip()
    except (OSError, TypeError, UnicodeDecodeError, subprocess.SubprocessError):
        return None


def _common_dir(path: Path, run_git: GitRunner) -> str | None:
    """The absolute common git dir of the repository containing ``path``."""
    return _git_text(path, run_git, "rev-parse", "--path-format=absolute", "--git-common-dir")


def _toplevel(path: Path, run_git: GitRunner) -> Path | None:
    """The worktree root containing ``path``, or ``None`` when git fails."""
    text = _git_text(path, run_git, "rev-parse", "--show-toplevel")
    return None if text is None or not text else Path(text)


def _entry(
    probe: WorktreeProbe,
    catalog_by_root: Mapping[Path, Workspace],
    main_root: Path,
) -> WorktreeEntry:
    if probe.path is None:
        return WorktreeEntry(
            probe=probe,
            id=None,
            path_abs="",
            path_rel=None,
            catalog=None,
            controlled=False,
            manifest_summary=None,
            branch_mode=None,
            error=probe.error,
        )
    catalog = catalog_by_root.get(_canonical(probe.path))
    manifest_path = find_project_manifest_at(probe.path)
    controlled = manifest_path is not None
    manifest = None
    manifest_summary = None
    error: str | None = None
    if controlled and manifest_path is not None:
        try:
            manifest = parse_project_manifest_bytes(
                manifest_path.read_bytes(), repo_path=str(manifest_path)
            )
            manifest_summary = ManifestSummary(
                project_id=manifest.project_id,
                project_name=manifest.project_name,
                state_root=manifest.state_root,
                engine_version=manifest.engine_version,
            )
        except (OSError, AsgsError):
            # The worktree stays controlled; only the summary is lost.
            error = "manifest_unreadable"
    branch_mode: str | None = None
    try:
        # The runtime manifest lives at ``{state_root}/runtime.yaml`` (canonical
        # ``.asgs/runtime.yaml``), with the legacy root ``.runtime.yaml`` as the
        # transition fallback; an uncontrolled worktree (no manifest) reads with
        # the canonical default state root.
        runtime = read_runtime_manifest(
            probe.path, state_root=manifest.state_root if manifest is not None else None
        )
        if runtime is not None:
            branch_mode = runtime.branch_mode
    except AsgsError:
        # A malformed runtime manifest is the load-bearing isolation error:
        # the manifest summary (when readable) stays intact, and this error
        # takes precedence over "manifest_unreadable" (fail-closed).
        error = "runtime_unreadable"
    worktree_id = str(catalog.workspace_id) if catalog else derive_worktree_id(probe.path)
    return WorktreeEntry(
        probe=probe,
        id=worktree_id,
        path_abs=str(probe.path),
        path_rel=_relative_path(probe.path, main_root),
        catalog=catalog,
        controlled=controlled,
        manifest_summary=manifest_summary,
        branch_mode=branch_mode,
        error=error,
    )


def _canonical(path: Path) -> Path:
    """Resolve ``path`` absolutely; fall back to ``abspath`` when resolution fails."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(os.fspath(path)))


def _relative_path(path: Path, main_root: Path) -> str | None:
    """Relative path from the main worktree root; cross-drive (ValueError) -> None."""
    try:
        return os.path.relpath(path, main_root)
    except ValueError:
        return None


def _worktree_not_found(worktree_id: WorktreeId | None) -> AsgsError:
    return AsgsError(
        ErrorCode.WORKTREE_NOT_FOUND,
        "ASGS worktree not found.",
        details={"worktree_id": worktree_id},
    )


__all__ = [
    "ManifestSummary",
    "WorktreeEntry",
    "WorktreeId",
    "bound_directory",
    "derive_worktree_id",
    "project_entries",
    "resolve_id",
]
