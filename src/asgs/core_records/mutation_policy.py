"""One generic CRUD policy shared by single-record and bundle planners."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Literal

from asgs.core_records.models import (
    CONTRACT_RECORD_TYPES,
    CoreMutationContext,
    _strict_value_equal,
    is_core_record_type,
)
from asgs.errors import AsgsError, ErrorCode

if TYPE_CHECKING:
    from asgs.records.loader import RecordSet


_SYSTEM_ONLY_TYPES = frozenset({"TestEvidence", "TaskResult", "StageResult"})
_CREATE_FORBIDDEN = {
    "Plan": ("execution_status", "not_started", "create_plan_with_stages"),
    "PlanStage": ("status", "planned", "create_plan_with_stages"),
    "TestEvidence": ("type", "create", "record_test_evidence"),
    "TaskResult": ("type", "create", "complete_task"),
    "StageResult": ("type", "create", "complete_stage"),
}
_CREATE_INITIAL = {
    "Requirement": ("lifecycle_status", "active"),
    "Task": ("status", "planned"),
    "AgentBootstrapProfile": ("status", "active"),
    "ModuleTestCase": ("definition_status", "active"),
    "UserJourneyTestCase": ("definition_status", "active"),
    **{record_type: ("status", "provisional") for record_type in CONTRACT_RECORD_TYPES},
}
_UPDATE_RULES = {
    "Requirement": ("lifecycle_status", frozenset({"active"}), "retire_requirement"),
    "Plan": ("execution_status", frozenset({"not_started"}), "plan_lifecycle_command"),
    "PlanStage": ("status", frozenset({"planned"}), "stage_lifecycle_command"),
    "Task": ("status", frozenset({"planned"}), "task_lifecycle_command"),
    "AgentBootstrapProfile": ("status", frozenset({"active"}), "profile_lifecycle_command"),
    "ModuleTestCase": ("definition_status", frozenset({"active"}), "test_case_lifecycle_command"),
    "UserJourneyTestCase": (
        "definition_status",
        frozenset({"active"}),
        "test_case_lifecycle_command",
    ),
    **{
        record_type: ("status", frozenset({"provisional", "active"}), "contract_lifecycle_command")
        for record_type in CONTRACT_RECORD_TYPES
    },
}
_FORBIDDEN_UPDATE_FIELDS = {
    "Requirement": frozenset({"lifecycle_status"}),
    "Plan": frozenset({"execution_status"}),
    "PlanStage": frozenset(
        {"plan_id", "ordinal", "depends_on_stage_ids", "status", "blocked_reason", "rework_reason"}
    ),
    "Task": frozenset({"stage_id", "status", "blocked_reason", "rework_reason"}),
    "AgentBootstrapProfile": frozenset({"status"}),
    "ModuleTestCase": frozenset({"definition_status"}),
    "UserJourneyTestCase": frozenset({"definition_status"}),
    **{record_type: frozenset({"status"}) for record_type in CONTRACT_RECORD_TYPES},
    "TestBinding": frozenset({"binding_state"}),
}
_DELETE_INITIAL = {
    "Requirement": ("lifecycle_status", "active"),
    "Plan": ("execution_status", "not_started"),
    "PlanStage": ("status", "planned"),
    "Task": ("status", "planned"),
    "AgentBootstrapProfile": ("status", "active"),
    "ModuleTestCase": ("definition_status", "active"),
    "UserJourneyTestCase": ("definition_status", "active"),
    **{record_type: ("status", "provisional") for record_type in CONTRACT_RECORD_TYPES},
}
_DELETE_FORBIDDEN = {
    "Plan": ("execution_status", "delete", "delete_plan_with_stages"),
    "PlanStage": ("status", "delete", "delete_plan_stage"),
}
# Recovery starts (spec §8.4/§8.5 lines 571/641): a ``start_stage`` /
# ``start_task`` may clear exactly the reason its before state carries (spec
# line 1098).  ``planned`` carries no reason slot at all.
_START_REASON_FIELDS_BY_SOURCE: dict[str, frozenset[str]] = {
    "blocked": frozenset({"blocked_reason"}),
    "rework_required": frozenset({"rework_reason"}),
}
_PLAN_STRUCTURE_COMMANDS = frozenset(
    {
        "create_plan_with_stages",
        "add_plan_stage",
        "update_plan_structure",
        "delete_plan_stage",
        "delete_plan_with_stages",
    }
)
_COMPLETION_COMMANDS = frozenset({"complete_task", "complete_stage", "complete_plan"})
_CANCELLATION_COMMANDS = frozenset({"cancel_plan"})
_TODO_DUMP_COMMANDS = frozenset({"todo_dump_finished"})
_EXEC_TRAJ_UNDO_COMMANDS = frozenset({"todo_undo_finished"})
# §2.3 ②: both activation paths share the one frontier bundle validator;
# ``extreme_start`` (Phase 6B) lands with the extreme capability.
_FRONTIER_COMMANDS = frozenset({"start_frontier", "extreme_start"})
# §2.3 ③: a completed Plan must not leave behind any Task that is still
# planned, running, paused, blocked, or under rework (a Plan status update
# must never mask unfinished Tasks).
_PLAN_COMPLETION_INCOMPLETE_TASK_STATES = frozenset(
    {"planned", "active", "paused", "blocked", "rework_required"}
)
_STRUCTURE_UPDATE_FIELDS = frozenset({"ordinal", "depends_on_stage_ids"})
_STRUCTURE_UPDATE_OPERATION_SHAPES = (
    ("set", "ordinal"),
    ("set", "depends_on_stage_ids"),
)
_PLAN_DRAFT_LIST_BOUNDS = {
    "requirement_ids": (1, 100),
    "included_components": (0, 100),
    "included_paths": (1, 100),
    "included_behaviors": (0, 100),
    "excluded_components": (0, 100),
    "excluded_paths": (0, 100),
    "excluded_behaviors": (0, 100),
}
_PLAN_STAGE_DRAFT_LIST_BOUNDS = {
    "depends_on_stage_ids": (0, 14),
    "entry_conditions": (0, 100),
    "expected_results": (0, 100),
    "completion_conditions": (1, 100),
}
_EMBEDDED_FIELDS = {
    ("Requirement", "user_stories"): "story_id",
    ("Requirement", "acceptance_criteria"): "criterion_id",
    ("UserJourneyTestCase", "steps"): "step_id",
}
_LIFECYCLE_COMMANDS: dict[str, tuple[frozenset[str], str, frozenset[str], str, frozenset[str]]] = {
    "retire_requirement": (
        frozenset({"Requirement"}),
        "lifecycle_status",
        frozenset({"active"}),
        "retired",
        frozenset(),
    ),
    "retire_agent_profile": (
        frozenset({"AgentBootstrapProfile"}),
        "status",
        frozenset({"active"}),
        "retired",
        frozenset(),
    ),
    "retire_test_case": (
        frozenset({"ModuleTestCase", "UserJourneyTestCase"}),
        "definition_status",
        frozenset({"active"}),
        "retired",
        frozenset(),
    ),
    "activate_contract": (
        CONTRACT_RECORD_TYPES,
        "status",
        frozenset({"provisional"}),
        "active",
        frozenset(),
    ),
    "retire_contract": (
        CONTRACT_RECORD_TYPES,
        "status",
        frozenset({"provisional", "active"}),
        "retired",
        frozenset(),
    ),
    "start_plan": (
        frozenset({"Plan"}),
        "execution_status",
        frozenset({"not_started"}),
        "active",
        frozenset(),
    ),
    "pause_plan": (
        frozenset({"Plan"}),
        "execution_status",
        frozenset({"active"}),
        "paused",
        frozenset(),
    ),
    "resume_plan": (
        frozenset({"Plan"}),
        "execution_status",
        frozenset({"paused"}),
        "active",
        frozenset(),
    ),
    "block_plan": (
        frozenset({"Plan"}),
        "execution_status",
        frozenset({"active", "paused"}),
        "blocked",
        frozenset({"blocked_reason"}),
    ),
    "start_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"planned", "blocked", "rework_required"}),
        "active",
        frozenset({"blocked_reason", "rework_reason"}),
    ),
    "pause_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"active"}),
        "paused",
        frozenset(),
    ),
    "resume_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"paused"}),
        "active",
        frozenset(),
    ),
    "block_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"active", "paused"}),
        "blocked",
        frozenset({"blocked_reason"}),
    ),
    "rework_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"completed"}),
        "rework_required",
        frozenset({"rework_reason"}),
    ),
    "cancel_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"planned", "active", "paused", "blocked"}),
        "cancelled",
        frozenset(),
    ),
    "start_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"planned", "blocked", "rework_required"}),
        "active",
        frozenset({"blocked_reason", "rework_reason"}),
    ),
    "pause_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"active"}),
        "paused",
        frozenset(),
    ),
    "resume_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"paused"}),
        "active",
        frozenset(),
    ),
    "block_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"active", "paused"}),
        "blocked",
        frozenset({"blocked_reason"}),
    ),
    "rework_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"completed"}),
        "rework_required",
        frozenset({"rework_reason"}),
    ),
    "cancel_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"planned", "active", "paused", "blocked"}),
        "cancelled",
        frozenset(),
    ),
}


def _state_transition(
    record_id: str,
    field: str,
    current: object,
    requested: object,
    required_command: str,
) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Generic record mutation is not permitted in the current lifecycle state.",
        details={
            "record_id": record_id,
            "field": field,
            "current": current,
            "requested": requested,
            "required_command": required_command,
        },
    )


def _value(data: Mapping[str, object] | None, field: str) -> object:
    return None if data is None else data.get(field)


def _embedded_ids(data: Mapping[str, object], field: str, id_field: str) -> frozenset[str]:
    value = data.get(field, ())
    if not isinstance(value, (list, tuple)):
        return frozenset()
    return frozenset(
        item[id_field]
        for item in value
        if isinstance(item, Mapping) and type(item.get(id_field)) is str
    )


def _validate_embedded_stable_ids(
    *,
    record_id: str,
    record_type: str,
    before: Mapping[str, object],
    after: Mapping[str, object],
    explicit_embedded_removals: frozenset[tuple[str, str]],
) -> None:
    for (owner_type, field), id_field in _EMBEDDED_FIELDS.items():
        if owner_type != record_type:
            continue
        removed = _embedded_ids(before, field, id_field) - _embedded_ids(after, field, id_field)
        allowed = {
            embedded_id
            for removal_field, embedded_id in explicit_embedded_removals
            if removal_field == field
        }
        if removed - allowed:
            raise _state_transition(
                record_id,
                field,
                _value(before, field),
                _value(after, field),
                "remove_embedded_by_id",
            )


def _authorized_lifecycle_update(
    *,
    record_id: str,
    record_type: str,
    before: Mapping[str, object],
    after: Mapping[str, object],
    changed_fields: frozenset[str],
    command_name: str | None,
) -> bool:
    """Allow exactly the narrow state transition named by a v3 bundle command."""
    if command_name is None:
        return False
    transition = _LIFECYCLE_COMMANDS.get(command_name)
    if transition is None:
        return False
    allowed_types, state_field, source_states, target_state, allowed_extra_fields = transition
    if record_type not in allowed_types:
        raise _state_transition(
            record_id,
            state_field,
            _value(before, state_field),
            _value(after, state_field),
            "lifecycle_command",
        )
    if (
        _value(before, state_field) not in source_states
        or _value(after, state_field) != target_state
    ):
        raise _state_transition(
            record_id,
            state_field,
            _value(before, state_field),
            _value(after, state_field),
            command_name,
        )
    allowed_fields = {state_field} | allowed_extra_fields
    if record_type in CONTRACT_RECORD_TYPES:
        allowed_fields.add("mock_contract_digest")
    if command_name in {"start_stage", "start_task"}:
        # Recovery starts: the before state picks which one reason field may
        # change (``blocked`` → ``blocked_reason``, ``rework_required`` →
        # ``rework_reason``, ``planned`` → none), and that field may only be
        # cleared — its after value must be None.
        allowed_fields = {state_field}
        before_state = _value(before, state_field)
        if type(before_state) is str:
            allowed_fields |= _START_REASON_FIELDS_BY_SOURCE.get(before_state, frozenset())
        for field in sorted(changed_fields - allowed_fields):
            raise _state_transition(
                record_id,
                field,
                _value(before, field),
                _value(after, field),
                command_name,
            )
        for field in sorted(changed_fields & frozenset({"blocked_reason", "rework_reason"})):
            if _value(after, field) is not None:
                raise _state_transition(
                    record_id,
                    field,
                    _value(before, field),
                    _value(after, field),
                    command_name,
                )
        return True
    for field in sorted(changed_fields - allowed_fields):
        raise _state_transition(
            record_id,
            field,
            _value(before, field),
            _value(after, field),
            command_name,
        )
    return True


def validate_lifecycle_bundle_contexts(contexts: Sequence[CoreMutationContext]) -> None:
    """Reserve each named lifecycle action for one exact v3 mutation.

    A bundle command name is shared by all of its inner mutations.  Checking
    only each mutation would let a manually assembled bundle retire several
    definitions behind one lifecycle request, even though the public service
    intentionally exposes one expected-revision transition at a time.
    """
    lifecycle_contexts = [
        context for context in contexts if context.command_name in _LIFECYCLE_COMMANDS
    ]
    if not lifecycle_contexts:
        return
    command_name = lifecycle_contexts[0].command_name
    assert command_name is not None  # Selected only from named lifecycle contexts.
    if (
        len(contexts) == 1
        and len(lifecycle_contexts) == 1
        and contexts[0].command_name == command_name
    ):
        return
    raise _state_transition(
        lifecycle_contexts[0].record_id,
        "command_name",
        len(contexts),
        command_name,
        command_name,
    )


def _plan_structure_update_authorized(
    *,
    record_type: str,
    operation: Literal["create", "update", "delete"],
    command_name: str | None,
) -> bool:
    """Return whether this one mutation belongs to a bounded Plan action.

    The stronger, multi-record shape check lives in
    :func:`validate_plan_structure_bundle_contexts`.  This local permission
    exists only so generic CRUD policy does not reject its deliberately narrow
    Plan/PlanStage mutations before that final-state check can inspect them.
    """
    if command_name == "create_plan_with_stages":
        return operation == "create" and record_type in {"Plan", "PlanStage"}
    if command_name == "add_plan_stage":
        return operation == "create" and record_type == "PlanStage"
    if command_name == "update_plan_structure":
        return operation == "update" and record_type == "PlanStage"
    if command_name == "delete_plan_stage":
        return operation == "delete" and record_type == "PlanStage"
    return (
        command_name == "delete_plan_with_stages"
        and operation == "delete"
        and record_type in {"Plan", "PlanStage"}
    )


def _completion_mutation_authorized(
    *,
    record_type: str,
    operation: Literal["create", "update", "delete"],
    command_name: str | None,
) -> bool:
    """Return whether this one mutation belongs to a bounded completion action.

    This local permission exists only so generic CRUD policy does not reject
    the deliberately narrow result-create and status-update mutations before
    the final-state completion validator (:func:`validate_completion_bundle_contexts`)
    can inspect the whole bundle.  ``record_test_evidence`` is the one
    system-only create authorized here; it has no multi-change bundle shape.
    """
    if command_name == "complete_task":
        return (operation == "create" and record_type == "TaskResult") or (
            operation == "update" and record_type == "Task"
        )
    if command_name == "complete_stage":
        return (operation == "create" and record_type == "StageResult") or (
            operation == "update" and record_type == "PlanStage"
        )
    if command_name == "complete_plan":
        return operation == "update" and record_type == "Plan"
    if command_name == "record_test_evidence":
        return operation == "create" and record_type == "TestEvidence"
    return False


def _cancellation_mutation_authorized(
    *,
    record_type: str,
    operation: Literal["create", "update", "delete"],
    command_name: str | None,
) -> bool:
    """Return whether this one mutation belongs to a bounded cancellation action.

    This local permission exists only so generic CRUD policy does not reject
    the deliberately narrow status updates before the final-state cancellation
    validator (:func:`validate_cancellation_bundle_contexts`) can inspect the
    whole bundle.  Only the ``cancel_plan`` command name authorizes updates of
    Plan/PlanStage/Task records.
    """
    return (
        command_name == "cancel_plan"
        and operation == "update"
        and record_type in {"Plan", "PlanStage", "Task"}
    )


def _todo_dump_mutation_authorized(
    *,
    record_type: str,
    operation: Literal["create", "update", "delete"],
    command_name: str | None,
) -> bool:
    """Return whether this one mutation belongs to a bounded todo dump action.

    This local permission exists only so generic CRUD policy does not reject
    the deliberately narrow Task ``exec_traj`` update before the
    final-state dump validator (:func:`validate_exec_traj_dump_bundle_contexts`)
    can inspect the whole bundle.  Joining the ``lifecycle_authorized`` OR
    chain is required: ``_UPDATE_RULES`` would otherwise reject the dump on an
    active or completed Task (only ``planned`` Tasks are generically editable).
    """
    return command_name == "todo_dump_finished" and operation == "update" and record_type == "Task"


def _todo_undo_mutation_authorized(
    *,
    record_type: str,
    operation: Literal["create", "update", "delete"],
    command_name: str | None,
) -> bool:
    """Return whether this one mutation belongs to a bounded todo undo action.

    The mirror of :func:`_todo_dump_mutation_authorized` for the
    ``todo_undo_finished`` exec_traj unset: generic CRUD policy must not
    reject the narrow Task update before the final-state undo validator
    (:func:`validate_exec_traj_undo_bundle_contexts`) can inspect the bundle.
    """
    return command_name == "todo_undo_finished" and operation == "update" and record_type == "Task"


def _frontier_mutation_authorized(
    *,
    record_type: str,
    operation: Literal["create", "update", "delete"],
    command_name: str | None,
) -> bool:
    """Return whether this one mutation belongs to a bounded frontier action.

    This local permission exists only so generic CRUD policy does not reject
    the deliberately narrow PlanStage ``planned → active`` updates before the
    final-state frontier validator (:func:`validate_frontier_activation_contexts`)
    can inspect the whole bundle.  Joining the ``lifecycle_authorized`` OR
    chain is required, exactly like :func:`_todo_dump_mutation_authorized`:
    ``_UPDATE_RULES`` only lets a ``planned`` PlanStage be edited generically,
    and ``_FORBIDDEN_UPDATE_FIELDS`` forbids the ``status`` field outright —
    both would reject the activation on an already-started Stage.
    """
    return (
        command_name in _FRONTIER_COMMANDS and operation == "update" and record_type == "PlanStage"
    )


def _plan_stage_parent_id(context: CoreMutationContext) -> object:
    data = context.after_data if context.after_data is not None else context.before_data
    return _value(data, "plan_id")


def _plan_structure_references(
    record_id: str,
    references: Sequence[Mapping[str, str]],
) -> AsgsError:
    return AsgsError(
        ErrorCode.REFERENCE_VIOLATION,
        "Plan structure action would leave related dynamic facts behind.",
        details={"record_id": record_id, "references": [dict(item) for item in references]},
    )


def _plan_deletion_dynamic_fact_references(
    final_records: "RecordSet",
    plan_id: str,
    stage_ids: frozenset[str],
) -> tuple[Mapping[str, str], ...]:
    """Find future dynamic facts that prohibit a reserved Plan deletion.

    This is deliberately a final-state validation companion to the high-level
    Plan service.  A caller can construct a durable bundle without going
    through that service, so reserving the command name is only safe when the
    final validator applies the same Approval/Result ownership boundary.
    """
    references: list[Mapping[str, str]] = []
    task_ids = {
        record.record_id
        for record in final_records.by_id.values()
        if record.type == "Task" and record.data.get("stage_id") in stage_ids
    }
    for record in final_records.by_id.values():
        if record.type in {"Approval", "PlanApproval"} and (
            record.data.get("subject_id") in stage_ids | task_ids
            or record.data.get("plan_id") == plan_id
            or (
                record.data.get("subject_type") == "plan"
                and record.data.get("subject_id") == plan_id
            )
        ):
            references.append({"record_id": record.record_id, "reason": "approval_in_plan"})
        if record.type in {"TaskResult", "StageResult"} and (
            record.data.get("stage_id") in stage_ids
            or record.data.get("task_id") in task_ids
            or record.data.get("subject_id") in stage_ids | task_ids
        ):
            references.append({"record_id": record.record_id, "reason": "result_in_plan"})
    return tuple(references)


def _stage_deletion_dynamic_fact_references(
    final_records: "RecordSet",
    stage_id: str,
) -> tuple[Mapping[str, str], ...]:
    """Find durable facts that would become orphaned by one Stage deletion."""
    references: list[Mapping[str, str]] = []
    for record in final_records.by_id.values():
        if record.type in {"Approval", "PlanApproval"} and (
            record.data.get("subject_id") == stage_id or record.data.get("stage_id") == stage_id
        ):
            references.append({"record_id": record.record_id, "reason": "approval_for_stage"})
        if record.type in {"TaskResult", "StageResult"} and (
            record.data.get("stage_id") == stage_id
            or (
                record.data.get("subject_type") == "stage"
                and record.data.get("subject_id") == stage_id
            )
        ):
            references.append({"record_id": record.record_id, "reason": "result_for_stage"})
    return tuple(references)


def _structure_context_error(
    context: CoreMutationContext,
    requested: object,
    required_command: str,
) -> AsgsError:
    return _state_transition(
        context.record_id,
        "command_name",
        context.command_name,
        requested,
        required_command,
    )


def _validate_structure_payload_list_bounds(
    context: CoreMutationContext,
    bounds: Mapping[str, tuple[int, int]],
    command_name: str,
) -> None:
    """Keep raw named bundles inside the corresponding public DTO bounds."""
    for field, (minimum, maximum) in bounds.items():
        value = _value(context.after_data, field)
        count = len(value) if type(value) is tuple else None
        if count is None or not minimum <= count <= maximum:
            raise _structure_context_error(
                context,
                {"field": field, "count": count},
                command_name,
            )


def validate_plan_structure_bundle_contexts(
    contexts: Sequence[CoreMutationContext],
    final_records: "RecordSet",
) -> None:
    """Reserve Plan structural commands for exact, final-state-safe bundles.

    A durable v3 bundle is public enough that a caller could otherwise forge a
    special ``command_name`` around arbitrary generic mutations.  The action
    services intentionally expose only five shapes; validate them at the same
    final-state boundary that validates DAG integrity and typed references.
    """
    special_contexts = [
        context for context in contexts if context.command_name in _PLAN_STRUCTURE_COMMANDS
    ]
    if not special_contexts:
        return
    first = special_contexts[0]
    command_name = first.command_name
    assert command_name is not None
    if len(special_contexts) != len(contexts) or any(
        context.command_name != command_name for context in contexts
    ):
        raise _structure_context_error(first, command_name, command_name)

    if command_name == "create_plan_with_stages":
        plans = [
            context
            for context in contexts
            if context.operation == "create" and context.record_type == "Plan"
        ]
        stages = [
            context
            for context in contexts
            if context.operation == "create" and context.record_type == "PlanStage"
        ]
        if (
            len(plans) != 1
            or not 1 <= len(stages) <= 15
            or len(contexts) != len(plans) + len(stages)
        ):
            raise _structure_context_error(first, len(contexts), command_name)
        plan_context = plans[0]
        if _value(plan_context.after_data, "execution_status") != "not_started" or any(
            _plan_stage_parent_id(stage) != plan_context.record_id
            or _value(stage.after_data, "status") != "planned"
            for stage in stages
        ):
            raise _structure_context_error(first, "invalid initial Plan structure", command_name)
        _validate_structure_payload_list_bounds(
            plan_context,
            _PLAN_DRAFT_LIST_BOUNDS,
            command_name,
        )
        for stage in stages:
            _validate_structure_payload_list_bounds(
                stage,
                _PLAN_STAGE_DRAFT_LIST_BOUNDS,
                command_name,
            )
        return

    if command_name == "add_plan_stage":
        if len(contexts) != 1:
            raise _structure_context_error(first, len(contexts), command_name)
        stage = first
        plan_id = _plan_stage_parent_id(stage)
        plan_record = final_records.by_id.get(plan_id) if type(plan_id) is str else None
        if (
            stage.operation != "create"
            or stage.record_type != "PlanStage"
            or _value(stage.after_data, "status") != "planned"
            or plan_record is None
            or plan_record.type != "Plan"
            or plan_record.data.get("execution_status") != "not_started"
        ):
            raise _structure_context_error(
                first, "one planned Stage in an unstarted Plan", command_name
            )
        _validate_structure_payload_list_bounds(
            stage,
            _PLAN_STAGE_DRAFT_LIST_BOUNDS,
            command_name,
        )
        return

    if command_name == "update_plan_structure":
        if not 1 <= len(contexts) <= 15:
            raise _structure_context_error(first, len(contexts), command_name)
        plan_ids = {_plan_stage_parent_id(context) for context in contexts}
        if (
            any(
                context.operation != "update"
                or context.record_type != "PlanStage"
                or context.changed_fields != _STRUCTURE_UPDATE_FIELDS
                or context.operation_shapes != _STRUCTURE_UPDATE_OPERATION_SHAPES
                for context in contexts
            )
            or len(plan_ids) != 1
        ):
            raise _structure_context_error(
                first, "PlanStage ordinal/dependency updates", command_name
            )
        plan_id = next(iter(plan_ids))
        plan_record = final_records.by_id.get(plan_id) if type(plan_id) is str else None
        if (
            plan_record is None
            or plan_record.type != "Plan"
            or plan_record.data.get("execution_status") != "not_started"
        ):
            raise _structure_context_error(first, "stages in one unstarted Plan", command_name)
        return

    if command_name == "delete_plan_stage":
        if len(contexts) != 1:
            raise _structure_context_error(first, len(contexts), command_name)
        stage = first
        plan_id = _plan_stage_parent_id(stage)
        plan_record = final_records.by_id.get(plan_id) if type(plan_id) is str else None
        if (
            stage.operation != "delete"
            or stage.record_type != "PlanStage"
            or _value(stage.before_data, "status") != "planned"
            or plan_record is None
            or plan_record.type != "Plan"
            or plan_record.data.get("execution_status") != "not_started"
        ):
            raise _structure_context_error(
                first, "one planned Stage in an unstarted Plan", command_name
            )
        references = _stage_deletion_dynamic_fact_references(final_records, stage.record_id)
        if references:
            raise _plan_structure_references(stage.record_id, references)
        return

    assert command_name == "delete_plan_with_stages"
    plans = [
        context
        for context in contexts
        if context.operation == "delete" and context.record_type == "Plan"
    ]
    stages = [
        context
        for context in contexts
        if context.operation == "delete" and context.record_type == "PlanStage"
    ]
    if len(plans) != 1 or len(stages) > 15 or len(contexts) != len(plans) + len(stages):
        raise _structure_context_error(first, len(contexts), command_name)
    plan_context = plans[0]
    if _value(plan_context.before_data, "execution_status") != "not_started" or any(
        _plan_stage_parent_id(stage) != plan_context.record_id
        or _value(stage.before_data, "status") != "planned"
        for stage in stages
    ):
        raise _structure_context_error(first, "Plan and its planned Stages", command_name)
    if plan_context.record_id in final_records.by_id or any(
        record.type == "PlanStage" and record.data.get("plan_id") == plan_context.record_id
        for record in final_records.by_id.values()
    ):
        raise _structure_context_error(first, "complete Plan deletion", command_name)
    deleted_stage_ids = frozenset(stage.record_id for stage in stages)
    references = _plan_deletion_dynamic_fact_references(
        final_records,
        plan_context.record_id,
        deleted_stage_ids,
    )
    if references:
        raise _plan_structure_references(plan_context.record_id, references)


def _completion_bundle_error(
    context: CoreMutationContext,
    requested: object,
    required_command: str,
) -> AsgsError:
    return _state_transition(
        context.record_id,
        "command_name",
        context.command_name,
        requested,
        required_command,
    )


def _completion_sequence(data: Mapping[str, object] | None, field: str) -> tuple[object, ...]:
    value = _value(data, field)
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(value)


def _completion_evidence_ids(context: CoreMutationContext) -> tuple[object, ...]:
    return _completion_sequence(context.after_data, "test_evidence_ids")


def _validate_completion_evidence(
    result: CoreMutationContext,
    final_records: "RecordSet",
    command_name: str,
) -> None:
    """Enforce the evidence gate: at least one committed TestEvidence record."""
    evidence_ids = _completion_evidence_ids(result)
    if not evidence_ids:
        raise _completion_bundle_error(result, "evidence_required", command_name)
    for evidence_id in evidence_ids:
        if type(evidence_id) is not str:
            raise _completion_bundle_error(result, "evidence_invalid_id", command_name)
        evidence = final_records.by_id.get(evidence_id)
        if evidence is None or evidence.type != "TestEvidence":
            raise _completion_bundle_error(result, "evidence_missing_or_wrong_type", command_name)


def _validate_task_completion_references(
    result: CoreMutationContext,
    task_update: CoreMutationContext,
    final_records: "RecordSet",
    command_name: str,
) -> None:
    if _value(result.after_data, "task_id") != task_update.record_id:
        raise _completion_bundle_error(result, "task_id_mismatch", command_name)
    if (
        _value(result.after_data, "subject_type") != "task"
        or _value(result.after_data, "subject_id") != task_update.record_id
    ):
        raise _completion_bundle_error(result, "subject_mismatch", command_name)
    task_record = final_records.by_id.get(task_update.record_id)
    if task_record is None or task_record.type != "Task":
        raise _completion_bundle_error(result, "task_missing", command_name)
    if task_record.data.get("status") != "completed":
        raise _completion_bundle_error(task_update, "target_not_completed", command_name)
    task_stage_id = task_record.data.get("stage_id")
    if _value(result.after_data, "stage_id") != task_stage_id:
        raise _completion_bundle_error(result, "stage_mismatch", command_name)
    plan_id = _value(result.after_data, "plan_id")
    stage_record = final_records.by_id.get(task_stage_id) if type(task_stage_id) is str else None
    if (
        stage_record is None
        or stage_record.type != "PlanStage"
        or stage_record.data.get("plan_id") != plan_id
    ):
        raise _completion_bundle_error(result, "plan_mismatch", command_name)
    _validate_completion_evidence(result, final_records, command_name)
    # Evidence must relate to the completed target's own test cases when the
    # target declares any; otherwise completion is not evidence-gated by it.
    task_cases = frozenset(
        item
        for item in _completion_sequence(task_record.data, "implements_test_case_ids")
        if type(item) is str
    )
    if not task_cases:
        return
    for evidence_id in _completion_evidence_ids(result):
        if type(evidence_id) is not str:
            continue
        evidence = final_records.by_id[evidence_id]
        if evidence.data.get("test_case_id") not in task_cases:
            raise _completion_bundle_error(result, "evidence_test_case_unrelated", command_name)


def _validate_stage_completion_references(
    result: CoreMutationContext,
    stage_update: CoreMutationContext,
    final_records: "RecordSet",
    command_name: str,
) -> None:
    if _value(result.after_data, "stage_id") != stage_update.record_id:
        raise _completion_bundle_error(result, "stage_id_mismatch", command_name)
    if (
        _value(result.after_data, "subject_type") != "stage"
        or _value(result.after_data, "subject_id") != stage_update.record_id
    ):
        raise _completion_bundle_error(result, "subject_mismatch", command_name)
    stage_record = final_records.by_id.get(stage_update.record_id)
    if stage_record is None or stage_record.type != "PlanStage":
        raise _completion_bundle_error(result, "stage_missing", command_name)
    if stage_record.data.get("status") != "completed":
        raise _completion_bundle_error(stage_update, "target_not_completed", command_name)
    if stage_record.data.get("plan_id") != _value(result.after_data, "plan_id"):
        raise _completion_bundle_error(result, "plan_mismatch", command_name)
    _validate_completion_evidence(result, final_records, command_name)


def validate_completion_bundle_contexts(
    contexts: Sequence[CoreMutationContext],
    final_records: "RecordSet",
) -> None:
    """Reserve completion commands for exact, evidence-gated final bundles.

    ``complete_task`` / ``complete_stage`` are two mutations (one result
    create plus one status update); ``complete_plan`` is the one Plan
    execution-status update, final-state-checked so the Plan status can never
    mask an unfinished Stage or Task (§2.3 ③).  Generic CRUD never produces
    these shapes, so authorizing the narrow mutations under a completion
    command name is only safe when this final-state validator applies the
    same evidence gate and ownership boundary that the public service
    enforces.
    """
    completion_contexts = [
        context for context in contexts if context.command_name in _COMPLETION_COMMANDS
    ]
    if not completion_contexts:
        return
    first = completion_contexts[0]
    command_name = first.command_name
    assert command_name is not None  # Selected only from named completion contexts.
    if len(completion_contexts) != len(contexts) or any(
        context.command_name != command_name for context in contexts
    ):
        raise _completion_bundle_error(first, len(contexts), command_name)

    if command_name == "complete_task":
        result_creates = [
            context
            for context in contexts
            if context.operation == "create" and context.record_type == "TaskResult"
        ]
        task_updates = [
            context
            for context in contexts
            if context.operation == "update" and context.record_type == "Task"
        ]
        if (
            len(contexts) != 2
            or len(result_creates) != 1
            or len(task_updates) != 1
            or task_updates[0].changed_fields != frozenset({"status"})
            or task_updates[0].operation_shapes != (("set", "status"),)
        ):
            raise _completion_bundle_error(first, "exact_one_result_and_one_status", command_name)
        _validate_task_completion_references(
            result_creates[0],
            task_updates[0],
            final_records,
            command_name,
        )
        return

    if command_name == "complete_plan":
        plan_updates = [
            context
            for context in contexts
            if context.operation == "update" and context.record_type == "Plan"
        ]
        if (
            len(contexts) != 1
            or len(plan_updates) != 1
            or plan_updates[0].changed_fields != frozenset({"execution_status"})
            or plan_updates[0].operation_shapes != (("set", "execution_status"),)
            or _value(plan_updates[0].before_data, "execution_status") != "active"
            or _value(plan_updates[0].after_data, "execution_status") != "completed"
        ):
            raise _completion_bundle_error(
                first, "one Plan execution_status completion", command_name
            )
        plan_id = plan_updates[0].record_id
        final_stage_ids = frozenset(
            record.record_id
            for record in final_records.by_id.values()
            if record.type == "PlanStage" and record.data.get("plan_id") == plan_id
        )
        for record in final_records.by_id.values():
            if record.type == "PlanStage" and record.data.get("plan_id") == plan_id:
                if record.data.get("status") != "completed":
                    raise _completion_bundle_error(
                        plan_updates[0], "stage_not_completed", command_name
                    )
                if not any(
                    other.type == "StageResult" and other.data.get("stage_id") == record.record_id
                    for other in final_records.by_id.values()
                ):
                    raise _completion_bundle_error(
                        plan_updates[0], "stage_result_missing", command_name
                    )
            if (
                record.type == "Task"
                and record.data.get("stage_id") in final_stage_ids
                and record.data.get("status") in _PLAN_COMPLETION_INCOMPLETE_TASK_STATES
            ):
                raise _completion_bundle_error(
                    plan_updates[0], "task_still_incomplete", command_name
                )
        return

    assert command_name == "complete_stage"
    result_creates = [
        context
        for context in contexts
        if context.operation == "create" and context.record_type == "StageResult"
    ]
    stage_updates = [
        context
        for context in contexts
        if context.operation == "update" and context.record_type == "PlanStage"
    ]
    if (
        len(contexts) != 2
        or len(result_creates) != 1
        or len(stage_updates) != 1
        or stage_updates[0].changed_fields != frozenset({"status"})
        or stage_updates[0].operation_shapes != (("set", "status"),)
    ):
        raise _completion_bundle_error(first, "exact_one_result_and_one_status", command_name)
    _validate_stage_completion_references(
        result_creates[0],
        stage_updates[0],
        final_records,
        command_name,
    )


_CANCELLATION_BUNDLE_SOURCE_STATES = frozenset({"not_started", "active", "paused", "blocked"})
_CANCELLATION_MEMBER_SOURCE_STATES = frozenset({"planned", "active", "paused", "blocked"})
_CANCELLATION_INCOMPLETE_STATES = frozenset(
    {"planned", "active", "paused", "blocked", "rework_required"}
)


def _cancellation_bundle_error(
    context: CoreMutationContext,
    requested: object,
    required_command: str,
) -> AsgsError:
    return _state_transition(
        context.record_id,
        "command_name",
        context.command_name,
        requested,
        required_command,
    )


def validate_cancellation_bundle_contexts(
    contexts: Sequence[CoreMutationContext],
    final_records: "RecordSet",
) -> None:
    """Reserve ``cancel_plan`` for exact, final-state-safe cancellation bundles.

    A cancellation bundle is one Plan update (``execution_status →
    cancelled``) plus zero or more PlanStage/Task updates (``status →
    cancelled``).  Generic CRUD never produces this shape, so authorizing the
    narrow updates under the command name is only safe when this final-state
    validator applies the same membership boundary and before-state source
    sets that the public service enforces, and proves that no incomplete
    member survives in the final record set.
    """
    cancellation_contexts = [
        context for context in contexts if context.command_name in _CANCELLATION_COMMANDS
    ]
    if not cancellation_contexts:
        return
    first = cancellation_contexts[0]
    command_name = first.command_name
    assert command_name is not None  # Selected only from named cancellation contexts.
    if len(cancellation_contexts) != len(contexts) or any(
        context.command_name != command_name for context in contexts
    ):
        raise _cancellation_bundle_error(first, len(contexts), command_name)

    plan_updates = [
        context
        for context in contexts
        if context.operation == "update" and context.record_type == "Plan"
    ]
    member_updates = [
        context
        for context in contexts
        if context.operation == "update" and context.record_type in {"PlanStage", "Task"}
    ]
    if len(plan_updates) != 1 or len(contexts) != 1 + len(member_updates):
        raise _cancellation_bundle_error(first, len(contexts), command_name)
    plan_context = plan_updates[0]
    if (
        plan_context.changed_fields != frozenset({"execution_status"})
        or plan_context.operation_shapes != (("set", "execution_status"),)
        or _value(plan_context.before_data, "execution_status")
        not in _CANCELLATION_BUNDLE_SOURCE_STATES
        or _value(plan_context.after_data, "execution_status") != "cancelled"
    ):
        raise _cancellation_bundle_error(
            plan_context, "one Plan execution_status cancellation", command_name
        )
    plan_id = plan_context.record_id
    final_stage_ids = frozenset(
        record.record_id
        for record in final_records.by_id.values()
        if record.type == "PlanStage" and record.data.get("plan_id") == plan_id
    )
    for member in member_updates:
        if (
            member.changed_fields != frozenset({"status"})
            or member.operation_shapes != (("set", "status"),)
            or _value(member.before_data, "status") not in _CANCELLATION_MEMBER_SOURCE_STATES
            or _value(member.after_data, "status") != "cancelled"
        ):
            raise _cancellation_bundle_error(member, "one status cancellation", command_name)
        if member.record_type == "PlanStage":
            if _value(member.before_data, "plan_id") != plan_id:
                raise _cancellation_bundle_error(member, "stage_in_other_plan", command_name)
        elif _value(member.before_data, "stage_id") not in final_stage_ids:
            raise _cancellation_bundle_error(member, "task_in_other_plan", command_name)
    for record in final_records.by_id.values():
        if (
            record.type == "PlanStage"
            and record.data.get("plan_id") == plan_id
            and record.data.get("status") in _CANCELLATION_INCOMPLETE_STATES
        ):
            raise _cancellation_bundle_error(plan_context, "stage_still_incomplete", command_name)
        if (
            record.type == "Task"
            and record.data.get("stage_id") in final_stage_ids
            and record.data.get("status") in _CANCELLATION_INCOMPLETE_STATES
        ):
            raise _cancellation_bundle_error(plan_context, "task_still_incomplete", command_name)


def _todo_dump_bundle_error(
    context: CoreMutationContext,
    requested: object,
    required_command: str,
) -> AsgsError:
    return _state_transition(
        context.record_id,
        "command_name",
        context.command_name,
        requested,
        required_command,
    )


def validate_exec_traj_dump_bundle_contexts(
    contexts: Sequence[CoreMutationContext],
    final_records: "RecordSet",
) -> None:
    """Reserve ``todo_dump_finished`` for exactly one Task ``exec_traj`` update.

    A dump is the only writer of the lazy ``exec_traj`` field: one Task
    update whose changed fields are exactly ``{exec_traj}`` and whose
    before state carries no exec_traj.  Repeated dumps never reach this
    validator: the branch deque service intercepts them (``dump_state ==
    dumped``) and returns the original result before any bundle is
    constructed — ``CoreMutationContext`` merges the real before/after diff
    into ``changed_fields``, so a repeated dump would not even match this
    shape.  No completion, lifecycle, create, or delete change may share the
    bundle.
    """
    dump_contexts = [context for context in contexts if context.command_name in _TODO_DUMP_COMMANDS]
    if not dump_contexts:
        return
    first = dump_contexts[0]
    command_name = first.command_name
    assert command_name is not None  # Selected only from named dump contexts.
    if len(dump_contexts) != len(contexts) or any(
        context.command_name != command_name for context in contexts
    ):
        raise _todo_dump_bundle_error(first, len(contexts), command_name)
    if (
        len(contexts) != 1
        or first.operation != "update"
        or first.record_type != "Task"
        or first.changed_fields != frozenset({"exec_traj"})
        or first.operation_shapes != (("set", "exec_traj"),)
        or first.before_data is None
        or "exec_traj" in first.before_data
        or first.after_data is None
        or "exec_traj" not in first.after_data
    ):
        raise _todo_dump_bundle_error(first, "one Task exec_traj update", command_name)
    task_record = final_records.by_id.get(first.record_id)
    if (
        task_record is None
        or task_record.type != "Task"
        or "exec_traj" not in task_record.data
        or not _strict_value_equal(
            task_record.data.get("exec_traj"), first.after_data.get("exec_traj")
        )
    ):
        raise _todo_dump_bundle_error(first, "task_trajectory_final_state_mismatch", command_name)


def validate_exec_traj_undo_bundle_contexts(
    contexts: Sequence[CoreMutationContext],
    final_records: "RecordSet",
) -> None:
    """Reserve ``todo_undo_finished`` for exactly one Task ``exec_traj`` unset.

    The undo is the only remover of the lazy ``exec_traj`` field: one Task
    update whose changed fields are exactly ``{exec_traj}``, whose operation
    shape is an ``unset``, and whose before state carries an exec_traj that
    the after state and the final records no longer have.  A repeated undo
    never reaches this validator: the branch deque service rejects it
    (``dump_state != dumped``) before any bundle is constructed.  No
    completion, lifecycle, create, or delete change may share the bundle.
    """
    undo_contexts = [
        context for context in contexts if context.command_name in _EXEC_TRAJ_UNDO_COMMANDS
    ]
    if not undo_contexts:
        return
    first = undo_contexts[0]
    command_name = first.command_name
    assert command_name is not None  # Selected only from named undo contexts.
    if len(undo_contexts) != len(contexts) or any(
        context.command_name != command_name for context in contexts
    ):
        raise _todo_dump_bundle_error(first, len(contexts), command_name)
    if (
        len(contexts) != 1
        or first.operation != "update"
        or first.record_type != "Task"
        or first.changed_fields != frozenset({"exec_traj"})
        or first.operation_shapes != (("unset", "exec_traj"),)
        or first.before_data is None
        or "exec_traj" not in first.before_data
        or first.after_data is None
        or "exec_traj" in first.after_data
    ):
        raise _todo_dump_bundle_error(first, "one Task exec_traj unset", command_name)
    task_record = final_records.by_id.get(first.record_id)
    if task_record is None or task_record.type != "Task" or "exec_traj" in task_record.data:
        raise _todo_dump_bundle_error(first, "task_trajectory_final_state_mismatch", command_name)


def _frontier_bundle_error(
    context: CoreMutationContext,
    requested: object,
    required_command: str,
) -> AsgsError:
    return _state_transition(
        context.record_id,
        "command_name",
        context.command_name,
        requested,
        required_command,
    )


def validate_frontier_activation_contexts(
    contexts: Sequence[CoreMutationContext],
    final_records: "RecordSet",
) -> None:
    """Reserve frontier activation commands for exact, complete activation bundles.

    ``start_frontier`` activates the whole ready frontier of one Plan in one
    bundle (§2.3 ②): every context must be one PlanStage ``planned → active``
    update (``changed_fields == {status}``, ``operation_shapes == (("set",
    "status"),)``) of the same Plan, with no create, delete, or other command
    mixed in, and the final record set must show each bundled Stage active
    (the write actually applied).  The bundle must also be complete: no ready
    stage may survive in the final record set, so a hand-forged raw bundle
    cannot silently omit part of the frontier behind the command name.  The
    service path guarantees this under the lock (the resolver activates every
    ready stage); the final-state check is the same defense the completion
    validator applies to evidence — resolver checks facts, validator checks
    shape.
    """
    frontier_contexts = [
        context for context in contexts if context.command_name in _FRONTIER_COMMANDS
    ]
    if not frontier_contexts:
        return
    first = frontier_contexts[0]
    command_name = first.command_name
    assert command_name is not None  # Selected only from named frontier contexts.
    if len(frontier_contexts) != len(contexts) or any(
        context.command_name != command_name for context in contexts
    ):
        raise _frontier_bundle_error(first, len(contexts), command_name)

    plan_ids: set[str] = set()
    for context in contexts:
        if (
            context.operation != "update"
            or context.record_type != "PlanStage"
            or context.changed_fields != frozenset({"status"})
            or context.operation_shapes != (("set", "status"),)
            or context.before_data is None
            or context.after_data is None
            or context.before_data.get("status") != "planned"
            or context.after_data.get("status") != "active"
        ):
            raise _frontier_bundle_error(first, "one planned→active Stage update", command_name)
        plan_id = context.after_data.get("plan_id")
        if type(plan_id) is not str:
            raise _frontier_bundle_error(first, "stage_in_unknown_plan", command_name)
        plan_ids.add(plan_id)
        record = final_records.by_id.get(context.record_id)
        if record is None or record.type != "PlanStage" or record.data.get("status") != "active":
            raise _frontier_bundle_error(first, "stage_final_state_mismatch", command_name)
    if len(plan_ids) != 1:
        raise _frontier_bundle_error(first, "stages_in_one_plan", command_name)

    # Completeness: after the activation, no ready stage of the Plan may
    # remain in the final record set (an omitted ready stage would mean the
    # frontier was only partially activated).
    from asgs.plans.frontier import compute_ready_frontier  # noqa: PLC0415

    plan_id = next(iter(plan_ids))
    remaining = compute_ready_frontier(final_records, plan_id, mode="normal")
    if remaining.ready_stage_ids:
        raise _frontier_bundle_error(first, "ready_stage_not_activated", command_name)


def validate_generic_mutation(
    *,
    operation: Literal["create", "update", "delete"],
    record_id: str,
    record_type: str,
    before: Mapping[str, object] | None,
    after: Mapping[str, object] | None,
    changed_fields: frozenset[str],
    explicit_embedded_removals: frozenset[tuple[str, str]],
    command_name: str | None = None,
) -> None:
    """Reject policy-bypassing generic CRUD while leaving legacy types unchanged."""
    if not is_core_record_type(record_type) and record_type not in _SYSTEM_ONLY_TYPES:
        return
    if operation == "create":
        forbidden = _CREATE_FORBIDDEN.get(record_type)
        bounded_authorized = _plan_structure_update_authorized(
            record_type=record_type,
            operation=operation,
            command_name=command_name,
        ) or _completion_mutation_authorized(
            record_type=record_type,
            operation=operation,
            command_name=command_name,
        )
        if forbidden is not None and not bounded_authorized:
            field, requested, required_command = forbidden
            raise _state_transition(record_id, field, None, requested, required_command)
        initial = _CREATE_INITIAL.get(record_type)
        if initial is not None:
            field, required = initial
            requested_value = _value(after, field)
            if requested_value != required:
                raise _state_transition(
                    record_id, field, None, requested_value, "lifecycle_command"
                )
        return

    if operation == "delete":
        forbidden_delete = _DELETE_FORBIDDEN.get(record_type)
        structure_authorized = _plan_structure_update_authorized(
            record_type=record_type,
            operation=operation,
            command_name=command_name,
        )
        if forbidden_delete is not None and not structure_authorized:
            field, requested, required_command = forbidden_delete
            raise _state_transition(
                record_id,
                field,
                _value(before, field),
                requested,
                required_command,
            )
        if record_type in _SYSTEM_ONLY_TYPES:
            raise _state_transition(
                record_id, "type", _value(before, "type"), "delete", "lifecycle_command"
            )
        initial = _DELETE_INITIAL.get(record_type)
        if initial is None:
            return
        field, required = initial
        current = _value(before, field)
        if current != required:
            raise _state_transition(record_id, field, current, "delete", "lifecycle_command")
        return

    if operation != "update":
        raise TypeError("generic mutation operation is unsupported")
    if record_type in _SYSTEM_ONLY_TYPES:
        raise _state_transition(
            record_id, "type", _value(before, "type"), "update", "lifecycle_command"
        )
    if before is None or after is None:
        raise TypeError("updates require before and after records")
    lifecycle_authorized = (
        _authorized_lifecycle_update(
            record_id=record_id,
            record_type=record_type,
            before=before,
            after=after,
            changed_fields=changed_fields,
            command_name=command_name,
        )
        or _completion_mutation_authorized(
            record_type=record_type,
            operation=operation,
            command_name=command_name,
        )
        or _cancellation_mutation_authorized(
            record_type=record_type,
            operation=operation,
            command_name=command_name,
        )
        or _todo_dump_mutation_authorized(
            record_type=record_type,
            operation=operation,
            command_name=command_name,
        )
        or _todo_undo_mutation_authorized(
            record_type=record_type,
            operation=operation,
            command_name=command_name,
        )
        or _frontier_mutation_authorized(
            record_type=record_type,
            operation=operation,
            command_name=command_name,
        )
    )
    rule = _UPDATE_RULES.get(record_type)
    # A named lifecycle command has already validated the exact state transition
    # (including its allowed extra fields).  Once a Plan/Stage/Task starts, the
    # generic ``_UPDATE_RULES`` editable-state boundary would otherwise reject
    # every later execution-status command, so it only governs generic updates.
    if rule is not None and not lifecycle_authorized:
        state_field, editable_states, required_command = rule
        current = _value(before, state_field)
        if current not in editable_states:
            raise _state_transition(
                record_id, state_field, current, _value(after, state_field), required_command
            )
    forbidden_fields = _FORBIDDEN_UPDATE_FIELDS.get(record_type, frozenset())
    structure_authorized = _plan_structure_update_authorized(
        record_type=record_type,
        operation=operation,
        command_name=command_name,
    )
    authorized_fields = {
        "lifecycle_status",
        "status",
        "definition_status",
        "execution_status",
        "blocked_reason",
        "rework_reason",
    }
    if structure_authorized:
        authorized_fields.update(_STRUCTURE_UPDATE_FIELDS)
    for field in sorted(
        (changed_fields & forbidden_fields)
        - (authorized_fields if lifecycle_authorized or structure_authorized else set())
    ):
        raise _state_transition(
            record_id,
            field,
            _value(before, field),
            _value(after, field),
            "lifecycle_command",
        )
    _validate_embedded_stable_ids(
        record_id=record_id,
        record_type=record_type,
        before=before,
        after=after,
        explicit_embedded_removals=explicit_embedded_removals,
    )


__all__ = [
    "validate_cancellation_bundle_contexts",
    "validate_completion_bundle_contexts",
    "validate_frontier_activation_contexts",
    "validate_generic_mutation",
    "validate_lifecycle_bundle_contexts",
    "validate_plan_structure_bundle_contexts",
    "validate_exec_traj_dump_bundle_contexts",
]
