"""Behavioral tests for the read-only visualization projection."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]
from pydantic import ValidationError

from asgs.errors import AsgsError, ErrorCode
from asgs.visualization.models import Plan
from asgs.visualization.service import VisualizationService
from asgs.workspaces import Workspace, WorkspaceCatalog


_PROJECT_A = UUID("11111111-1111-1111-1111-111111111111")
_PROJECT_B = UUID("22222222-2222-2222-2222-222222222222")
_PROJECT_FIRST = UUID("00000000-0000-0000-0000-000000000001")
_WORKSPACE_A1 = UUID("11111111-0000-0000-0000-000000000002")
_WORKSPACE_A2 = UUID("11111111-0000-0000-0000-000000000001")
_WORKSPACE_B = UUID("22222222-0000-0000-0000-000000000001")
_WORKSPACE_FIRST = UUID("00000000-0000-0000-0000-000000000001")

_FIELD_TYPES = {
    "version": 1,
    "types": {
        "integer": {"kind": "integer"},
        "integer_list": {"kind": "list", "item_kind": "integer"},
        "string": {"kind": "string"},
        "reference": {"kind": "reference"},
        "string_list": {"kind": "list", "item_kind": "string"},
    },
}
_FIELDS = {
    "version": 1,
    "fields": {
        name: {"type": field_type}
        for name, field_type in {
            "id": "string",
            "type": "string",
            "summary": "string",
            "status": "string",
            "priority": "string",
            "module_id": "reference",
            "derived_from": "reference",
            "name": "string",
            "kind": "string",
            "inputs": "string_list",
            "outputs": "string_list",
            "source_module": "reference",
            "target_module": "reference",
            "data": "string",
        }.items()
    },
    "record_types": {
        "plan": {"required": ["id", "type", "summary", "status"], "optional": []},
        "todo": {
            "required": ["id", "type", "summary", "status", "priority"],
            "optional": ["module_id"],
        },
        "task": {
            "required": ["id", "type", "summary", "status"],
            "optional": ["derived_from", "module_id"],
        },
        "module": {
            "required": ["id", "type", "name"],
            "optional": ["summary", "kind", "status", "inputs", "outputs"],
        },
        "business_flow": {
            "required": [
                "id",
                "type",
                "name",
                "source_module",
                "target_module",
                "data",
                "status",
            ],
            "optional": [],
        },
    },
}


def _write_project(
    root: Path,
    *,
    project_id: UUID,
    project_name: str,
    records: tuple[dict[str, object], ...] = (),
    registry_fields: dict[str, object] | None = None,
) -> None:
    root.mkdir()
    (root / ".asgs.yaml").write_text(
        yaml.safe_dump(
            {
                "schema": "asgs-project/v1",
                "project_id": str(project_id),
                "project_name": project_name,
                "state_root": ".agent-state",
                "engine_version": "0.1.0",
                "registry_revision": 1,
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    registry = root / ".agent-state" / "registry"
    registry.mkdir(parents=True)
    (registry / "field-types.yaml").write_text(yaml.safe_dump(_FIELD_TYPES), encoding="utf-8")
    (registry / "fields.yaml").write_text(
        yaml.safe_dump(_FIELDS if registry_fields is None else registry_fields),
        encoding="utf-8",
    )
    for record in records:
        record_path = (
            root / ".agent-state" / "records" / str(record["type"]) / f"{record['id']}.yaml"
        )
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_text(yaml.safe_dump(record, sort_keys=True), encoding="utf-8")


def _catalog(path: Path, workspaces: tuple[Workspace, ...]) -> WorkspaceCatalog:
    catalog = WorkspaceCatalog(path)
    catalog._write_entries(  # noqa: SLF001 - public parser is exercised through the service.
        {(workspace.project_id, workspace.workspace_id): workspace for workspace in workspaces}
    )
    return catalog


def _workspace(
    project_id: UUID, workspace_id: UUID, project_name: str, root: Path, branch: str
) -> Workspace:
    return Workspace(project_id, workspace_id, project_name, branch, root)


def _fields_for_record_type(
    record_type: str,
    *,
    required: tuple[str, ...],
    optional: tuple[str, ...] = (),
    field_types: dict[str, str] | None = None,
) -> dict[str, object]:
    type_overrides = {} if field_types is None else field_types
    return {
        "version": 1,
        "fields": {
            field_name: {"type": type_overrides.get(field_name, "string")}
            for field_name in (*required, *optional)
        },
        "record_types": {record_type: {"required": list(required), "optional": list(optional)}},
    }


def test_response_models_reject_non_strict_fields() -> None:
    with pytest.raises(ValidationError) as raised:
        Plan(id="plan.a", summary=1, status="active")  # type: ignore[arg-type]

    assert raised.value.errors()[0]["type"] == "string_type"


def test_response_models_forbid_extra_fields() -> None:
    with pytest.raises(ValidationError) as raised:
        Plan(id="plan.a", summary="Alpha", status="active", extra="value")  # type: ignore[call-arg]

    assert raised.value.errors()[0]["type"] == "extra_forbidden"


def test_response_models_are_frozen() -> None:
    plan = Plan(id="plan.a", summary="Alpha", status="active")

    with pytest.raises(ValidationError) as raised:
        plan.summary = "Changed"

    assert raised.value.errors()[0]["type"] == "frozen_instance"


def test_repositories_group_catalog_worktrees_and_sort_stably(tmp_path: Path) -> None:
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    _write_project(project_a, project_id=_PROJECT_A, project_name="Alpha")
    _write_project(project_b, project_id=_PROJECT_B, project_name="Beta")
    service = VisualizationService(
        _catalog(
            tmp_path / "catalog.yaml",
            (
                _workspace(_PROJECT_B, _WORKSPACE_B, "Beta", project_b, "main"),
                _workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", tmp_path / "missing", "feature/z"),
                _workspace(_PROJECT_A, _WORKSPACE_A2, "Alpha", project_a, "feature/a"),
            ),
        )
    )

    repositories = service.repositories()

    assert [repository.project_id for repository in repositories] == [_PROJECT_A, _PROJECT_B]
    assert [worktree.workspace_id for worktree in repositories[0].worktrees] == [
        _WORKSPACE_A2,
        _WORKSPACE_A1,
    ]
    assert [worktree.available for worktree in repositories[0].worktrees] == [True, False]


def test_overview_projects_current_records_and_maps_module_and_flow_fields(tmp_path: Path) -> None:
    root = tmp_path / "project"
    other_root = tmp_path / "first-project"
    _write_project(other_root, project_id=_PROJECT_FIRST, project_name="First")
    _write_project(
        root,
        project_id=_PROJECT_A,
        project_name="Alpha",
        records=(
            {"id": "plan.z", "type": "plan", "summary": "Last", "status": "done"},
            {"id": "plan.a", "type": "plan", "summary": "First", "status": "active"},
            {
                "id": "todo.done",
                "type": "todo",
                "summary": "Done",
                "status": "done",
                "priority": "low",
            },
            {
                "id": "todo.cancelled",
                "type": "todo",
                "summary": "Cancelled",
                "status": "cancelled",
                "priority": "low",
            },
            {
                "id": "todo.a",
                "type": "todo",
                "summary": "Current",
                "status": "active",
                "priority": "high",
                "module_id": "module.api",
            },
            {
                "id": "task.z",
                "type": "task",
                "summary": "In progress",
                "status": "in_progress",
                "derived_from": "plan.z",
            },
            {
                "id": "task.a",
                "type": "task",
                "summary": "Active",
                "status": "active",
                "derived_from": "plan.a",
                "module_id": "module.api",
            },
            {
                "id": "task.done",
                "type": "task",
                "summary": "Done",
                "status": "done",
                "derived_from": "plan.a",
            },
            {
                "id": "module.api",
                "type": "module",
                "name": "API",
                "summary": "Handles requests",
                "kind": "service",
                "status": "active",
                "inputs": ["request"],
                "outputs": ["response"],
            },
            {"id": "module.empty", "type": "module", "name": "Empty"},
            {
                "id": "flow.z",
                "type": "business_flow",
                "name": "Response",
                "source_module": "module.api",
                "target_module": "module.empty",
                "data": "response",
                "status": "active",
            },
            {
                "id": "flow.a",
                "type": "business_flow",
                "name": "Request",
                "source_module": "module.empty",
                "target_module": "module.api",
                "data": "request",
                "status": "active",
            },
        ),
    )
    service = VisualizationService(
        _catalog(
            tmp_path / "catalog.yaml",
            (
                _workspace(
                    _PROJECT_FIRST,
                    _WORKSPACE_FIRST,
                    "First",
                    other_root,
                    "other",
                ),
                _workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", root, "main"),
            ),
        )
    )

    overview = service.overview(_PROJECT_A, _WORKSPACE_A1)

    assert overview.repository.project_id == _PROJECT_A
    assert overview.repository.project_name == "Alpha"
    assert overview.worktree.workspace_id == _WORKSPACE_A1
    assert overview.worktree.root == str(root)
    assert [plan.id for plan in overview.plans] == ["plan.a", "plan.z"]
    assert [todo.id for todo in overview.todos] == ["todo.a"]
    assert overview.todos[0].module_id == "module.api"
    assert [task.id for task in overview.tasks] == ["task.a", "task.z"]
    assert overview.tasks[1].plan_id == "plan.z"
    assert overview.modules[0].model_dump() == {
        "id": "module.api",
        "name": "API",
        "summary": "Handles requests",
        "kind": "service",
        "status": "active",
        "inputs": ("request",),
        "outputs": ("response",),
    }
    assert overview.modules[1].model_dump() == {
        "id": "module.empty",
        "name": "Empty",
        "summary": None,
        "kind": None,
        "status": None,
        "inputs": (),
        "outputs": (),
    }
    assert [flow.id for flow in overview.flows] == ["flow.a", "flow.z"]
    assert overview.flows[0].model_dump() == {
        "id": "flow.a",
        "name": "Request",
        "source_module_id": "module.empty",
        "target_module_id": "module.api",
        "data": "request",
        "status": "active",
    }
    assert overview.summary.model_dump() == {
        "plan_count": 2,
        "todo_count": 1,
        "current_task_count": 2,
        "module_count": 2,
        "flow_count": 2,
    }


def test_overview_returns_empty_collections_for_missing_record_types(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(
        root,
        project_id=_PROJECT_A,
        project_name="Alpha",
        records=({"id": "plan.a", "type": "plan", "summary": "Only plan", "status": "active"},),
    )
    service = VisualizationService(
        _catalog(
            tmp_path / "catalog.yaml",
            (_workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", root, "main"),),
        )
    )

    overview = service.overview(_PROJECT_A, _WORKSPACE_A1)

    assert overview.todos == ()
    assert overview.tasks == ()
    assert overview.modules == ()
    assert overview.flows == ()


def test_overview_opens_fresh_state_for_each_request(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(
        root,
        project_id=_PROJECT_A,
        project_name="Alpha",
        records=(
            {
                "id": "task.a",
                "type": "task",
                "summary": "Before",
                "status": "active",
                "derived_from": "plan.a",
            },
        ),
    )
    service = VisualizationService(
        _catalog(
            tmp_path / "catalog.yaml",
            (_workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", root, "main"),),
        )
    )

    first = service.overview(_PROJECT_A, _WORKSPACE_A1)
    (root / ".agent-state" / "records" / "task" / "task.a.yaml").write_text(
        "id: task.a\ntype: task\nsummary: After\nstatus: done\nderived_from: plan.a\n",
        encoding="utf-8",
    )
    second = service.overview(_PROJECT_A, _WORKSPACE_A1)

    assert first.tasks[0].summary == "Before"
    assert second.tasks == ()


def test_overview_allows_a_current_task_without_a_derived_plan(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(
        root,
        project_id=_PROJECT_A,
        project_name="Alpha",
        records=({"id": "task.a", "type": "task", "summary": "Unplanned", "status": "active"},),
    )
    service = VisualizationService(
        _catalog(
            tmp_path / "catalog.yaml",
            (_workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", root, "main"),),
        )
    )

    overview = service.overview(_PROJECT_A, _WORKSPACE_A1)

    assert overview.tasks[0].plan_id is None


@pytest.mark.parametrize(
    ("record", "registry_fields", "expected_field"),
    (
        (
            {"id": "plan.missing", "type": "plan", "status": "active"},
            _fields_for_record_type(
                "plan",
                required=("id", "type", "status"),
            ),
            "summary",
        ),
        (
            {
                "id": "todo.integer",
                "type": "todo",
                "summary": "Integer priority",
                "status": "active",
                "priority": 1,
            },
            _fields_for_record_type(
                "todo",
                required=("id", "type", "summary", "status", "priority"),
                field_types={"priority": "integer"},
            ),
            "priority",
        ),
        (
            {
                "id": "plan.empty",
                "type": "plan",
                "summary": "",
                "status": "active",
            },
            _fields_for_record_type(
                "plan",
                required=("id", "type", "summary", "status"),
            ),
            "summary",
        ),
        (
            {
                "id": "task.integer",
                "type": "task",
                "summary": "Integer plan",
                "status": "active",
                "derived_from": 1,
            },
            _fields_for_record_type(
                "task",
                required=("id", "type", "summary", "status"),
                optional=("derived_from",),
                field_types={"derived_from": "integer"},
            ),
            "derived_from",
        ),
        (
            {
                "id": "task.empty",
                "type": "task",
                "summary": "Empty plan",
                "status": "active",
                "derived_from": "",
            },
            _fields_for_record_type(
                "task",
                required=("id", "type", "summary", "status"),
                optional=("derived_from",),
            ),
            "derived_from",
        ),
        (
            {
                "id": "module.integer",
                "type": "module",
                "name": "Integer inputs",
                "inputs": 1,
            },
            _fields_for_record_type(
                "module",
                required=("id", "type", "name"),
                optional=("inputs",),
                field_types={"inputs": "integer"},
            ),
            "inputs",
        ),
        (
            {
                "id": "module.integer-list",
                "type": "module",
                "name": "Integer list",
                "inputs": [1],
            },
            _fields_for_record_type(
                "module",
                required=("id", "type", "name"),
                optional=("inputs",),
                field_types={"inputs": "integer_list"},
            ),
            "inputs",
        ),
        (
            {
                "id": "module.empty-item",
                "type": "module",
                "name": "Empty item",
                "inputs": [""],
            },
            _fields_for_record_type(
                "module",
                required=("id", "type", "name"),
                optional=("inputs",),
                field_types={"inputs": "string_list"},
            ),
            "inputs",
        ),
    ),
    ids=(
        "missing-required-string",
        "wrong-required-string-type",
        "empty-required-string",
        "wrong-optional-string-type",
        "empty-optional-string",
        "wrong-optional-string-list-container",
        "wrong-optional-string-list-item-type",
        "empty-optional-string-list-item",
    ),
)
def test_overview_rejects_records_incompatible_with_visualization_conventions(
    tmp_path: Path,
    record: dict[str, object],
    registry_fields: dict[str, object],
    expected_field: str,
) -> None:
    root = tmp_path / "project"
    _write_project(
        root,
        project_id=_PROJECT_A,
        project_name="Alpha",
        records=(record,),
        registry_fields=registry_fields,
    )
    service = VisualizationService(
        _catalog(
            tmp_path / "catalog.yaml",
            (_workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", root, "main"),),
        )
    )

    with pytest.raises(AsgsError) as raised:
        service.overview(_PROJECT_A, _WORKSPACE_A1)

    assert raised.value.code is ErrorCode.INVALID_RECORD
    assert raised.value.details == {
        "record_id": record["id"],
        "record_type": record["type"],
        "field": expected_field,
    }


def test_overview_filters_inactive_work_before_projecting_its_other_fields(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    registry_fields = {
        "version": 1,
        "fields": {
            "id": {"type": "string"},
            "type": {"type": "string"},
            "status": {"type": "string"},
        },
        "record_types": {
            "todo": {"required": ["id", "type", "status"], "optional": []},
            "task": {"required": ["id", "type", "status"], "optional": []},
        },
    }
    _write_project(
        root,
        project_id=_PROJECT_A,
        project_name="Alpha",
        records=(
            {"id": "todo.done", "type": "todo", "status": "done"},
            {"id": "task.done", "type": "task", "status": "done"},
        ),
        registry_fields=registry_fields,
    )
    service = VisualizationService(
        _catalog(
            tmp_path / "catalog.yaml",
            (_workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", root, "main"),),
        )
    )

    overview = service.overview(_PROJECT_A, _WORKSPACE_A1)

    assert overview.todos == ()
    assert overview.tasks == ()


def test_overview_rejects_catalog_manifest_identity_mismatch(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(root, project_id=_PROJECT_B, project_name="Beta")
    service = VisualizationService(
        _catalog(
            tmp_path / "catalog.yaml",
            (_workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", root, "main"),),
        )
    )

    with pytest.raises(AsgsError) as raised:
        service.overview(_PROJECT_A, _WORKSPACE_A1)

    assert raised.value.code is ErrorCode.INVALID_WORKSPACE
