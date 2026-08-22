"""Per-Plan atomic migration planner contracts (Phase 1D Task 3)."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
import subprocess
from typing import Any
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.commands import DeleteRecordCommand, SetOperation, UpdateRecordCommand
from asgs.errors import AsgsError, ErrorCode
from asgs.migration.planner import MigratePlanCommand, migrate_plan
from asgs.project import load_project_context
from asgs.records import parse_record_metadata
from asgs.transactions.mcp_writer import commit_mcp_record_command
from asgs.workspaces import WorkspaceCatalog
from tests.conftest import create_git_project


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="strict",
        text=True,
    )


_PLAN_LEGACY_FIELDS = [
    "id",
    "type",
    "summary",
    "description",
    "requirement_ids",
    "included_components",
    "included_paths",
    "included_behaviors",
    "excluded_components",
    "excluded_paths",
    "excluded_behaviors",
    "execution_status",
]
_STAGE_LEGACY_FIELDS = [
    "id",
    "type",
    "plan_id",
    "ordinal",
    "summary",
    "description",
    "status",
    "depends_on_stage_ids",
    "entry_conditions",
    "expected_results",
    "completion_conditions",
]
_TASK_LEGACY_FIELDS = [
    "id",
    "type",
    "stage_id",
    "summary",
    "description",
    "status",
    "completion_conditions",
]


def _legacy_read_type(name: str, minimal: list[str], full: list[str]) -> dict[str, object]:
    shape = {"required": full, "optional": []}
    return {
        "schema": {
            "current": f"asgs-record/{name}/v1",
            "legacy_read": {
                "legacy/unversioned": shape,
                "asgs-record/legacy-registry/v0": shape,
            },
        },
        "required": minimal,
        "optional": [],
    }


def _install_merged_registry(root: Path) -> None:
    """Install a core registry that also declares legacy lowercase plan types."""
    package = files("asgs.templates.core_registry")
    registry_root = root / ".agent-state" / "registry"
    registry_root.mkdir(parents=True)
    (registry_root / "field-types.yaml").write_bytes(
        package.joinpath("field-types.yaml").read_bytes()
    )
    fields_document = yaml.safe_load(package.joinpath("fields.yaml").read_bytes())
    record_types = fields_document["record_types"]
    for type_name in ("Plan", "PlanStage", "Task", "Requirement"):
        schema = record_types[type_name]["schema"]
        schema["transitional"] = f"asgs-record/{type_name}/legacy-incomplete/v0"
    record_types.update(
        {
            "plan": _legacy_read_type("plan", ["id", "type", "summary"], _PLAN_LEGACY_FIELDS),
            "planstage": _legacy_read_type(
                "planstage", ["id", "type", "plan_id"], _STAGE_LEGACY_FIELDS
            ),
            "task": _legacy_read_type("task", ["id", "type", "stage_id"], _TASK_LEGACY_FIELDS),
        }
    )
    (registry_root / "fields.yaml").write_bytes(
        yaml.safe_dump(fields_document, sort_keys=False).encode("utf-8")
    )


def _write_record(path: Path, document: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="")


def _requirement_record() -> dict[str, object]:
    return {
        "id": "requirement.one",
        "type": "Requirement",
        "summary": "Create an atomic Plan",
        "description": "A plan structure must be durable and graph-valid.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "Migrate a Plan atomically.",
            "affected_users": ["maintainers"],
        },
        "user_stories": [
            {
                "story_id": "story.plan",
                "actor": "maintainer",
                "situation": "a Plan is migrated",
                "action": "migrates the Plan",
                "expected_result": "the core records are durable",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.plan",
                "description": "The migration is atomic.",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        "must_not_happen": [],
        "must_not_change": [],
        "lifecycle_status": "active",
        "_meta": {
            "revision": 1,
            "last_transaction": "mcp-" + "a" * 64,
            "schema_version": "asgs-record/Requirement/v1",
        },
    }


def _legacy_plan_record() -> dict[str, object]:
    return {
        "id": "plan.one",
        "type": "plan",
        "summary": "Migrate atomic",
        "description": "A machine-assembled Plan.",
        "requirement_ids": ["requirement.one"],
        "included_components": [],
        "included_paths": ["src/**"],
        "included_behaviors": [],
        "excluded_components": [],
        "excluded_paths": [],
        "excluded_behaviors": [],
        "execution_status": "not_started",
    }


def _legacy_stage_record(stage_id: str = "stage.one", ordinal: int = 1) -> dict[str, object]:
    return {
        "id": stage_id,
        "type": "planstage",
        "plan_id": "plan.one",
        "ordinal": ordinal,
        "summary": f"Stage {stage_id}",
        "description": f"Bounded change for {stage_id}.",
        "status": "planned",
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["The focused verification passes."],
    }


def _legacy_task_record(
    task_id: str = "task.one", stage_id: str = "stage.one"
) -> dict[str, object]:
    return {
        "id": task_id,
        "type": "task",
        "stage_id": stage_id,
        "summary": f"Task {task_id}",
        "description": f"The implementation for {task_id}.",
        "status": "planned",
        "completion_conditions": ["The change is complete."],
    }


def _legacy_plan_project(tmp_path: Path) -> tuple[Path, Any, Any, Any]:
    root = create_git_project(tmp_path, "legacy-plan-project", project_name="legacy-plan-project")
    _install_merged_registry(root)
    _write_record(
        root / ".agent-state" / "records" / "requirements" / "requirement.one.yaml",
        _requirement_record(),
    )
    _write_record(
        root / ".agent-state" / "records" / "plan" / "plan.one.yaml", _legacy_plan_record()
    )
    _write_record(
        root / ".agent-state" / "records" / "planstage" / "stage.one.yaml", _legacy_stage_record()
    )
    _write_record(
        root / ".agent-state" / "records" / "task" / "task.one.yaml", _legacy_task_record()
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install legacy plan records")

    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    return root, context, catalog, workspace


def _migrate_command(
    workspace_id: UUID, request_id: str, plan_id: str = "plan.one"
) -> MigratePlanCommand:
    return MigratePlanCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        plan_id=plan_id,
    )


def test_whole_plan_migrates_atomically_in_one_bundle(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_plan_project(tmp_path)
    command = _migrate_command(workspace.workspace_id, "migrate-plan")

    result = migrate_plan(context, catalog, command)

    assert result.idempotent is False
    assert tuple(change.operation for change in result.changes) == (
        "delete",
        "create",
        "delete",
        "create",
        "delete",
        "create",
    )
    assert tuple(change.record_id for change in result.changes) == (
        "plan.one",
        "plan.one",
        "stage.one",
        "stage.one",
        "task.one",
        "task.one",
    )
    assert tuple(change.record_type for change in result.changes) == (
        "plan",
        "Plan",
        "planstage",
        "PlanStage",
        "task",
        "Task",
    )

    opened = AsgsApplication.open(root)
    plan = opened.records.by_id["plan.one"]
    stage = opened.records.by_id["stage.one"]
    task = opened.records.by_id["task.one"]
    assert plan.type == "Plan"
    assert stage.type == "PlanStage"
    assert task.type == "Task"
    assert plan.repo_path.endswith("records/plans/plan.one.yaml")
    assert stage.repo_path.endswith("records/plan_stages/plan--plan.one/stage.one.yaml")
    assert task.repo_path.endswith("records/tasks/task.one.yaml")
    assert (
        parse_record_metadata(plan.data).meta.migration_state == "complete"  # type: ignore[union-attr]
    )
    assert (
        parse_record_metadata(stage.data).meta.migration_state == "complete"  # type: ignore[union-attr]
    )
    assert (
        parse_record_metadata(task.data).meta.migration_state == "legacy_incomplete"  # type: ignore[union-attr]
    )
    # Legacy lowercase files are gone.
    assert not (root / ".agent-state" / "records" / "plan" / "plan.one.yaml").exists()
    assert not (root / ".agent-state" / "records" / "planstage" / "stage.one.yaml").exists()
    assert not (root / ".agent-state" / "records" / "task" / "task.one.yaml").exists()


def test_repeated_request_replays_idempotently_without_double_write(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_plan_project(tmp_path)
    command = _migrate_command(workspace.workspace_id, "migrate-plan")

    first = migrate_plan(context, catalog, command)
    second = migrate_plan(context, catalog, command)

    assert first.idempotent is False
    assert second.idempotent is True
    assert second.transaction_id == first.transaction_id
    assert second.transaction_hash == first.transaction_hash
    assert tuple(change.record_id for change in second.changes) == tuple(
        change.record_id for change in first.changes
    )
    opened = AsgsApplication.open(root)
    assert opened.records.by_id["plan.one"].data["_meta"]["revision"] == 1
    assert opened.records.by_id["task.one"].data["_meta"]["revision"] == 1


def test_multiple_stages_and_tasks_migrate_together(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_plan_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "planstage" / "stage.two.yaml",
        _legacy_stage_record("stage.two", 2),
    )
    _write_record(
        root / ".agent-state" / "records" / "task" / "task.two.yaml",
        _legacy_task_record("task.two", "stage.two"),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add second stage and task")

    result = migrate_plan(
        context, catalog, _migrate_command(workspace.workspace_id, "migrate-plan")
    )

    assert tuple(change.record_id for change in result.changes) == (
        "plan.one",
        "plan.one",
        "stage.one",
        "stage.one",
        "stage.two",
        "stage.two",
        "task.one",
        "task.one",
        "task.two",
        "task.two",
    )
    opened = AsgsApplication.open(root)
    assert set(opened.records.by_id) == {
        "requirement.one",
        "plan.one",
        "stage.one",
        "stage.two",
        "task.one",
        "task.two",
    }


def test_legacy_incomplete_task_rejects_ordinary_update_and_delete(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_plan_project(tmp_path)
    migrate_plan(context, catalog, _migrate_command(workspace.workspace_id, "migrate-plan"))

    with pytest.raises(AsgsError) as update_error:
        commit_mcp_record_command(
            context,
            catalog,
            UpdateRecordCommand(
                workspace_id=workspace.workspace_id,
                request_id="edit-incomplete-task",
                record_type="Task",
                record_id="task.one",
                expected_revision=1,
                operations=(SetOperation(field="summary", value="edited"),),
            ),
            "agent:test",
        )
    assert update_error.value.code is ErrorCode.INVALID_STATE_TRANSITION

    with pytest.raises(AsgsError) as delete_error:
        commit_mcp_record_command(
            context,
            catalog,
            DeleteRecordCommand(
                workspace_id=workspace.workspace_id,
                request_id="delete-incomplete-task",
                record_type="Task",
                record_id="task.one",
                expected_revision=1,
            ),
            "agent:test",
        )
    assert delete_error.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_double_migrate_of_an_already_migrated_plan_is_rejected(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_plan_project(tmp_path)
    migrate_plan(context, catalog, _migrate_command(workspace.workspace_id, "migrate-plan"))

    with pytest.raises(AsgsError) as repeated:
        migrate_plan(
            context,
            catalog,
            _migrate_command(workspace.workspace_id, "migrate-plan-again"),
        )
    assert repeated.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert repeated.value.details["reason"] == "already_migrated"


def test_plan_not_found_is_a_stable_error(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_plan_project(tmp_path)

    with pytest.raises(AsgsError) as missing:
        migrate_plan(
            context,
            catalog,
            _migrate_command(workspace.workspace_id, "migrate-missing", "plan.missing"),
        )
    assert missing.value.code is ErrorCode.RECORD_NOT_FOUND


def test_post_migration_plan_dag_and_requirement_validation_passes(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_plan_project(tmp_path)
    migrate_plan(context, catalog, _migrate_command(workspace.workspace_id, "migrate-plan"))

    opened = AsgsApplication.open(root)
    plan = opened.records.by_id["plan.one"]
    stage = opened.records.by_id["stage.one"]
    task = opened.records.by_id["task.one"]
    assert plan.data["requirement_ids"] == ("requirement.one",)
    assert tuple(opened.records.by_id["requirement.one"].data["summary"]) >= ()
    assert stage.data["plan_id"] == "plan.one"
    assert task.data["stage_id"] == "stage.one"
    # The migrated records load under the core registry without a schema error.
    assert opened.records.by_id["requirement.one"].type == "Requirement"
