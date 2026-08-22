"""Local, movable identities for Git workspaces.

Project metadata belongs in the committed manifest.  A checkout's identity does
not: its marker lives in that checkout's Git administrative directory, while
the local catalog records only machine-local attachment metadata.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterator
from uuid import UUID, uuid4

import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.local_lock import LockTimeoutError, exclusive_lock
from asgs.project import ProjectContext, load_project_context
from asgs.serde import safe_load_unique

_CATALOG_SCHEMA = "asgs-workspace-catalog/v1"
_DETACHED = "DETACHED"
_GIT_TIMEOUT = 15.0
_LOCK_TIMEOUT = 5.0


@dataclass(frozen=True)
class Workspace:
    """A locally attached Git checkout of an ASGS project.

    ``git_connected`` is a business-face hint reconciled by ``scan``; the
    read model derives the authoritative three-state link from it plus live
    Git facts at request time.  It is False for bound entries and for older
    catalog files that predate the field.
    """

    project_id: UUID
    workspace_id: UUID
    project_name: str
    branch: str
    root: Path
    git_connected: bool = False


@dataclass(frozen=True)
class ScanOutcome:
    """The reconciled catalog outcome of one workspace scan."""

    worktrees: int
    registered: int
    upgraded: int
    disconnected: int


class WorkspaceCatalog:
    """A UTF-8, atomic local catalog keyed by project and workspace identity."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def attach(self, start: Path) -> Workspace:
        """Attach the project containing ``start`` and update its local metadata."""
        root = Path(start)
        inside_work_tree = self._git_stdout(
            root, "verify_repository", "rev-parse", "--is-inside-work-tree"
        )
        if inside_work_tree.strip() != "true":
            raise _invalid_repo_path(root, "verify_repository")
        context = load_project_context(root)
        self._validate_catalog_location(context)
        workspace_id = self._workspace_id(context)
        workspace = Workspace(
            project_id=context.manifest.project_id,
            workspace_id=workspace_id,
            project_name=context.manifest.project_name,
            branch=self._branch(context.root),
            root=context.root,
            git_connected=True,
        )
        with self._catalog_lock():
            entries = self._read_entries()
            entries[(workspace.project_id, workspace.workspace_id)] = workspace
            self._write_entries(entries)
        return workspace

    def bind(self, branch: str, start: Path) -> Workspace:
        """Register one branch on the business face without creating a worktree.

        The entry starts disconnected (``git_connected=False``) and this never
        writes to any Git administrative directory; a later ``scan`` upgrades
        it to connected once a real worktree for the branch appears.  Binding a
        branch that already has a catalog entry is an idempotent no-op.
        """
        if not isinstance(branch, str) or not branch:
            raise ValueError("branch must be a non-empty string")
        root = Path(start)
        inside_work_tree = self._git_stdout(
            root, "verify_repository", "rev-parse", "--is-inside-work-tree"
        )
        if inside_work_tree.strip() != "true":
            raise _invalid_repo_path(root, "verify_repository")
        context = load_project_context(root)
        self._validate_catalog_location(context)
        with self._catalog_lock():
            entries = self._read_entries()
            for (project_id, workspace_id), workspace in entries.items():
                if project_id == context.manifest.project_id and workspace.branch == branch:
                    return workspace
            workspace = Workspace(
                project_id=context.manifest.project_id,
                workspace_id=uuid4(),
                project_name=context.manifest.project_name,
                branch=branch,
                root=context.root,
                git_connected=False,
            )
            entries[(workspace.project_id, workspace.workspace_id)] = workspace
            self._write_entries(entries)
            return workspace

    def scan(self, start: Path) -> ScanOutcome:
        """Reconcile the catalog against the repository's real Git worktrees.

        Read-only against Git: never writes a workspace marker and never
        mutates any linked worktree.  A real worktree that already has a
        catalog entry (same project and root while connected, or same project
        and branch while disconnected) is refreshed in place; one without an
        entry is registered; every catalog entry that matches no real worktree
        is downgraded to ``git_connected=False`` while keeping its business
        registration so the UI can still present it as disconnected or missing.
        """
        root = Path(start)
        discovered = self._discover_worktrees(root)
        with self._catalog_lock():
            entries = self._read_entries()
            matched: set[tuple[UUID, UUID]] = set()
            registered = 0
            upgraded = 0
            for worktree_root, project_id, project_name, branch in discovered:
                key = _upgrade_key(entries, project_id, branch, worktree_root)
                if key is None:
                    workspace = Workspace(
                        project_id=project_id,
                        workspace_id=uuid4(),
                        project_name=project_name,
                        branch=branch,
                        root=worktree_root,
                        git_connected=True,
                    )
                    entries[(project_id, workspace.workspace_id)] = workspace
                    matched.add((project_id, workspace.workspace_id))
                    registered += 1
                else:
                    current = entries[key]
                    entries[key] = replace(
                        current,
                        project_name=project_name,
                        branch=branch,
                        root=worktree_root,
                        git_connected=True,
                    )
                    matched.add(key)
                    upgraded += 1
            disconnected = 0
            for key, workspace in list(entries.items()):
                if key not in matched and workspace.git_connected:
                    entries[key] = replace(workspace, git_connected=False)
                    disconnected += 1
            self._write_entries(entries)
        return ScanOutcome(
            worktrees=len(discovered),
            registered=registered,
            upgraded=upgraded,
            disconnected=disconnected,
        )

    def _discover_worktrees(self, root: Path) -> tuple[tuple[Path, UUID, str, str], ...]:
        """Read every real Git worktree of ``root`` under the parent project.

        A linked worktree is a different branch checkout of the same
        repository, so each is registered under the parent repository's
        project identity (resolved once from ``root``) rather than whatever
        manifest the checkout happens to carry.  The returned root is the
        resolved worktree path (matching how ``attach`` records it).
        """
        context = load_project_context(root)
        output = self._git_stdout(root, "list_worktrees", "worktree", "list", "--porcelain")
        discovered: list[tuple[Path, UUID, str, str]] = []
        for worktree_root in _parse_worktree_paths(output):
            try:
                branch = self._branch(worktree_root)
                resolved_root = worktree_root.resolve()
            except (OSError, AsgsError):
                # Git still lists the worktree, but its checkout directory has
                # been removed or is unreadable (a "prunable" worktree).  Skip
                # it so one stale entry cannot fail the whole scan; existing
                # catalog entries then fall through the normal "no match" path
                # and are downgraded to git_connected=False.
                continue
            discovered.append(
                (resolved_root, context.manifest.project_id, context.manifest.project_name, branch)
            )
        return tuple(discovered)

    def get(self, project_id: UUID, workspace_id: UUID) -> Workspace:
        """Return exactly the workspace identified by its immutable identity pair."""
        if not isinstance(project_id, UUID) or not isinstance(workspace_id, UUID):
            raise TypeError("project_id and workspace_id must be UUID values")
        try:
            with self._catalog_lock():
                return self._read_entries()[(project_id, workspace_id)]
        except KeyError:
            raise AsgsError(
                ErrorCode.WORKSPACE_NOT_FOUND,
                "ASGS workspace not found.",
                details={"project_id": str(project_id), "workspace_id": str(workspace_id)},
            ) from None

    def list_all(self) -> tuple[Workspace, ...]:
        """Return every catalog workspace in stable identity order."""
        with self._catalog_lock():
            entries = self._read_entries()
        return tuple(
            sorted(
                entries.values(),
                key=lambda workspace: (str(workspace.project_id), str(workspace.workspace_id)),
            )
        )

    def _workspace_id(self, context: ProjectContext) -> UUID:
        git_dir = Path(
            self._git_stdout(
                context.root,
                "resolve_git_directory",
                "rev-parse",
                "--path-format=absolute",
                "--git-dir",
            ).strip()
        )
        marker = git_dir / "asgs" / "workspace-id"
        try:
            with exclusive_lock(_lock_path(marker), timeout=_LOCK_TIMEOUT):
                try:
                    return _read_marker(marker)
                except FileNotFoundError:
                    return _create_marker(marker)
        except LockTimeoutError:
            raise _invalid_workspace(marker, "lock_marker") from None
        except (OSError, UnicodeError, ValueError):
            raise _invalid_workspace(marker, "read_marker") from None

    def _branch(self, root: Path) -> str:
        branch = self._git_stdout(root, "read_branch", "branch", "--show-current").strip()
        return branch or _DETACHED

    def _git_stdout(self, root: Path, operation: str, *arguments: str) -> str:
        try:
            completed = subprocess.run(
                ["git", *arguments],
                cwd=root,
                check=True,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="strict",
                text=True,
                timeout=_GIT_TIMEOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, UnicodeError, subprocess.SubprocessError):
            raise _invalid_repo_path(root, operation) from None
        return completed.stdout

    @contextmanager
    def _catalog_lock(self) -> Iterator[None]:
        lock_path = _lock_path(self._path)
        body_failed = False
        try:
            with exclusive_lock(lock_path, timeout=_LOCK_TIMEOUT):
                try:
                    yield
                except BaseException:
                    body_failed = True
                    raise
        except LockTimeoutError:
            if body_failed:
                raise
            raise _invalid_workspace(self._path, "lock_catalog") from None
        except OSError:
            if body_failed:
                raise
            raise _invalid_catalog_lock(lock_path) from None

    def _read_entries(self) -> dict[tuple[UUID, UUID], Workspace]:
        try:
            if not self._path.exists():
                return {}
            text = self._path.read_text(encoding="utf-8")
            loaded = safe_load_unique(text, str(self._path))
            return _parse_entries(loaded)
        except (OSError, UnicodeError, ValueError, yaml.YAMLError):
            raise _invalid_catalog(self._path, "read_catalog") from None

    def _write_entries(self, entries: Mapping[tuple[UUID, UUID], Workspace]) -> None:
        document = {
            "schema": _CATALOG_SCHEMA,
            "workspaces": {
                str(project_id): {
                    str(workspace_id): {
                        "branch": workspace.branch,
                        "git_connected": workspace.git_connected,
                        "project_name": workspace.project_name,
                        "root": str(workspace.root),
                    }
                    for (entry_project_id, workspace_id), workspace in entries.items()
                    if entry_project_id == project_id
                }
                for project_id in sorted({project_id for project_id, _ in entries}, key=str)
            },
        }
        temporary_path: Path | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = yaml.safe_dump(document, allow_unicode=True, sort_keys=True).encode("utf-8")
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self._path.parent, delete=False, prefix=f".{self._path.name}."
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(payload)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, self._path)
        except (OSError, UnicodeError, yaml.YAMLError):
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise _invalid_catalog(self._path, "write_catalog") from None

    def _validate_catalog_location(self, context: ProjectContext) -> None:
        try:
            catalog_path = self._path.resolve()
            root = context.root.resolve()
        except (OSError, RuntimeError):
            raise _invalid_workspace_catalog_location(
                self._path, context.root, "resolve_catalog_location"
            ) from None
        if catalog_path.is_relative_to(root):
            raise _invalid_workspace_catalog_location(
                catalog_path, root, "verify_catalog_outside_project"
            )


def _read_marker(marker: Path) -> UUID:
    raw = marker.read_bytes()
    text = raw.decode("ascii")
    identifier = UUID(text.rstrip("\n"))
    if raw != f"{identifier}\n".encode("ascii"):
        raise ValueError("workspace marker must contain a canonical UUID followed by LF")
    return identifier


def _create_marker(marker: Path) -> UUID:
    identifier = uuid4()
    temporary_path: Path | None = None
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        payload = f"{identifier}\n".encode("ascii")
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=marker.parent, delete=False, prefix=f".{marker.name}."
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, marker)
        return identifier
    except OSError:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise _invalid_workspace(marker, "create_marker") from None


def _lock_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.lock")


def _parse_worktree_paths(text: str) -> tuple[Path, ...]:
    """Return every ``worktree <path>`` line from a porcelain listing."""
    paths: list[Path] = []
    for line in text.splitlines():
        if line.startswith("worktree "):
            paths.append(Path(line[len("worktree ") :]))
    return tuple(paths)


def _upgrade_key(
    entries: Mapping[tuple[UUID, UUID], Workspace],
    project_id: UUID,
    branch: str,
    root: Path,
) -> tuple[UUID, UUID] | None:
    """Return the catalog key a real worktree should refresh, or None.

    A connected entry with the same project and root is the same physical
    checkout (refresh its branch); a disconnected entry with the same project
    and branch is a bound branch that now has a real worktree (upgrade it).
    """
    for key, workspace in entries.items():
        if key[0] == project_id and workspace.git_connected and workspace.root == root:
            return key
    for key, workspace in entries.items():
        if key[0] == project_id and not workspace.git_connected and workspace.branch == branch:
            return key
    return None


def _parse_entries(loaded: object) -> dict[tuple[UUID, UUID], Workspace]:
    if not isinstance(loaded, Mapping) or set(loaded) != {"schema", "workspaces"}:
        raise ValueError("catalog must contain schema and workspaces mappings")
    if loaded["schema"] != _CATALOG_SCHEMA or not isinstance(loaded["workspaces"], Mapping):
        raise ValueError("catalog schema is invalid")
    entries: dict[tuple[UUID, UUID], Workspace] = {}
    for project_text, workspaces in loaded["workspaces"].items():
        project_id = _canonical_uuid(project_text)
        if not isinstance(workspaces, Mapping):
            raise ValueError("project workspaces must be a mapping")
        for workspace_text, values in workspaces.items():
            workspace_id = _canonical_uuid(workspace_text)
            if not isinstance(values, Mapping) or not {"branch", "project_name", "root"} <= set(
                values
            ):
                raise ValueError("workspace catalog entry is invalid")
            branch = values["branch"]
            project_name = values["project_name"]
            root = values["root"]
            git_connected = values.get("git_connected", False)
            if (
                not isinstance(branch, str)
                or not branch
                or not isinstance(project_name, str)
                or not project_name
                or not isinstance(root, str)
                or not Path(root).is_absolute()
                or not isinstance(git_connected, bool)
            ):
                raise ValueError("workspace catalog entry has invalid fields")
            entries[(project_id, workspace_id)] = Workspace(
                project_id=project_id,
                workspace_id=workspace_id,
                project_name=project_name,
                branch=branch,
                root=Path(root),
                git_connected=git_connected,
            )
    return entries


def _canonical_uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise ValueError("identifier must be a string")
    identifier = UUID(value)
    if str(identifier) != value:
        raise ValueError("identifier must be canonical")
    return identifier


def _invalid_workspace(marker: Path, operation: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_WORKSPACE,
        "Invalid ASGS workspace identity.",
        details={"marker": str(marker), "operation": operation},
    )


def _invalid_repo_path(root: Path, operation: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REPO_PATH,
        "Unable to inspect Git workspace.",
        details={"root": str(root), "operation": operation},
    )


def _invalid_workspace_catalog_location(path: Path, root: Path, operation: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_WORKSPACE,
        "Workspace catalog must be outside the project root.",
        details={"path": str(path), "root": str(root), "operation": operation},
    )


def _invalid_catalog(path: Path, operation: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REGISTRY,
        "Invalid ASGS workspace catalog.",
        details={"catalog": str(path), "operation": operation},
    )


def _invalid_catalog_lock(path: Path) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REGISTRY,
        "Invalid ASGS workspace catalog.",
        details={"path": str(path), "operation": "lock_catalog"},
    )
