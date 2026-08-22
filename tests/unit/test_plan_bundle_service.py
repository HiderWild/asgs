"""Plan and PlanStage structural actions are one bounded v3 record bundle."""

from __future__ import annotations

from importlib.resources import files
import json
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from asgs.application import AsgsApplication
from asgs.commands import (
    AppendOperation,
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordBundleCommand,
    SetOperation,
    UpdateRecordCommand,
    plan_record_bundle,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.plans.commands import (
    AddPlanStageCommand,
    CreatePlanWithStagesCommand,
    DeletePlanStageCommand,
    DeletePlanWithStagesCommand,
    PlanBundleAction,
    PlanDraft,
    PlanStageDraft,
    PlanStageRevision,
    PlanStageStructureUpdate,
    UpdatePlanStructureCommand,
)
from asgs.plans.service import (
    add_plan_stage,
    create_plan_with_stages,
    delete_plan_stage,
    delete_plan_with_stages,
    update_plan_structure,
)
from asgs.core_records.models import is_core_record_type
from asgs.project import ProjectContext, ProjectManifest
from asgs.query import ReferenceGraph
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes
from asgs.workspaces import WorkspaceCatalog


_TXN = "mcp-" + "a" * 64
_WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")


def _registry():  # type: ignore[no-untyped-def]
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _record(record_type: str, record_id: str, fields: dict[str, object]) -> LoadedRecord:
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


def _requirement() -> LoadedRecord:
    return _record(
        "Requirement",
        "requirement.one",
        {
            "summary": "Plan a bounded change",
            "description": "The Plan must use one approved Requirement.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Create a Plan atomically with its stages.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.one",
                    "actor": "maintainer",
                    "situation": "a change needs preparation",
                    "action": "creates a plan",
                    "expected_result": "the stages are structurally valid",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.one",
                    "description": "The Plan has a valid stage graph.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
    )


def _plan() -> LoadedRecord:
    return _record(
        "Plan",
        "plan.one",
        {
            "summary": "Create a structured plan",
            "description": "The plan begins with two ordered stages.",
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


def _stage(
    stage_id: str,
    ordinal: int,
    dependencies: list[str] | None = None,
) -> LoadedRecord:
    return _record(
        "PlanStage",
        stage_id,
        {
            "plan_id": "plan.one",
            "ordinal": ordinal,
            "summary": f"Stage {stage_id}",
            "description": f"Perform the work assigned to {stage_id}.",
            "status": "planned",
            "depends_on_stage_ids": [] if dependencies is None else dependencies,
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The focused tests pass."],
        },
    )


def _task(stage_id: str) -> LoadedRecord:
    return _record(
        "Task",
        "task.one",
        {
            "stage_id": stage_id,
            "summary": "Make a bounded change",
            "description": "The task deliberately owns one PlanStage reference.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/asgs/plans.py"],
                    "expected_after": "The Plan service is updated.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )


def _test_case() -> LoadedRecord:
    return _record(
        "ModuleTestCase",
        "moduletestcase.one",
        {
            "summary": "Stage result gate test",
            "purpose": "Produce evidence for a StageResult fixture.",
            "definition_status": "active",
            "verifies_criterion_ids": ["requirement.one#criterion.one"],
            "required_platforms": ["windows"],
            "required_evidence_kinds": ["assertion_report"],
            "target_module_id": "asgs.plan",
            "inputs": ["a completing stage"],
            "expected_outputs": ["a passing focused test"],
            "setup": ["seed the fixture"],
            "fixtures": ["tests/fixtures/plan.yaml"],
            "assertions": ["the focused test passes"],
            "cleanup": ["remove artifacts"],
        },
    )


def _binding() -> LoadedRecord:
    return _record(
        "TestBinding",
        "testbinding.one",
        {
            "test_case_id": "moduletestcase.one",
            "test_method": "framework_test",
            "paths": ["tests/test_plan.py"],
            "supported_platforms": ["windows"],
            "artifact_role": "source_test",
            "covers_step_ids": [],
            "produces_evidence_kinds": ["assertion_report"],
        },
    )


def _evidence() -> LoadedRecord:
    return _record(
        "TestEvidence",
        "evidence.one",
        {
            "test_case_id": "moduletestcase.one",
            "test_binding_id": "testbinding.one",
            "test_case_definition_digest": "sha256:" + "1" * 64,
            "test_binding_definition_digest": "sha256:" + "2" * 64,
            "tested_commit": "a" * 40,
            "tested_tree_digest": "sha256:" + "3" * 64,
            "outcome": "passed",
            "evidence_kind": "assertion_report",
            "observed_at": "2026-08-12T00:00:00Z",
        },
    )


def _system_record(record_type: str, record_id: str, fields: dict[str, object]) -> LoadedRecord:
    data: dict[str, object] = {"id": record_id, "type": record_type, **fields}
    registry = _registry()
    if is_core_record_type(record_type):
        # Core result types are now strict records: build them with the same
        # metadata and canonical path the completion service would produce.
        data = with_record_meta(
            data,
            1,
            _TXN,
            operation="create",
            new_schema_version=f"asgs-record/{record_type}/v1",
        )
        repo_path = canonical_record_repo_path(".agent-state", record_type, record_id, data)
        raw_bytes = canonical_record_bytes(record_type, data, registry)
    else:
        repo_path = f".agent-state/records/system/{record_id}.yaml"
        raw_bytes = b""
    return LoadedRecord(record_id, record_type, repo_path, data, raw_bytes)


def _opened(tmp_path: Path, *records: LoadedRecord) -> AsgsApplication:
    root = tmp_path / "project"
    root.mkdir()
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "plan-bundle-service",
            "state_root": ".agent-state",
            "engine_version": "0.2.0",
            "registry_revision": 2,
        }
    )
    return AsgsApplication(
        context=ProjectContext(root, root / ".agent-state", root / ".asgs.yaml", manifest),
        registry=_registry(),
        records=RecordSet({record.record_id: record for record in records}),
        reference_graph=ReferenceGraph(nodes=(), edges=()),
    )


def _plan_draft() -> PlanDraft:
    return PlanDraft(
        plan_id="plan.one",
        summary="Create a structured plan",
        description="The plan begins with two ordered stages.",
        requirement_ids=("requirement.one",),
        included_components=(),
        included_paths=("src/**",),
        included_behaviors=(),
        excluded_components=(),
        excluded_paths=(),
        excluded_behaviors=(),
    )


def _stage_draft(
    stage_id: str,
    ordinal: int,
    dependencies: tuple[str, ...] = (),
) -> PlanStageDraft:
    return PlanStageDraft(
        stage_id=stage_id,
        ordinal=ordinal,
        summary=f"Stage {stage_id}",
        description=f"Perform the work assigned to {stage_id}.",
        depends_on_stage_ids=dependencies,
        entry_conditions=(),
        expected_results=(),
        completion_conditions=("The focused tests pass.",),
    )


def _capture_commit(monkeypatch: pytest.MonkeyPatch, opened: AsgsApplication):
    from asgs.plans import service

    captured: list[RecordBundleCommand] = []
    sentinel = object()
    monkeypatch.setattr(service.AsgsApplication, "open", classmethod(lambda _cls, _root: opened))

    def _capture(_context, _catalog, command, **kwargs):  # type: ignore[no-untyped-def]
        preflight = kwargs.get("preflight")
        assert callable(preflight)
        preflight(opened)
        captured.append(command)
        return sentinel

    monkeypatch.setattr(service, "commit_mcp_record_bundle", _capture)
    return captured, sentinel


def test_plan_bundle_action_is_a_closed_json_tagged_union() -> None:
    payload = {
        "action": "delete_plan_stage",
        "workspace_id": str(_WORKSPACE_ID),
        "request_id": "typed-union",
        "plan_id": "plan.one",
        "stage_id": "stage.one",
        "expected_revision": 1,
    }

    parsed = TypeAdapter(PlanBundleAction).validate_json(json.dumps(payload))
    assert type(parsed) is DeletePlanStageCommand
    with pytest.raises(ValueError):
        TypeAdapter(PlanBundleAction).validate_json(json.dumps({**payload, "mutations": []}))


def test_create_plan_with_stages_emits_one_named_valid_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(tmp_path, _requirement())
    captured, sentinel = _capture_commit(monkeypatch, opened)
    command = CreatePlanWithStagesCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="create-plan",
        plan=_plan_draft(),
        stages=(
            _stage_draft("stage.design", 1),
            _stage_draft("stage.implement", 2, ("stage.design",)),
        ),
    )

    result = create_plan_with_stages(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        command,
    )

    assert result is sentinel
    assert len(captured) == 1
    bundle = captured[0]
    assert bundle.command_name == "create_plan_with_stages"
    assert tuple(type(item).__name__ for item in bundle.commands) == (
        "CreateRecordCommand",
        "CreateRecordCommand",
        "CreateRecordCommand",
    )
    assert tuple(item.record_id for item in bundle.commands) == (
        "plan.one",
        "stage.design",
        "stage.implement",
    )
    assert bundle.commands[0].fields["execution_status"] == "not_started"
    assert bundle.commands[1].fields["plan_id"] == "plan.one"
    assert bundle.commands[1].fields["status"] == "planned"
    assert bundle.commands[2].fields["depends_on_stage_ids"] == ("stage.design",)

    final = plan_record_bundle(opened, bundle).final_records
    assert set(final.by_id) == {"requirement.one", "plan.one", "stage.design", "stage.implement"}


def test_plan_structure_service_revalidates_model_copy_before_any_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(tmp_path, _requirement())
    captured, _sentinel = _capture_commit(monkeypatch, opened)
    command = CreatePlanWithStagesCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="copy-boundary",
        plan=_plan_draft(),
        stages=(_stage_draft("stage.one", 1),),
    ).model_copy(update={"stages": ()})

    with pytest.raises(ValueError):
        create_plan_with_stages(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            command,
        )

    assert captured == []


def test_add_plan_stage_emits_one_create_without_rewriting_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(tmp_path, _requirement(), _plan(), _stage("stage.one", 1))
    captured, sentinel = _capture_commit(monkeypatch, opened)
    command = AddPlanStageCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="add-stage",
        plan_id="plan.one",
        stage=_stage_draft("stage.two", 2, ("stage.one",)),
    )

    result = add_plan_stage(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        command,
    )

    assert result is sentinel
    assert len(captured) == 1
    bundle = captured[0]
    assert bundle.command_name == "add_plan_stage"
    assert len(bundle.commands) == 1
    stage = bundle.commands[0]
    assert stage.record_type == "PlanStage"
    assert stage.record_id == "stage.two"
    assert stage.fields["plan_id"] == "plan.one"
    assert plan_record_bundle(opened, bundle).final_records.by_id["stage.two"].data["ordinal"] == 2


def test_add_plan_stage_cannot_expand_a_plan_beyond_fifteen_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stages = tuple(_stage(f"stage.{ordinal:02}", ordinal) for ordinal in range(1, 16))
    opened = _opened(tmp_path, _requirement(), _plan(), *stages)
    captured, sentinel = _capture_commit(monkeypatch, opened)
    command = AddPlanStageCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="sixteenth-stage",
        plan_id="plan.one",
        stage=_stage_draft("stage.16", 16),
    )

    assert (
        add_plan_stage(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            command,
        )
        is sentinel
    )
    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, captured[0])

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {
        "record_id": "plan.one",
        "reason": "plan_stage_count",
        "stage_count": 16,
    }


def test_update_plan_structure_uses_one_after_state_bundle_for_a_reorder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _stage("stage.two", 2, ["stage.one"]),
    )
    captured, sentinel = _capture_commit(monkeypatch, opened)
    command = UpdatePlanStructureCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="reorder-stages",
        plan_id="plan.one",
        stage_updates=(
            PlanStageStructureUpdate(
                stage_id="stage.one",
                expected_revision=1,
                ordinal=2,
                depends_on_stage_ids=("stage.two",),
            ),
            PlanStageStructureUpdate(
                stage_id="stage.two",
                expected_revision=1,
                ordinal=1,
                depends_on_stage_ids=(),
            ),
        ),
    )

    result = update_plan_structure(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        command,
    )

    assert result is sentinel
    bundle = captured[0]
    assert bundle.command_name == "update_plan_structure"
    assert tuple(type(item) for item in bundle.commands) == (
        UpdateRecordCommand,
        UpdateRecordCommand,
    )
    assert all(
        tuple(operation.field for operation in item.operations)
        == ("ordinal", "depends_on_stage_ids")
        for item in bundle.commands
    )
    final = plan_record_bundle(opened, bundle).final_records
    assert final.by_id["stage.one"].data["ordinal"] == 2
    assert final.by_id["stage.two"].data["depends_on_stage_ids"] == ()


def test_update_plan_structure_rejects_a_cycle_in_the_after_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _stage("stage.two", 2, ["stage.one"]),
    )
    captured, sentinel = _capture_commit(monkeypatch, opened)
    command = UpdatePlanStructureCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="cycle-after-state",
        plan_id="plan.one",
        stage_updates=(
            PlanStageStructureUpdate(
                stage_id="stage.one",
                expected_revision=1,
                ordinal=1,
                depends_on_stage_ids=("stage.two",),
            ),
        ),
    )

    assert (
        update_plan_structure(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            command,
        )
        is sentinel
    )
    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, captured[0])

    assert caught.value.code is ErrorCode.DEPENDENCY_CYCLE
    assert caught.value.details == {
        "plan_id": "plan.one",
        "reason": "cycle",
        "stage_ids": ("stage.one", "stage.two"),
    }


def test_named_plan_structure_actions_cannot_be_spoofed_as_generic_bundles(
    tmp_path: Path,
) -> None:
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
    )
    malformed_create = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="spoof-create",
        command_name="create_plan_with_stages",
        commands=(
            CreateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="spoof-create",
                record_type="Plan",
                record_id="plan.spoofed",
                expected_revision=0,
                fields={
                    "summary": "Missing stages",
                    "description": "A reserved name cannot permit generic creation.",
                    "requirement_ids": ["requirement.one"],
                    "included_components": [],
                    "included_paths": ["src/**"],
                    "included_behaviors": [],
                    "excluded_components": [],
                    "excluded_paths": [],
                    "excluded_behaviors": [],
                    "execution_status": "not_started",
                },
            ),
        ),
    )
    malformed_update = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="spoof-update",
        command_name="update_plan_structure",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="spoof-update",
                record_type="PlanStage",
                record_id="stage.one",
                expected_revision=1,
                operations=(SetOperation(field="ordinal", value=2),),
            ),
        ),
    )

    for bundle in (malformed_create, malformed_update):
        with pytest.raises(AsgsError) as caught:
            plan_record_bundle(opened, bundle)
        assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
        assert caught.value.details["field"] == "command_name"


@pytest.mark.parametrize(
    ("command_name", "commands"),
    [
        (
            "create_plan_with_stages",
            lambda: (
                CreateRecordCommand(
                    workspace_id=_WORKSPACE_ID,
                    request_id="oversized-plan-payload",
                    record_type="Plan",
                    record_id="plan.oversized",
                    expected_revision=0,
                    fields={
                        "summary": "Reject an oversized Plan payload",
                        "description": "The named action must preserve PlanDraft bounds.",
                        "requirement_ids": ["requirement.one"],
                        "included_components": [f"component.{index}" for index in range(101)],
                        "included_paths": ["src/**"],
                        "included_behaviors": [],
                        "excluded_components": [],
                        "excluded_paths": [],
                        "excluded_behaviors": [],
                        "execution_status": "not_started",
                    },
                ),
                CreateRecordCommand(
                    workspace_id=_WORKSPACE_ID,
                    request_id="oversized-plan-payload",
                    record_type="PlanStage",
                    record_id="stage.oversized-plan",
                    expected_revision=0,
                    fields={
                        "plan_id": "plan.oversized",
                        "ordinal": 1,
                        "summary": "One valid stage",
                        "description": "The oversized Plan list is the only invalid action payload.",
                        "status": "planned",
                        "depends_on_stage_ids": [],
                        "entry_conditions": [],
                        "expected_results": [],
                        "completion_conditions": ["The focused tests pass."],
                    },
                ),
            ),
        ),
        (
            "add_plan_stage",
            lambda: (
                CreateRecordCommand(
                    workspace_id=_WORKSPACE_ID,
                    request_id="oversized-stage-payload",
                    record_type="PlanStage",
                    record_id="stage.oversized-stage",
                    expected_revision=0,
                    fields={
                        "plan_id": "plan.one",
                        "ordinal": 2,
                        "summary": "Reject an oversized Stage payload",
                        "description": "The named action must preserve PlanStageDraft bounds.",
                        "status": "planned",
                        "depends_on_stage_ids": [],
                        "entry_conditions": [f"Condition {index}" for index in range(101)],
                        "expected_results": [],
                        "completion_conditions": ["The focused tests pass."],
                    },
                ),
            ),
        ),
    ],
    ids=["plan-list", "stage-list"],
)
def test_named_plan_structure_actions_preserve_typed_payload_list_bounds(
    tmp_path: Path,
    command_name: str,
    commands,
) -> None:
    """Raw named bundles cannot bypass the public Plan action DTO limits."""
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
    )
    request_id = (
        "oversized-plan-payload"
        if command_name == "create_plan_with_stages"
        else "oversized-stage-payload"
    )
    malformed = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id=request_id,
        command_name=command_name,
        commands=commands(),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, malformed)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["field"] == "command_name"


def test_update_plan_structure_requires_complete_set_replacements(
    tmp_path: Path,
) -> None:
    """The reserved action cannot smuggle a partial list mutation through v3."""
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _stage("stage.two", 2),
    )
    malformed_update = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="spoof-partial-structure-update",
        command_name="update_plan_structure",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="spoof-partial-structure-update",
                record_type="PlanStage",
                record_id="stage.two",
                expected_revision=1,
                operations=(
                    SetOperation(field="ordinal", value=2),
                    AppendOperation(field="depends_on_stage_ids", value="stage.one"),
                ),
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, malformed_update)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["field"] == "command_name"


def test_update_plan_structure_preserves_typed_stage_update_bound(tmp_path: Path) -> None:
    """A raw named action cannot update more stages than its closed DTO permits."""
    stage_ids = tuple(f"stage.{ordinal:02d}" for ordinal in range(1, 17))
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        *(_stage(stage_id, ordinal) for ordinal, stage_id in enumerate(stage_ids, start=1)),
    )
    malformed = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="oversized-structure-update",
        command_name="update_plan_structure",
        commands=tuple(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="oversized-structure-update",
                record_type="PlanStage",
                record_id=stage_id,
                expected_revision=1,
                operations=(
                    SetOperation(field="ordinal", value=ordinal),
                    SetOperation(field="depends_on_stage_ids", value=[]),
                ),
            )
            for ordinal, stage_id in enumerate(stage_ids, start=1)
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, malformed)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["field"] == "command_name"


def test_delete_plan_with_stages_preserves_typed_stage_revision_bound(tmp_path: Path) -> None:
    """A raw named delete cannot exceed DeletePlanWithStagesCommand's stage limit."""
    stage_ids = tuple(f"stage.{ordinal:02d}" for ordinal in range(1, 17))
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        *(_stage(stage_id, ordinal) for ordinal, stage_id in enumerate(stage_ids, start=1)),
    )
    malformed = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="oversized-plan-delete",
        command_name="delete_plan_with_stages",
        commands=(
            DeleteRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="oversized-plan-delete",
                record_type="Plan",
                record_id="plan.one",
                expected_revision=1,
            ),
            *(
                DeleteRecordCommand(
                    workspace_id=_WORKSPACE_ID,
                    request_id="oversized-plan-delete",
                    record_type="PlanStage",
                    record_id=stage_id,
                    expected_revision=1,
                )
                for stage_id in stage_ids
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, malformed)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["field"] == "command_name"


@pytest.mark.parametrize(
    ("record_type", "record_id", "fields", "reason"),
    [
        (
            "Approval",
            "approval.stage",
            {"subject_id": "stage.one", "subject_type": "stage"},
            "approval_for_stage",
        ),
        (
            "StageResult",
            "stage-result.one",
            {
                "stage_id": "stage.one",
                "plan_id": "plan.one",
                "subject_type": "stage",
                "subject_id": "stage.one",
                "outcome": "passed",
                "test_evidence_ids": ["evidence.one"],
                "observed_at": "2026-08-12T00:00:00Z",
            },
            "result_for_stage",
        ),
    ],
    ids=["approval", "stage-result"],
)
def test_reserved_stage_deletion_cannot_bypass_related_dynamic_facts(
    tmp_path: Path,
    record_type: str,
    record_id: str,
    fields: dict[str, object],
    reason: str,
) -> None:
    """A named raw delete must not leave future Approval or Result facts orphaned."""
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _stage("stage.two", 2),
        _test_case(),
        _binding(),
        _evidence(),
        _system_record(record_type, record_id, fields),
    )
    bundle = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id=f"direct-stage-delete-{record_type}",
        command_name="delete_plan_stage",
        commands=(
            DeleteRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id=f"direct-stage-delete-{record_type}",
                record_type="PlanStage",
                record_id="stage.one",
                expected_revision=1,
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, bundle)

    if record_type == "Approval":
        assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
        assert caught.value.details == {
            "record_id": "stage.one",
            "references": [{"record_id": record_id, "reason": reason}],
        }
    else:
        # StageResult now declares a typed ``stage_id`` reference, so the
        # generic reference validator enforces the dangling target before the
        # reserved Plan/Stage deletion guard runs.
        assert caught.value.code is ErrorCode.INVALID_REFERENCE
        assert caught.value.details["reason"] == "target_missing"
        assert caught.value.details["target_id"] == "stage.one"


@pytest.mark.parametrize(
    ("record_type", "record_id", "fields", "reason"),
    [
        (
            "Approval",
            "approval.related",
            {"plan_id": "plan.one"},
            "approval_in_plan",
        ),
        (
            "StageResult",
            "stage-result.related",
            {
                "stage_id": "stage.one",
                "plan_id": "plan.one",
                "subject_type": "stage",
                "subject_id": "stage.one",
                "outcome": "passed",
                "test_evidence_ids": ["evidence.one"],
                "observed_at": "2026-08-12T00:00:00Z",
            },
            "result_in_plan",
        ),
    ],
    ids=["approval", "stage-result"],
)
def test_reserved_plan_deletion_cannot_bypass_related_dynamic_facts(
    tmp_path: Path,
    record_type: str,
    record_id: str,
    fields: dict[str, object],
    reason: str,
) -> None:
    """A forged reserved command name must not bypass the high-level service guard."""
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _test_case(),
        _binding(),
        _evidence(),
        _system_record(record_type, record_id, fields),
    )
    bundle = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id=f"direct-delete-{record_type}",
        command_name="delete_plan_with_stages",
        commands=(
            DeleteRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id=f"direct-delete-{record_type}",
                record_type="Plan",
                record_id="plan.one",
                expected_revision=1,
            ),
            DeleteRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id=f"direct-delete-{record_type}",
                record_type="PlanStage",
                record_id="stage.one",
                expected_revision=1,
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, bundle)

    if record_type == "Approval":
        assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
        assert caught.value.details == {
            "record_id": "plan.one",
            "references": [{"record_id": record_id, "reason": reason}],
        }
    else:
        # StageResult now declares typed ``stage_id`` / ``plan_id`` references,
        # so the generic reference validator enforces the dangling target
        # before the reserved Plan/Stage deletion guard runs.
        assert caught.value.code is ErrorCode.INVALID_REFERENCE
        assert caught.value.details["reason"] == "target_missing"
        assert caught.value.details["target_id"] in {"plan.one", "stage.one"}


def test_delete_plan_stage_rejects_a_stage_with_an_inbound_edge_before_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _stage("stage.two", 2, ["stage.one"]),
    )
    captured, _sentinel = _capture_commit(monkeypatch, opened)
    command = DeletePlanStageCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="delete-stage",
        plan_id="plan.one",
        stage_id="stage.one",
        expected_revision=1,
    )

    with pytest.raises(AsgsError) as caught:
        delete_plan_stage(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            command,
        )

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert captured == []


def test_delete_plan_stage_defers_its_live_preflight_to_the_durable_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer must replay durable evidence before any live-state preflight."""
    from asgs.plans import service

    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _stage("stage.two", 2),
    )
    captured: dict[str, object] = {}
    sentinel = object()

    def _unexpected_open(_cls, _root):  # type: ignore[no-untyped-def]
        raise AssertionError("the high-level service must not open before durable evidence")

    monkeypatch.setattr(service.AsgsApplication, "open", classmethod(_unexpected_open))
    monkeypatch.setattr(
        service,
        "commit_mcp_record_bundle",
        lambda _context, _catalog, _bundle, **kwargs: (captured.update(kwargs), sentinel)[1],
    )

    result = delete_plan_stage(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        DeletePlanStageCommand(
            workspace_id=_WORKSPACE_ID,
            request_id="defer-stage-preflight",
            plan_id="plan.one",
            stage_id="stage.one",
            expected_revision=1,
        ),
    )

    assert result is sentinel
    preflight = captured["preflight"]
    assert callable(preflight)
    preflight(opened)


def test_plan_action_identity_includes_its_parent_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Raw Stage deletes can look identical; durable action identity must not."""
    from asgs.plans import service

    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _stage("stage.two", 2),
    )
    fingerprints: list[str] = []
    sentinel = object()
    monkeypatch.setattr(
        service,
        "commit_mcp_record_bundle",
        lambda _context, _catalog, _bundle, **kwargs: (
            fingerprints.append(kwargs["request_fingerprint"]),
            sentinel,
        )[1],
    )

    for plan_id in ("plan.one", "plan.other"):
        result = delete_plan_stage(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            DeletePlanStageCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="same-stage-delete-request",
                plan_id=plan_id,
                stage_id="stage.one",
                expected_revision=1,
            ),
        )
        assert result is sentinel

    assert len(fingerprints) == 2
    assert fingerprints[0].startswith("sha256:")
    assert fingerprints[0] != fingerprints[1]


def test_delete_plan_stage_rejects_a_stage_with_an_inbound_task_before_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _stage("stage.two", 2),
        _task("stage.one"),
    )
    captured, _sentinel = _capture_commit(monkeypatch, opened)
    command = DeletePlanStageCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="delete-task-stage",
        plan_id="plan.one",
        stage_id="stage.one",
        expected_revision=1,
    )

    with pytest.raises(AsgsError) as caught:
        delete_plan_stage(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            command,
        )

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details["record_id"] == "stage.one"
    assert caught.value.details["references"] == [
        {"source_id": "task.one", "field_path": "stage_id", "raw_reference": "stage.one"}
    ]
    assert captured == []


def test_delete_plan_stage_cannot_leave_an_unstarted_plan_without_a_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(tmp_path, _requirement(), _plan(), _stage("stage.one", 1))
    captured, _sentinel = _capture_commit(monkeypatch, opened)
    command = DeletePlanStageCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="delete-only-stage",
        plan_id="plan.one",
        stage_id="stage.one",
        expected_revision=1,
    )

    with pytest.raises(AsgsError) as caught:
        delete_plan_stage(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            command,
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {
        "record_id": "plan.one",
        "action": "delete_plan_stage",
        "reason": "plan_requires_stage",
    }
    assert captured == []


def test_delete_plan_with_stages_emits_one_bundle_with_every_expected_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _stage("stage.two", 2),
    )
    captured, sentinel = _capture_commit(monkeypatch, opened)
    command = DeletePlanWithStagesCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="delete-plan",
        plan_id="plan.one",
        expected_revision=1,
        stage_revisions=(
            PlanStageRevision(stage_id="stage.one", expected_revision=1),
            PlanStageRevision(stage_id="stage.two", expected_revision=1),
        ),
    )

    result = delete_plan_with_stages(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        command,
    )

    assert result is sentinel
    bundle = captured[0]
    assert bundle.command_name == "delete_plan_with_stages"
    assert tuple(type(item) for item in bundle.commands) == (
        DeleteRecordCommand,
        DeleteRecordCommand,
        DeleteRecordCommand,
    )
    assert tuple(item.record_id for item in bundle.commands) == (
        "plan.one",
        "stage.one",
        "stage.two",
    )
    assert set(plan_record_bundle(opened, bundle).final_records.by_id) == {"requirement.one"}


def test_delete_plan_with_stages_rejects_tasks_before_the_durable_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _task("stage.one"),
    )
    captured, _sentinel = _capture_commit(monkeypatch, opened)
    command = DeletePlanWithStagesCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="delete-plan-with-task",
        plan_id="plan.one",
        expected_revision=1,
        stage_revisions=(PlanStageRevision(stage_id="stage.one", expected_revision=1),),
    )

    with pytest.raises(AsgsError) as caught:
        delete_plan_with_stages(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            command,
        )

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details == {
        "record_id": "plan.one",
        "references": [{"record_id": "task.one", "reason": "task_in_plan"}],
    }
    assert captured == []


def test_delete_plan_with_stages_does_not_claim_unrelated_approval_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _opened(
        tmp_path,
        _requirement(),
        _plan(),
        _stage("stage.one", 1),
        _system_record("Approval", "approval.other", {"plan_id": "plan.other"}),
    )
    captured, sentinel = _capture_commit(monkeypatch, opened)
    command = DeletePlanWithStagesCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="delete-plan-unrelated-approval",
        plan_id="plan.one",
        expected_revision=1,
        stage_revisions=(PlanStageRevision(stage_id="stage.one", expected_revision=1),),
    )

    assert (
        delete_plan_with_stages(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            command,
        )
        is sentinel
    )
    assert tuple(item.record_id for item in captured[0].commands) == ("plan.one", "stage.one")
