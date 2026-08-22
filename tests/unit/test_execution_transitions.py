"""Execution-status transition table, bundle governance, and service resolution.

Task 3 extends the shared ``_LIFECYCLE_COMMANDS`` table with the 16
Plan/PlanStage/Task execution-status transitions (``cancel_plan`` moved to the
cancellation bundle in Task 4).  These tests pin the fixed ``§2.3`` table
shape through the generic mutation policy, the lifecycle bundle validator, and
the isomorphic execution service bundle resolution.  Recovery starts (spec
lines 571/641/1098) extend ``start_stage`` / ``start_task`` to recover from
``blocked`` / ``rework_required`` by clearing exactly the before state's own
reason field.
"""

from __future__ import annotations

import base64
from importlib.resources import files
from pathlib import Path
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.approval.models import LocalApproval
from asgs.commands import RecordBundleCommand, SetOperation, UpdateRecordCommand, plan_record_bundle
from asgs.core_records.models import CoreMutationContext
from asgs.core_records.mutation_policy import (
    validate_generic_mutation,
    validate_lifecycle_bundle_contexts,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext, ProjectManifest
from asgs.query import ReferenceGraph
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes
from asgs.transactions.hashing import blob_hash
from asgs.transactions.mcp_models import (
    FileMutation,
    McpTransactionContextV3,
    McpTransactionPlanV3,
    derive_mcp_transaction_id,
)
from asgs.workspaces import WorkspaceCatalog


_TXN = "mcp-" + "a" * 64
_WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")

# The fixed §2.3 transition table, mirrored exactly as 5-tuples.  The
# ``start_stage`` / ``start_task`` sources include the recovery states
# ``blocked`` / ``rework_required`` (spec lines 571/641) and their allowed
# extra fields carry both reason slots; the before state then picks which one
# may be cleared (spec line 1098).
_EXECUTION_TABLE: dict[str, tuple[frozenset[str], str, frozenset[str], str, frozenset[str]]] = {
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


def _registry():  # type: ignore[no-untyped-def]
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _assert_transition_passes(
    command: str,
    *,
    source: str,
    target: str,
    changed_fields: tuple[str, ...] = (),
    before_extra: dict[str, object] | None = None,
    after_extra: dict[str, object] | None = None,
    record_type: str | None = None,
) -> None:
    types, field, _sources, _target, _extra = _EXECUTION_TABLE[command]
    record_type = record_type or next(iter(types))
    record_id = f"{record_type.lower()}.one"
    before: dict[str, object] = {"id": record_id, "type": record_type, field: source}
    after: dict[str, object] = {"id": record_id, "type": record_type, field: target}
    before.update(before_extra or {})
    after.update(after_extra or {})
    validate_generic_mutation(
        operation="update",
        record_id=record_id,
        record_type=record_type,
        before=before,
        after=after,
        changed_fields=frozenset({field, *changed_fields}),
        explicit_embedded_removals=frozenset(),
        command_name=command,
    )


def _assert_transition_rejected(
    command: str,
    *,
    source: str,
    target: str,
    changed_fields: tuple[str, ...] = (),
    before_extra: dict[str, object] | None = None,
    after_extra: dict[str, object] | None = None,
    record_type: str | None = None,
    required_command: str | None = None,
) -> dict[str, object]:
    types, field, _sources, _target, _extra = _EXECUTION_TABLE[command]
    record_type = record_type or next(iter(types))
    record_id = f"{record_type.lower()}.one"
    before: dict[str, object] = {"id": record_id, "type": record_type, field: source}
    after: dict[str, object] = {"id": record_id, "type": record_type, field: target}
    before.update(before_extra or {})
    after.update(after_extra or {})
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="update",
            record_id=record_id,
            record_type=record_type,
            before=before,
            after=after,
            changed_fields=frozenset({field, *changed_fields}),
            explicit_embedded_removals=frozenset(),
            command_name=command,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    if required_command is not None:
        assert caught.value.details["required_command"] == required_command
    return caught.value.details


@pytest.mark.parametrize(
    ("command", "source"),
    [
        ("start_plan", "not_started"),
        ("pause_plan", "active"),
        ("resume_plan", "paused"),
        ("block_plan", "active"),
        ("start_stage", "planned"),
        ("start_stage", "blocked"),
        ("start_stage", "rework_required"),
        ("pause_stage", "active"),
        ("resume_stage", "paused"),
        ("block_stage", "active"),
        ("rework_stage", "completed"),
        ("cancel_stage", "planned"),
        ("start_task", "planned"),
        ("start_task", "blocked"),
        ("start_task", "rework_required"),
        ("pause_task", "active"),
        ("resume_task", "paused"),
        ("block_task", "active"),
        ("rework_task", "completed"),
        ("cancel_task", "planned"),
    ],
)
def test_each_execution_command_accepts_a_legal_source_transition(
    command: str, source: str
) -> None:
    _sources, target = _EXECUTION_TABLE[command][2], _EXECUTION_TABLE[command][3]
    _assert_transition_passes(command, source=source, target=target)


@pytest.mark.parametrize(
    ("command", "illegal_source"),
    [
        ("start_plan", "active"),
        ("pause_plan", "not_started"),
        ("resume_plan", "not_started"),
        ("block_plan", "not_started"),
        ("start_stage", "active"),
        ("pause_stage", "planned"),
        ("resume_stage", "planned"),
        ("block_stage", "planned"),
        ("rework_stage", "planned"),
        ("cancel_stage", "completed"),
        ("start_task", "active"),
        ("pause_task", "planned"),
        ("resume_task", "planned"),
        ("block_task", "planned"),
        ("rework_task", "planned"),
        ("cancel_task", "completed"),
    ],
)
def test_each_execution_command_rejects_an_illegal_source_state(
    command: str, illegal_source: str
) -> None:
    _sources, target = _EXECUTION_TABLE[command][2], _EXECUTION_TABLE[command][3]
    details = _assert_transition_rejected(
        command,
        source=illegal_source,
        target=target,
        required_command=command,
    )
    assert details["required_command"] == command


def test_block_commands_allow_blocked_reason_only() -> None:
    _assert_transition_passes(
        "block_task",
        source="active",
        target="blocked",
        changed_fields=("blocked_reason",),
        after_extra={"blocked_reason": "Blocked by the reviewer."},
    )
    _assert_transition_passes(
        "block_stage",
        source="paused",
        target="blocked",
        changed_fields=("blocked_reason",),
        after_extra={"blocked_reason": "Blocked by infrastructure."},
    )
    _assert_transition_passes(
        "block_plan",
        source="paused",
        target="blocked",
        changed_fields=("blocked_reason",),
        after_extra={"blocked_reason": "Blocked awaiting approval."},
    )


def test_rework_commands_allow_rework_reason_only() -> None:
    _assert_transition_passes(
        "rework_task",
        source="completed",
        target="rework_required",
        changed_fields=("rework_reason",),
        after_extra={"rework_reason": "The focused test is flaky."},
    )
    _assert_transition_passes(
        "rework_stage",
        source="completed",
        target="rework_required",
        changed_fields=("rework_reason",),
        after_extra={"rework_reason": "A completion condition regressed."},
    )


@pytest.mark.parametrize(
    ("command", "source"),
    [
        ("start_stage", "planned"),
        ("start_task", "planned"),
        ("pause_task", "active"),
        ("resume_task", "paused"),
        ("cancel_task", "planned"),
    ],
)
@pytest.mark.parametrize("forbidden_extra", ["blocked_reason", "rework_reason"])
def test_non_block_rework_commands_reject_reason_fields(
    command: str, source: str, forbidden_extra: str
) -> None:
    # A planned start must not carry any reason change; the other commands
    # reject reason fields from every source state.
    target = _EXECUTION_TABLE[command][3]
    _assert_transition_rejected(
        command,
        source=source,
        target=target,
        changed_fields=(forbidden_extra,),
        after_extra={forbidden_extra: "Unexpected reason field."},
        required_command=command,
    )


@pytest.mark.parametrize("command", ["block_task", "block_stage", "block_plan"])
def test_block_commands_reject_rework_reason(command: str) -> None:
    sources, target = _EXECUTION_TABLE[command][2], _EXECUTION_TABLE[command][3]
    _assert_transition_rejected(
        command,
        source=next(iter(sources)),
        target=target,
        changed_fields=("rework_reason",),
        after_extra={"rework_reason": "Wrong reason field for a block."},
        required_command=command,
    )


@pytest.mark.parametrize("command", ["rework_task", "rework_stage"])
def test_rework_commands_reject_blocked_reason(command: str) -> None:
    sources, target = _EXECUTION_TABLE[command][2], _EXECUTION_TABLE[command][3]
    _assert_transition_rejected(
        command,
        source=next(iter(sources)),
        target=target,
        changed_fields=("blocked_reason",),
        after_extra={"blocked_reason": "Wrong reason field for a rework."},
        required_command=command,
    )


# -- recovery starts: blocked / rework_required → active (spec lines 571/641) --


def test_recovery_start_stage_clears_blocked_reason() -> None:
    """blocked Stage → active clears exactly ``blocked_reason`` (spec line 1098)."""
    _assert_transition_passes(
        "start_stage",
        source="blocked",
        target="active",
        changed_fields=("blocked_reason",),
        before_extra={"blocked_reason": "Blocked by infrastructure."},
        after_extra={"blocked_reason": None},
    )


def test_recovery_start_stage_clears_rework_reason() -> None:
    _assert_transition_passes(
        "start_stage",
        source="rework_required",
        target="active",
        changed_fields=("rework_reason",),
        before_extra={"rework_reason": "A completion condition regressed."},
        after_extra={"rework_reason": None},
    )


def test_recovery_start_task_clears_blocked_reason() -> None:
    _assert_transition_passes(
        "start_task",
        source="blocked",
        target="active",
        changed_fields=("blocked_reason",),
        before_extra={"blocked_reason": "Blocked by the reviewer."},
        after_extra={"blocked_reason": None},
    )


def test_recovery_start_task_clears_rework_reason() -> None:
    _assert_transition_passes(
        "start_task",
        source="rework_required",
        target="active",
        changed_fields=("rework_reason",),
        before_extra={"rework_reason": "The focused test is flaky."},
        after_extra={"rework_reason": None},
    )


@pytest.mark.parametrize(
    ("command", "source", "cleared", "foreign"),
    [
        ("start_stage", "blocked", "blocked_reason", "rework_reason"),
        ("start_stage", "rework_required", "rework_reason", "blocked_reason"),
        ("start_task", "blocked", "blocked_reason", "rework_reason"),
        ("start_task", "rework_required", "rework_reason", "blocked_reason"),
    ],
)
def test_recovery_start_clears_only_the_before_states_own_reason(
    command: str, source: str, cleared: str, foreign: str
) -> None:
    """The reason field must belong to the before state; the other is rejected."""
    _assert_transition_passes(
        command,
        source=source,
        target="active",
        changed_fields=(cleared,),
        before_extra={cleared: "Before reason."},
        after_extra={cleared: None},
    )
    _assert_transition_rejected(
        command,
        source=source,
        target="active",
        changed_fields=(foreign,),
        before_extra={foreign: "Before reason."},
        after_extra={foreign: None},
        required_command=command,
    )


@pytest.mark.parametrize("command", ["start_stage", "start_task"])
def test_recovery_start_rejects_clearing_both_reasons_at_once(command: str) -> None:
    for source, own in (("blocked", "blocked_reason"), ("rework_required", "rework_reason")):
        foreign = "rework_reason" if own == "blocked_reason" else "blocked_reason"
        _assert_transition_rejected(
            command,
            source=source,
            target="active",
            changed_fields=(own, foreign),
            before_extra={own: "Before reason.", foreign: "Before reason."},
            after_extra={own: None, foreign: None},
            required_command=command,
        )


@pytest.mark.parametrize("command", ["start_stage", "start_task"])
@pytest.mark.parametrize("source", ["blocked", "rework_required"])
def test_recovery_start_rejects_a_non_none_reason_after_value(command: str, source: str) -> None:
    """A recovery may only clear the reason; writing a value is rejected."""
    own = "blocked_reason" if source == "blocked" else "rework_reason"
    _assert_transition_rejected(
        command,
        source=source,
        target="active",
        changed_fields=(own,),
        before_extra={own: "Before reason."},
        after_extra={own: "Still present."},
        required_command=command,
    )


@pytest.mark.parametrize("command", ["start_stage", "start_task"])
def test_recovery_start_rejects_carrying_an_unrelated_field(command: str) -> None:
    _assert_transition_rejected(
        command,
        source="blocked",
        target="active",
        changed_fields=("blocked_reason", "summary"),
        before_extra={"blocked_reason": "Blocked.", "summary": "Before"},
        after_extra={"blocked_reason": None, "summary": "After"},
        required_command=command,
    )


# -- cancels are status-only: the before state's reason survives -------------


@pytest.mark.parametrize("command", ["cancel_stage", "cancel_task"])
def test_cancel_from_blocked_preserves_blocked_reason(command: str) -> None:
    """blocked → cancelled is a status-only change; ``blocked_reason`` survives."""
    _assert_transition_passes(
        command,
        source="blocked",
        target="cancelled",
        before_extra={"blocked_reason": "Blocked by infrastructure."},
        after_extra={"blocked_reason": "Blocked by infrastructure."},
    )


@pytest.mark.parametrize("command", ["cancel_stage", "cancel_task"])
def test_cancel_rejects_clearing_the_blocked_reason(command: str) -> None:
    """A cancel may never carry a reason clear; only recovery starts may."""
    _assert_transition_rejected(
        command,
        source="blocked",
        target="cancelled",
        changed_fields=("blocked_reason",),
        before_extra={"blocked_reason": "Blocked by infrastructure."},
        after_extra={"blocked_reason": None},
        required_command=command,
    )


@pytest.mark.parametrize("command", ["start_task", "pause_plan", "block_stage"])
def test_lifecycle_update_rejects_a_same_bundle_non_state_field_change(command: str) -> None:
    # ``start_task`` now has three legal sources; pin the planned source so
    # the assertion stays deterministic (planned starts carry no reason slot).
    pinned_sources = {"start_task": "planned"}
    target = _EXECUTION_TABLE[command][3]
    _assert_transition_rejected(
        command,
        source=pinned_sources.get(command, next(iter(_EXECUTION_TABLE[command][2]))),
        target=target,
        changed_fields=("summary",),
        before_extra={"summary": "Before"},
        after_extra={"summary": "After"},
        required_command=command,
    )


def test_cancel_plan_is_no_longer_a_single_record_execution_transition() -> None:
    """Task 4 moves cancel_plan to the cancellation bundle; the table drops it.

    The one-record execution-status path and the generic lifecycle table no
    longer know ``cancel_plan``; its bundle shape is enforced by
    ``validate_cancellation_bundle_contexts`` instead.
    """
    from asgs.core_records import execution_service
    from asgs.core_records.mutation_policy import _LIFECYCLE_COMMANDS  # noqa: PLC2701

    assert "cancel_plan" not in _LIFECYCLE_COMMANDS
    assert "cancel_plan" not in execution_service._EXECUTION_TARGETS  # noqa: SLF001
    assert "cancel_plan" not in execution_service.ExecutionStatusAction.__args__  # type: ignore[attr-defined]


def test_generic_update_after_start_is_blocked_by_update_rules() -> None:
    """Once a Task starts, only the execution-status command family edits it."""
    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="update",
            record_id="task.one",
            record_type="Task",
            before={"id": "task.one", "type": "Task", "status": "active"},
            after={"id": "task.one", "type": "Task", "status": "active", "summary": "Changed"},
            changed_fields=frozenset({"summary"}),
            explicit_embedded_removals=frozenset(),
            command_name=None,
        )

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "task_lifecycle_command"


def _lifecycle_context(
    command: str, source: str, target: str, record_id: str = "record.one"
) -> CoreMutationContext:
    types, field, _sources, _target, _extra = _EXECUTION_TABLE[command]
    record_type = next(iter(types))
    return CoreMutationContext(
        record_id=record_id,
        record_type=record_type,
        operation="update",
        before_data={"id": record_id, "type": record_type, field: source},
        after_data={"id": record_id, "type": record_type, field: target},
        changed_fields=frozenset({field}),
        explicit_embedded_removals=frozenset(),
        command_name=command,
    )


def test_lifecycle_bundle_validator_accepts_one_execution_change() -> None:
    only = _lifecycle_context("start_task", "planned", "active", record_id="task.one")
    validate_lifecycle_bundle_contexts((only,))  # must not raise


def test_lifecycle_bundle_validator_rejects_multiple_execution_changes() -> None:
    first = _lifecycle_context("start_task", "planned", "active", record_id="task.one")
    second = _lifecycle_context("pause_task", "active", "paused", record_id="task.one")
    with pytest.raises(AsgsError) as caught:
        validate_lifecycle_bundle_contexts((first, second))

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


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


def _opened(tmp_path: Path, *records: LoadedRecord) -> AsgsApplication:
    root = tmp_path / "project"
    root.mkdir(parents=True)
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "execution-transitions",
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


def _plan_graph(
    *,
    stage_status: str = "planned",
    task_status: str = "planned",
    stage_extra: dict[str, object] | None = None,
    task_extra: dict[str, object] | None = None,
):
    requirement = _loaded_core_record(
        "Requirement",
        "requirement.one",
        {
            "summary": "Strict execution",
            "description": "Validate execution-status transitions.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Execution commands are governed.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.execution",
                    "actor": "maintainer",
                    "situation": "a plan is running",
                    "action": "drives its execution status",
                    "expected_result": "the transition is exact",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.execution",
                    "description": "Execution transitions are exact.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
    )
    plan = _loaded_core_record(
        "Plan",
        "plan.one",
        {
            "summary": "Execution plan",
            "description": "The execution-status test plan.",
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
            "summary": "Execute the plan",
            "description": "The one execution stage.",
            "status": stage_status,
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The execution is exact."],
            **(stage_extra or {}),
        },
    )
    task = _loaded_core_record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Drive execution status",
            "description": "The task whose status is transitioned.",
            "status": task_status,
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/execution.py"],
                    "expected_after": "The execution status changes.",
                }
            ],
            "completion_conditions": ["The focused tests pass."],
            **(task_extra or {}),
        },
    )
    return requirement, plan, stage, task


def test_block_stage_bundle_carries_blocked_reason(tmp_path: Path) -> None:
    records = _plan_graph(stage_status="active")
    opened = _opened(tmp_path, *records)
    command = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="block-stage-bundle",
        command_name="block_stage",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="block-stage-bundle",
                record_type="PlanStage",
                record_id="stage.one",
                expected_revision=1,
                operations=(
                    SetOperation(field="status", value="blocked"),
                    SetOperation(field="blocked_reason", value="Infrastructure outage."),
                ),
            ),
        ),
    )

    intent = plan_record_bundle(opened, command)

    final = intent.final_records.by_id["stage.one"].data
    assert final["status"] == "blocked"
    assert final["blocked_reason"] == "Infrastructure outage."


def test_execution_service_resolves_a_block_bundle_with_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.core_records import execution_service

    records = _plan_graph(task_status="active")
    opened = _opened(tmp_path, *records)
    captured: list[object] = []
    sentinel = object()

    def semantic_commit(
        _context: object, _catalog: object, action: object, **_kwargs: object
    ) -> object:
        captured.append(action.resolve_bundle(opened))
        return sentinel

    monkeypatch.setattr(execution_service, "commit_mcp_semantic_bundle_action", semantic_commit)

    result = execution_service.execution_status_action(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="block-task-service",
        action="block_task",
        record_id="task.one",
        expected_revision=1,
        reason="Blocked by the reviewer.",
    )

    assert result is sentinel
    command = captured[0]
    assert command.command_name == "block_task"
    inner = command.commands[0]
    assert inner.record_type == "Task"
    assert inner.record_id == "task.one"
    assert inner.expected_revision == 1
    assert [(operation.field, operation.value) for operation in inner.operations] == [
        ("status", "blocked"),
        ("blocked_reason", "Blocked by the reviewer."),
    ]


# -- §9.2 approval gating through the service resolver ----------------------


def _write_local_approval(opened: AsgsApplication, approval: LocalApproval) -> None:
    """Plant one current Approval object in the project's local area."""
    target = (
        opened.context.state_root
        / "local"
        / "approvals"
        / approval.subject_type
        / f"{approval.subject_id}.yaml"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(approval.to_data(), sort_keys=True), encoding="utf-8")


def _approved_approval(
    opened: AsgsApplication,
    *,
    subject_type: str,
    subject_id: str,
    digest: str,
) -> LocalApproval:
    return LocalApproval(
        id=f"{subject_type}:{subject_id}",
        subject_type=subject_type,  # type: ignore[arg-type]
        subject_id=subject_id,
        subject_digest=digest,
        subject_commit=None,
        state="approved",
        revision=0,
        created_at="2026-08-14T00:00:00Z",
        updated_at="2026-08-14T00:00:00Z",
        note=None,
    )


def _service_capture(monkeypatch: pytest.MonkeyPatch, opened: AsgsApplication):
    from asgs.core_records import execution_service

    captured: list[object] = []
    sentinel = object()

    def semantic_commit(
        _context: object, _catalog: object, action: object, **_kwargs: object
    ) -> object:
        captured.append(action.resolve_bundle(opened))
        return sentinel

    monkeypatch.setattr(execution_service, "commit_mcp_semantic_bundle_action", semantic_commit)
    return execution_service, captured, sentinel


def test_execution_service_start_plan_resolves_through_the_approval_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.definitions.digest import definition_digest, plan_aggregate_digest

    requirement, plan, _stage, _task = _plan_graph()
    opened = _opened(tmp_path, requirement, plan, _stage, _task)
    _write_local_approval(
        opened,
        _approved_approval(
            opened,
            subject_type="requirement",
            subject_id="requirement.one",
            digest=definition_digest(requirement, opened.registry),
        ),
    )
    _write_local_approval(
        opened,
        _approved_approval(
            opened,
            subject_type="plan",
            subject_id="plan.one",
            digest=plan_aggregate_digest(opened.records, "plan.one", opened.registry),
        ),
    )
    execution_service, captured, sentinel = _service_capture(monkeypatch, opened)

    result = execution_service.execution_status_action(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="start-plan-service",
        action="start_plan",
        record_id="plan.one",
        expected_revision=1,
    )

    assert result is sentinel
    command = captured[0]
    assert command.command_name == "start_plan"
    inner = command.commands[0]
    assert inner.record_type == "Plan"
    assert inner.record_id == "plan.one"
    assert [(operation.field, operation.value) for operation in inner.operations] == [
        ("execution_status", "active"),
    ]


def test_execution_service_start_plan_rejected_by_missing_plan_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requirement, plan, stage, task = _plan_graph()
    opened = _opened(tmp_path, requirement, plan, stage, task)
    execution_service, captured, sentinel = _service_capture(monkeypatch, opened)

    with pytest.raises(AsgsError) as caught:
        execution_service.execution_status_action(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            _WORKSPACE_ID,
            request_id="start-plan-service",
            action="start_plan",
            record_id="plan.one",
            expected_revision=1,
        )

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details["reason"] == "approval_missing"
    assert caught.value.details["subject_type"] == "plan"
    assert caught.value.details["subject_id"] == "plan.one"
    assert captured == []


def test_execution_service_start_plan_rejected_by_inactive_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.definitions.digest import definition_digest, plan_aggregate_digest

    requirement, plan, stage, task = _plan_graph()
    retired_data = {key: value for key, value in requirement.data.items() if key != "_meta"}
    retired_data["lifecycle_status"] = "retired"
    retired = _loaded_core_record("Requirement", "requirement.one", retired_data)
    opened = _opened(tmp_path, retired, plan, stage, task)
    # Both approvals exist and bind the current digests: only the inactive
    # Requirement may reject the start.
    _write_local_approval(
        opened,
        _approved_approval(
            opened,
            subject_type="requirement",
            subject_id="requirement.one",
            digest=definition_digest(retired, opened.registry),
        ),
    )
    _write_local_approval(
        opened,
        _approved_approval(
            opened,
            subject_type="plan",
            subject_id="plan.one",
            digest=plan_aggregate_digest(opened.records, "plan.one", opened.registry),
        ),
    )
    execution_service, captured, sentinel = _service_capture(monkeypatch, opened)

    with pytest.raises(AsgsError) as caught:
        execution_service.execution_status_action(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            _WORKSPACE_ID,
            request_id="start-plan-service",
            action="start_plan",
            record_id="plan.one",
            expected_revision=1,
        )

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["reason"] == "requirement_inactive"
    assert caught.value.details["requirement_id"] == "requirement.one"
    assert caught.value.details["lifecycle_status"] == "retired"
    assert captured == []


# -- recovery starts through the service resolver ---------------------------


def test_execution_service_start_stage_recovery_clears_blocked_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.definitions.digest import plan_aggregate_digest

    records = _plan_graph(
        stage_status="blocked",
        stage_extra={"blocked_reason": "Infrastructure outage."},
    )
    opened = _opened(tmp_path, *records)
    _write_local_approval(
        opened,
        _approved_approval(
            opened,
            subject_type="plan",
            subject_id="plan.one",
            digest=plan_aggregate_digest(opened.records, "plan.one", opened.registry),
        ),
    )
    execution_service, captured, sentinel = _service_capture(monkeypatch, opened)

    result = execution_service.execution_status_action(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="recover-stage-service",
        action="start_stage",
        record_id="stage.one",
        expected_revision=1,
    )

    assert result is sentinel
    command = captured[0]
    assert command.command_name == "start_stage"
    inner = command.commands[0]
    assert inner.record_type == "PlanStage"
    assert inner.record_id == "stage.one"
    assert inner.expected_revision == 1
    assert [(operation.op, operation.field) for operation in inner.operations] == [
        ("set", "status"),
        ("unset", "blocked_reason"),
    ]
    assert (
        next(operation.value for operation in inner.operations if operation.op == "set") == "active"
    )


def test_execution_service_start_task_recovery_clears_rework_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.definitions.digest import plan_aggregate_digest

    records = _plan_graph(
        task_status="rework_required",
        task_extra={"rework_reason": "The focused test is flaky."},
    )
    opened = _opened(tmp_path, *records)
    _write_local_approval(
        opened,
        _approved_approval(
            opened,
            subject_type="plan",
            subject_id="plan.one",
            digest=plan_aggregate_digest(opened.records, "plan.one", opened.registry),
        ),
    )
    execution_service, captured, sentinel = _service_capture(monkeypatch, opened)

    result = execution_service.execution_status_action(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="recover-task-service",
        action="start_task",
        record_id="task.one",
        expected_revision=1,
    )

    assert result is sentinel
    command = captured[0]
    assert command.command_name == "start_task"
    inner = command.commands[0]
    assert inner.record_type == "Task"
    assert [(operation.op, operation.field) for operation in inner.operations] == [
        ("set", "status"),
        ("unset", "rework_reason"),
    ]


def test_execution_service_planned_start_stays_a_single_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """planned → active keeps the existing one-operation shape; reason is ignored."""
    records = _plan_graph()  # stage planned
    opened = _opened(tmp_path, *records)
    execution_service, captured, sentinel = _service_capture(monkeypatch, opened)

    result = execution_service.execution_status_action(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="start-stage-service",
        action="start_stage",
        record_id="stage.one",
        expected_revision=1,
        reason="A stray reason is not external input.",
    )

    assert result is sentinel
    inner = captured[0].commands[0]
    assert [(operation.field, operation.value) for operation in inner.operations] == [
        ("status", "active"),
    ]


def test_execution_service_cancel_task_from_blocked_stays_a_single_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """blocked Task → cancelled is status-only; the reason is never cleared."""
    records = _plan_graph(
        task_status="blocked",
        task_extra={"blocked_reason": "Blocked by the reviewer."},
    )
    opened = _opened(tmp_path, *records)
    execution_service, captured, sentinel = _service_capture(monkeypatch, opened)

    result = execution_service.execution_status_action(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="cancel-task-service",
        action="cancel_task",
        record_id="task.one",
        expected_revision=1,
    )

    assert result is sentinel
    inner = captured[0].commands[0]
    assert inner.record_type == "Task"
    assert inner.record_id == "task.one"
    assert [(operation.op, operation.field) for operation in inner.operations] == [
        ("set", "status"),
    ]
    assert (
        next(operation.value for operation in inner.operations if operation.op == "set")
        == "cancelled"
    )


def test_execution_service_cancel_stage_from_blocked_stays_a_single_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """blocked Stage → cancelled is status-only; the reason is never cleared."""
    records = _plan_graph(
        stage_status="blocked",
        stage_extra={"blocked_reason": "Infrastructure outage."},
    )
    opened = _opened(tmp_path, *records)
    execution_service, captured, sentinel = _service_capture(monkeypatch, opened)

    result = execution_service.execution_status_action(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="cancel-stage-service",
        action="cancel_stage",
        record_id="stage.one",
        expected_revision=1,
    )

    assert result is sentinel
    inner = captured[0].commands[0]
    assert inner.record_type == "PlanStage"
    assert inner.record_id == "stage.one"
    assert [(operation.op, operation.field) for operation in inner.operations] == [
        ("set", "status"),
    ]
    assert (
        next(operation.value for operation in inner.operations if operation.op == "set")
        == "cancelled"
    )


def test_execution_service_recovery_rejected_by_missing_plan_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = _plan_graph(stage_status="blocked")
    opened = _opened(tmp_path, *records)
    execution_service, captured, sentinel = _service_capture(monkeypatch, opened)

    with pytest.raises(AsgsError) as caught:
        execution_service.execution_status_action(
            opened.context,
            WorkspaceCatalog(tmp_path / "catalog.yaml"),
            _WORKSPACE_ID,
            request_id="recover-stage-service",
            action="start_stage",
            record_id="stage.one",
            expected_revision=1,
        )

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details["reason"] == "approval_missing"
    assert caught.value.details["subject_type"] == "plan"
    assert caught.value.details["subject_id"] == "plan.one"
    assert caught.value.details["plan_id"] == "plan.one"
    assert caught.value.details["action"] == "start_stage"
    assert captured == []


# -- recovery starts through the historical matcher -------------------------


def _execution_history_plan(
    *,
    record_type: str,
    record_id: str,
    body_before: dict[str, object],
    body_after: dict[str, object],
    before_revision: int,
) -> McpTransactionPlanV3:
    """A committed one-update v3 plan whose one mutation is a recovery start."""

    def document(body: dict[str, object], revision: int) -> bytes:
        payload = yaml.safe_dump(
            {
                "id": record_id,
                "type": record_type,
                **body,
                "_meta": {"revision": revision, "last_transaction": "mcp-" + "1" * 64},
            },
            sort_keys=False,
        )
        return payload.encode("utf-8")

    repo_path = canonical_record_repo_path(
        ".agent-state",
        record_type,
        record_id,
        {"id": record_id, "type": record_type, **body_before},
    )
    before_bytes = document(body_before, before_revision)
    after_bytes = document(body_after, before_revision + 1)
    return McpTransactionPlanV3(
        transaction_id=derive_mcp_transaction_id(_WORKSPACE_ID, "recover-history"),
        context=McpTransactionContextV3(
            request_id="recover-history",
            workspace_id=str(_WORKSPACE_ID),
            branch="codex/architecture-cache-design",
            base_commit="a" * 40,
            engine_version="0.2.0",
            schema_revision=1,
            request_fingerprint="sha256:" + "a" * 64,
            command_name="start_stage",
        ),
        mutations=(
            FileMutation(
                repo_path=repo_path,
                before_blob_hash=blob_hash(before_bytes),
                after_blob_hash=blob_hash(after_bytes),
                before_bytes_b64=base64.b64encode(before_bytes).decode("ascii"),
                after_bytes_b64=base64.b64encode(after_bytes).decode("ascii"),
            ),
        ),
    )


def _reconstruct_recovery(
    plan: McpTransactionPlanV3,
    *,
    action: str,
    record_id: str,
    expected_revision: int,
) -> RecordBundleCommand:
    from asgs.core_records.execution_service import _reconstruct_execution_historical_bundle

    return _reconstruct_execution_historical_bundle(
        plan,
        workspace_id=_WORKSPACE_ID,
        request_id="recover-history",
        action=action,  # type: ignore[arg-type]
        record_id=record_id,
        expected_revision=expected_revision,
        reason=None,
    )


def test_execution_historical_matcher_reconstructs_a_blocked_recovery() -> None:
    # The committed clear is an unset: the journal's after record omits the
    # reason field entirely, which the matcher must read as a cleared value.
    plan = _execution_history_plan(
        record_type="PlanStage",
        record_id="stage.one",
        body_before={"plan_id": "plan.one", "status": "blocked", "blocked_reason": "Infra outage."},
        body_after={"plan_id": "plan.one", "status": "active"},
        before_revision=2,
    )

    command = _reconstruct_recovery(
        plan, action="start_stage", record_id="stage.one", expected_revision=2
    )

    inner = command.commands[0]
    assert [(operation.op, operation.field) for operation in inner.operations] == [
        ("set", "status"),
        ("unset", "blocked_reason"),
    ]


def test_execution_historical_matcher_reconstructs_a_rework_recovery() -> None:
    plan = _execution_history_plan(
        record_type="Task",
        record_id="task.one",
        body_before={
            "stage_id": "stage.one",
            "status": "rework_required",
            "rework_reason": "Flaky.",
        },
        body_after={"stage_id": "stage.one", "status": "active"},
        before_revision=2,
    )

    command = _reconstruct_recovery(
        plan, action="start_task", record_id="task.one", expected_revision=2
    )

    inner = command.commands[0]
    assert [(operation.op, operation.field) for operation in inner.operations] == [
        ("set", "status"),
        ("unset", "rework_reason"),
    ]


def test_execution_historical_matcher_reconstructs_a_blocked_cancel() -> None:
    """blocked → cancelled stays status-only; the unchanged reason is not cleared."""
    plan = _execution_history_plan(
        record_type="Task",
        record_id="task.one",
        body_before={
            "stage_id": "stage.one",
            "status": "blocked",
            "blocked_reason": "Blocked by the reviewer.",
        },
        body_after={
            "stage_id": "stage.one",
            "status": "cancelled",
            "blocked_reason": "Blocked by the reviewer.",
        },
        before_revision=2,
    )

    command = _reconstruct_recovery(
        plan, action="cancel_task", record_id="task.one", expected_revision=2
    )

    inner = command.commands[0]
    assert [(operation.op, operation.field) for operation in inner.operations] == [
        ("set", "status"),
    ]


def test_execution_historical_matcher_rejects_a_cancel_that_cleared_the_reason() -> None:
    """A cancel is status-only; a committed reason clear is a foreign mutation."""
    plan = _execution_history_plan(
        record_type="PlanStage",
        record_id="stage.one",
        body_before={
            "plan_id": "plan.one",
            "status": "blocked",
            "blocked_reason": "Infra outage.",
        },
        body_after={"plan_id": "plan.one", "status": "cancelled", "blocked_reason": None},
        before_revision=2,
    )

    with pytest.raises(ValueError, match="unexpected record mutation"):
        _reconstruct_recovery(
            plan, action="cancel_stage", record_id="stage.one", expected_revision=2
        )


@pytest.mark.parametrize(
    ("before_state", "cleared", "foreign"),
    [
        ("blocked", "blocked_reason", "rework_reason"),
        ("rework_required", "rework_reason", "blocked_reason"),
    ],
)
def test_execution_historical_matcher_rejects_a_foreign_reason_clear(
    before_state: str, cleared: str, foreign: str
) -> None:
    plan = _execution_history_plan(
        record_type="PlanStage",
        record_id="stage.one",
        body_before={
            "plan_id": "plan.one",
            "status": before_state,
            cleared: "Before reason.",
        },
        body_after={
            "plan_id": "plan.one",
            "status": "active",
            cleared: None,
            foreign: None,
        },
        before_revision=2,
    )

    with pytest.raises(ValueError, match="unexpected record mutation"):
        _reconstruct_recovery(
            plan, action="start_stage", record_id="stage.one", expected_revision=2
        )


def test_execution_historical_matcher_rejects_a_non_cleared_reason() -> None:
    plan = _execution_history_plan(
        record_type="PlanStage",
        record_id="stage.one",
        body_before={"plan_id": "plan.one", "status": "blocked", "blocked_reason": "Infra outage."},
        body_after={"plan_id": "plan.one", "status": "active", "blocked_reason": "Still blocked."},
        before_revision=2,
    )

    with pytest.raises(ValueError, match="cleared reason"):
        _reconstruct_recovery(
            plan, action="start_stage", record_id="stage.one", expected_revision=2
        )


def test_execution_historical_matcher_accepts_a_null_after_reason_as_cleared() -> None:
    """A history that stored an explicit null still reads as cleared and unsets."""
    plan = _execution_history_plan(
        record_type="PlanStage",
        record_id="stage.one",
        body_before={"plan_id": "plan.one", "status": "blocked", "blocked_reason": "Infra outage."},
        body_after={"plan_id": "plan.one", "status": "active", "blocked_reason": None},
        before_revision=2,
    )

    command = _reconstruct_recovery(
        plan, action="start_stage", record_id="stage.one", expected_revision=2
    )

    inner = command.commands[0]
    assert [(operation.op, operation.field) for operation in inner.operations] == [
        ("set", "status"),
        ("unset", "blocked_reason"),
    ]


def test_execution_historical_matcher_rejects_a_planned_start_with_reason_change() -> None:
    plan = _execution_history_plan(
        record_type="PlanStage",
        record_id="stage.one",
        body_before={"plan_id": "plan.one", "status": "planned"},
        body_after={"plan_id": "plan.one", "status": "active", "blocked_reason": None},
        before_revision=2,
    )

    with pytest.raises(ValueError, match="unexpected record mutation"):
        _reconstruct_recovery(
            plan, action="start_stage", record_id="stage.one", expected_revision=2
        )
