"""Generic mutation boundaries for Phase 1C core records."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from uuid import UUID

import pytest

import asgs.commands as command_api
from asgs.application import AsgsApplication
from asgs.commands.bundle import plan_record_bundle
from asgs.commands.models import (
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordBundleCommand,
    RemoveEmbeddedById,
    ReplaceOperation,
    SetOperation,
    UpdateRecordCommand,
)
from asgs.commands.service import create_repo_path, plan_record_mutation
from asgs.core_records.mutation_policy import validate_generic_mutation
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext, ProjectManifest
from asgs.query.models import ReferenceGraph
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes


_TXN = "mcp-" + "a" * 64
_WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")


def _registry():  # type: ignore[no-untyped-def]
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _requirement_fields() -> dict[str, object]:
    return {
        "summary": "Strict planning",
        "description": "Validate planning records.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "Strict plans are checked.",
            "affected_users": ["maintainers"],
        },
        "user_stories": [
            {
                "story_id": "story.one",
                "actor": "maintainer",
                "situation": "planning",
                "action": "submits a plan",
                "expected_result": "safe validation",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.one",
                "description": "Plans have a path scope.",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        "must_not_happen": [],
        "must_not_change": [],
        "lifecycle_status": "active",
    }


def _loaded_requirement(record_id: str) -> LoadedRecord:
    return _loaded_core_record("Requirement", record_id, _requirement_fields())


def _loaded_core_record(
    record_type: str, record_id: str, fields: dict[str, object]
) -> LoadedRecord:
    registry = _registry()
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        1,
        _TXN,
        operation="create",
        new_schema_version=f"asgs-record/{record_type}/v1",
    )
    path = canonical_record_repo_path(".agent-state", record_type, record_id, data)
    return LoadedRecord(
        record_id,
        record_type,
        path,
        data,
        canonical_record_bytes(record_type, data, registry),
    )


def _opened(tmp_path: Path, records: dict[str, LoadedRecord]) -> AsgsApplication:
    root = tmp_path / "project"
    root.mkdir(parents=True)
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "core-mutation-policy",
            "state_root": ".agent-state",
            "engine_version": "0.2.0",
            "registry_revision": 2,
        }
    )
    return AsgsApplication(
        context=ProjectContext(
            root=root,
            state_root=root / ".agent-state",
            manifest_path=root / ".asgs.yaml",
            manifest=manifest,
        ),
        registry=_registry(),
        records=RecordSet(records),
        reference_graph=ReferenceGraph(nodes=(), edges=()),
    )


def test_remove_embedded_by_id_is_an_explicit_command_operation() -> None:
    operation = RemoveEmbeddedById(field="acceptance_criteria", embedded_id="criterion.old")

    assert operation.op == "remove_embedded_by_id"
    assert operation.field == "acceptance_criteria"
    assert operation.embedded_id == "criterion.old"


def test_remove_embedded_by_id_is_available_from_the_public_command_facade() -> None:
    assert command_api.RemoveEmbeddedById is RemoveEmbeddedById


def test_root_state_creation_uses_a_root_records_path(tmp_path: Path) -> None:
    root = tmp_path / "root-state-project"
    root.mkdir(parents=True)
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "root-state-policy",
            "state_root": ".",
            "engine_version": "0.2.0",
            "registry_revision": 2,
        }
    )
    opened = AsgsApplication(
        context=ProjectContext(
            root=root,
            state_root=root,
            manifest_path=root / ".asgs.yaml",
            manifest=manifest,
        ),
        registry=_registry(),
        records=RecordSet({}),
        reference_graph=ReferenceGraph(nodes=(), edges=()),
    )
    command = CreateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="root-state-path",
        record_type="Requirement",
        record_id="requirement.one",
        expected_revision=0,
        fields=_requirement_fields(),
    )

    assert create_repo_path(opened, command) == "records/requirements/requirement.one.yaml"


def _custom_v1_plan_registry():  # type: ignore[no-untyped-def]
    return load_registry_bytes(
        b"""version: 1\ntypes:\n  text:\n    kind: string\n""",
        b"""version: 1\nfields:\n  id: {type: text}\n  type: {type: text}\n  summary: {type: text}\n  status: {type: text}\nrecord_types:\n  Plan:\n    required: [id, type, summary, status]\n    optional: []\n""",
        repo_registry_root=".agent-state/registry",
    )


def _custom_v1_plan_record() -> LoadedRecord:
    registry = _custom_v1_plan_registry()
    data = with_record_meta(
        {"id": "plan.one", "type": "Plan", "summary": "Custom plan", "status": "draft"},
        1,
        _TXN,
        operation="create",
    )
    return LoadedRecord(
        "plan.one",
        "Plan",
        ".agent-state/records/Plan/plan.one.yaml",
        data,
        canonical_record_bytes("Plan", data, registry),
    )


def test_custom_v1_capitalized_plan_create_does_not_inherit_core_policy(tmp_path: Path) -> None:
    registry = _custom_v1_plan_registry()
    root = tmp_path / "v1-create"
    root.mkdir(parents=True)
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "custom-v1-create",
            "state_root": ".agent-state",
            "engine_version": "0.2.0",
            "registry_revision": 1,
        }
    )
    opened = AsgsApplication(
        context=ProjectContext(
            root=root,
            state_root=root / ".agent-state",
            manifest_path=root / ".asgs.yaml",
            manifest=manifest,
        ),
        registry=registry,
        records=RecordSet({}),
        reference_graph=ReferenceGraph(nodes=(), edges=()),
    )
    command = CreateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="custom-v1-plan-create",
        record_type="Plan",
        record_id="plan.one",
        expected_revision=0,
        fields={"summary": "Custom plan", "status": "draft"},
    )

    intent = plan_record_mutation(opened, command, _TXN)

    assert intent.repo_path == ".agent-state/records/Plan/plan.one.yaml"


def test_custom_v1_capitalized_plan_update_does_not_inherit_core_policy(tmp_path: Path) -> None:
    registry = _custom_v1_plan_registry()
    record = _custom_v1_plan_record()
    root = tmp_path / "v1-update"
    root.mkdir(parents=True)
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "custom-v1-update",
            "state_root": ".agent-state",
            "engine_version": "0.2.0",
            "registry_revision": 1,
        }
    )
    opened = AsgsApplication(
        context=ProjectContext(
            root=root,
            state_root=root / ".agent-state",
            manifest_path=root / ".asgs.yaml",
            manifest=manifest,
        ),
        registry=registry,
        records=RecordSet({record.record_id: record}),
        reference_graph=ReferenceGraph(nodes=(), edges=()),
    )
    command = UpdateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="custom-v1-plan-update",
        record_type="Plan",
        record_id="plan.one",
        expected_revision=1,
        operations=(SetOperation(field="summary", value="Updated custom plan"),),
    )

    intent = plan_record_mutation(opened, command, _TXN)

    assert intent.durable_data["summary"] == "Updated custom plan"


@pytest.mark.parametrize(
    ("record_type", "after", "required_command"),
    [
        ("Plan", {"execution_status": "not_started"}, "create_plan_with_stages"),
        ("PlanStage", {"status": "planned"}, "create_plan_with_stages"),
        ("TestEvidence", {}, "record_test_evidence"),
    ],
)
def test_generic_create_rejects_types_reserved_for_special_commands(
    record_type: str, after: dict[str, object], required_command: str
) -> None:
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="create",
            record_id="record.one",
            record_type=record_type,
            before=None,
            after={"id": "record.one", "type": record_type, **after},
            changed_fields=frozenset(after),
            explicit_embedded_removals=frozenset(),
        )

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details == {
        "record_id": "record.one",
        "field": "status"
        if record_type == "PlanStage"
        else "execution_status"
        if record_type == "Plan"
        else "type",
        "current": None,
        "requested": "planned"
        if record_type == "PlanStage"
        else "not_started"
        if record_type == "Plan"
        else "create",
        "required_command": required_command,
    }


def test_generic_update_cannot_change_task_status_or_silently_remove_a_story() -> None:
    before = {
        "id": "requirement.one",
        "type": "Requirement",
        "lifecycle_status": "active",
        "user_stories": [{"story_id": "story.old"}],
        "acceptance_criteria": [{"criterion_id": "criterion.one"}],
    }
    after = {**before, "user_stories": []}

    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="update",
            record_id="requirement.one",
            record_type="Requirement",
            before=before,
            after=after,
            changed_fields=frozenset({"user_stories"}),
            explicit_embedded_removals=frozenset(),
        )

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["field"] == "user_stories"
    assert caught.value.details["required_command"] == "remove_embedded_by_id"


def test_single_generic_plan_create_is_reserved_for_the_future_plan_bundle_service(
    tmp_path: Path,
) -> None:
    requirement = _loaded_requirement("requirement.one")
    command = CreateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="plan-generic-create",
        record_type="Plan",
        record_id="plan.one",
        expected_revision=0,
        fields={
            "summary": "Implement strict planning",
            "description": "Add the validation layer.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(_opened(tmp_path, {requirement.record_id: requirement}), command, _TXN)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "create_plan_with_stages"


def test_reserved_generic_policy_precedes_an_unrelated_reference_error(tmp_path: Path) -> None:
    command = CreateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="plan-policy-before-reference-check",
        record_type="Plan",
        record_id="plan.one",
        expected_revision=0,
        fields={
            "summary": "A reserved generic plan mutation",
            "description": "Policy must reject it before reference selection.",
            "requirement_ids": ["requirement.missing"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(_opened(tmp_path, {}), command, _TXN)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "create_plan_with_stages"


def test_single_create_rejects_windows_equivalent_canonical_core_path_collision(
    tmp_path: Path,
) -> None:
    existing = _loaded_requirement("Requirement.One")
    command = CreateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="case-collision",
        record_type="Requirement",
        record_id="requirement.one",
        expected_revision=0,
        fields=_requirement_fields(),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(_opened(tmp_path, {existing.record_id: existing}), command, _TXN)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {
        "record": ".agent-state/records/requirements/requirement.one.yaml"
    }


@pytest.mark.parametrize("record_type", ["Plan", "PlanStage"])
def test_generic_delete_keeps_plan_structure_for_dedicated_services(record_type: str) -> None:
    before = {
        "id": "record.one",
        "type": record_type,
        "execution_status": "not_started",
        "status": "planned",
    }

    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="delete",
            record_id="record.one",
            record_type=record_type,
            before=before,
            after=None,
            changed_fields=frozenset(),
            explicit_embedded_removals=frozenset(),
        )

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_bundle_allows_explicit_anchor_removal_only_when_its_final_state_retargets_consumers(
    tmp_path: Path,
) -> None:
    """The candidates are briefly incompatible, but the one final set is valid."""
    requirement_fields = _requirement_fields()
    requirement_fields["acceptance_criteria"] = [
        {
            "criterion_id": "criterion.old",
            "description": "The older criterion remains referenced before the bundle.",
            "verification_method": "module_test",
            "required_evidence_kinds": ["assertion_report"],
        },
        {
            "criterion_id": "criterion.new",
            "description": "The replacement criterion is explicitly introduced.",
            "verification_method": "module_test",
            "required_evidence_kinds": ["assertion_report"],
        },
    ]
    requirement = _loaded_core_record("Requirement", "requirement.one", requirement_fields)
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "Use the new criterion",
            "description": "Keep one bounded implementation plan.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _loaded_core_record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Update the implementation",
            "description": "Perform the one planned change.",
            "status": "planned",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    task = _loaded_core_record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Retarget the criterion",
            "description": "The task moves to the new criterion in the same atomic change.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/asgs/rules.py"],
                    "expected_after": "The task follows the new criterion.",
                }
            ],
            "completion_conditions": ["The focused tests pass."],
            "satisfies_criterion_ids": ["requirement.one#criterion.old"],
        },
    )
    opened = _opened(
        tmp_path,
        {item.record_id: item for item in (requirement, plan, stage, task)},
    )
    removal = UpdateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="retarget-criterion",
        record_type="Requirement",
        record_id="requirement.one",
        expected_revision=1,
        operations=(
            RemoveEmbeddedById(
                field="acceptance_criteria",
                embedded_id="criterion.old",
            ),
        ),
    )
    retarget = UpdateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="retarget-criterion",
        record_type="Task",
        record_id="task.one",
        expected_revision=1,
        operations=(
            ReplaceOperation(
                field="satisfies_criterion_ids",
                value=["requirement.one#criterion.new"],
            ),
        ),
    )

    valid_bundle = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="retarget-criterion",
        command_name="retarget-criterion-and-remove-old-anchor",
        commands=(removal, retarget),
    )
    intent = plan_record_bundle(opened, valid_bundle)

    assert tuple(item.record_id for item in intent.intents) == ("requirement.one", "task.one")
    assert intent.final_records.by_id["task.one"].data["satisfies_criterion_ids"] == (
        "requirement.one#criterion.new",
    )

    invalid_bundle = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="remove-criterion-only",
        command_name="remove-anchor-without-retargeting-consumer",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="remove-criterion-only",
                record_type="Requirement",
                record_id="requirement.one",
                expected_revision=1,
                operations=(
                    RemoveEmbeddedById(
                        field="acceptance_criteria",
                        embedded_id="criterion.old",
                    ),
                ),
            ),
        ),
    )
    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, invalid_bundle)

    assert caught.value.code is ErrorCode.REFERENCE_ANCHOR_MISSING


def test_bundle_can_remove_a_task_that_conflicts_with_new_requirement_protection(
    tmp_path: Path,
) -> None:
    requirement = _loaded_requirement("requirement.one")
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "Protect the implementation",
            "description": "Keep one bounded implementation plan.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _loaded_core_record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Protect the implementation",
            "description": "Perform the planned change.",
            "status": "planned",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    task = _loaded_core_record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Change protected code",
            "description": "This task must be removed by the final bundle.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/protected.py"],
                    "expected_after": "The protected code changes.",
                }
            ],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    restriction = {
        "rule_id": "rule.protected",
        "kind": "path",
        "path_rule": "src/protected.py",
        "description": "The protected implementation must not change.",
    }
    opened = _opened(
        tmp_path,
        {item.record_id: item for item in (requirement, plan, stage, task)},
    )
    protect_requirement = UpdateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="protect-and-delete-task",
        record_type="Requirement",
        record_id="requirement.one",
        expected_revision=1,
        operations=(SetOperation(field="must_not_change", value=[restriction]),),
    )
    delete_task = DeleteRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="protect-and-delete-task",
        record_type="Task",
        record_id="task.one",
        expected_revision=1,
    )

    intent = plan_record_bundle(
        opened,
        RecordBundleCommand(
            workspace_id=_WORKSPACE_ID,
            request_id="protect-and-delete-task",
            command_name="protect-path-and-delete-conflicting-task",
            commands=(protect_requirement, delete_task),
        ),
    )

    assert "task.one" not in intent.final_records.by_id
    assert tuple(item.record_id for item in intent.intents) == ("requirement.one", "task.one")


def test_requirement_rule_text_update_does_not_reject_a_preexisting_task_scope_conflict(
    tmp_path: Path,
) -> None:
    restriction = {
        "rule_id": "rule.protected",
        "kind": "path",
        "path_rule": "src/protected.py",
        "description": "The protected implementation must not change.",
    }
    requirement_fields = _requirement_fields()
    requirement_fields["must_not_change"] = [restriction]
    requirement = _loaded_core_record("Requirement", "requirement.one", requirement_fields)
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "Protect the implementation",
            "description": "Keep one bounded implementation plan.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _loaded_core_record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Protect the implementation",
            "description": "Perform the planned change.",
            "status": "planned",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    task = _loaded_core_record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Change protected code",
            "description": "This conflict predates the unrelated edit.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/protected.py"],
                    "expected_after": "The protected code changes.",
                }
            ],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    opened = _opened(
        tmp_path,
        {item.record_id: item for item in (requirement, plan, stage, task)},
    )

    updated_restriction = {
        **restriction,
        "description": "Clarify why the existing protected scope is important.",
    }
    intent = plan_record_bundle(
        opened,
        RecordBundleCommand(
            workspace_id=_WORKSPACE_ID,
            request_id="edit-requirement-rule-text",
            command_name="edit-requirement-rule-text",
            commands=(
                UpdateRecordCommand(
                    workspace_id=_WORKSPACE_ID,
                    request_id="edit-requirement-rule-text",
                    record_type="Requirement",
                    record_id="requirement.one",
                    expected_revision=1,
                    operations=(
                        SetOperation(field="must_not_change", value=[updated_restriction]),
                    ),
                ),
            ),
        ),
    )

    assert (
        intent.final_records.by_id["requirement.one"].data["must_not_change"][0]["description"]
        == updated_restriction["description"]
    )


@pytest.mark.parametrize(
    ("record_type", "record_id"),
    [
        ("Plan", "plan.one"),
        ("PlanStage", "stage.one"),
        ("Task", "task.one"),
    ],
)
def test_local_planning_text_update_does_not_reject_an_invalid_sibling_task(
    tmp_path: Path, record_type: str, record_id: str
) -> None:
    requirement = _loaded_requirement("requirement.one")
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "Keep planning narrow",
            "description": "The base plan description.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _loaded_core_record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Implement the plan",
            "description": "The base stage description.",
            "status": "planned",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    task = _loaded_core_record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Implement the local change",
            "description": "The base task description.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/local.py"],
                    "expected_after": "The local implementation changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    invalid_sibling = _loaded_core_record(
        "Task",
        "task.sibling",
        {
            "stage_id": "stage.one",
            "summary": "A hand-edited invalid task",
            "description": "This was invalid before the local update.",
            "status": "retired",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/sibling.py"],
                    "expected_after": "The sibling implementation changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    opened = _opened(
        tmp_path,
        {item.record_id: item for item in (requirement, plan, stage, task, invalid_sibling)},
    )

    intent = plan_record_mutation(
        opened,
        UpdateRecordCommand(
            workspace_id=_WORKSPACE_ID,
            request_id=f"update-local-{record_id}",
            record_type=record_type,
            record_id=record_id,
            expected_revision=1,
            operations=(SetOperation(field="description", value="Clarify only this record."),),
        ),
        "mcp-" + "b" * 64,
    )

    assert intent.record_id == record_id


def test_task_scope_update_rejects_an_invalid_parent_plan_scope(tmp_path: Path) -> None:
    requirement = _loaded_requirement("requirement.one")
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "A hand-edited plan",
            "description": "Its path grammar was already invalid.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/*.py"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _loaded_core_record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Implement the plan",
            "description": "The one stage.",
            "status": "planned",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    task = _loaded_core_record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Change one path",
            "description": "The current task.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/old.py"],
                    "expected_after": "The old path changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    opened = _opened(
        tmp_path,
        {item.record_id: item for item in (requirement, plan, stage, task)},
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(
            opened,
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="update-task-scope-under-invalid-plan",
                record_type="Task",
                record_id="task.one",
                expected_revision=1,
                operations=(
                    SetOperation(
                        field="planned_changes",
                        value=[
                            {
                                "operation": "modify",
                                "target_paths": ["src/new.py"],
                                "expected_after": "The new path changes.",
                            }
                        ],
                    ),
                ),
            ),
            "mcp-" + "c" * 64,
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["record_id"] == "plan.one"
    assert caught.value.details["reason"] == "invalid_path_rule"


def test_task_create_does_not_reject_an_invalid_sibling_task(tmp_path: Path) -> None:
    requirement = _loaded_requirement("requirement.one")
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "Keep the plan usable",
            "description": "The Plan itself is valid.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _loaded_core_record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Implement the plan",
            "description": "The one stage.",
            "status": "planned",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    invalid_sibling = _loaded_core_record(
        "Task",
        "task.sibling",
        {
            "stage_id": "stage.one",
            "summary": "A hand-edited invalid task",
            "description": "It was invalid before this new Task was created.",
            "status": "retired",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/sibling.py"],
                    "expected_after": "The sibling implementation changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    opened = _opened(
        tmp_path,
        {item.record_id: item for item in (requirement, plan, stage, invalid_sibling)},
    )

    intent = plan_record_mutation(
        opened,
        CreateRecordCommand(
            workspace_id=_WORKSPACE_ID,
            request_id="create-task-with-invalid-sibling",
            record_type="Task",
            record_id="task.new",
            expected_revision=0,
            fields={
                "stage_id": "stage.one",
                "summary": "Create the new local task",
                "description": "This Task does not depend on its invalid sibling.",
                "status": "planned",
                "completion_requirement": "required",
                "planned_changes": [
                    {
                        "operation": "modify",
                        "target_paths": ["src/new.py"],
                        "expected_after": "The new implementation changes.",
                    }
                ],
                "completion_conditions": ["Focused tests pass."],
            },
        ),
        "mcp-" + "d" * 64,
    )

    assert intent.record_id == "task.new"


def test_plan_scope_expansion_does_not_reject_an_invalid_sibling_task(tmp_path: Path) -> None:
    requirement = _loaded_requirement("requirement.one")
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "Expand a valid scope",
            "description": "The original scope contains both Tasks.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _loaded_core_record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Implement the plan",
            "description": "The one stage.",
            "status": "planned",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    valid_task = _loaded_core_record(
        "Task",
        "task.valid",
        {
            "stage_id": "stage.one",
            "summary": "A valid task",
            "description": "Its planned change remains in the expanded scope.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/valid.py"],
                    "expected_after": "The valid implementation changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    invalid_sibling = _loaded_core_record(
        "Task",
        "task.sibling",
        {
            "stage_id": "stage.one",
            "summary": "A hand-edited invalid task",
            "description": "Its status was invalid before the scope expansion.",
            "status": "retired",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/sibling.py"],
                    "expected_after": "The sibling implementation changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    opened = _opened(
        tmp_path,
        {item.record_id: item for item in (requirement, plan, stage, valid_task, invalid_sibling)},
    )

    intent = plan_record_mutation(
        opened,
        UpdateRecordCommand(
            workspace_id=_WORKSPACE_ID,
            request_id="expand-plan-scope-with-invalid-sibling",
            record_type="Plan",
            record_id="plan.one",
            expected_revision=1,
            operations=(SetOperation(field="included_paths", value=["**"]),),
        ),
        "mcp-" + "e" * 64,
    )

    assert intent.durable_data["included_paths"] == ("**",)


def test_task_scope_update_rejects_an_invalid_requirement_protection_scope(
    tmp_path: Path,
) -> None:
    requirement_fields = _requirement_fields()
    requirement_fields["must_not_change"] = [
        {
            "rule_id": "rule.invalid",
            "kind": "path",
            "path_rule": "src/*.py",
            "description": "This old protection scope has invalid grammar.",
        }
    ]
    requirement = _loaded_core_record("Requirement", "requirement.one", requirement_fields)
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "A valid plan",
            "description": "Only its Requirement protection scope is invalid.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _loaded_core_record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Implement the plan",
            "description": "The one stage.",
            "status": "planned",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    task = _loaded_core_record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Change one path",
            "description": "The current task.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/old.py"],
                    "expected_after": "The old path changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    opened = _opened(
        tmp_path,
        {item.record_id: item for item in (requirement, plan, stage, task)},
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(
            opened,
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="update-task-scope-under-invalid-requirement",
                record_type="Task",
                record_id="task.one",
                expected_revision=1,
                operations=(
                    SetOperation(
                        field="planned_changes",
                        value=[
                            {
                                "operation": "modify",
                                "target_paths": ["src/new.py"],
                                "expected_after": "The new path changes.",
                            }
                        ],
                    ),
                ),
            ),
            "mcp-" + "f" * 64,
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["record_id"] == "requirement.one"
    assert caught.value.details["reason"] == "invalid_path_rule"

    # A Plan scope edit has the same prerequisite: its final Requirement
    # protection scopes must be parseable before its child Tasks can be
    # re-evaluated against that scope.
    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(
            opened,
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="update-plan-scope-under-invalid-requirement",
                record_type="Plan",
                record_id="plan.one",
                expected_revision=1,
                operations=(SetOperation(field="included_paths", value=["**"]),),
            ),
            "mcp-" + "0" * 64,
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["record_id"] == "requirement.one"
    assert caught.value.details["reason"] == "invalid_path_rule"


def test_lifecycle_update_still_allows_the_contract_mock_digest_rebind() -> None:
    """The 5-tuple lifecycle form must not regress the contract mock digest."""
    before = {
        "id": "contract.one",
        "type": "HttpContract",
        "status": "provisional",
        "mock_contract_digest": "sha256:" + "b" * 64,
    }
    after = {**before, "status": "active", "mock_contract_digest": "sha256:" + "c" * 64}

    validate_generic_mutation(
        operation="update",
        record_id="contract.one",
        record_type="HttpContract",
        before=before,
        after=after,
        changed_fields=frozenset({"status", "mock_contract_digest"}),
        explicit_embedded_removals=frozenset(),
        command_name="activate_contract",
    )  # must not raise


# -- cancellation bundle shapes (Task 4) -------------------------------------


def _cancellation_graph() -> dict[str, LoadedRecord]:
    """Requirement + Plan(active) + two active stages + two planned tasks."""
    requirement = _loaded_core_record("Requirement", "requirement.one", _requirement_fields())
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "Cancellation shape plan",
            "description": "The bundle shapes are pinned.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "active",
        },
    )
    stage_one = _loaded_core_record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Stage one",
            "description": "The first active stage.",
            "status": "active",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    stage_two = _loaded_core_record(
        "PlanStage",
        "stage.two",
        {
            "plan_id": "plan.one",
            "ordinal": 2,
            "summary": "Stage two",
            "description": "The second active stage.",
            "status": "active",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    task_one = _loaded_core_record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Task one",
            "description": "The first planned task.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/one.py"],
                    "expected_after": "The first implementation changes.",
                }
            ],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    task_two = _loaded_core_record(
        "Task",
        "task.two",
        {
            "stage_id": "stage.one",
            "summary": "Task two",
            "description": "The second planned task.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/two.py"],
                    "expected_after": "The second implementation changes.",
                }
            ],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    return {
        item.record_id: item
        for item in (requirement, plan, stage_one, stage_two, task_one, task_two)
    }


def _cancellation_bundle(
    request_id: str,
    *,
    members: tuple[tuple[str, str], ...] = (("stage.one", "PlanStage"), ("task.one", "Task")),
    plan_operations: tuple[SetOperation, ...] = (
        SetOperation(field="execution_status", value="cancelled"),
    ),
    plan_revision: int = 1,
) -> RecordBundleCommand:
    commands = [
        UpdateRecordCommand(
            workspace_id=_WORKSPACE_ID,
            request_id=request_id,
            record_type="Plan",
            record_id="plan.one",
            expected_revision=plan_revision,
            operations=plan_operations,
        )
    ]
    for record_id, record_type in members:
        commands.append(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id=request_id,
                record_type=record_type,
                record_id=record_id,
                expected_revision=1,
                operations=(SetOperation(field="status", value="cancelled"),),
            )
        )
    return RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id=request_id,
        command_name="cancel_plan",
        commands=tuple(commands),
    )


def test_cancellation_bundle_accepts_plan_plus_incomplete_members(tmp_path: Path) -> None:
    records = _cancellation_graph()
    intent = plan_record_bundle(
        _opened(tmp_path, records),
        _cancellation_bundle(
            "cancel-shape-valid",
            members=(
                ("stage.one", "PlanStage"),
                ("stage.two", "PlanStage"),
                ("task.one", "Task"),
                ("task.two", "Task"),
            ),
        ),
    )

    assert intent.command_name == "cancel_plan"
    final = intent.final_records
    assert final.by_id["plan.one"].data["execution_status"] == "cancelled"
    assert final.by_id["stage.one"].data["status"] == "cancelled"
    assert final.by_id["stage.two"].data["status"] == "cancelled"
    assert final.by_id["task.one"].data["status"] == "cancelled"
    assert final.by_id["task.two"].data["status"] == "cancelled"


def test_cancellation_bundle_rejects_a_missing_plan_update(tmp_path: Path) -> None:
    records = _cancellation_graph()
    bundle = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="cancel-shape-no-plan",
        command_name="cancel_plan",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="cancel-shape-no-plan",
                record_type="PlanStage",
                record_id="stage.one",
                expected_revision=1,
                operations=(SetOperation(field="status", value="cancelled"),),
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(_opened(tmp_path, records), bundle)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_cancellation_bundle_rejects_a_third_kind_of_change(tmp_path: Path) -> None:
    records = _cancellation_graph()
    bundle = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="cancel-shape-extra",
        command_name="cancel_plan",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="cancel-shape-extra",
                record_type="Plan",
                record_id="plan.one",
                expected_revision=1,
                operations=(SetOperation(field="execution_status", value="cancelled"),),
            ),
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="cancel-shape-extra",
                record_type="PlanStage",
                record_id="stage.one",
                expected_revision=1,
                operations=(SetOperation(field="status", value="cancelled"),),
            ),
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="cancel-shape-extra",
                record_type="Requirement",
                record_id="requirement.one",
                expected_revision=1,
                operations=(SetOperation(field="lifecycle_status", value="retired"),),
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(_opened(tmp_path, records), bundle)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_cancellation_bundle_rejects_a_completed_member(tmp_path: Path) -> None:
    records = _cancellation_graph()
    completed_stage = _loaded_core_record(
        "PlanStage",
        "stage.done",
        {
            "plan_id": "plan.one",
            "ordinal": 3,
            "summary": "Stage done",
            "description": "Already completed.",
            "status": "completed",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    records = {**records, completed_stage.record_id: completed_stage}
    bundle = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="cancel-shape-completed-member",
        command_name="cancel_plan",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="cancel-shape-completed-member",
                record_type="Plan",
                record_id="plan.one",
                expected_revision=1,
                operations=(SetOperation(field="execution_status", value="cancelled"),),
            ),
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="cancel-shape-completed-member",
                record_type="PlanStage",
                record_id="stage.done",
                expected_revision=1,
                operations=(SetOperation(field="status", value="cancelled"),),
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(_opened(tmp_path, records), bundle)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_cancellation_bundle_rejects_a_member_from_another_plan(tmp_path: Path) -> None:
    records = _cancellation_graph()
    other_plan = _loaded_core_record(
        "Plan",
        "plan.other",
        {
            "summary": "The other plan",
            "description": "Owns the foreign stage.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    foreign_stage = _loaded_core_record(
        "PlanStage",
        "stage.foreign",
        {
            "plan_id": "plan.other",
            "ordinal": 1,
            "summary": "Foreign stage",
            "description": "Belongs to another plan.",
            "status": "active",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The focused tests pass."],
        },
    )
    records = {**records, other_plan.record_id: other_plan, foreign_stage.record_id: foreign_stage}
    bundle = _cancellation_bundle(
        "cancel-shape-foreign-member",
        members=(("stage.foreign", "PlanStage"),),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(_opened(tmp_path, records), bundle)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_cancellation_bundle_rejects_an_uncovered_incomplete_member(
    tmp_path: Path,
) -> None:
    records = _cancellation_graph()
    # The bundle cancels the Plan but leaves stage.two active in the final set.
    bundle = _cancellation_bundle("cancel-shape-uncovered", members=())

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(_opened(tmp_path, records), bundle)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_cancellation_bundle_rejects_extra_plan_fields(tmp_path: Path) -> None:
    records = _cancellation_graph()
    bundle = _cancellation_bundle(
        "cancel-shape-extra-plan-field",
        plan_operations=(
            SetOperation(field="execution_status", value="cancelled"),
            SetOperation(field="summary", value="Cancelled summary"),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(_opened(tmp_path, records), bundle)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


# -- recovery start bundle shapes (spec lines 571/641/1098) ------------------


def _recovery_mutation(
    *,
    command: str,
    record_type: str,
    source: str,
    target: str,
    changed_fields: tuple[str, ...] = (),
    before_extra: dict[str, object] | None = None,
    after_extra: dict[str, object] | None = None,
) -> None:
    """Run ``validate_generic_mutation`` for one manually assembled bundle update."""
    record_id = f"{record_type.lower()}.one"
    before: dict[str, object] = {"id": record_id, "type": record_type, "status": source}
    after: dict[str, object] = {"id": record_id, "type": record_type, "status": target}
    before.update(before_extra or {})
    after.update(after_extra or {})
    validate_generic_mutation(
        operation="update",
        record_id=record_id,
        record_type=record_type,
        before=before,
        after=after,
        changed_fields=frozenset({"status", *changed_fields}),
        explicit_embedded_removals=frozenset(),
        command_name=command,
    )


def _assert_recovery_rejected(
    *,
    command: str,
    record_type: str,
    source: str,
    target: str,
    changed_fields: tuple[str, ...],
    before_extra: dict[str, object] | None = None,
    after_extra: dict[str, object] | None = None,
) -> None:
    record_id = f"{record_type.lower()}.one"
    before: dict[str, object] = {"id": record_id, "type": record_type, "status": source}
    after: dict[str, object] = {"id": record_id, "type": record_type, "status": target}
    before.update(before_extra or {})
    after.update(after_extra or {})
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="update",
            record_id=record_id,
            record_type=record_type,
            before=before,
            after=after,
            changed_fields=frozenset({"status", *changed_fields}),
            explicit_embedded_removals=frozenset(),
            command_name=command,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == command


def test_recovery_bundle_accepts_a_blocked_stage_start() -> None:
    """blocked → active with ``blocked_reason`` cleared is the authorized shape."""
    _recovery_mutation(
        command="start_stage",
        record_type="PlanStage",
        source="blocked",
        target="active",
        changed_fields=("blocked_reason",),
        before_extra={"blocked_reason": "Infrastructure outage."},
        after_extra={"blocked_reason": None},
    )


def test_recovery_bundle_accepts_a_rework_required_task_start() -> None:
    _recovery_mutation(
        command="start_task",
        record_type="Task",
        source="rework_required",
        target="active",
        changed_fields=("rework_reason",),
        before_extra={"rework_reason": "The focused test is flaky."},
        after_extra={"rework_reason": None},
    )


@pytest.mark.parametrize(
    ("command", "record_type"),
    [("start_stage", "PlanStage"), ("start_task", "Task")],
)
def test_recovery_bundle_rejects_a_missing_status_set(command: str, record_type: str) -> None:
    """A bundle that only clears the reason without the status set is rejected."""
    record_id = f"{record_type.lower()}.one"
    before: dict[str, object] = {
        "id": record_id,
        "type": record_type,
        "status": "blocked",
        "blocked_reason": "Infrastructure outage.",
    }
    after: dict[str, object] = {
        "id": record_id,
        "type": record_type,
        "status": "blocked",
        "blocked_reason": None,
    }
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="update",
            record_id=record_id,
            record_type=record_type,
            before=before,
            after=after,
            changed_fields=frozenset({"blocked_reason"}),
            explicit_embedded_removals=frozenset(),
            command_name=command,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == command


@pytest.mark.parametrize(
    ("command", "record_type", "source", "cleared", "foreign"),
    [
        ("start_stage", "PlanStage", "blocked", "blocked_reason", "rework_reason"),
        ("start_stage", "PlanStage", "rework_required", "rework_reason", "blocked_reason"),
        ("start_task", "Task", "blocked", "blocked_reason", "rework_reason"),
        ("start_task", "Task", "rework_required", "rework_reason", "blocked_reason"),
    ],
)
def test_recovery_bundle_rejects_a_reason_field_outside_the_before_state(
    command: str, record_type: str, source: str, cleared: str, foreign: str
) -> None:
    """A recovery may clear only the reason its before state actually carries."""
    _recovery_mutation(
        command=command,
        record_type=record_type,
        source=source,
        target="active",
        changed_fields=(cleared,),
        before_extra={cleared: "Before reason."},
        after_extra={cleared: None},
    )
    _assert_recovery_rejected(
        command=command,
        record_type=record_type,
        source=source,
        target="active",
        changed_fields=(foreign,),
        before_extra={foreign: "Before reason."},
        after_extra={foreign: None},
    )


@pytest.mark.parametrize(
    ("command", "record_type", "source", "cleared"),
    [
        ("start_stage", "PlanStage", "blocked", "blocked_reason"),
        ("start_stage", "PlanStage", "rework_required", "rework_reason"),
        ("start_task", "Task", "blocked", "blocked_reason"),
        ("start_task", "Task", "rework_required", "rework_reason"),
    ],
)
def test_recovery_bundle_rejects_clearing_both_reasons_at_once(
    command: str, record_type: str, source: str, cleared: str
) -> None:
    foreign = "rework_reason" if cleared == "blocked_reason" else "blocked_reason"
    _assert_recovery_rejected(
        command=command,
        record_type=record_type,
        source=source,
        target="active",
        changed_fields=(cleared, foreign),
        before_extra={cleared: "Before reason.", foreign: "Before reason."},
        after_extra={cleared: None, foreign: None},
    )


@pytest.mark.parametrize(
    ("command", "record_type", "source", "cleared"),
    [
        ("start_stage", "PlanStage", "blocked", "blocked_reason"),
        ("start_task", "Task", "rework_required", "rework_reason"),
    ],
)
def test_recovery_bundle_rejects_a_non_none_reason_after_value(
    command: str, record_type: str, source: str, cleared: str
) -> None:
    """The after value of the cleared reason must be None, never a new value."""
    _assert_recovery_rejected(
        command=command,
        record_type=record_type,
        source=source,
        target="active",
        changed_fields=(cleared,),
        before_extra={cleared: "Before reason."},
        after_extra={cleared: "Still present."},
    )


def test_recovery_bundle_rejects_carrying_an_unrelated_field() -> None:
    _assert_recovery_rejected(
        command="start_task",
        record_type="Task",
        source="blocked",
        target="active",
        changed_fields=("blocked_reason", "summary"),
        before_extra={"blocked_reason": "Blocked.", "summary": "Before"},
        after_extra={"blocked_reason": None, "summary": "After"},
    )
