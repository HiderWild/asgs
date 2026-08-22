"""Read the committed per-worktree snapshot of one repository worktree.

The worktree query service is the read-only committed side of cross-worktree
addressing: for one worktree root it reads the manifest, registry, records
and AGENTS.md exactly as checked in at that worktree's own HEAD, plus the
optional architecture assets.  Every read is isolated per block: a failing
block becomes a ``WorktreeReadError`` entry and never fails the whole read
(the per-item error isolation shape of ``VisualizationServiceV2.repositories``).

The reply always carries the captured ``commit_id`` and ``branch`` (None only
when HEAD itself is unavailable, e.g. an unborn worktree).  Live local objects
(todo deques, approvals) are deliberately not read here — that depends on the
file-gateway plan.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from asgs.architecture.git_snapshot import (
    ArchitectureAssetLoadError,
    CommittedArchitectureAssetLoader,
    CommittedArchitectureSnapshot,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectManifest
from asgs.records import RecordSet, thaw_json
from asgs.schema.models import Registry
from asgs.visualization.architecture_models import project_architecture
from asgs.visualization.git_snapshot import (
    CommittedProjectSnapshotLoader,
    GitRunner,
    _run_git,
)
from asgs.visualization.models_v2 import (
    CorePlanV2,
    PlanRequirementV2,
    PlanStageV2,
    PlanTaskV2,
    PlanV2,
)
from asgs.visualization.projection_v2 import project_worktree_resource_items

WorktreeId = str

_AGENTS_MD_PATH = "AGENTS.md"
_TRAJ_NAMESPACE = "asgs.exec_traj.v1"


@dataclass(frozen=True)
class WorktreeReadError:
    """One isolated block-level failure while reading a worktree snapshot."""

    reason: str  # not_controlled | version_mismatch | snapshot_read_failed | head_unavailable | architecture_failed | agents_md_unavailable
    message: str
    details: dict[str, object]


@dataclass(frozen=True)
class WorktreeCommitted:
    """The committed read model of one worktree, never raised as one failure."""

    worktree_id: WorktreeId | None
    path_abs: str
    commit_id: str | None  # None only when HEAD itself is unavailable (unborn)
    branch: str | None
    manifest: ProjectManifest | None  # None when the core block failed
    registry: Registry | None
    records: RecordSet | None
    architecture: CommittedArchitectureSnapshot | None  # None when the assets block failed
    agents_md: (
        str | None
    )  # HEAD blob text; None when absent or unreadable (not an error when absent)
    errors: tuple[WorktreeReadError, ...]


def _details(details: object) -> dict[str, object]:
    if isinstance(details, Mapping):
        return dict(details)
    return {}


def _core_error(error: AsgsError) -> WorktreeReadError:
    """Map one core-block AsgsError to a stable per-item failure reason."""
    if error.code is ErrorCode.COMMITTED_ASGS_STATE_NOT_FOUND:
        reason = "not_controlled"
    elif error.code in (ErrorCode.VERSION_UNAVAILABLE, ErrorCode.ENGINE_VERSION_UNSUPPORTED):
        reason = "version_mismatch"
    elif error.code is ErrorCode.GIT_HEAD_UNAVAILABLE:
        reason = "head_unavailable"
    else:
        reason = "snapshot_read_failed"
    return WorktreeReadError(reason, str(error), details=_details(error.details))


class WorktreeQueryService:
    """Read one worktree's committed snapshot with per-block error isolation."""

    def __init__(
        self,
        *,
        loader: CommittedProjectSnapshotLoader | None = None,
        architecture_loader: CommittedArchitectureAssetLoader | None = None,
        run_git: GitRunner = _run_git,
    ) -> None:
        self._loader = (
            loader if loader is not None else CommittedProjectSnapshotLoader(run_git=run_git)
        )
        self._architecture_loader = (
            architecture_loader
            if architecture_loader is not None
            else CommittedArchitectureAssetLoader(run_git=run_git)
        )

    def read(self, root: Path, *, worktree_id: WorktreeId | None = None) -> WorktreeCommitted:
        """Read the committed snapshot of the worktree at ``root``.

        Blocks are independent try blocks: HEAD facts, then the core
        snapshot (``load_exact_root``), then the optional architecture
        assets (``load_assets``), then the AGENTS.md HEAD blob.  A failure in
        any block appends a ``WorktreeReadError`` and leaves the other
        blocks' results intact.  HEAD facts are read up front so the
        ``commit_id``/``branch`` and the AGENTS.md block survive core-block
        failures (``not_controlled`` / ``version_mismatch``).
        """
        errors: list[WorktreeReadError] = []
        commit_id: str | None = None
        branch: str | None = None
        manifest: ProjectManifest | None = None
        registry: Registry | None = None
        records: RecordSet | None = None

        try:
            commit_id, branch = self._loader._read_head_and_branch(root)  # noqa: SLF001
        except AsgsError as error:
            errors.append(_core_error(error))
        else:
            try:
                snapshot = self._loader.load_exact_root(root)
            except AsgsError as error:
                errors.append(_core_error(error))
            else:
                commit_id = snapshot.commit_id
                branch = snapshot.branch
                manifest = snapshot.manifest
                registry = snapshot.registry
                records = snapshot.records

        architecture: CommittedArchitectureSnapshot | None = None
        try:
            architecture = self._architecture_loader.load_assets(root)
        except ArchitectureAssetLoadError as error:
            errors.append(
                WorktreeReadError(
                    "architecture_failed",
                    str(error),
                    details=_details(error.details),
                )
            )

        agents_md: str | None = None
        if commit_id is not None:
            agents_md = self._read_agents_md(root, commit_id, errors)

        return WorktreeCommitted(
            worktree_id=worktree_id,
            path_abs=str(root),
            commit_id=commit_id,
            branch=branch,
            manifest=manifest,
            registry=registry,
            records=records,
            architecture=architecture,
            agents_md=agents_md,
            errors=tuple(errors),
        )

    def resource(self, committed: WorktreeCommitted, resource: str) -> Mapping[str, object]:
        """Project one whitelisted resource of a committed read model."""
        if resource == "architecture":
            return self._architecture_resource(committed)
        if resource == "plans":
            return self._plans_resource(committed)
        if resource == "stages":
            return self._single_resource(committed, "stages", "stages")
        if resource == "tasks":
            return self._single_resource(committed, "tasks", "tasks")
        if resource == "test_cases":
            return self._single_resource(committed, "test_cases", "test_cases")
        if resource == "todo":
            return self._todo_resource(committed)
        if resource == "agents_md":
            return self._agents_md_resource(committed)
        raise ValueError(f"unknown worktree resource: {resource}")

    def _read_agents_md(
        self, root: Path, commit_id: str, errors: list[WorktreeReadError]
    ) -> str | None:
        """Read the AGENTS.md blob at ``commit_id``; absent is None, not an error."""
        try:
            raw = self._loader._read_blob(root, commit_id, _AGENTS_MD_PATH)  # noqa: SLF001
            return raw.decode("utf-8")
        except AsgsError as error:
            if error.code is ErrorCode.COMMITTED_ASGS_STATE_NOT_FOUND:
                return None
            errors.append(
                WorktreeReadError(
                    "agents_md_unavailable",
                    str(error),
                    details=_details(error.details),
                )
            )
            return None
        except UnicodeError:
            errors.append(
                WorktreeReadError(
                    "agents_md_unavailable",
                    "AGENTS.md is not valid UTF-8.",
                    details={"root": str(root)},
                )
            )
            return None

    def _items(self, committed: WorktreeCommitted, resource: str) -> tuple[BaseModel, ...]:
        if committed.records is None or committed.registry is None:
            return ()
        return project_worktree_resource_items(committed.records, committed.registry, resource)

    def _architecture_resource(self, committed: WorktreeCommitted) -> Mapping[str, object]:
        architecture = committed.architecture
        if architecture is None:
            return {"present": False, "guides": [], "git_links": [], "errors": []}
        # The canonical wire-safe projection copies frozen attribute mappings
        # into plain JSON; only the plan's four payload keys are kept.
        response = project_architecture(architecture, local_links=())
        return {
            "present": response.present,
            "guides": [item.model_dump(mode="json") for item in response.guides],
            "git_links": [item.model_dump(mode="json") for item in response.git_links],
            "errors": [item.model_dump(mode="json") for item in response.errors],
        }

    def _plans_resource(self, committed: WorktreeCommitted) -> Mapping[str, object]:
        items = self._items(committed, "plans")
        return {
            "plans": [
                item.model_dump(mode="json")
                for item in items
                if isinstance(item, (PlanV2, CorePlanV2))
            ],
            "requirements": [
                item.model_dump(mode="json")
                for item in items
                if isinstance(item, PlanRequirementV2)
            ],
            "stages": [
                item.model_dump(mode="json") for item in items if isinstance(item, PlanStageV2)
            ],
            "tasks": [
                item.model_dump(mode="json") for item in items if isinstance(item, PlanTaskV2)
            ],
        }

    def _single_resource(
        self, committed: WorktreeCommitted, resource: str, key: str
    ) -> Mapping[str, object]:
        return {key: [item.model_dump(mode="json") for item in self._items(committed, resource)]}

    def _todo_resource(self, committed: WorktreeCommitted) -> Mapping[str, object]:
        items = self._items(committed, "todo")
        return {
            "legacy_todos": [item.model_dump(mode="json") for item in items],
            "exec_traj": self._exec_traj(committed),
            "live_read": "pending_plan_b",
        }

    def _exec_traj(self, committed: WorktreeCommitted) -> list[dict[str, object]]:
        """Read every committed Task ``exec_traj`` (final name, plan A)."""
        entries: list[dict[str, object]] = []
        records = committed.records
        if records is None:
            return entries
        for record_id in sorted(records.by_id):
            record = records.by_id[record_id]
            if record.type != "Task":
                continue
            value = record.data.get("exec_traj")
            if not isinstance(value, Mapping):
                continue
            payload = value.get(_TRAJ_NAMESPACE)
            if payload is None:
                continue
            entries.append({"task_id": record_id, "exec_traj": thaw_json(payload)})
        return entries

    def _agents_md_resource(self, committed: WorktreeCommitted) -> Mapping[str, object]:
        return {"present": committed.agents_md is not None, "content": committed.agents_md}


__all__ = [
    "WorktreeCommitted",
    "WorktreeId",
    "WorktreeQueryService",
    "WorktreeReadError",
]
