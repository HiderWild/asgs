"""Whole-frontier activation bundle governance (Phase 6A A3).

``start_frontier`` activates the whole ready frontier of one Plan in a
single v3 bundle: exactly one ``planned → active`` update per ready stage,
no create/delete or other command mixed in, all stages of the same Plan,
and — after the activation — no ready stage left behind.  These tests pin
the narrow generic-mutation authorization and the final-state bundle
validator that together make the activation atomic and complete, and prove
the validator is registered in ``validate_core_final_record_set`` (a
shape violation that only the frontier validator can catch is rejected
through the full chain).
"""

from __future__ import annotations

from importlib.resources import files

import pytest

from asgs.core_records.models import CoreMutationContext
from asgs.core_records.mutation_policy import (
    _FRONTIER_COMMANDS,
    validate_frontier_activation_contexts,
    validate_generic_mutation,
)
from asgs.core_records.validation import validate_core_final_record_set
from asgs.errors import AsgsError, ErrorCode
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes

_TXN = "mcp-" + "b" * 64
_PLAN_ID = "plan.frontier"
_STAGE_A = "stage.frontier.a"
_STAGE_B = "stage.frontier.b"
_STAGE_C = "stage.frontier.c"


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


def _plan(execution_status: str = "active") -> LoadedRecord:
    return _loaded(
        "Plan",
        _PLAN_ID,
        {
            "summary": "Frontier activation plan",
            "description": "The whole-frontier activation bundle.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": execution_status,
        },
    )


def _stage(
    stage_id: str,
    status: str = "planned",
    depends_on: tuple[str, ...] = (),
    plan_id: str = _PLAN_ID,
) -> LoadedRecord:
    return _loaded(
        "PlanStage",
        stage_id,
        {
            "plan_id": plan_id,
            "ordinal": 1,
            "summary": f"Stage {stage_id}",
            "description": "A frontier stage.",
            "status": status,
            "depends_on_stage_ids": list(depends_on),
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The frontier applies."],
        },
    )


def _stage_result(stage_id: str, result_id: str) -> LoadedRecord:
    return _loaded(
        "StageResult",
        result_id,
        {
            "stage_id": stage_id,
            "plan_id": _PLAN_ID,
            "subject_type": "stage",
            "subject_id": stage_id,
            "outcome": "passed",
            "test_evidence_ids": ["evidence.one"],
            "observed_at": "2026-08-15T00:00:00Z",
        },
    )


def _requirement() -> LoadedRecord:
    return _loaded(
        "Requirement",
        "requirement.one",
        {
            "summary": "Frontier requirement",
            "description": "Anchor the frontier plan.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "The whole frontier activates atomically.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.frontier",
                    "actor": "maintainer",
                    "situation": "a plan must be scheduled",
                    "action": "activates the whole frontier",
                    "expected_result": "every ready stage starts atomically",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.frontier",
                    "description": "The activation bundle is complete.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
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
            "observed_at": "2026-08-15T00:00:00Z",
        },
    )


def _test_case() -> LoadedRecord:
    return _loaded(
        "ModuleTestCase",
        "moduletestcase.one",
        {
            "summary": "Frontier gate test",
            "purpose": "Produce evidence for the frontier.",
            "definition_status": "active",
            "verifies_criterion_ids": ["requirement.one#criterion.frontier"],
            "required_platforms": ["windows"],
            "required_evidence_kinds": ["assertion_report"],
            "target_module_id": "asgs.frontier",
            "inputs": ["a frontier"],
            "expected_outputs": ["an activation"],
            "setup": ["seed the fixture"],
            "fixtures": ["tests/fixtures/frontier.yaml"],
            "assertions": ["the frontier activates"],
            "cleanup": ["remove artifacts"],
        },
    )


def _test_binding() -> LoadedRecord:
    return _loaded(
        "TestBinding",
        "testbinding.one",
        {
            "test_case_id": "moduletestcase.one",
            "test_method": "framework_test",
            "runner_id": "pytest",
            "paths": ["tests/test_frontier.py"],
            "supported_platforms": ["windows"],
            "artifact_role": "source_test",
            "covers_step_ids": [],
            "produces_evidence_kinds": ["assertion_report"],
        },
    )


def _record_set(*records: LoadedRecord) -> RecordSet:
    return RecordSet({record.record_id: record for record in records})


def _frontier_update_context(
    *,
    stage_id: str,
    before_status: str = "planned",
    after_status: str = "active",
    command_name: str = "start_frontier",
    plan_id: str = _PLAN_ID,
    changed_fields: frozenset[str] | None = None,
    operation_shapes: tuple[tuple[str, str], ...] = (("set", "status"),),
) -> CoreMutationContext:
    before = {
        "id": stage_id,
        "type": "PlanStage",
        "plan_id": plan_id,
        "ordinal": 1,
        "summary": f"Stage {stage_id}",
        "description": "A frontier stage.",
        "status": before_status,
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["The frontier applies."],
    }
    after = {**before, "status": after_status}
    return CoreMutationContext(
        record_id=stage_id,
        record_type="PlanStage",
        operation="update",
        before_data=before,
        after_data=after,
        changed_fields=frozenset({"status"}) if changed_fields is None else changed_fields,
        explicit_embedded_removals=frozenset(),
        operation_shapes=operation_shapes,
        command_name=command_name,
    )


def _context_from_final_record(
    final: RecordSet,
    stage_id: str,
    *,
    before_status: str = "planned",
    command_name: str = "start_frontier",
) -> CoreMutationContext:
    """One context whose after data matches the final record byte for byte."""
    record = final.by_id[stage_id]
    after = dict(record.data)
    before = {**after, "status": before_status}
    return CoreMutationContext(
        record_id=stage_id,
        record_type="PlanStage",
        operation="update",
        before_data=before,
        after_data=after,
        changed_fields=frozenset({"status"}),
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "status"),),
        command_name=command_name,
    )


def _assert_rejected(contexts: tuple[CoreMutationContext, ...], records: RecordSet) -> AsgsError:
    with pytest.raises(AsgsError) as caught:
        validate_frontier_activation_contexts(contexts, records)
    return caught.value


def test_frontier_commands_are_exactly_the_two_activation_actions() -> None:
    assert _FRONTIER_COMMANDS == frozenset({"start_frontier", "extreme_start"})


def test_frontier_bundle_accepts_one_update_per_ready_stage() -> None:
    # Fork plan (A→B, A→C) with no result on A: the only ready stage is A,
    # so one update is a complete activation and B/C legitimately stay
    # planned (their dependency has no current result yet).
    context = _frontier_update_context(stage_id=_STAGE_A)
    records = _record_set(
        _requirement(),
        _plan(),
        _stage(_STAGE_A, "active"),
        _stage(_STAGE_B, "planned", depends_on=(_STAGE_A,)),
        _stage(_STAGE_C, "planned", depends_on=(_STAGE_A,)),
    )
    validate_frontier_activation_contexts((context,), records)


def test_frontier_bundle_rejects_a_mixed_second_command() -> None:
    contexts = (
        _frontier_update_context(stage_id=_STAGE_A),
        _frontier_update_context(
            stage_id=_STAGE_B, command_name="complete_task", plan_id="plan.other"
        ),
    )
    error = _assert_rejected(contexts, _record_set())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION
    assert error.details["required_command"] == "start_frontier"


def test_frontier_bundle_rejects_mixed_command_names() -> None:
    contexts = (
        _frontier_update_context(stage_id=_STAGE_A),
        _frontier_update_context(stage_id=_STAGE_B, command_name=None),
    )
    error = _assert_rejected(contexts, _record_set())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_frontier_bundle_rejects_a_stage_that_is_not_planned() -> None:
    context = _frontier_update_context(stage_id=_STAGE_A, before_status="active")
    error = _assert_rejected((context,), _record_set())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_frontier_bundle_rejects_an_extra_changed_field() -> None:
    context = _frontier_update_context(
        stage_id=_STAGE_A,
        changed_fields=frozenset({"status", "ordinal"}),
        operation_shapes=(("set", "status"), ("set", "ordinal")),
    )
    error = _assert_rejected((context,), _record_set())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_frontier_bundle_rejects_stages_in_different_plans() -> None:
    contexts = (
        _frontier_update_context(stage_id=_STAGE_A),
        _frontier_update_context(stage_id=_STAGE_B, plan_id="plan.other"),
    )
    error = _assert_rejected(contexts, _record_set())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_frontier_bundle_rejects_a_stage_whose_final_status_is_not_active() -> None:
    context = _frontier_update_context(stage_id=_STAGE_A)
    records = _record_set(_plan(), _stage(_STAGE_A, "planned"))
    error = _assert_rejected((context,), records)
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION
    assert error.details["requested"] == "stage_final_state_mismatch"


def test_frontier_bundle_rejects_an_incomplete_activation() -> None:
    """A bundle that omits a ready stage leaves it ready in the final set."""
    context = _frontier_update_context(stage_id=_STAGE_A)
    records = _record_set(
        _plan(),
        _stage(_STAGE_A, "active"),
        _stage(_STAGE_B, "planned", depends_on=(_STAGE_A,)),
        _stage(_STAGE_C, "planned", depends_on=(_STAGE_A,)),
        _stage_result(_STAGE_A, "result.frontier.a"),
    )
    error = _assert_rejected((context,), records)
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION
    assert error.details["requested"] == "ready_stage_not_activated"


def test_frontier_bundle_accepts_a_complete_activation_through_the_full_chain() -> None:
    records = _record_set(
        _requirement(),
        _plan(),
        _stage(_STAGE_A, "active"),
        _stage(_STAGE_B, "planned", depends_on=(_STAGE_A,)),
        _stage(_STAGE_C, "planned", depends_on=(_STAGE_A,)),
        _evidence(),
        _test_case(),
        _test_binding(),
    )
    contexts = (_context_from_final_record(records, _STAGE_A),)
    registry = _registry()
    validate_core_final_record_set(records, registry, contexts=contexts)


def test_frontier_bundle_incomplete_activation_is_rejected_through_the_full_chain() -> None:
    """Registration proof: only the frontier validator can catch this bundle."""
    records = _record_set(
        _plan(),
        _stage(_STAGE_A, "active"),
        _stage(_STAGE_B, "planned", depends_on=(_STAGE_A,)),
        _stage(_STAGE_C, "planned", depends_on=(_STAGE_A,)),
        _stage_result(_STAGE_A, "result.frontier.a"),
        _evidence(),
        _test_case(),
        _test_binding(),
    )
    contexts = (_context_from_final_record(records, _STAGE_A),)
    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, _registry(), contexts=contexts)
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["requested"] == "ready_stage_not_activated"


def test_frontier_bundle_non_planned_noop_is_rejected_through_the_full_chain() -> None:
    """Registration proof: a no-op update on an active stage passes generic CRUD."""
    records = _record_set(_plan(), _stage(_STAGE_A, "active"))
    context = _context_from_final_record(records, _STAGE_A, before_status="active")
    context = CoreMutationContext(
        record_id=context.record_id,
        record_type=context.record_type,
        operation="update",
        before_data=context.before_data,
        after_data=context.after_data,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "status"),),
        command_name="start_frontier",
    )
    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, _registry(), contexts=(context,))
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_unregistered_command_name_does_not_authorize_a_frontier_update() -> None:
    """A command name that authorizes nothing cannot smuggle a status patch."""
    records = _record_set(_plan(), _stage(_STAGE_A, "active"))
    context = _context_from_final_record(records, _STAGE_A, command_name="activate_everything")
    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, _registry(), contexts=(context,))
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_generic_update_of_stage_status_requires_the_frontier_command() -> None:
    """Generic CRUD (no command name) can never move a Stage to ``active``."""
    before = {
        "id": _STAGE_A,
        "type": "PlanStage",
        "plan_id": _PLAN_ID,
        "status": "planned",
    }
    after = {**before, "status": "active"}
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="update",
            record_id=_STAGE_A,
            record_type="PlanStage",
            before=before,
            after=after,
            changed_fields=frozenset({"status"}),
            explicit_embedded_removals=frozenset(),
            command_name=None,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_frontier_command_authorizes_only_narrow_plan_stage_updates() -> None:
    """start_frontier never authorizes creates, deletes, or other record types."""
    stage_before = {"id": _STAGE_A, "type": "PlanStage", "plan_id": _PLAN_ID, "status": "planned"}
    stage_after = {**stage_before, "status": "active"}
    for operation, record_type, before, after in (
        ("create", "PlanStage", None, stage_after),
        ("delete", "PlanStage", stage_before, None),
        ("update", "Task", stage_before, stage_after),
    ):
        with pytest.raises(AsgsError) as caught:
            validate_generic_mutation(
                operation=operation,  # type: ignore[arg-type]
                record_id=_STAGE_A,
                record_type=record_type,
                before=before,
                after=after,
                changed_fields=frozenset({"status"}),
                explicit_embedded_removals=frozenset(),
                command_name="start_frontier",
            )
        assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
