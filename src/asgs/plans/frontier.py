"""Pure, deterministic ready-frontier computation for one Plan (Phase 6A/6B).

The frontier is the set of PlanStages the ordinary scheduler may activate in
one bundle: the Plan is ``active``, the Stage is ``planned``, and every direct
dependency has a current-valid StageResult (§2.3 ① of the 6A/6B plan).
``dependency_ready_stage_ids`` and ``ready_stage_ids`` are two separate sets:
a Stage whose ``entry_conditions`` are non-empty is dependency-ready but not
entry-ready, because the machine cannot evaluate those conditions — the
caller/agent confirms them through the per-record ``asgs_execution_status``
path.

The extreme view (Phase 6B, §2.3 ④) adds ``extreme_dependency_ready_stage_ids``
and ``extreme_ready_stage_ids``: the same two-set separation under the
per-node speculative-start rules, where a Stage may start on a preparation
mock for a direct dependency unless it declares
``speculative_start_forbidden=true``.  The flag is read from the Stage's own
record only — it never propagates to ancestors, successors, or siblings, and
the ordinary-mode branch ignores it entirely.  This module never imports the
extreme package: the caller passes the preparation as a read-only view whose
``mock_bindings`` are keyed by ``(consumer_stage_id, dependency_stage_id)``.

The graph is built from every PlanStage in the record set (the full graph,
exactly like the core final-state validator), while the frontier itself and
the passthrough diagnostics are scoped to the requested Plan: a cycle in
another Plan does not block this Plan's frontier, and a cross-Plan dependency
invalidates the consuming Plan only.

This module is pure: it reads no files, takes no locks, and performs no I/O.
``compute_ready_frontier`` over the same ``RecordSet`` twice returns
byte-identical views.  An invalid graph (cycle, self reference, cross-Plan,
duplicate dependency) is diagnosable but not executable: ``graph_valid`` is
``False``, all four stage lists are empty, and the Plan's graph diagnostics
pass through unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from asgs.core_records.completion_service import _stage_current_valid_result
from asgs.plans.dependency_graph import (
    _validation_priority,
    build_plan_stage_dependency_graph,
)
from asgs.plans.models import PlanStageDependencyNode, PlanStageGraphDiagnostic
from asgs.records import RecordSet
from asgs.records.loader import LoadedRecord

_STAGE_REASON = Literal[
    "ready",
    "entry_conditions_pending",
    "blocked_by_results",
    "status_not_activatable",
    "plan_not_active",
    "invalid_graph",
]


#: One mock binding as exposed per stage: (dependency_stage_id, mock_digest, contract_digest | None).
MockBinding = tuple[str, str, str | None]


class MockBindingInfo(Protocol):
    """Read-only mock binding info (the extreme package lands in B2).

    Duck-typed on purpose: frontier.py never imports the extreme package.
    """

    mock_digest: str
    contract_digest: str | None


class PreparationView(Protocol):
    """Read-only view of an ExtremePreparation (the extreme package lands in B2).

    B1 implements the extreme eligibility rules (§2.3 ④) against
    ``mock_bindings``, keyed by ``(consumer_stage_id, dependency_stage_id)`` —
    each entry means a mock is available for that one consumer's edge.
    """

    mock_bindings: Mapping[tuple[str, str], MockBindingInfo]


@dataclass(frozen=True)
class ReadyFrontierStage:
    """One PlanStage's readiness under the §2.3 ① frontier rules."""

    stage_id: str
    dependency_ready: bool
    entry_ready: bool  # dependency_ready ∧ entry_conditions == []
    blocked_dependency_ids: tuple[str, ...]  # direct dependencies lacking a current result
    reason: _STAGE_REASON
    #: Direct dependency edges with a preparation mock for this consumer
    #: (extreme mode, §2.3 ④); empty in ordinary mode.
    mock_bindings: tuple[MockBinding, ...] = ()


@dataclass(frozen=True)
class ReadyFrontierView:
    """The complete ready frontier of one Plan (stable, order-independent)."""

    plan_id: str
    mode: Literal["normal", "extreme"]
    extreme_parallel_enabled: bool
    extreme_dependency_ready_stage_ids: tuple[str, ...]
    extreme_ready_stage_ids: tuple[str, ...]
    plan_execution_status: str | None
    dependency_ready_stage_ids: tuple[str, ...]
    ready_stage_ids: tuple[str, ...]
    stages: tuple[ReadyFrontierStage, ...]
    graph_valid: bool
    diagnostics: tuple[PlanStageGraphDiagnostic, ...]


def _string_dependency_ids(value: object) -> tuple[str, ...]:
    """The declared dependency stage IDs, guarding the same way validation.py does."""
    if isinstance(value, (list, tuple)):
        return tuple(item for item in value if type(item) is str)
    return ()


def _node_plan_id(record: LoadedRecord) -> str:
    """The record's declared Plan ID, or an empty string when malformed."""
    plan_id = record.data.get("plan_id")
    return plan_id if type(plan_id) is str else ""


def _ready_stage(
    stage_id: str,
    dependency_ready: bool,
    entry_ready: bool,
    blocked_dependency_ids: tuple[str, ...],
    reason: _STAGE_REASON,
    mock_bindings: tuple[MockBinding, ...] = (),
) -> ReadyFrontierStage:
    return ReadyFrontierStage(
        stage_id=stage_id,
        dependency_ready=dependency_ready,
        entry_ready=entry_ready,
        blocked_dependency_ids=blocked_dependency_ids,
        reason=reason,
        mock_bindings=mock_bindings,
    )


def _extreme_dependency_satisfied(
    records: RecordSet,
    consumer_stage_id: str,
    dependency_stage_id: str,
    forbidden: bool,
    preparation: PreparationView | None,
) -> bool:
    """§2.3 ④: one direct dependency edge under the extreme rules.

    A current-valid result always satisfies the edge (a ``true`` Stage accepts
    its predecessor's ordinary result without tracing whether that result was
    produced from mock inputs).  Without a result, only a non-forbidden
    consumer with a preparation mock bound to this exact edge may start.
    """
    if _stage_current_valid_result(records, dependency_stage_id) is not None:
        return True
    if forbidden:
        return False
    if preparation is None:
        return False
    return preparation.mock_bindings.get((consumer_stage_id, dependency_stage_id)) is not None


def _stage_mock_bindings(
    stage_id: str,
    predecessor_ids: tuple[str, ...],
    preparation: PreparationView | None,
) -> tuple[MockBinding, ...]:
    """The preparation's mock entries for this Stage's direct dependency edges."""
    if preparation is None:
        return ()
    bindings: list[MockBinding] = []
    for dependency_stage_id in predecessor_ids:
        binding = preparation.mock_bindings.get((stage_id, dependency_stage_id))
        if binding is not None:
            bindings.append((dependency_stage_id, binding.mock_digest, binding.contract_digest))
    return tuple(bindings)


def compute_ready_frontier(
    records: RecordSet,
    plan_id: str,
    *,
    mode: Literal["normal", "extreme"] = "normal",
    preparation: PreparationView | None = None,
    extreme_parallel_enabled: bool = False,
) -> ReadyFrontierView:
    """Compute the ready frontier of one Plan with no I/O.

    The graph is the full PlanStage graph (all Plans), so cross-Plan
    dependencies are detected exactly like the core final-state validator;
    only this Plan's diagnostics gate ``graph_valid``.  ``valid_result`` is
    ``completion_service._stage_current_valid_result`` — the same function the
    ``complete_plan`` preflight uses, so the frontier and the completion gate
    can never disagree.

    The ordinary-mode branch (§2.3 ①) is byte-identical whether or not the
    extreme capability is on.  The extreme lists (§2.3 ④) are computed only
    when ``mode="extreme"`` and ``extreme_parallel_enabled`` — the caller
    passes the manifest's ``extreme_parallel`` capability; when it is off,
    both extreme lists are empty and per-stage ``mock_bindings`` stay empty.
    """
    extreme_mode = mode == "extreme" and extreme_parallel_enabled
    plan = records.by_id.get(plan_id)
    if plan is not None and plan.type != "Plan":
        plan = None
    plan_execution_status: str | None = None
    if plan is not None:
        status = plan.data.get("execution_status")
        if type(status) is str:
            plan_execution_status = status
    plan_active = plan_execution_status == "active"

    all_stages = [record for record in records.by_id.values() if record.type == "PlanStage"]
    graph = build_plan_stage_dependency_graph(
        PlanStageDependencyNode(
            stage_id=record.record_id,
            plan_id=_node_plan_id(record),
            dependency_ids=_string_dependency_ids(record.data.get("depends_on_stage_ids")),
        )
        for record in all_stages
    )
    plan_diagnostics = tuple(
        diagnostic for diagnostic in graph.diagnostics if diagnostic.plan_id == plan_id
    )
    graph_valid = not any(
        _validation_priority(diagnostic) is not None for diagnostic in plan_diagnostics
    )

    stage_records = tuple(
        record
        for record in sorted(all_stages, key=lambda record: record.record_id)
        if record.data.get("plan_id") == plan_id
    )
    stages: list[ReadyFrontierStage] = []
    extreme_dependency_ready: list[str] = []
    extreme_ready: list[str] = []
    for record in stage_records:
        stage_id = record.record_id
        if not plan_active:
            stages.append(_ready_stage(stage_id, False, False, (), "plan_not_active"))
            continue
        if not graph_valid:
            stages.append(_ready_stage(stage_id, False, False, (), "invalid_graph"))
            continue
        if record.data.get("status") != "planned":
            stages.append(_ready_stage(stage_id, False, False, (), "status_not_activatable"))
            continue
        predecessor_ids = tuple(
            edge.dependency_stage_id for edge in graph.edges if edge.dependent_stage_id == stage_id
        )
        stage_mock_bindings = (
            _stage_mock_bindings(stage_id, predecessor_ids, preparation) if extreme_mode else ()
        )
        if extreme_mode:
            # §2.3 ④: the flag is read from this Stage's own record only and
            # never propagates; a mock edge satisfies one dependency for this
            # consumer, never for anyone else.  Runs before the ordinary
            # blocked check: a mock-satisfied edge is still blocked in the
            # ordinary sense but extreme-eligible.
            forbidden = record.data.get("speculative_start_forbidden") is True
            if all(
                _extreme_dependency_satisfied(
                    records, stage_id, dependency_stage_id, forbidden, preparation
                )
                for dependency_stage_id in predecessor_ids
            ):
                extreme_dependency_ready.append(stage_id)
                entry_conditions = record.data.get("entry_conditions")
                if isinstance(entry_conditions, (list, tuple)) and not entry_conditions:
                    extreme_ready.append(stage_id)
        blocked = tuple(
            dependency_stage_id
            for dependency_stage_id in predecessor_ids
            if _stage_current_valid_result(records, dependency_stage_id) is None
        )
        if blocked:
            stages.append(
                _ready_stage(
                    stage_id,
                    False,
                    False,
                    blocked,
                    "blocked_by_results",
                    stage_mock_bindings,
                )
            )
            continue
        # LoadedRecord freezes every list into a tuple, so compare empty
        # sequences explicitly; a missing field is not entry-ready.
        entry_conditions = record.data.get("entry_conditions")
        entry_ready = isinstance(entry_conditions, (list, tuple)) and not entry_conditions
        stages.append(
            _ready_stage(
                stage_id,
                True,
                entry_ready,
                (),
                "ready" if entry_ready else "entry_conditions_pending",
                stage_mock_bindings,
            )
        )

    return ReadyFrontierView(
        plan_id=plan_id,
        mode=mode,
        extreme_parallel_enabled=extreme_parallel_enabled,
        extreme_dependency_ready_stage_ids=tuple(extreme_dependency_ready),
        extreme_ready_stage_ids=tuple(extreme_ready),
        plan_execution_status=plan_execution_status,
        dependency_ready_stage_ids=tuple(
            stage.stage_id for stage in stages if stage.dependency_ready
        ),
        ready_stage_ids=tuple(stage.stage_id for stage in stages if stage.entry_ready),
        stages=tuple(stages),
        graph_valid=graph_valid,
        diagnostics=plan_diagnostics,
    )


__all__ = ["ReadyFrontierStage", "ReadyFrontierView", "compute_ready_frontier"]
