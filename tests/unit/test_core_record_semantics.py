"""Domain validation beyond the Registry v2 structural schema."""

from __future__ import annotations

from importlib.resources import files

import pytest

from asgs.core_records.models import CoreMutationContext
from asgs.core_records.validation import (
    diagnose_core_record_set,
    validate_core_final_record_set,
    validate_core_generic_mutation_contexts,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.records import LoadedRecord, RecordSet, thaw_json, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes


_TXN = "mcp-" + "a" * 64


def _registry():  # type: ignore[no-untyped-def]
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


@pytest.mark.parametrize(
    ("changed_fields", "explicit_embedded_removals"),
    [
        ("status", frozenset()),
        (frozenset({"status"}), (("acceptance_criteria", "criterion.one"),)),
    ],
)
def test_core_mutation_context_requires_frozen_provenance_sets(
    changed_fields: object, explicit_embedded_removals: object
) -> None:
    with pytest.raises(TypeError):
        CoreMutationContext(
            record_id="task.one",
            record_type="Task",
            operation="update",
            before_data={"id": "task.one", "type": "Task", "status": "planned"},
            after_data={"id": "task.one", "type": "Task", "status": "completed"},
            changed_fields=changed_fields,  # type: ignore[arg-type]
            explicit_embedded_removals=explicit_embedded_removals,  # type: ignore[arg-type]
        )


def test_core_mutation_context_cannot_underreport_an_actual_status_change() -> None:
    context = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data={"id": "task.one", "type": "Task", "status": "planned"},
        after_data={"id": "task.one", "type": "Task", "status": "completed"},
        changed_fields=frozenset({"summary"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_generic_mutation_contexts((context,), _registry())

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["field"] == "status"


def test_core_mutation_context_requires_data_identity_and_operation_shape() -> None:
    with pytest.raises(ValueError):
        CoreMutationContext(
            record_id="task.one",
            record_type="NotACoreType",
            operation="update",
            before_data={"id": "task.one", "type": "Task", "status": "planned"},
            after_data={"id": "task.one", "type": "Task", "status": "completed"},
            changed_fields=frozenset({"status"}),
            explicit_embedded_removals=frozenset(),
        )

    with pytest.raises(ValueError):
        CoreMutationContext(
            record_id="task.one",
            record_type="Task",
            operation="delete",
            before_data={"id": "task.one", "type": "Task", "status": "planned"},
            after_data={"id": "task.one", "type": "Task", "status": "completed"},
            changed_fields=frozenset(),
            explicit_embedded_removals=frozenset(),
        )


def test_core_mutation_context_must_match_the_final_record_set() -> None:
    final = LoadedRecord(
        "task.one",
        "Task",
        ".agent-state/records/tasks/task.one.yaml",
        {"id": "task.one", "type": "Task", "status": "completed"},
        b"",
    )
    update = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data={"id": "task.one", "type": "Task", "status": "planned"},
        after_data={"id": "task.one", "type": "Task", "status": "planned"},
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
    )
    delete = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="delete",
        before_data={"id": "task.one", "type": "Task", "status": "planned"},
        after_data=None,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
    )

    for context in (update, delete):
        with pytest.raises(AsgsError) as caught:
            validate_core_final_record_set(
                RecordSet({"task.one": final}), _registry(), contexts=(context,)
            )

        assert caught.value.code is ErrorCode.INVALID_RECORD
        assert caught.value.details["reason"] == "mutation_context_final_state_mismatch"


def _record(record_type: str, record_id: str, fields: dict[str, object]) -> LoadedRecord:
    registry = _registry()
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        1,
        _TXN,
        operation="create",
        new_schema_version=f"asgs-record/{record_type}/v1",
    )
    repo_path = canonical_record_repo_path(".agent-state", record_type, record_id, data)
    return LoadedRecord(
        record_id,
        record_type,
        repo_path,
        data,
        canonical_record_bytes(record_type, data, registry),
    )


def _requirement(record_id: str = "requirement.one") -> LoadedRecord:
    return _record(
        "Requirement",
        record_id,
        {
            "summary": "Make planning strict",
            "description": "The project must reject unsafe planning changes.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Validate planning records.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.one",
                    "actor": "maintainer",
                    "situation": "planning a change",
                    "action": "submits a plan",
                    "expected_result": "the plan is validated",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.one",
                    "description": "Plan records have bounded paths.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
    )


def _plan(record_id: str = "plan.one") -> LoadedRecord:
    return _record(
        "Plan",
        record_id,
        {
            "summary": "Implement strict planning",
            "description": "Add the core planning rules.",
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
    record_id: str = "stage.one",
    *,
    dependencies: list[str] | None = None,
    plan_id: str = "plan.one",
) -> LoadedRecord:
    return _record(
        "PlanStage",
        record_id,
        {
            "plan_id": plan_id,
            "ordinal": 1,
            "summary": "Implement rules",
            "description": "Build the validation layer.",
            "status": "planned",
            "depends_on_stage_ids": [] if dependencies is None else dependencies,
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["All focused tests pass."],
        },
    )


def _scope_task(
    record_id: str,
    target_path: str,
    *,
    dependency_ids: list[str] | None = None,
    criterion_ids: list[str] | None = None,
) -> LoadedRecord:
    fields: dict[str, object] = {
        "stage_id": "stage.one",
        "summary": "Change a planned path",
        "description": "Exercise final-state scope validation.",
        "status": "planned",
        "completion_requirement": "required",
        "planned_changes": [
            {
                "operation": "modify",
                "target_paths": [target_path],
                "expected_after": "The target implementation changes.",
            }
        ],
        "completion_conditions": ["Focused tests pass."],
    }
    if dependency_ids is not None:
        fields["depends_on_task_ids"] = dependency_ids
    if criterion_ids is not None:
        fields["satisfies_criterion_ids"] = criterion_ids
    return _record(
        "Task",
        record_id,
        fields,
    )


def test_committed_invalid_core_stage_is_diagnosed_with_phase_1b_cycle_details() -> None:
    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    stage = _stage(dependencies=["stage.one"])

    diagnostics = diagnose_core_record_set(
        RecordSet({item.record_id: item for item in (requirement, plan, stage)}), registry
    )

    cycle = next(item for item in diagnostics if item.code is ErrorCode.DEPENDENCY_CYCLE)
    assert cycle.details == {
        "plan_id": "plan.one",
        "reason": "self_reference",
        "stage_ids": ("stage.one",),
        "stage_id": "stage.one",
    }


def test_committed_cross_plan_stage_dependency_keeps_phase_1b_error_details() -> None:
    registry = _registry()
    requirement = _requirement()
    first_plan = _plan()
    second_plan = _record(
        "Plan",
        "plan.two",
        {
            "summary": "A second bounded plan",
            "description": "The second plan intentionally contains a bad edge.",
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
    first_stage = _stage()
    second_stage = _stage("stage.two", dependencies=["stage.one"], plan_id="plan.two")

    diagnostics = diagnose_core_record_set(
        RecordSet(
            {
                item.record_id: item
                for item in (requirement, first_plan, second_plan, first_stage, second_stage)
            }
        ),
        registry,
    )

    cross_plan = next(item for item in diagnostics if item.code is ErrorCode.DEPENDENCY_CROSS_PLAN)
    assert cross_plan.details == {
        "plan_id": "plan.two",
        "stage_id": "stage.two",
        "dependency_stage_id": "stage.one",
        "dependency_plan_id": "plan.one",
    }


def test_plan_excluded_path_is_a_valid_carve_out_within_a_broad_include() -> None:
    registry = _registry()
    requirement = _requirement()
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "Implement strict planning",
            "description": "Add the core planning rules.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": ["src/api/**"],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _stage()

    validate_core_final_record_set(
        RecordSet({item.record_id: item for item in (requirement, plan, stage)}),
        registry,
        changed_record_ids=frozenset({"plan.one"}),
    )


def test_profile_reference_triple_must_be_complete_without_reimplementing_task4_digest_logic() -> (
    None
):
    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    stage = _record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Implement rules",
            "description": "Build the validation layer.",
            "status": "planned",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["All focused tests pass."],
            "default_agent_profile_id": "profile.one",
        },
    )
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage)})

    assert any(
        item.details.get("reason") == "incomplete_profile_reference"
        for item in diagnose_core_record_set(records, registry)
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            records, registry, changed_record_ids=frozenset({"stage.one"})
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "incomplete_profile_reference"


def test_unproven_legacy_core_diagnostics_remain_nonblocking() -> None:
    """A read-only validation call cannot turn historical dirt into a write failure."""
    registry = _registry()
    requirement = _requirement()
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "A legacy conflicted plan",
            "description": "It has an existing exclusion conflict.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": ["src/protected/**"],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _stage()
    task = _scope_task("task.old", "src/protected/old.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    assert any(
        item.details.get("reason") == "task_path_intersects_protected_scope"
        for item in diagnose_core_record_set(records, registry)
    )

    validate_core_final_record_set(records, registry)


def test_unproven_deleted_requirement_id_blocks_its_final_missing_reference() -> None:
    """The conservative fallback must still see consumers after their provider is gone."""
    registry = _registry()
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "A Plan left behind after a Requirement deletion",
            "description": "The final reference is no longer resolvable.",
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
    stage = _stage()
    records = RecordSet({item.record_id: item for item in (plan, stage)})
    assert any(
        item.details.get("reason") == "plan_requirement_missing"
        for item in diagnose_core_record_set(records, registry)
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            records, registry, changed_record_ids=frozenset({"requirement.one"})
        )

    assert caught.value.code is ErrorCode.INVALID_REFERENCE
    assert caught.value.details["reason"] == "plan_requirement_missing"


def test_unproven_deleted_stage_id_blocks_its_final_missing_reference() -> None:
    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    task = _scope_task("task.one", "src/target.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, task)})

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            records, registry, changed_record_ids=frozenset({"stage.one"})
        )

    assert caught.value.code is ErrorCode.INVALID_REFERENCE
    assert caught.value.details["reason"] == "task_stage_missing"


def test_unproven_deleted_task_id_blocks_its_final_missing_reference() -> None:
    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    stage = _stage()
    task = _scope_task("task.two", "src/target.py", dependency_ids=["task.one"])
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            records, registry, changed_record_ids=frozenset({"task.one"})
        )

    assert caught.value.code is ErrorCode.INVALID_REFERENCE
    assert caught.value.details["reason"] == "task_dependency_missing"


def test_unproven_deleted_plan_id_blocks_its_final_missing_reference() -> None:
    registry = _registry()
    stage = _stage()
    records = RecordSet({stage.record_id: stage})

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            records, registry, changed_record_ids=frozenset({"plan.one"})
        )

    assert caught.value.code is ErrorCode.INVALID_REFERENCE
    assert caught.value.details["reason"] == "stage_plan_missing"


def test_unproven_retyped_requirement_id_blocks_its_final_missing_reference() -> None:
    """A target with the wrong type is a logical deletion for typed consumers."""
    registry = _registry()
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "A Plan with a logically deleted Requirement",
            "description": "The reused ID has the wrong target type.",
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
    stage = _stage()
    legacy = LoadedRecord(
        "requirement.one",
        "LegacyThing",
        ".agent-state/records/legacy.yaml",
        {"id": "requirement.one", "type": "LegacyThing"},
        b"",
    )
    records = RecordSet({item.record_id: item for item in (plan, stage, legacy)})
    assert any(
        item.details.get("reason") == "plan_requirement_missing"
        for item in diagnose_core_record_set(records, registry)
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            records, registry, changed_record_ids=frozenset({"requirement.one"})
        )

    assert caught.value.code is ErrorCode.INVALID_REFERENCE
    assert caught.value.details["reason"] == "plan_requirement_missing"


def test_provider_retirement_does_not_block_an_existing_plan_but_a_new_plan_reference_is_rejected() -> (
    None
):
    registry = _registry()
    original = _requirement()
    retired_fields = thaw_json(original.data)
    assert type(retired_fields) is dict
    retired_fields.pop("id")
    retired_fields.pop("type")
    retired_fields.pop("_meta")
    retired_fields["lifecycle_status"] = "retired"
    retired = _record("Requirement", "requirement.one", retired_fields)
    plan = _plan()
    stage = _stage()
    records = RecordSet({item.record_id: item for item in (retired, plan, stage)})

    # A provider change is not a new Plan consumer: it remains diagnosable but
    # must not be rejected by generic final-state validation.
    validate_core_final_record_set(
        records, registry, changed_record_ids=frozenset({"requirement.one"})
    )

    before_plan = thaw_json(plan.data)
    assert type(before_plan) is dict
    before_plan["requirement_ids"] = []
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=before_plan,
        after_data=plan.data,
        changed_fields=frozenset({"requirement_ids"}),
        explicit_embedded_removals=frozenset(),
    )
    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))
    assert caught.value.code is ErrorCode.INVALID_REFERENCE
    assert caught.value.details["reason"] == "retired_requirement_reference"


def test_completion_dependency_graph_does_not_add_a_stage_to_task_edge() -> None:
    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    stage_one = _stage("stage.one")
    stage_two = _record(
        "PlanStage",
        "stage.two",
        {
            "plan_id": "plan.one",
            "ordinal": 2,
            "summary": "Verify rules",
            "description": "Check the validation layer.",
            "status": "planned",
            "depends_on_stage_ids": ["stage.one"],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    task_fields = {
        "summary": "Implement rule",
        "description": "Write the rule implementation.",
        "status": "planned",
        "completion_requirement": "required",
        "planned_changes": [
            {
                "operation": "modify",
                "target_paths": ["src/asgs/rules.py"],
                "expected_after": "The rule validates state.",
            }
        ],
        "completion_conditions": ["Focused tests pass."],
    }
    task_one = _record("Task", "task.one", {"stage_id": "stage.one", **task_fields})
    task_two = _record(
        "Task",
        "task.two",
        {"stage_id": "stage.two", "depends_on_task_ids": ["task.one"], **task_fields},
    )
    records = RecordSet(
        {
            item.record_id: item
            for item in (requirement, plan, stage_one, stage_two, task_one, task_two)
        }
    )

    assert not any(
        item.code is ErrorCode.DEPENDENCY_CYCLE
        for item in diagnose_core_record_set(records, registry)
    )


def _completion_task(record_id: str, dependency_ids: list[str]) -> LoadedRecord:
    """Build only the fields needed to exercise the completion graph."""
    return LoadedRecord(
        record_id,
        "Task",
        f"synthetic/{record_id}.yaml",
        {
            "id": record_id,
            "type": "Task",
            "depends_on_task_ids": dependency_ids,
        },
        b"",
    )


def _long_completion_chain(*, has_back_edge: bool) -> RecordSet:
    length = 1_100  # Deliberately exceeds Python's default recursion limit.
    records: dict[str, LoadedRecord] = {}
    for index in range(length):
        record_id = f"task.{index:04d}"
        dependencies = [] if index == 0 else [f"task.{index - 1:04d}"]
        if index == 0 and has_back_edge:
            dependencies = [f"task.{length - 1:04d}"]
        records[record_id] = _completion_task(record_id, dependencies)
    return RecordSet(records)


def test_completion_graph_handles_a_legal_chain_above_the_recursion_limit() -> None:
    diagnostics = diagnose_core_record_set(_long_completion_chain(has_back_edge=False), _registry())

    assert not any(item.code is ErrorCode.DEPENDENCY_CYCLE for item in diagnostics)


def test_completion_graph_reports_one_unique_stable_component_for_a_long_back_edge() -> None:
    diagnostics = diagnose_core_record_set(_long_completion_chain(has_back_edge=True), _registry())

    cycles = [item for item in diagnostics if item.code is ErrorCode.DEPENDENCY_CYCLE]
    assert len(cycles) == 1
    assert cycles[0].details["reason"] == "task_cycle"
    node_ids = cycles[0].details["node_ids"]
    assert node_ids == tuple(f"task:task.{index:04d}" for index in range(1_100))
    assert len(node_ids) == len(set(node_ids))


def test_requirement_change_propagates_its_path_protection_to_existing_plan_tasks() -> None:
    registry = _registry()
    before_requirement = _requirement()
    updated_fields = thaw_json(before_requirement.data)
    assert type(updated_fields) is dict
    updated_fields.pop("id")
    updated_fields.pop("type")
    updated_fields.pop("_meta")
    updated_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "The protected implementation must not change.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", updated_fields)
    plan = _plan()
    stage = _stage()
    task = _record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Change protected code",
            "description": "This existing task conflicts with the new Requirement restriction.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/protected.py"],
                    "expected_after": "The protected code changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    context = CoreMutationContext(
        record_id="requirement.one",
        record_type="Requirement",
        operation="update",
        before_data=before_requirement.data,
        after_data=requirement.data,
        changed_fields=frozenset({"must_not_change"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            RecordSet({item.record_id: item for item in (requirement, plan, stage, task)}),
            registry,
            contexts=(context,),
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"
    assert caught.value.details["scope_source"] == "requirement_protection"


@pytest.mark.parametrize("with_unrelated_context", [False, True])
def test_unproven_changed_requirement_id_keeps_conservative_protection_propagation(
    with_unrelated_context: bool,
) -> None:
    """The legacy changed-ID API has no field provenance, so it must be safe."""
    registry = _registry()
    requirement_fields = thaw_json(_requirement().data)
    assert type(requirement_fields) is dict
    requirement_fields.pop("id")
    requirement_fields.pop("type")
    requirement_fields.pop("_meta")
    requirement_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "The protected implementation must not change.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", requirement_fields)
    before_plan = _plan()
    plan_fields = thaw_json(before_plan.data)
    assert type(plan_fields) is dict
    plan_fields.pop("id")
    plan_fields.pop("type")
    plan_fields.pop("_meta")
    plan_fields["description"] = "This unrelated Plan edit has its own context."
    plan = _record("Plan", "plan.one", plan_fields)
    stage = _stage()
    task = _record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Change protected code",
            "description": "The existing Task conflicts with the new protection.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/protected.py"],
                    "expected_after": "The protected code changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    contexts = (
        (
            CoreMutationContext(
                record_id="plan.one",
                record_type="Plan",
                operation="update",
                before_data=before_plan.data,
                after_data=plan.data,
                changed_fields=frozenset({"description"}),
                explicit_embedded_removals=frozenset(),
            ),
        )
        if with_unrelated_context
        else ()
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            RecordSet({item.record_id: item for item in (requirement, plan, stage, task)}),
            registry,
            contexts=contexts,
            changed_record_ids=frozenset({"requirement.one"}),
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"
    assert caught.value.details["scope_source"] == "requirement_protection"


def test_requirement_scope_update_ignores_an_old_plan_exclusion_conflict() -> None:
    """A Requirement change cannot cause a Plan's already-excluded path error."""
    registry = _registry()
    before_requirement = _requirement()
    requirement_fields = thaw_json(before_requirement.data)
    assert type(requirement_fields) is dict
    requirement_fields.pop("id")
    requirement_fields.pop("type")
    requirement_fields.pop("_meta")
    requirement_fields["must_not_change"] = [
        {
            "rule_id": "rule.unrelated",
            "kind": "path",
            "path_rule": "src/other.py",
            "description": "Protect another path.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", requirement_fields)
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "A plan with an old carve-out conflict",
            "description": "The carve-out existed before the Requirement edit.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": ["src/excluded/**"],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _stage()
    task = _record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "An old invalid Task",
            "description": "It targets the Plan carve-out, not the new Requirement path.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/excluded/old.py"],
                    "expected_after": "The excluded implementation changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    assert any(
        item.details.get("reason") == "task_path_intersects_protected_scope"
        and item.details.get("scope_source") == "plan_excluded"
        for item in diagnose_core_record_set(records, registry)
    )
    context = CoreMutationContext(
        record_id="requirement.one",
        record_type="Requirement",
        operation="update",
        before_data=before_requirement.data,
        after_data=requirement.data,
        changed_fields=frozenset({"must_not_change"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_plan_scope_update_ignores_an_old_requirement_protection_conflict() -> None:
    """A Plan path edit cannot cause an old Requirement-protection conflict."""
    registry = _registry()
    requirement_fields = thaw_json(_requirement().data)
    assert type(requirement_fields) is dict
    requirement_fields.pop("id")
    requirement_fields.pop("type")
    requirement_fields.pop("_meta")
    requirement_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "Protect the current implementation.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", requirement_fields)
    before_plan = _plan()
    plan_fields = thaw_json(before_plan.data)
    assert type(plan_fields) is dict
    plan_fields.pop("id")
    plan_fields.pop("type")
    plan_fields.pop("_meta")
    plan_fields["included_paths"] = ["**"]
    plan = _record("Plan", "plan.one", plan_fields)
    stage = _stage()
    task = _record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "An old invalid Task",
            "description": "It already targets a protected Requirement path.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/protected.py"],
                    "expected_after": "The protected implementation changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    assert any(
        item.details.get("reason") == "task_path_intersects_protected_scope"
        and item.details.get("scope_source") == "requirement_protection"
        for item in diagnose_core_record_set(records, registry)
    )
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=before_plan.data,
        after_data=plan.data,
        changed_fields=frozenset({"included_paths"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_plan_scope_update_rejects_a_task_newly_in_a_plan_exclusion() -> None:
    registry = _registry()
    requirement = _requirement()
    before_plan = _plan()
    plan_fields = thaw_json(before_plan.data)
    assert type(plan_fields) is dict
    plan_fields.pop("id")
    plan_fields.pop("type")
    plan_fields.pop("_meta")
    plan_fields["excluded_paths"] = ["src/generated/**"]
    plan = _record("Plan", "plan.one", plan_fields)
    stage = _stage()
    task = _scope_task("task.one", "src/generated/client.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=before_plan.data,
        after_data=plan.data,
        changed_fields=frozenset({"excluded_paths"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"
    assert caught.value.details["scope_source"] == "plan_excluded"


def test_plan_requirement_update_rejects_a_task_newly_protected_by_requirement() -> None:
    registry = _registry()
    first_requirement = _requirement()
    second_fields = thaw_json(_requirement("requirement.two").data)
    assert type(second_fields) is dict
    second_fields.pop("id")
    second_fields.pop("type")
    second_fields.pop("_meta")
    second_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "Protect this implementation.",
        }
    ]
    second_requirement = _record("Requirement", "requirement.two", second_fields)
    before_plan = _plan()
    plan_fields = thaw_json(before_plan.data)
    assert type(plan_fields) is dict
    plan_fields.pop("id")
    plan_fields.pop("type")
    plan_fields.pop("_meta")
    plan_fields["requirement_ids"] = ["requirement.one", "requirement.two"]
    plan = _record("Plan", "plan.one", plan_fields)
    stage = _stage()
    task = _scope_task("task.one", "src/protected.py")
    records = RecordSet(
        {
            item.record_id: item
            for item in (first_requirement, second_requirement, plan, stage, task)
        }
    )
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=before_plan.data,
        after_data=plan.data,
        changed_fields=frozenset({"requirement_ids"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"
    assert caught.value.details["scope_source"] == "requirement_protection"


def test_no_op_plan_scope_declaration_does_not_recheck_an_old_exclusion_conflict() -> None:
    registry = _registry()
    requirement = _requirement()
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "An existing plan",
            "description": "Its scope declaration is unchanged by this no-op request.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": ["src/excluded/**"],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _stage()
    task = _scope_task("task.old", "src/excluded/a.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    assert any(
        item.details.get("reason") == "task_path_intersects_protected_scope"
        and item.details.get("scope_source") == "plan_excluded"
        for item in diagnose_core_record_set(records, registry)
    )
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=plan.data,
        after_data=plan.data,
        changed_fields=frozenset({"excluded_paths"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_no_op_task_scope_declaration_does_not_require_an_old_invalid_plan_scope() -> None:
    registry = _registry()
    requirement = _requirement()
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "An old malformed plan",
            "description": "Its path grammar predates the no-op Task request.",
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
    stage = _stage()
    task = _scope_task("task.one", "src/a.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    assert any(
        item.details.get("record_id") == "plan.one"
        and item.details.get("reason") == "invalid_path_rule"
        for item in diagnose_core_record_set(records, registry)
    )
    context = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data=task.data,
        after_data=task.data,
        changed_fields=frozenset({"planned_changes"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_requirement_id_reorder_does_not_recheck_an_old_protection_conflict() -> None:
    registry = _registry()
    first_fields = thaw_json(_requirement().data)
    assert type(first_fields) is dict
    first_fields.pop("id")
    first_fields.pop("type")
    first_fields.pop("_meta")
    first_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "Protect the existing implementation.",
        }
    ]
    first_requirement = _record("Requirement", "requirement.one", first_fields)
    second_requirement = _requirement("requirement.two")
    before_plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "A plan with two requirements",
            "description": "Only reference ordering changes.",
            "requirement_ids": ["requirement.one", "requirement.two"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    reordered_fields = thaw_json(before_plan.data)
    assert type(reordered_fields) is dict
    reordered_fields.pop("id")
    reordered_fields.pop("type")
    reordered_fields.pop("_meta")
    reordered_fields["requirement_ids"] = ["requirement.two", "requirement.one"]
    plan = _record("Plan", "plan.one", reordered_fields)
    stage = _stage()
    task = _scope_task("task.old", "src/protected.py")
    records = RecordSet(
        {
            item.record_id: item
            for item in (first_requirement, second_requirement, plan, stage, task)
        }
    )
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=before_plan.data,
        after_data=plan.data,
        changed_fields=frozenset({"requirement_ids"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_task_dependency_edit_ignores_an_old_unrelated_dependency_error() -> None:
    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    stage = _stage()
    before_task = _scope_task("task.a", "src/a.py", dependency_ids=[])
    task = _scope_task("task.a", "src/a.py", dependency_ids=["task.b"])
    dependency = _scope_task("task.b", "src/b.py", dependency_ids=[])
    old_invalid = _scope_task("task.old", "src/old.py", dependency_ids=["task.missing"])
    records = RecordSet(
        {item.record_id: item for item in (requirement, plan, stage, task, dependency, old_invalid)}
    )
    assert any(
        item.details.get("record_id") == "task.old"
        and item.details.get("reason") == "task_dependency_missing"
        for item in diagnose_core_record_set(records, registry)
    )
    context = CoreMutationContext(
        record_id="task.a",
        record_type="Task",
        operation="update",
        before_data=before_task.data,
        after_data=task.data,
        changed_fields=frozenset({"depends_on_task_ids"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_plan_requirement_change_rejects_existing_task_criterion_outside_final_plan() -> None:
    registry = _registry()
    first_requirement = _requirement()
    second_requirement = _requirement("requirement.two")
    before_plan = _plan()
    plan_fields = thaw_json(before_plan.data)
    assert type(plan_fields) is dict
    plan_fields.pop("id")
    plan_fields.pop("type")
    plan_fields.pop("_meta")
    plan_fields["requirement_ids"] = ["requirement.two"]
    plan = _record("Plan", "plan.one", plan_fields)
    stage = _stage()
    task = _scope_task(
        "task.one",
        "src/a.py",
        criterion_ids=["requirement.one#criterion.one"],
    )
    records = RecordSet(
        {
            item.record_id: item
            for item in (first_requirement, second_requirement, plan, stage, task)
        }
    )
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=before_plan.data,
        after_data=plan.data,
        changed_fields=frozenset({"requirement_ids"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.INVALID_REFERENCE
    assert caught.value.details["reason"] == "criterion_not_in_parent_plan"


def test_plan_exclusion_edit_ignores_an_old_outside_include_error() -> None:
    """An exclusion-only edit cannot revive an unrelated old include violation."""
    registry = _registry()
    requirement = _requirement()
    before_plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "A narrow plan",
            "description": "The old Task already lies outside its include scope.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/narrow/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    fields = thaw_json(before_plan.data)
    assert type(fields) is dict
    fields.pop("id")
    fields.pop("type")
    fields.pop("_meta")
    fields["excluded_paths"] = ["src/generated/**"]
    plan = _record("Plan", "plan.one", fields)
    stage = _stage()
    task = _scope_task("task.old", "src/other.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    assert any(
        item.details.get("reason") == "task_path_outside_plan_scope"
        for item in diagnose_core_record_set(records, registry)
    )
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=before_plan.data,
        after_data=plan.data,
        changed_fields=frozenset({"excluded_paths"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_plan_include_edit_ignores_an_old_plan_exclusion_error() -> None:
    """An include-only edit cannot revive an unchanged Plan carve-out conflict."""
    registry = _registry()
    requirement = _requirement()
    before_plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "A bounded plan",
            "description": "The old Task already targets its carve-out.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": ["src/excluded/**"],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    fields = thaw_json(before_plan.data)
    assert type(fields) is dict
    fields.pop("id")
    fields.pop("type")
    fields.pop("_meta")
    fields["included_paths"] = ["**"]
    plan = _record("Plan", "plan.one", fields)
    stage = _stage()
    task = _scope_task("task.old", "src/excluded/a.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=before_plan.data,
        after_data=plan.data,
        changed_fields=frozenset({"included_paths"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_plan_requirement_add_rejects_a_second_requirement_protection_source() -> None:
    """One old protection must not hide a newly introduced protection conflict."""
    registry = _registry()
    first_fields = thaw_json(_requirement().data)
    assert type(first_fields) is dict
    first_fields.pop("id")
    first_fields.pop("type")
    first_fields.pop("_meta")
    first_fields["must_not_change"] = [
        {
            "rule_id": "rule.first",
            "kind": "path",
            "path_rule": "src/shared.py",
            "description": "The first requirement already protects this path.",
        }
    ]
    first_requirement = _record("Requirement", "requirement.one", first_fields)
    second_fields = thaw_json(_requirement("requirement.two").data)
    assert type(second_fields) is dict
    second_fields.pop("id")
    second_fields.pop("type")
    second_fields.pop("_meta")
    second_fields["must_not_change"] = [
        {
            "rule_id": "rule.second",
            "kind": "path",
            "path_rule": "src/shared.py",
            "description": "The newly attached requirement also protects it.",
        }
    ]
    second_requirement = _record("Requirement", "requirement.two", second_fields)
    before_plan = _plan()
    fields = thaw_json(before_plan.data)
    assert type(fields) is dict
    fields.pop("id")
    fields.pop("type")
    fields.pop("_meta")
    fields["requirement_ids"] = ["requirement.one", "requirement.two"]
    plan = _record("Plan", "plan.one", fields)
    stage = _stage()
    task = _scope_task("task.one", "src/shared.py")
    records = RecordSet(
        {
            item.record_id: item
            for item in (first_requirement, second_requirement, plan, stage, task)
        }
    )
    context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=before_plan.data,
        after_data=plan.data,
        changed_fields=frozenset({"requirement_ids"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"
    assert caught.value.details["source_requirement_id"] == "requirement.two"
    assert caught.value.details["source_rule_id"] == "rule.second"


def test_requirement_rule_id_rename_does_not_reject_an_old_scope_conflict() -> None:
    """A rule identifier is provenance, not a distinct protected path scope."""
    registry = _registry()
    before_fields = thaw_json(_requirement().data)
    assert type(before_fields) is dict
    before_fields.pop("id")
    before_fields.pop("type")
    before_fields.pop("_meta")
    before_fields["must_not_change"] = [
        {
            "rule_id": "rule.old",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "Protect the existing implementation.",
        }
    ]
    before_requirement = _record("Requirement", "requirement.one", before_fields)
    after_fields = thaw_json(before_requirement.data)
    assert type(after_fields) is dict
    after_fields.pop("id")
    after_fields.pop("type")
    after_fields.pop("_meta")
    after_fields["must_not_change"] = [
        {
            "rule_id": "rule.new",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "Protect the existing implementation.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", after_fields)
    plan = _plan()
    stage = _stage()
    task = _scope_task("task.one", "src/protected.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="requirement.one",
        record_type="Requirement",
        operation="update",
        before_data=before_requirement.data,
        after_data=requirement.data,
        changed_fields=frozenset({"must_not_change"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_requirement_path_normalization_does_not_reject_an_old_scope_conflict() -> None:
    """NFD and NFC path spellings represent the same protected scope."""
    registry = _registry()
    before_fields = thaw_json(_requirement().data)
    assert type(before_fields) is dict
    before_fields.pop("id")
    before_fields.pop("type")
    before_fields.pop("_meta")
    before_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/cafe\u0301.py",
            "description": "Protect the existing implementation.",
        }
    ]
    before_requirement = _record("Requirement", "requirement.one", before_fields)
    after_fields = thaw_json(before_requirement.data)
    assert type(after_fields) is dict
    after_fields.pop("id")
    after_fields.pop("type")
    after_fields.pop("_meta")
    after_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/café.py",
            "description": "Protect the existing implementation.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", after_fields)
    plan = _plan()
    stage = _stage()
    task = _scope_task("task.one", "src/café.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="requirement.one",
        record_type="Requirement",
        operation="update",
        before_data=before_requirement.data,
        after_data=requirement.data,
        changed_fields=frozenset({"must_not_change"}),
        explicit_embedded_removals=frozenset(),
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_task_scope_update_rejects_a_second_same_scope_conflict() -> None:
    """A diagnostic diff is a multiset: a second identical violation is new."""
    registry = _registry()
    requirement_fields = thaw_json(_requirement().data)
    assert type(requirement_fields) is dict
    requirement_fields.pop("id")
    requirement_fields.pop("type")
    requirement_fields.pop("_meta")
    requirement_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "Protect the existing implementation.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", requirement_fields)
    plan = _plan()
    stage = _stage()
    before_task = _scope_task("task.one", "src/protected.py")
    task_fields = thaw_json(before_task.data)
    assert type(task_fields) is dict
    task_fields.pop("id")
    task_fields.pop("type")
    task_fields.pop("_meta")
    planned_changes = task_fields["planned_changes"]
    assert type(planned_changes) is list
    planned_changes.append(
        {
            "operation": "modify",
            "target_paths": ["src/protected.py"],
            "expected_after": "The same protected implementation changes again.",
        }
    )
    task = _record("Task", "task.one", task_fields)
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data=before_task.data,
        after_data=task.data,
        changed_fields=frozenset({"planned_changes"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"
    assert caught.value.details["scope_source"] == "requirement_protection"


def test_task_scope_operation_replacement_revalidates_an_old_scope_conflict() -> None:
    """Changing an unsafe planned change cannot reuse the old diagnostic occurrence."""
    registry = _registry()
    requirement_fields = thaw_json(_requirement().data)
    assert type(requirement_fields) is dict
    requirement_fields.pop("id")
    requirement_fields.pop("type")
    requirement_fields.pop("_meta")
    requirement_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "Protect the existing implementation.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", requirement_fields)
    plan = _plan()
    stage = _stage()
    before_task = _scope_task("task.one", "src/protected.py")
    task_fields = thaw_json(before_task.data)
    assert type(task_fields) is dict
    task_fields.pop("id")
    task_fields.pop("type")
    task_fields.pop("_meta")
    planned_changes = task_fields["planned_changes"]
    assert type(planned_changes) is list
    assert type(planned_changes[0]) is dict
    planned_changes[0]["operation"] = "delete"
    planned_changes[0].pop("expected_after")
    planned_changes[0]["expected_absence"] = "The protected implementation is removed."
    task = _record("Task", "task.one", task_fields)
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data=before_task.data,
        after_data=task.data,
        changed_fields=frozenset({"planned_changes"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"
    assert caught.value.details["scope_source"] == "requirement_protection"


def test_task_scope_content_replacement_revalidates_an_old_scope_conflict() -> None:
    """A changed planned-change body must not reuse an old unsafe occurrence."""
    registry = _registry()
    requirement_fields = thaw_json(_requirement().data)
    assert type(requirement_fields) is dict
    requirement_fields.pop("id")
    requirement_fields.pop("type")
    requirement_fields.pop("_meta")
    requirement_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "Protect the existing implementation.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", requirement_fields)
    plan = _plan()
    stage = _stage()
    before_task = _scope_task("task.one", "src/protected.py")
    task_fields = thaw_json(before_task.data)
    assert type(task_fields) is dict
    task_fields.pop("id")
    task_fields.pop("type")
    task_fields.pop("_meta")
    planned_changes = task_fields["planned_changes"]
    assert type(planned_changes) is list
    assert type(planned_changes[0]) is dict
    planned_changes[0]["expected_after"] = "A materially different protected change is planned."
    task = _record("Task", "task.one", task_fields)
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data=before_task.data,
        after_data=task.data,
        changed_fields=frozenset({"planned_changes"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"
    assert caught.value.details["scope_source"] == "requirement_protection"


def test_task_planned_change_reorder_does_not_recheck_an_old_empty_business_field() -> None:
    """Generic diagnostics within planned_changes use occurrence identity, not index."""
    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    stage = _stage()
    before_task = _record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "A legacy Task with one empty field",
            "description": "The old malformed change must remain editable around it.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/first.py"],
                    "expected_after": "",
                },
                {
                    "operation": "modify",
                    "target_paths": ["src/second.py"],
                    "expected_after": "The second file changes.",
                },
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    task_fields = thaw_json(before_task.data)
    assert type(task_fields) is dict
    task_fields.pop("id")
    task_fields.pop("type")
    task_fields.pop("_meta")
    planned_changes = task_fields["planned_changes"]
    assert type(planned_changes) is list
    planned_changes.reverse()
    task = _record("Task", "task.one", task_fields)
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data=before_task.data,
        after_data=task.data,
        changed_fields=frozenset({"planned_changes"}),
        explicit_embedded_removals=frozenset(),
    )
    assert any(
        item.details.get("reason") == "empty_business_text"
        for item in diagnose_core_record_set(records, registry)
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_task_planned_change_reorder_does_not_recheck_an_old_invalid_restriction() -> None:
    """Nested planned-change diagnostics also compare the occurrence, not its index."""
    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    stage = _stage()
    before_task = _record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "A legacy Task with one malformed restriction",
            "description": "Reordering it cannot turn its old diagnostic into a new one.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/first.py"],
                    "expected_after": "The first file changes.",
                    "must_not_change": [
                        {
                            "rule_id": "rule.invalid",
                            "kind": "path",
                            "path_rule": "src/*.py",
                            "description": "This legacy restriction has invalid grammar.",
                        }
                    ],
                },
                {
                    "operation": "modify",
                    "target_paths": ["src/second.py"],
                    "expected_after": "The second file changes.",
                },
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    task_fields = thaw_json(before_task.data)
    assert type(task_fields) is dict
    task_fields.pop("id")
    task_fields.pop("type")
    task_fields.pop("_meta")
    planned_changes = task_fields["planned_changes"]
    assert type(planned_changes) is list
    planned_changes.reverse()
    task = _record("Task", "task.one", task_fields)
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data=before_task.data,
        after_data=task.data,
        changed_fields=frozenset({"planned_changes"}),
        explicit_embedded_removals=frozenset(),
    )
    assert any(
        item.details.get("reason") == "invalid_path_rule"
        for item in diagnose_core_record_set(records, registry)
    )

    validate_core_final_record_set(records, registry, contexts=(context,))


def test_requirement_protection_update_is_not_hidden_by_an_invalid_plan_scope() -> None:
    """A malformed old Plan scope cannot mask a newly conflicting protection."""
    registry = _registry()
    before_requirement = _requirement()
    requirement_fields = thaw_json(before_requirement.data)
    assert type(requirement_fields) is dict
    requirement_fields.pop("id")
    requirement_fields.pop("type")
    requirement_fields.pop("_meta")
    requirement_fields["must_not_change"] = [
        {
            "rule_id": "rule.protected",
            "kind": "path",
            "path_rule": "src/protected.py",
            "description": "Protect the newly constrained implementation.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", requirement_fields)
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "A legacy malformed plan scope",
            "description": "Its invalid include must not suppress other validation.",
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
    stage = _stage()
    task = _scope_task("task.one", "src/protected.py")
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})
    context = CoreMutationContext(
        record_id="requirement.one",
        record_type="Requirement",
        operation="update",
        before_data=before_requirement.data,
        after_data=requirement.data,
        changed_fields=frozenset({"must_not_change"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"
    assert caught.value.details["scope_source"] == "requirement_protection"


def test_task_dependency_change_rejects_a_cycle_owned_by_an_unchanged_task() -> None:
    """A new graph cycle is blocked even when stable sorting chooses another owner."""
    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    stage = _stage()
    task_a = _scope_task("task.a", "src/a.py", dependency_ids=["task.z"])
    before_task_z = _scope_task("task.z", "src/z.py", dependency_ids=[])
    task_z = _scope_task("task.z", "src/z.py", dependency_ids=["task.a"])
    records = RecordSet(
        {item.record_id: item for item in (requirement, plan, stage, task_a, task_z)}
    )
    assert not any(
        item.details.get("reason") == "task_cycle"
        for item in diagnose_core_record_set(
            RecordSet(
                {item.record_id: item for item in (requirement, plan, stage, task_a, before_task_z)}
            ),
            registry,
        )
    )
    context = CoreMutationContext(
        record_id="task.z",
        record_type="Task",
        operation="update",
        before_data=before_task_z.data,
        after_data=task_z.data,
        changed_fields=frozenset({"depends_on_task_ids"}),
        explicit_embedded_removals=frozenset(),
    )

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.DEPENDENCY_CYCLE
    assert caught.value.details["reason"] == "task_cycle"
    assert caught.value.details["record_id"] == "task.a"


def test_task_targeting_an_excluded_plan_carve_out_is_rejected() -> None:
    registry = _registry()
    requirement = _requirement()
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "Implement strict planning",
            "description": "Add the core planning rules.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": ["src/generated/**"],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )
    stage = _stage()
    task = _record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Change generated output",
            "description": "Attempt to modify a plan carve-out.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/generated/client.py"],
                    "expected_after": "The generated client changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
        },
    )
    records = RecordSet({item.record_id: item for item in (requirement, plan, stage, task)})

    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            records, registry, changed_record_ids=frozenset({"task.one"})
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "task_path_intersects_protected_scope"


def test_contract_mock_digests_require_syntax_and_current_definition_equality() -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    common = {
        "owner_component_id": "api",
        "version": "v1",
        "status": "active",
        "method": "GET",
        "route": "/health",
        "request_schema": "EmptyRequest",
        "response_status": "200",
        "response_schema": "HealthResponse",
        "authentication_requirement": "none",
        "mock_path": "tests/mocks/health.yaml",
    }
    unbound = _record(
        "HttpContract",
        "contract.valid",
        common,
    )
    valid = _record(
        "HttpContract",
        "contract.valid",
        {
            **common,
            "mock_digest": "sha256:" + "a" * 64,
            "mock_contract_digest": definition_digest(unbound, registry),
        },
    )
    invalid = _record(
        "HttpContract",
        "contract.invalid",
        {
            **common,
            "mock_digest": "sha256:" + "A" * 64,
            "mock_contract_digest": "sha256:" + "c" * 64,
        },
    )

    assert not any(
        item.details.get("reason") == "invalid_mock_digest"
        for item in diagnose_core_record_set(RecordSet({valid.record_id: valid}), registry)
    )
    assert not any(
        item.details.get("reason") == "mock_contract_digest_mismatch"
        for item in diagnose_core_record_set(RecordSet({valid.record_id: valid}), registry)
    )
    assert any(
        item.details.get("reason") == "invalid_mock_digest"
        for item in diagnose_core_record_set(RecordSet({invalid.record_id: invalid}), registry)
    )
