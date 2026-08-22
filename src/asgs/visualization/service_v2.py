"""Committed-snapshot service boundary for the read-only V2 visualization API."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path
import subprocess
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from asgs.architecture.git_snapshot import (
    ArchitectureAssetLoadError,
    CommittedArchitectureAssetLoader,
    CommittedArchitectureSnapshot,
)
from asgs.architecture.models import ArchitectureLinkSet
from asgs.architecture.todo_links import get_todo_links
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.local_store.todo_deque import TodoDeque, todo_migration_imported
from asgs.project import ProjectManifest, load_project_context
from asgs.records import LoadedRecord, RecordSet
from asgs.versioning import runtime_version
from asgs.visualization.architecture_models import (
    ArchitectureErrorV2,
    ArchitectureResponseV2,
    project_architecture,
)
from asgs.visualization.git_snapshot import (
    CommittedProjectSnapshot,
    CommittedProjectSnapshotLoader,
    StreamEvent,
    _SnapshotHeader,
)
from asgs.visualization.models_v2 import (
    DefinitionsResponseV2,
    HealthResponseV2,
    LinkStateV2,
    OverviewResponseV2,
    PlansResponseV2,
    ProjectStructureResponseV2,
    RepositoriesResponseV2,
    RepositoryV2,
    ServiceMetaV2,
    SnapshotMetaV2,
    TasksResponseV2,
    TestCasesResponseV2,
    TodosResponseV2,
    WorktreeV2,
)
from asgs.visualization.projection_v2 import (
    _project_local_todo,
    project_definitions,
    project_overview,
    project_plans,
    project_resource,
    project_stream_item,
    project_structure,
    project_tasks,
    project_test_cases,
    project_todos,
)
from asgs.workspaces import Workspace, WorkspaceCatalog

_DETACHED = "DETACHED"
_GIT_TIMEOUT = 15.0

WorktreeProbe = Callable[[Path], tuple[str, str]]
BranchResolvableProbe = Callable[[Workspace], bool]


class SnapshotLoader(Protocol):
    """The narrow committed-snapshot dependency used by selected resources."""

    def load(self, workspace: Workspace) -> CommittedProjectSnapshot:
        """Load exactly one committed snapshot for ``workspace``."""

    def stream_snapshot(self, workspace: Workspace) -> Iterator[StreamEvent]:
        """Yield the committed header then each record for ``workspace``."""

    def read_manifest(self, workspace: Workspace) -> ProjectManifest:
        """Read exactly one committed manifest without registry or records."""


class ArchitectureAssetLoader(Protocol):
    """The narrow committed-asset dependency used by the architecture resource."""

    def load_assets(self, root: Path | str) -> CommittedArchitectureSnapshot:
        """Read exactly one committed architecture snapshot for ``root``."""


def _git_output(root: Path, *arguments: str) -> bytes:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=_GIT_TIMEOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.stdout


def _probe_worktree(root: Path) -> tuple[str, str]:
    """Read only the live HEAD and branch facts needed by repositories."""
    commit_id = (
        _git_output(root, "rev-parse", "--verify", "HEAD^{commit}")
        .decode("utf-8", errors="strict")
        .strip()
    )
    if len(commit_id) not in {40, 64} or any(
        character not in "0123456789abcdef" for character in commit_id.lower()
    ):
        raise ValueError("Git HEAD is not a commit ID")
    branch = _git_output(root, "branch", "--show-current").decode("utf-8", errors="strict").strip()
    return commit_id, branch or _DETACHED


def _branch_resolvable(workspace: Workspace) -> bool:
    """Return whether one disconnected branch's committed tree still resolves.

    The check runs inside the catalog root (the bind root / current checkout)
    against the shared ref store, so a bound branch whose worktree does not
    exist yet still resolves while a removed worktree root or a deleted branch
    both fail closed.
    """
    if not workspace.root.exists() or not workspace.branch or workspace.branch == _DETACHED:
        return False
    try:
        subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{workspace.branch}"],
            cwd=workspace.root,
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=_GIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False


def _snapshot_version_mismatch(service_version: str, snapshot_version: str) -> AsgsError:
    return AsgsError(
        ErrorCode.VERSION_UNAVAILABLE,
        "Committed snapshot ASGS version does not match the service runtime.",
        details={
            "service_asgs_version": service_version,
            "snapshot_asgs_version": snapshot_version,
        },
    )


def _architecture_load_error(error: ArchitectureAssetLoadError) -> AsgsError:
    """Map one committed-asset load failure onto the stable snapshot error codes."""
    code = {
        "head_changed": ErrorCode.GIT_HEAD_CHANGED,
        "head_unavailable": ErrorCode.GIT_HEAD_UNAVAILABLE,
    }.get(error.reason, ErrorCode.GIT_SNAPSHOT_READ_FAILED)
    return AsgsError(code, str(error), details=error.details)


def _read_local_todo_links(
    root: Path,
) -> tuple[tuple[ArchitectureLinkSet, ...], tuple[ArchitectureErrorV2, ...]]:
    """Read every Phase 2 local Todo attachment for one project root.

    Only ``{state_root}/local/todo-links/*.yaml`` is read through the Todo
    adapter; local documents are never part of the committed snapshot.  A
    broken working-tree manifest degrades to no local links (the committed
    architecture assets still serve), and a malformed local document becomes
    one error item instead of failing the whole resource.
    """
    try:
        context = load_project_context(root)
    except AsgsError:
        return (), ()
    links_dir = context.state_root / "local" / "todo-links"
    try:
        files = sorted(links_dir.glob("*.yaml")) if links_dir.is_dir() else []
    except OSError:
        files = []
    links: list[ArchitectureLinkSet] = []
    errors: list[ArchitectureErrorV2] = []
    state_root_rel = context.manifest.state_root
    local_prefix = "" if state_root_rel == "." else f"{state_root_rel}/"
    for path in files:
        todo_id = path.stem
        try:
            stored = get_todo_links(context, todo_id)
        except AsgsError as error:
            errors.append(
                ArchitectureErrorV2(
                    reason="invalid_document",
                    repo_path=f"{local_prefix}local/todo-links/{todo_id}.yaml",
                    message=str(error),
                )
            )
        else:
            if stored is not None:
                links.append(stored)
    return tuple(links), tuple(errors)


def _local_store(root: Path, manifest: ProjectManifest) -> LocalStore | None:
    """Return a working-tree LocalStore addressed by the committed state root.

    The local area is addressed by the *committed* manifest state root so a
    broken or relocated working-tree manifest never drags the committed
    projection down; a missing or unreadable local area degrades to no local
    data (the same degradation contract as ``_read_local_todo_links``).
    """
    try:
        state_root = (Path(root) / manifest.state_root).resolve()
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None
    try:
        store = LocalStore(state_root)
        store.read_state_document()
    except AsgsError:
        return None
    return store


def _snapshot_identity_mismatch(
    project_id: UUID,
    workspace_id: UUID,
    snapshot: CommittedProjectSnapshot,
) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_WORKSPACE,
        "Committed snapshot identity does not match the requested workspace.",
        details={
            "requested_project_id": str(project_id),
            "requested_workspace_id": str(workspace_id),
            "snapshot_project_id": str(snapshot.meta.project_id),
            "snapshot_workspace_id": str(snapshot.meta.workspace_id),
        },
    )


class VisualizationServiceV2:
    """Expose stable V2 resources from catalog and committed Git boundaries."""

    def __init__(
        self,
        catalog: WorkspaceCatalog,
        *,
        loader: SnapshotLoader | None = None,
        probe: WorktreeProbe | None = None,
        branch_resolvable: BranchResolvableProbe | None = None,
        architecture_loader: ArchitectureAssetLoader | None = None,
    ) -> None:
        self._catalog = catalog
        self._loader = loader if loader is not None else CommittedProjectSnapshotLoader()
        self._probe = probe if probe is not None else _probe_worktree
        self._branch_resolvable = (
            branch_resolvable if branch_resolvable is not None else _branch_resolvable
        )
        self._architecture_loader = (
            architecture_loader
            if architecture_loader is not None
            else CommittedArchitectureAssetLoader()
        )
        self._meta = ServiceMetaV2(asgs_version=runtime_version())

    @property
    def meta(self) -> ServiceMetaV2:
        """Return the frozen service identity shared by every V2 envelope."""
        return self._meta

    def health(self) -> HealthResponseV2:
        """Return the Git-free V2 health response."""
        return HealthResponseV2(meta=self._meta)

    def repositories(self) -> RepositoriesResponseV2:
        """Probe each catalog worktree independently and group it stably.

        The project name is projected from the committed manifest — the ground
        truth for a project's public name — and a workspace whose committed
        manifest is unreadable degrades to its catalog name without failing
        the list.  The catalog storage name stays the underlying fact: phase
        one never writes it back.
        """
        grouped: dict[UUID, list[Workspace]] = defaultdict(list)
        for workspace in self._catalog.list_all():
            grouped[workspace.project_id].append(workspace)

        repositories: list[RepositoryV2] = []
        for project_id, workspaces in sorted(grouped.items(), key=lambda item: str(item[0])):
            projected_worktrees: list[WorktreeV2] = []
            projected_names: list[str | None] = []
            for workspace in sorted(workspaces, key=lambda item: str(item.workspace_id)):
                try:
                    commit_id, branch = self._probe(workspace.root)
                    projected = WorktreeV2(
                        workspace_id=workspace.workspace_id,
                        link_state="connected",
                        available=True,
                        branch=branch,
                        head_commit_id=commit_id,
                    )
                except (
                    AsgsError,
                    AttributeError,
                    KeyError,
                    OSError,
                    RuntimeError,
                    TypeError,
                    UnicodeError,
                    ValueError,
                    ValidationError,
                    subprocess.SubprocessError,
                ):
                    # The probe is the ground truth for a live worktree.  A
                    # catalog flag of True with a failing probe means the
                    # checkout was moved or deleted externally; a False flag
                    # still resolves as disconnected while the branch's
                    # committed tree exists in the shared ref store.
                    if workspace.git_connected:
                        link_state: LinkStateV2 = "missing"
                    elif self._branch_resolvable(workspace):
                        link_state = "disconnected"
                    else:
                        link_state = "missing"
                    projected = WorktreeV2(
                        workspace_id=workspace.workspace_id,
                        link_state=link_state,
                        available=False,
                        branch=None,
                        head_commit_id=None,
                    )
                projected_worktrees.append(projected)
                projected_names.append(self._projected_project_name(workspace))
            project_name = next(
                (name for name in projected_names if name is not None),
                workspaces[0].project_name,
            )
            repositories.append(
                RepositoryV2(
                    project_id=project_id,
                    project_name=project_name,
                    worktrees=tuple(projected_worktrees),
                )
            )
        return RepositoriesResponseV2(meta=self._meta, repositories=tuple(repositories))

    def _projected_project_name(self, workspace: Workspace) -> str | None:
        """Return the committed manifest name for one worktree, or None.

        Mirrors the per-worktree degradation of ``repositories``: an unreadable
        committed manifest falls back to the catalog name instead of failing
        the whole list.
        """
        try:
            return self._loader.read_manifest(workspace).project_name
        except (
            AsgsError,
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            UnicodeError,
            ValueError,
            ValidationError,
            subprocess.SubprocessError,
        ):
            return None

    def _load_selected(self, project_id: UUID, workspace_id: UUID) -> CommittedProjectSnapshot:
        workspace = self._catalog.get(project_id, workspace_id)
        snapshot = self._loader.load(workspace)
        if snapshot.meta.asgs_version != self._meta.asgs_version:
            raise _snapshot_version_mismatch(self._meta.asgs_version, snapshot.meta.asgs_version)
        if snapshot.meta.project_id != project_id or snapshot.meta.workspace_id != workspace_id:
            raise _snapshot_identity_mismatch(project_id, workspace_id, snapshot)
        return snapshot

    def overview(self, project_id: UUID, workspace_id: UUID) -> OverviewResponseV2:
        """Project one overview from exactly one committed snapshot.

        Todo content follows the migration flag contract through the
        working-tree local area; a broken local area degrades to the
        committed-only projection.
        """
        workspace = self._catalog.get(project_id, workspace_id)
        snapshot = self._load_selected(project_id, workspace_id)
        return project_overview(
            snapshot, local_store=_local_store(workspace.root, snapshot.manifest)
        )

    def project_structure(self, project_id: UUID, workspace_id: UUID) -> ProjectStructureResponseV2:
        """Project one validated structure from exactly one committed snapshot."""
        return project_structure(self._load_selected(project_id, workspace_id))

    def architecture(self, project_id: UUID, workspace_id: UUID) -> ArchitectureResponseV2:
        """Project one optional architecture resource for the selected worktree.

        Reads only the committed architecture assets and the Phase 2 local
        Todo attachments; the core committed snapshot is never loaded, so a
        missing or corrupted guide can never affect this or any other
        resource.
        """
        workspace = self._catalog.get(project_id, workspace_id)
        try:
            snapshot = self._architecture_loader.load_assets(workspace.root)
        except ArchitectureAssetLoadError as error:
            raise _architecture_load_error(error) from None
        local_links, local_errors = _read_local_todo_links(workspace.root)
        return project_architecture(snapshot, local_links, local_errors)

    def definitions(self, project_id: UUID, workspace_id: UUID) -> DefinitionsResponseV2:
        """Project core definitions from exactly one committed snapshot."""
        return project_definitions(self._load_selected(project_id, workspace_id))

    def plans(self, project_id: UUID, workspace_id: UUID) -> PlansResponseV2:
        """Project all plans from exactly one committed snapshot."""
        return project_plans(self._load_selected(project_id, workspace_id))

    def todos(self, project_id: UUID, workspace_id: UUID) -> TodosResponseV2:
        """Project all TODOs from one committed snapshot plus the local deque.

        The local deque is read only when the migration flag is set; a broken
        local area degrades to the committed-only projection.
        """
        workspace = self._catalog.get(project_id, workspace_id)
        snapshot = self._load_selected(project_id, workspace_id)
        return project_todos(
            snapshot, local_store=_local_store(workspace.root, snapshot.manifest)
        )

    def tasks(self, project_id: UUID, workspace_id: UUID) -> TasksResponseV2:
        """Project all tasks from exactly one committed snapshot."""
        return project_tasks(self._load_selected(project_id, workspace_id))

    def test_cases(self, project_id: UUID, workspace_id: UUID) -> TestCasesResponseV2:
        """Project all test cases from exactly one committed snapshot."""
        return project_test_cases(self._load_selected(project_id, workspace_id))

    def stream_resource(
        self, project_id: UUID, workspace_id: UUID, resource: str
    ) -> Iterator[dict[str, object]]:
        """Yield item then done event dicts for one streamed V2 resource.

        Emits an ``item`` event for every record that belongs to the requested
        resource as its blob is read, then a single ``done`` event carrying the
        snapshot meta and the full resource payload.

        For the overview resource in the deque window the local Todo items are
        emitted as synthetic ``item`` events after the committed records —
        local real-time data beside the committed projection — while the
        committed v1 ``todo`` records stay read-only history and are
        suppressed.
        """
        workspace = self._catalog.get(project_id, workspace_id)
        header: _SnapshotHeader | None = None
        records: dict[str, LoadedRecord] = {}
        local_store: LocalStore | None = None
        deque_window = False
        for _kind, value in self._loader.stream_snapshot(workspace):
            if isinstance(value, _SnapshotHeader):
                header = value
                if header.meta.asgs_version != self._meta.asgs_version:
                    raise _snapshot_version_mismatch(
                        self._meta.asgs_version, header.meta.asgs_version
                    )
                if header.meta.project_id != project_id or header.meta.workspace_id != workspace_id:
                    raise _snapshot_identity_mismatch(
                        project_id,
                        workspace_id,
                        CommittedProjectSnapshot(
                            meta=header.meta,
                            project_name=header.project_name,
                            manifest=header.manifest,
                            registry=header.registry,
                            records=RecordSet({}),
                        ),
                    )
                local_store = _local_store(workspace.root, header.manifest)
                deque_window = local_store is not None and todo_migration_imported(local_store)
                yield {
                    "type": "header",
                    "meta": SnapshotMetaV2.from_committed_snapshot_meta(header.meta).model_dump(
                        mode="json"
                    ),
                    "project_name": header.project_name,
                }
            else:
                records[value.record_id] = value
                # In the deque window the local TodoDeque is the only todo read
                # source: committed v1 todo records are read-only history and
                # are suppressed from the overview stream (the deque items are
                # emitted as synthetic items after the records loop).
                if resource == "overview" and value.type == "todo" and deque_window:
                    continue
                item = project_stream_item(value, resource)
                if item is not None:
                    yield {
                        "type": "item",
                        "record_type": value.type,
                        "id": value.record_id,
                        "item": item,
                    }
        if header is None:  # pragma: no cover - stream_snapshot yields a header first.
            raise RuntimeError("stream_snapshot must yield a header")
        if resource == "overview" and deque_window and local_store is not None:
            for todo in TodoDeque(local_store).all():
                yield {
                    "type": "item",
                    "record_type": "todo",
                    "id": todo.id,
                    "item": _project_local_todo(todo).model_dump(mode="json"),
                }
        snapshot = CommittedProjectSnapshot(
            meta=header.meta,
            project_name=header.project_name,
            manifest=header.manifest,
            registry=header.registry,
            records=RecordSet(records),
        )
        payload = project_resource(snapshot, resource, local_store=local_store)
        yield {
            "type": "done",
            "meta": SnapshotMetaV2.from_committed_snapshot_meta(header.meta).model_dump(
                mode="json"
            ),
            "payload": payload.model_dump(mode="json"),
        }


__all__ = [
    "ArchitectureAssetLoader",
    "BranchResolvableProbe",
    "SnapshotLoader",
    "VisualizationServiceV2",
    "WorktreeProbe",
]
