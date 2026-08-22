"""Repository membership validation and open-time path safety (gateway T2).

This module is the default ``PathValidator`` implementation consumed by the
file gateway service (``service.py``, task T1): it builds the member-set
snapshot a gateway thread operates against and validates every open against
that snapshot.  It never imports ``service.py`` — the contract between the
two halves is the ``PathValidator`` protocol signature, not a module import.

Membership (``build_member_set``) has three steps, in order:

1. Fixed-root project identity: the addressed worktree must be a catalogued
   workspace of the fixed root's project (``require_catalog_workspace``
   discipline).  Cross-repository worktrees are unaddressable.
2. ``--git-common-dir`` equality: the worktree's common git directory must
   equal the fixed root's (the unique invariant of "same repository").
3. ``git worktree list --porcelain`` enumeration with a per-entry
   common-dir recheck (guards against a tampered listing), all compared
   through ``os.path.realpath``.

Open-time validation (``validate_and_open``) realpath-resolves the target,
bounds it inside the member set, applies the exclusion set (git directories,
literal ``.git`` entries, nested repository boundaries such as submodules,
and the state root in write mode), opens the file, then re-checks the
resolved path after opening and compares ``(st_dev, st_ino)`` of the
re-resolved path against the opened fd (Windows lacks ``O_NOFOLLOW``; the
post-open recheck is the backstop).

The member set is a snapshot: paths under worktrees added after
enumeration are rejected (fail-closed, re-open/rebuild re-enumerates),
while paths of removed worktrees that still exist on disk remain openable
(fail-open).  All path comparison uses ``os.path.realpath`` — never
``Path.resolve()``, whose strict=False form does not follow symlinks on
Python 3.10 (bpo-34365).
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from typing import Literal

from asgs.errors import AsgsError, ErrorCode
from asgs.paths import normalize_repo_path
from asgs.project import ProjectContext, load_project_context
from asgs.visualization.git_snapshot import GitRunner, _run_git
from asgs.workspaces import Workspace, WorkspaceCatalog

__all__ = ["MemberSet", "build_member_set", "validate_and_open"]

_GIT_OPERATION = "file_gateway_membership"
_WORKTREE_PREFIX = "worktree "


@dataclass(frozen=True)
class MemberSet:
    """Repository membership snapshot captured at thread initialization.

    Every path is ``os.path.realpath``-canonicalized and absolute.
    """

    roots: tuple[Path, ...]  # main worktree + every linked worktree root
    common_dir: Path  # common git directory (exclusion baseline)
    git_dirs: tuple[Path, ...]  # common dir + every linked worktree gitdir (deduplicated)
    state_root: (
        Path | None
    )  # target worktree state root; None when unresolvable (write exclusion off)


def _invalid_repo_path(raw: object, operation: str) -> AsgsError:
    """Create the stable error exposed for every invalid gateway path."""
    return AsgsError(
        ErrorCode.INVALID_REPO_PATH,
        "Invalid repository-relative path.",
        details={"path": raw if isinstance(raw, str) else repr(raw), "operation": operation},
    )


def _realpath(path: Path, operation: str) -> Path:
    """Follow symlinks/junctions to the canonical absolute path (bpo-34365 safe)."""
    try:
        return Path(os.path.realpath(path))
    except (OSError, RuntimeError):
        raise _invalid_repo_path(path, operation) from None


def _run_bounded_git(root: Path, run_git: GitRunner, operation: str, *arguments: str) -> bytes:
    """Run one bounded git command for membership, mapping failures to a domain error."""
    try:
        output = run_git(root, *arguments)
        if type(output) is not bytes:
            raise TypeError("Git runner must return bytes")
    except (OSError, TypeError, subprocess.SubprocessError):
        raise _invalid_repo_path(root, operation) from None
    return output


def _single_line_path(raw: bytes, operation: str) -> Path:
    try:
        line = raw.decode("utf-8", errors="strict").strip()
    except UnicodeError:
        raise _invalid_repo_path(raw, operation) from None
    if not line:
        raise _invalid_repo_path(raw, operation)
    return Path(line)


def _common_and_git_dir(root: Path, run_git: GitRunner) -> tuple[Path, Path]:
    """Resolve the common git directory and this worktree's gitdir in one call."""
    raw = _run_bounded_git(
        root,
        run_git,
        "resolve_repository_directories",
        "rev-parse",
        "--path-format=absolute",
        "--git-common-dir",
        "--git-dir",
    )
    try:
        lines = raw.decode("utf-8", errors="strict").splitlines()
    except UnicodeError:
        raise _invalid_repo_path(raw, "resolve_repository_directories") from None
    if len(lines) != 2 or not lines[0].strip() or not lines[1].strip():
        raise _invalid_repo_path(raw, "resolve_repository_directories")
    return Path(lines[0].strip()), Path(lines[1].strip())


def _extract_worktree_paths(raw: bytes) -> tuple[str, ...]:
    """Extract the ``worktree <path>`` lines from porcelain output (minimal parse).

    Only the path line is consumed — the shape stays compatible with plan C's
    ``WorktreeProbe.path`` — and the parse deliberately does not require the
    HEAD line, so bare-repository entries (``worktree <path>`` + ``bare``)
    enumerate correctly.  A malformed block fails the whole build (fail-closed).
    """
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeError:
        raise _invalid_repo_path(raw, "parse_worktree_list") from None
    paths: list[str] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        lines = block.splitlines()
        if not lines or not lines[0].startswith(_WORKTREE_PREFIX):
            raise _invalid_repo_path(raw, "parse_worktree_list")
        path_text = lines[0][len(_WORKTREE_PREFIX) :].strip()
        if not path_text:
            raise _invalid_repo_path(raw, "parse_worktree_list")
        paths.append(path_text)
    return tuple(paths)


def _invalid_workspace(operation: str, message: str, workspace_id: object = "unknown") -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_WORKSPACE,
        message,
        details={"workspace_id": str(workspace_id), "operation": operation},
    )


def _catalog_workspace(
    worktree_root: Path, fixed_root: ProjectContext, catalog: WorkspaceCatalog
) -> Workspace:
    """Return the catalogued workspace whose root is the addressed worktree.

    Only a workspace of the fixed root's project matches: a root catalogued
    under a different project is an invalid workspace (cross-repository
    addressing), and an uncatalogued root is not found.  A root that fails to
    resolve is invalid (the ``require_catalog_workspace`` resolve discipline).
    """
    requested = _realpath(worktree_root, "file_gateway_workspace_root")
    same_project: Workspace | None = None
    cross_project: Workspace | None = None
    for workspace in catalog.list_all():
        try:
            catalogued_root = _realpath(workspace.root, "file_gateway_workspace_root")
        except AsgsError:
            raise _invalid_workspace(
                "file_gateway_fixed_root",
                "Invalid ASGS workspace identity.",
                workspace.workspace_id,
            ) from None
        if catalogued_root != requested:
            continue
        if workspace.project_id == fixed_root.manifest.project_id:
            same_project = workspace
        else:
            cross_project = workspace
    if same_project is not None:
        return same_project
    if cross_project is not None:
        raise _invalid_workspace(
            "file_gateway_fixed_root",
            "Worktree belongs to a different ASGS project.",
            cross_project.workspace_id,
        )
    raise AsgsError(
        ErrorCode.WORKSPACE_NOT_FOUND,
        "ASGS workspace not found.",
        details={"worktree_root": str(requested), "operation": _GIT_OPERATION},
    )


def build_member_set(
    *,
    worktree_root: Path,
    fixed_root: ProjectContext,
    catalog: WorkspaceCatalog,
    run_git: GitRunner = _run_git,
) -> MemberSet:
    """Build the repository membership snapshot for the addressed worktree.

    Step 1 verifies the worktree is a catalogued workspace of the fixed
    root's project (cross-repository worktrees are unaddressable); step 2
    verifies ``--git-common-dir`` equality against the fixed root (the same
    repository's unique invariant); step 3 enumerates ``git worktree list
    --porcelain`` and rechecks every entry's common dir, so a tampered
    listing cannot smuggle a member root into the set.
    """
    # Step 1: fixed-root project_id discipline (require_catalog_workspace).
    _catalog_workspace(worktree_root, fixed_root, catalog)

    # Step 2: common-dir equality against the fixed root.
    worktree_common = _realpath(
        _single_line_path(
            _run_bounded_git(
                worktree_root,
                run_git,
                "resolve_common_directory",
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ),
            "resolve_common_directory",
        ),
        "file_gateway_common_dir",
    )
    fixed_common = _realpath(
        _single_line_path(
            _run_bounded_git(
                fixed_root.root,
                run_git,
                "resolve_common_directory",
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ),
            "resolve_common_directory",
        ),
        "file_gateway_common_dir",
    )
    if worktree_common != fixed_common:
        raise _invalid_workspace(
            operation="file_gateway_common_dir",
            message="Worktree is not a member of the fixed root repository.",
        )

    # Step 3: enumerate and recheck every worktree of the repository.
    raw = _run_bounded_git(
        worktree_root, run_git, "list_worktrees", "worktree", "list", "--porcelain"
    )
    roots: list[Path] = []
    git_dirs: list[Path] = []
    for path_text in _extract_worktree_paths(raw):
        listed_root = Path(path_text)
        if not listed_root.is_absolute():
            listed_root = worktree_root / listed_root
        member_root = _realpath(listed_root, "file_gateway_member_root")
        entry_common, entry_git_dir = _common_and_git_dir(member_root, run_git)
        if _realpath(entry_common, "file_gateway_member_common_dir") != fixed_common:
            raise _invalid_workspace(
                operation="file_gateway_member_common_dir",
                message="Enumerated worktree is not a member of the fixed root repository.",
            )
        roots.append(member_root)
        git_dir = _realpath(entry_git_dir, "file_gateway_member_git_dir")
        if git_dir not in git_dirs:
            git_dirs.append(git_dir)

    # state_root for write exclusion; unresolvable -> None (no write exclusion).
    try:
        context = load_project_context(worktree_root)
        state_root: Path | None = _realpath(context.state_root, "file_gateway_state_root")
    except (AsgsError, OSError, RuntimeError):
        state_root = None

    return MemberSet(
        roots=tuple(roots),
        common_dir=fixed_common,
        git_dirs=tuple(git_dirs),
        state_root=state_root,
    )


def _has_git_boundary_ancestor(path: Path, member_roots: tuple[Path, ...]) -> bool:
    """Return whether any ancestor directory below a member root holds a literal ``.git`` entry.

    A directory containing a literal ``.git`` file or directory is the root of
    an independent repository (submodule, gitfile worktree, embedded clone) and
    is not part of this repository's member set; everything beneath it is
    excluded.  The walk stops at any member root, so nested worktrees of this
    repository (which are themselves members) are not rejected.
    """
    cursor = path if path.is_dir() else path.parent
    while True:
        if cursor == cursor.parent or any(cursor == root for root in member_roots):
            return False
        if (cursor / ".git").exists():
            return True
        cursor = cursor.parent


def _is_member_path(member_set: MemberSet, resolved: Path, mode: Literal["read", "write"]) -> bool:
    """Return whether the realpath-resolved path is a permissible member path.

    The path must lie within a member root and avoid the exclusion set:
    the common git directory (and any non-common git dir) subtree, the
    literal ``.git`` entry of every member root, nested repository
    boundaries, and — in write mode only — the state root subtree.
    """
    for root in member_set.roots:
        if not resolved.is_relative_to(root):
            continue
        if resolved.is_relative_to(root / ".git"):
            return False
        if _has_git_boundary_ancestor(resolved, member_set.roots):
            return False
        if any(resolved.is_relative_to(git_dir) for git_dir in member_set.git_dirs):
            return False
        if (
            mode == "write"
            and member_set.state_root is not None
            and resolved.is_relative_to(member_set.state_root)
        ):
            return False
        return True
    return False


def _open_flags(mode: Literal["read", "write"]) -> int:
    if mode == "write":
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    else:
        flags = os.O_RDONLY
    # Windows raw bytes: without O_BINARY the fd is text-mode and translates
    # CRLF (audit/inventory.py:131 precedent); O_NOINHERIT keeps the fd out of
    # child processes (same precedent).
    flags |= getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOINHERIT", 0)
    if os.name == "posix":
        flags |= getattr(os, "O_NOFOLLOW", 0)
    return flags


def _deepest_missing_parent(path: Path) -> Path:
    """Return the deepest ancestor of ``path`` that does not exist on disk."""
    cursor = path.parent
    missing = cursor
    while not cursor.exists():
        missing = cursor
        cursor = cursor.parent
    return missing


def _same_opened_file(after_open: os.stat_result, opened: os.stat_result) -> bool:
    """Compare ``(st_dev, st_ino)``, degrading when both inodes read zero (FAT/network)."""
    if after_open.st_ino == 0 and opened.st_ino == 0:
        return True  # degraded: realpath bounds alone carry the check
    return (after_open.st_dev, after_open.st_ino) == (opened.st_dev, opened.st_ino)


def _not_a_member(worktree_root: Path, rel_path: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REPO_PATH,
        "Path is not a member of the fixed root repository; re-open or rebuild "
        "the gateway thread to re-enumerate members.",
        details={
            "worktree_root": str(worktree_root),
            "path": rel_path,
            "operation": "file_gateway_validate",
        },
    )


def validate_and_open(
    member_set: MemberSet,
    worktree_root: Path,
    rel_path: str,
    mode: Literal["read", "write"],
) -> tuple[int, Path]:
    """Validate ``rel_path`` against the member set and open it, returning (fd, resolved).

    The path is normalized (``normalize_repo_path`` semantics: absolute paths,
    ``..``, NUL, Windows device names and forbidden characters are rejected),
    realpath-resolved, bounded inside the member roots, checked against the
    exclusion set, and opened.  After opening, the path is re-resolved and
    re-checked, and ``os.stat`` of the new realpath must match ``os.fstat`` of
    the fd — a swapped symlink/junction chain between the two checks closes
    the fd and fails with ``INVALID_REPO_PATH``.
    """
    normalized = normalize_repo_path(rel_path)
    resolved = _realpath(worktree_root / normalized, "file_gateway_validate")
    if not _is_member_path(member_set, resolved, mode):
        raise _not_a_member(worktree_root, rel_path)
    try:
        fd = os.open(resolved, _open_flags(mode), 0o644)
    except FileNotFoundError:
        if mode == "write":
            raise AsgsError(
                ErrorCode.FILE_NOT_FOUND,
                "File parent directory does not exist.",
                details={
                    "path": rel_path,
                    "operation": "file_gateway_open",
                    "missing_parent": str(_deepest_missing_parent(resolved)),
                },
            ) from None
        raise AsgsError(
            ErrorCode.FILE_NOT_FOUND,
            "File does not exist.",
            details={"path": rel_path, "operation": "file_gateway_open"},
        ) from None

    # Post-open recheck against the freshly re-resolved path (anti-TOCTOU).
    reopened = _realpath(worktree_root / normalized, "file_gateway_recheck")
    if not _is_member_path(member_set, reopened, mode):
        os.close(fd)
        raise _not_a_member(worktree_root, rel_path)
    try:
        after_open = os.stat(reopened)
    except OSError:
        os.close(fd)
        raise _not_a_member(worktree_root, rel_path) from None
    if not _same_opened_file(after_open, os.fstat(fd)):
        os.close(fd)
        raise _not_a_member(worktree_root, rel_path)
    return fd, resolved
