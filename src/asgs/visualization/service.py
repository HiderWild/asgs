"""Fresh, read-only projections for registered ASGS workspaces."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import UUID

from asgs.application import AsgsApplication
from asgs.errors import AsgsError, ErrorCode
from asgs.project import find_project_manifest_at
from asgs.records import LoadedRecord
from asgs.visualization.models import (
    BusinessFlow,
    Module,
    Overview,
    OverviewRepository,
    OverviewSummary,
    OverviewWorktree,
    Plan,
    Repository,
    Task,
    Todo,
    Worktree,
)
from asgs.workspaces import Workspace, WorkspaceCatalog


def _invalid_projection_field(record: LoadedRecord, field: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Record field is incompatible with the visualization convention.",
        details={
            "record_id": record.record_id,
            "record_type": record.type,
            "field": field,
        },
    )


def _required_string(record: LoadedRecord, field: str) -> str:
    try:
        value = record.data[field]
    except KeyError:
        raise _invalid_projection_field(record, field) from None
    if type(value) is not str or not value:
        raise _invalid_projection_field(record, field)
    return value


def _optional_string(record: LoadedRecord, field: str) -> str | None:
    if field not in record.data:
        return None
    value = record.data[field]
    if type(value) is not str or not value:
        raise _invalid_projection_field(record, field)
    return value


def _optional_strings(record: LoadedRecord, field: str) -> tuple[str, ...]:
    if field not in record.data:
        return ()
    value = record.data[field]
    if type(value) not in (list, tuple):
        raise _invalid_projection_field(record, field)
    items = cast(list[object] | tuple[object, ...], value)
    if any(type(item) is not str or not item for item in items):
        raise _invalid_projection_field(record, field)
    return tuple(cast(str, item) for item in items)


def _records_of_type(application: AsgsApplication, record_type: str) -> tuple[LoadedRecord, ...]:
    return tuple(
        application.records.by_id[record_id]
        for record_id in sorted(application.records.by_id)
        if application.records.by_id[record_id].type == record_type
    )


def _worktree_is_available(root: Path) -> bool:
    return root.is_dir() and find_project_manifest_at(root) is not None


@dataclass(frozen=True)
class VisualizationService:
    """Enumerate registered worktrees and project a fresh selected snapshot."""

    catalog: WorkspaceCatalog

    def repositories(self) -> tuple[Repository, ...]:
        """Return catalog worktrees grouped by project in stable identity order."""
        grouped: dict[UUID, list[Workspace]] = defaultdict(list)
        for workspace in self.catalog.list_all():
            grouped[workspace.project_id].append(workspace)
        return tuple(
            Repository(
                project_id=project_id,
                project_name=workspaces[0].project_name,
                worktrees=tuple(
                    Worktree(
                        workspace_id=workspace.workspace_id,
                        branch=workspace.branch,
                        root=str(workspace.root),
                        available=_worktree_is_available(workspace.root),
                    )
                    for workspace in sorted(workspaces, key=lambda item: str(item.workspace_id))
                ),
            )
            for project_id, workspaces in sorted(grouped.items(), key=lambda item: str(item[0]))
        )

    def overview(self, project_id: UUID, workspace_id: UUID) -> Overview:
        """Open one catalog-selected workspace afresh and project its declared records."""
        workspace = self.catalog.get(project_id, workspace_id)
        application = AsgsApplication.open(workspace.root)
        manifest = application.context.manifest
        if manifest.project_id != workspace.project_id:
            raise AsgsError(
                ErrorCode.INVALID_WORKSPACE,
                "Workspace manifest identity does not match its catalog entry.",
                details={
                    "catalog_project_id": str(workspace.project_id),
                    "manifest_project_id": str(manifest.project_id),
                    "workspace_id": str(workspace.workspace_id),
                },
            )

        plans = tuple(
            Plan(
                id=record.record_id,
                summary=_required_string(record, "summary"),
                status=_required_string(record, "status"),
            )
            for record in _records_of_type(application, "plan")
        )
        todos = tuple(
            Todo(
                id=record.record_id,
                summary=_required_string(record, "summary"),
                status=status,
                priority=_required_string(record, "priority"),
                module_id=_optional_string(record, "module_id"),
            )
            for record in _records_of_type(application, "todo")
            if (status := _required_string(record, "status")) not in {"done", "cancelled"}
        )
        tasks = tuple(
            Task(
                id=record.record_id,
                summary=_required_string(record, "summary"),
                status=status,
                plan_id=_optional_string(record, "derived_from"),
                module_id=_optional_string(record, "module_id"),
            )
            for record in _records_of_type(application, "task")
            if (status := _required_string(record, "status")) in {"active", "in_progress"}
        )
        modules = tuple(
            Module(
                id=record.record_id,
                name=_required_string(record, "name"),
                summary=_optional_string(record, "summary"),
                kind=_optional_string(record, "kind"),
                status=_optional_string(record, "status"),
                inputs=_optional_strings(record, "inputs"),
                outputs=_optional_strings(record, "outputs"),
            )
            for record in _records_of_type(application, "module")
        )
        flows = tuple(
            BusinessFlow(
                id=record.record_id,
                name=_required_string(record, "name"),
                source_module_id=_required_string(record, "source_module"),
                target_module_id=_required_string(record, "target_module"),
                data=_required_string(record, "data"),
                status=_required_string(record, "status"),
            )
            for record in _records_of_type(application, "business_flow")
        )
        return Overview(
            repository=OverviewRepository(
                project_id=workspace.project_id, project_name=manifest.project_name
            ),
            worktree=OverviewWorktree(
                workspace_id=workspace.workspace_id,
                branch=workspace.branch,
                root=str(workspace.root),
            ),
            summary=OverviewSummary(
                plan_count=len(plans),
                todo_count=len(todos),
                current_task_count=len(tasks),
                module_count=len(modules),
                flow_count=len(flows),
            ),
            plans=plans,
            todos=todos,
            tasks=tasks,
            modules=modules,
            flows=flows,
        )


__all__ = ["VisualizationService"]
