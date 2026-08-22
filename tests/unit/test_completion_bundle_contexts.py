"""Evidence-gated completion bundle governance (TaskResult / StageResult).

``complete_task`` and ``complete_stage`` are the two multi-change completion
commands that generic CRUD must never fake.  These tests pin the narrow
generic-mutation authorization and the final-state bundle validator that
together make the completion transaction evidence-gated.
"""

from __future__ import annotations

from importlib.resources import files

import pytest

from asgs.core_records.models import CoreMutationContext
from asgs.core_records.mutation_policy import (
    _COMPLETION_COMMANDS,
    validate_completion_bundle_contexts,
    validate_generic_mutation,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes

_TXN = "mcp-" + "a" * 64


def _registry():
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _loaded(
    record_type: str, record_id: str, fields: dict[str, object], revision: int = 1
) -> LoadedRecord:
    registry = _registry()
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        revision,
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


def _evidence() -> LoadedRecord:
    return _loaded(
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


def _task(status: str, revision: int = 2) -> LoadedRecord:
    fields: dict[str, object] = {
        "stage_id": "stage.one",
        "summary": "Complete under the evidence gate",
        "description": "The task completed with committed evidence.",
        "status": status,
        "completion_requirement": "required",
        "planned_changes": [
            {
                "operation": "modify",
                "target_paths": ["src/completion.py"],
                "expected_after": "The completion applies.",
            }
        ],
        "completion_conditions": ["The focused tests pass."],
        "implements_test_case_ids": ["moduletestcase.one"],
    }
    return _loaded("Task", "task.one", fields, revision=revision)


def _stage(status: str = "active", stage_id: str = "stage.one") -> LoadedRecord:
    return _loaded(
        "PlanStage",
        stage_id,
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Execute the plan",
            "description": "The one execution stage.",
            "status": status,
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The execution is exact."],
        },
    )


def _stage_result(
    result_id: str = "result.stage.one",
    stage_id: str = "stage.one",
    evidence_ids: tuple[object, ...] = ("evidence.one",),
) -> LoadedRecord:
    return _loaded(
        "StageResult",
        result_id,
        {
            "stage_id": stage_id,
            "plan_id": "plan.one",
            "subject_type": "stage",
            "subject_id": stage_id,
            "outcome": "passed",
            "test_evidence_ids": list(evidence_ids),
            "observed_at": "2026-08-12T00:00:00Z",
        },
    )


def _plan() -> LoadedRecord:
    return _loaded(
        "Plan",
        "plan.one",
        {
            "summary": "Completion plan",
            "description": "The evidence-gated completion plan.",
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


def _requirement() -> LoadedRecord:
    return _loaded(
        "Requirement",
        "requirement.one",
        {
            "summary": "Completion requirement",
            "description": "Anchor the completion plan.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Completions are evidence-gated.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.completion",
                    "actor": "maintainer",
                    "situation": "a task finishes",
                    "action": "completes it with evidence",
                    "expected_result": "a TaskResult is durable",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.one",
                    "description": "Completions are evidence-gated.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
    )


def _final_records(
    *,
    task_status: str = "completed",
    stage_status: str = "active",
) -> RecordSet:
    records = {
        record.record_id: record
        for record in (
            _requirement(),
            _plan(),
            _stage(stage_status),
            _task(task_status),
            _evidence(),
        )
    }
    return RecordSet(records)


def _task_update_context(
    *,
    before_status: str = "active",
    after_status: str = "completed",
    command_name: str = "complete_task",
    changed_fields: frozenset[str] | None = None,
) -> CoreMutationContext:
    task_id = "task.one"
    before = {"id": task_id, "type": "Task", "status": before_status, "stage_id": "stage.one"}
    after = {"id": task_id, "type": "Task", "status": after_status, "stage_id": "stage.one"}
    return CoreMutationContext(
        record_id=task_id,
        record_type="Task",
        operation="update",
        before_data=before,
        after_data=after,
        changed_fields=frozenset({"status"}) if changed_fields is None else changed_fields,
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "status"),),
        command_name=command_name,
    )


def _task_result_create_context(
    *,
    command_name: str = "complete_task",
    result_id: str = "result.task.one",
    task_id: str = "task.one",
    stage_id: object = "stage.one",
    plan_id: object = "plan.one",
    subject_type: object = "task",
    subject_id: object = "task.one",
    evidence_ids: tuple[object, ...] = ("evidence.one",),
    outcome: object = "passed",
) -> CoreMutationContext:
    after: dict[str, object] = {
        "id": result_id,
        "type": "TaskResult",
        "task_id": task_id,
        "stage_id": stage_id,
        "plan_id": plan_id,
        "subject_type": subject_type,
        "subject_id": subject_id,
        "outcome": outcome,
        "test_evidence_ids": list(evidence_ids),
        "observed_at": "2026-08-12T00:00:00Z",
    }
    return CoreMutationContext(
        record_id=result_id,
        record_type="TaskResult",
        operation="create",
        before_data=None,
        after_data=after,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        command_name=command_name,
    )


def _stage_update_context(
    *, before_status: str = "active", after_status: str = "completed"
) -> CoreMutationContext:
    stage_id = "stage.one"
    before = {"id": stage_id, "type": "PlanStage", "status": before_status, "plan_id": "plan.one"}
    after = {"id": stage_id, "type": "PlanStage", "status": after_status, "plan_id": "plan.one"}
    return CoreMutationContext(
        record_id=stage_id,
        record_type="PlanStage",
        operation="update",
        before_data=before,
        after_data=after,
        changed_fields=frozenset({"status"}),
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "status"),),
        command_name="complete_stage",
    )


def _stage_result_create_context(
    *,
    result_id: str = "result.stage.one",
    stage_id: object = "stage.one",
    plan_id: object = "plan.one",
    subject_type: object = "stage",
    subject_id: object = "stage.one",
    evidence_ids: tuple[object, ...] = ("evidence.one",),
    command_name: str = "complete_stage",
) -> CoreMutationContext:
    after: dict[str, object] = {
        "id": result_id,
        "type": "StageResult",
        "stage_id": stage_id,
        "plan_id": plan_id,
        "subject_type": subject_type,
        "subject_id": subject_id,
        "outcome": "passed",
        "test_evidence_ids": list(evidence_ids),
        "observed_at": "2026-08-12T00:00:00Z",
    }
    return CoreMutationContext(
        record_id=result_id,
        record_type="StageResult",
        operation="create",
        before_data=None,
        after_data=after,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        command_name=command_name,
    )


def _plan_update_context(
    *,
    command_name: str = "complete_plan",
    before_status: str = "active",
    after_status: str = "completed",
    changed_fields: frozenset[str] | None = None,
    operation_shapes: tuple[tuple[str, str], ...] | None = None,
) -> CoreMutationContext:
    plan_id = "plan.one"
    before = {"id": plan_id, "type": "Plan", "execution_status": before_status}
    after = {"id": plan_id, "type": "Plan", "execution_status": after_status}
    return CoreMutationContext(
        record_id=plan_id,
        record_type="Plan",
        operation="update",
        before_data=before,
        after_data=after,
        changed_fields=frozenset({"execution_status"})
        if changed_fields is None
        else changed_fields,
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "execution_status"),)
        if operation_shapes is None
        else operation_shapes,
        command_name=command_name,
    )


def _plan_completion_final_records(
    *,
    stage_statuses: tuple[str, str] = ("completed", "completed"),
    stage_result_stages: tuple[str, ...] = ("stage.one", "stage.two"),
    task_status: str | None = None,
) -> RecordSet:
    records = {
        record.record_id: record
        for record in (
            _requirement(),
            _plan(),
            _stage(stage_statuses[0], "stage.one"),
            _stage(stage_statuses[1], "stage.two"),
            _evidence(),
        )
    }
    for stage_id in stage_result_stages:
        records[f"result.stage.{stage_id}"] = _stage_result(f"result.stage.{stage_id}", stage_id)
    if task_status is not None:
        records["task.one"] = _task(task_status)
    return RecordSet(records)


def _completion_contexts(
    *,
    command_name: str = "complete_task",
    include_result: bool = True,
    include_update: bool = True,
    extra: tuple[CoreMutationContext, ...] = (),
    before_status: str = "active",
    after_status: str = "completed",
    **result_kwargs: object,
) -> tuple[CoreMutationContext, ...]:
    result = (
        _task_result_create_context(command_name=command_name, **result_kwargs)
        if include_result
        else None
    )
    update = (
        _task_update_context(
            command_name=command_name,
            before_status=before_status,
            after_status=after_status,
        )
        if include_update
        else None
    )
    contexts = tuple(item for item in (result, update) if item is not None)
    return (*contexts, *extra)


def _assert_rejected(contexts: tuple[CoreMutationContext, ...], records: RecordSet) -> AsgsError:
    with pytest.raises(AsgsError) as caught:
        validate_completion_bundle_contexts(contexts, records)
    return caught.value


def test_completion_commands_are_exactly_the_three_completion_actions() -> None:
    assert _COMPLETION_COMMANDS == frozenset({"complete_task", "complete_stage", "complete_plan"})


def test_task_completion_bundle_accepts_one_result_create_and_one_status_update() -> None:
    contexts = _completion_contexts()
    validate_completion_bundle_contexts(contexts, _final_records())


def test_stage_completion_bundle_accepts_one_result_create_and_one_status_update() -> None:
    validate_completion_bundle_contexts(
        (_stage_result_create_context(), _stage_update_context()),
        _final_records(stage_status="completed"),
    )


def test_completion_bundle_rejects_a_third_change() -> None:
    extra = _task_result_create_context(result_id="result.second", command_name="complete_task")
    error = _assert_rejected(_completion_contexts(extra=(extra,)), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_missing_result() -> None:
    error = _assert_rejected(_completion_contexts(include_result=False), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_missing_status_update() -> None:
    error = _assert_rejected(_completion_contexts(include_update=False), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_mixed_command_names() -> None:
    result = _task_result_create_context(command_name="complete_task")
    stage_update = _stage_update_context()
    error = _assert_rejected((result, stage_update), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_empty_evidence() -> None:
    error = _assert_rejected(_completion_contexts(evidence_ids=()), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_missing_evidence_record() -> None:
    error = _assert_rejected(
        _completion_contexts(evidence_ids=("evidence.missing",)), _final_records()
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_wrong_type_evidence() -> None:
    # ``task.one`` exists in the final set but is a Task, never TestEvidence.
    error = _assert_rejected(_completion_contexts(evidence_ids=("task.one",)), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_a_task_that_is_not_completed() -> None:
    error = _assert_rejected(
        _completion_contexts(after_status="active"), _final_records(task_status="active")
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_a_result_for_the_wrong_task() -> None:
    error = _assert_rejected(_completion_contexts(task_id="task.other"), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_a_result_with_the_wrong_subject() -> None:
    error = _assert_rejected(
        _completion_contexts(subject_type="stage", subject_id="stage.one"), _final_records()
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_a_result_stage_mismatch() -> None:
    error = _assert_rejected(_completion_contexts(stage_id="stage.other"), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_a_result_plan_mismatch() -> None:
    error = _assert_rejected(_completion_contexts(plan_id="plan.other"), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_completion_bundle_rejects_evidence_unrelated_to_the_task() -> None:
    unrelated = _loaded(
        "TestEvidence",
        "evidence.other",
        {
            "test_case_id": "moduletestcase.other",
            "test_binding_id": "testbinding.other",
            "test_case_definition_digest": "sha256:" + "4" * 64,
            "test_binding_definition_digest": "sha256:" + "5" * 64,
            "tested_commit": "b" * 40,
            "tested_tree_digest": "sha256:" + "6" * 64,
            "outcome": "passed",
            "evidence_kind": "assertion_report",
            "observed_at": "2026-08-12T00:00:00Z",
        },
    )
    records = _final_records()
    final_with_unrelated = RecordSet({**records.by_id, unrelated.record_id: unrelated})
    error = _assert_rejected(
        _completion_contexts(evidence_ids=("evidence.other",)), final_with_unrelated
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_stage_completion_bundle_rejects_the_wrong_subject() -> None:
    result = _stage_result_create_context(subject_type="task", subject_id="task.one")
    error = _assert_rejected(
        (result, _stage_update_context()), _final_records(stage_status="completed")
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_stage_completion_bundle_rejects_a_result_plan_mismatch() -> None:
    result = _stage_result_create_context(plan_id="plan.other")
    error = _assert_rejected(
        (result, _stage_update_context()), _final_records(stage_status="completed")
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_generic_create_of_task_result_is_rejected_without_the_completion_command() -> None:
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="create",
            record_id="result.task.one",
            record_type="TaskResult",
            before=None,
            after={"id": "result.task.one", "type": "TaskResult", "outcome": "passed"},
            changed_fields=frozenset(),
            explicit_embedded_removals=frozenset(),
            command_name=None,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "complete_task"


def test_generic_create_of_stage_result_is_rejected_without_the_completion_command() -> None:
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="create",
            record_id="result.stage.one",
            record_type="StageResult",
            before=None,
            after={"id": "result.stage.one", "type": "StageResult", "outcome": "passed"},
            changed_fields=frozenset(),
            explicit_embedded_removals=frozenset(),
            command_name=None,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "complete_stage"


def test_generic_create_of_test_evidence_requires_record_test_evidence() -> None:
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="create",
            record_id="evidence.one",
            record_type="TestEvidence",
            before=None,
            after={"id": "evidence.one", "type": "TestEvidence", "outcome": "passed"},
            changed_fields=frozenset(),
            explicit_embedded_removals=frozenset(),
            command_name=None,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "record_test_evidence"


def test_generic_update_and_delete_of_system_result_types_are_rejected() -> None:
    for operation in ("update", "delete"):
        with pytest.raises(AsgsError) as caught:
            validate_generic_mutation(
                operation=operation,  # type: ignore[arg-type]
                record_id="result.task.one",
                record_type="TaskResult",
                before={"id": "result.task.one", "type": "TaskResult", "outcome": "passed"},
                after=None
                if operation == "delete"
                else {
                    "id": "result.task.one",
                    "type": "TaskResult",
                    "outcome": "failed",
                },
                changed_fields=frozenset({"outcome"}) if operation == "update" else frozenset(),
                explicit_embedded_removals=frozenset(),
                command_name=None,
            )
        assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
        assert caught.value.details["required_command"] == "lifecycle_command"


def test_completion_command_authorizes_only_the_narrow_create_and_update() -> None:
    result_after = {
        "id": "result.task.one",
        "type": "TaskResult",
        "task_id": "task.one",
        "stage_id": "stage.one",
        "plan_id": "plan.one",
        "subject_type": "task",
        "subject_id": "task.one",
        "outcome": "passed",
        "test_evidence_ids": ["evidence.one"],
        "observed_at": "2026-08-12T00:00:00Z",
    }
    validate_generic_mutation(
        operation="create",
        record_id="result.task.one",
        record_type="TaskResult",
        before=None,
        after=result_after,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        command_name="complete_task",
    )
    task_before = {"id": "task.one", "type": "Task", "status": "active", "stage_id": "stage.one"}
    task_after = {"id": "task.one", "type": "Task", "status": "completed", "stage_id": "stage.one"}
    validate_generic_mutation(
        operation="update",
        record_id="task.one",
        record_type="Task",
        before=task_before,
        after=task_after,
        changed_fields=frozenset({"status"}),
        explicit_embedded_removals=frozenset(),
        command_name="complete_task",
    )


def test_stage_completion_command_authorizes_the_narrow_create_and_update() -> None:
    result_after = {
        "id": "result.stage.one",
        "type": "StageResult",
        "stage_id": "stage.one",
        "plan_id": "plan.one",
        "subject_type": "stage",
        "subject_id": "stage.one",
        "outcome": "passed",
        "test_evidence_ids": ["evidence.one"],
        "observed_at": "2026-08-12T00:00:00Z",
    }
    validate_generic_mutation(
        operation="create",
        record_id="result.stage.one",
        record_type="StageResult",
        before=None,
        after=result_after,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        command_name="complete_stage",
    )
    stage_before = {
        "id": "stage.one",
        "type": "PlanStage",
        "status": "active",
        "plan_id": "plan.one",
    }
    stage_after = {
        "id": "stage.one",
        "type": "PlanStage",
        "status": "completed",
        "plan_id": "plan.one",
    }
    validate_generic_mutation(
        operation="update",
        record_id="stage.one",
        record_type="PlanStage",
        before=stage_before,
        after=stage_after,
        changed_fields=frozenset({"status"}),
        explicit_embedded_removals=frozenset(),
        command_name="complete_stage",
    )


def test_record_test_evidence_command_authorizes_the_system_create() -> None:
    validate_generic_mutation(
        operation="create",
        record_id="evidence.one",
        record_type="TestEvidence",
        before=None,
        after={
            "id": "evidence.one",
            "type": "TestEvidence",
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
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        command_name="record_test_evidence",
    )


def test_generic_update_of_task_status_requires_the_completion_command() -> None:
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="update",
            record_id="task.one",
            record_type="Task",
            before={"id": "task.one", "type": "Task", "status": "active"},
            after={"id": "task.one", "type": "Task", "status": "completed"},
            changed_fields=frozenset({"status"}),
            explicit_embedded_removals=frozenset(),
            command_name=None,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] in {
        "task_lifecycle_command",
        "lifecycle_command",
    }


# -- complete_plan final-state bundle ---------------------------------------


def test_plan_completion_bundle_accepts_one_plan_execution_status_update() -> None:
    validate_completion_bundle_contexts(
        (_plan_update_context(),),
        _plan_completion_final_records(),
    )


def test_plan_completion_bundle_rejects_a_stage_that_is_not_completed() -> None:
    error = _assert_rejected(
        (_plan_update_context(),),
        _plan_completion_final_records(stage_statuses=("active", "completed")),
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION
    assert error.details["requested"] == "stage_not_completed"


def test_plan_completion_bundle_rejects_a_stage_without_a_stage_result() -> None:
    error = _assert_rejected(
        (_plan_update_context(),),
        _plan_completion_final_records(stage_result_stages=("stage.two",)),
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION
    assert error.details["requested"] == "stage_result_missing"


@pytest.mark.parametrize(
    "task_status",
    ("planned", "active", "paused", "blocked", "rework_required"),
)
def test_plan_completion_bundle_rejects_a_task_left_in_an_incomplete_state(
    task_status: str,
) -> None:
    error = _assert_rejected(
        (_plan_update_context(),),
        _plan_completion_final_records(task_status=task_status),
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION
    assert error.details["requested"] == "task_still_incomplete"


def test_plan_completion_bundle_rejects_a_plan_that_was_not_active() -> None:
    error = _assert_rejected(
        (_plan_update_context(before_status="paused"),),
        _plan_completion_final_records(),
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_plan_completion_bundle_rejects_an_extra_change() -> None:
    extra = _stage_result_create_context(
        command_name="complete_plan",
        result_id="result.stage.one",
    )
    error = _assert_rejected(
        (_plan_update_context(), extra),
        _plan_completion_final_records(),
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_plan_completion_bundle_rejects_a_wrong_update_shape() -> None:
    error = _assert_rejected(
        (
            _plan_update_context(
                changed_fields=frozenset({"execution_status", "summary"}),
            ),
        ),
        _plan_completion_final_records(),
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_plan_completion_command_authorizes_the_narrow_plan_update() -> None:
    validate_generic_mutation(
        operation="update",
        record_id="plan.one",
        record_type="Plan",
        before={"id": "plan.one", "type": "Plan", "execution_status": "active"},
        after={"id": "plan.one", "type": "Plan", "execution_status": "completed"},
        changed_fields=frozenset({"execution_status"}),
        explicit_embedded_removals=frozenset(),
        command_name="complete_plan",
    )


def test_generic_update_of_plan_execution_status_requires_a_completion_command() -> None:
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="update",
            record_id="plan.one",
            record_type="Plan",
            before={"id": "plan.one", "type": "Plan", "execution_status": "active"},
            after={"id": "plan.one", "type": "Plan", "execution_status": "completed"},
            changed_fields=frozenset({"execution_status"}),
            explicit_embedded_removals=frozenset(),
            command_name=None,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] in {
        "plan_lifecycle_command",
        "lifecycle_command",
    }
