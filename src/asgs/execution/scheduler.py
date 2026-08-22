"""Activate and run one Plan's whole ready frontier in parallel (Phase 6A A3).

``start_frontier`` is the closed frontier-activation action of the ordinary
scheduler: under the workspace write lock it recomputes the ready frontier
from the locked records (the Plan must be ``active``, no cancellation may be
pending, and the stage graph must be valid), commits exactly one
``planned → active`` update per ready stage as a single v3 bundle, and then
— outside the lock — dispatches every executable TestBinding of every
activated Stage through a stdlib ``concurrent.futures.ThreadPoolExecutor``.

The activation is atomic (one transaction id for the whole frontier; an
empty frontier is a successful no-op with ``empty_frontier=true``).  The
binding runs are the ordinary Phase 3A execution path
(:func:`asgs.execution.service.execute_test_binding`), so a failed binding
commits ``outcome=failed`` evidence and leaves its Stage ``active`` for the
agent to block/rework under the normal rules, and an executor-level failure
is reported in ``errors`` without inventing record state.  Each dispatch
identity is derived deterministically as ``f"{request_id}:{stage_id}:{binding_id}"``,
so an idempotent replay reconstructs the exact original run (the runner is
skipped when durable artifacts exist).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast
from uuid import UUID

from asgs.application import AsgsApplication
from asgs.commands import RecordBundleCommand, SetOperation, UpdateRecordCommand
from asgs.core_records.completion_service import _decode_historical_mutation_cards
from asgs.core_records.execution_service import (
    ExecutionStatusAction,
    _preflight_cancellation_fence,
)
from asgs.core_records.service import _changed_lifecycle_fields
from asgs.errors import AsgsError, ErrorCode
from asgs.execution.catalog import resolve_binding
from asgs.execution.service import execute_test_binding
from asgs.plans.dependency_graph import _validation_priority
from asgs.plans.frontier import ReadyFrontierView, compute_ready_frontier
from asgs.project import ProjectContext
from asgs.records import RecordSet
from asgs.transactions.bundle_evidence import DurableRecordChange
from asgs.transactions.bundle_writer import (
    McpBundleCommitResult,
    SemanticBundleAction,
    commit_mcp_semantic_bundle_action,
)
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.locking import record_revision
from asgs.transactions.mcp_models import McpTransactionPlanV3, derive_mcp_transaction_id
from asgs.workspaces import WorkspaceCatalog

if TYPE_CHECKING:
    from asgs.records.loader import LoadedRecord

_FRONTIER_COMMAND_NAME = "start_frontier"
_FINGERPRINT_SCHEMA = "asgs-mcp-start-frontier-action/v1"
_EVIDENCE_ID_SCHEMA = "asgs-mcp-start-frontier-evidence/v1"
_OBSERVED_AT_SCHEMA = "asgs-mcp-start-frontier-observed-at/v1"
_MAX_REQUEST_ID_LENGTH = 128


@dataclass(frozen=True)
class FrontierBindingResult:
    """One dispatched TestBinding's attested evidence outcome."""

    stage_id: str
    binding_id: str
    evidence_id: str
    outcome: str
    failure_class: str | None


@dataclass(frozen=True)
class FrontierStartResult:
    """The durable outcome of one whole-frontier activation.

    ``activated_stage_ids`` is the stable-sorted set of Stages the single
    bundle moved to ``active``; ``binding_results`` are the per-binding
    evidence outcomes; ``empty_frontier`` is a successful no-op (nothing was
    activated, so there is no transaction hash); ``errors`` lists only
    executor-level dispatch failures — activated Stages are never rolled
    back and no record state is invented.
    """

    transaction_id: str
    transaction_hash: str | None
    activated_stage_ids: tuple[str, ...]
    binding_results: tuple[FrontierBindingResult, ...]
    empty_frontier: bool
    errors: tuple[str, ...]
    idempotent: bool


class _EmptyFrontierError(Exception):
    """Raised by the locked resolver when the frontier has no ready stages.

    ``start_frontier`` converts it into a successful empty result; it is
    never surfaced as an error at the MCP boundary.
    """


def _validate_call(
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
    concurrency: int,
    lock_timeout: float,
) -> None:
    if type(workspace_id) is not UUID:
        raise TypeError("workspace_id must be an exact UUID")
    if type(request_id) is not str or not request_id or len(request_id) > _MAX_REQUEST_ID_LENGTH:
        raise ValueError("request_id must be a non-empty string of at most 128 characters")
    if type(plan_id) is not str or not plan_id:
        raise TypeError("plan_id must be a non-empty string")
    if type(concurrency) is not int or concurrency < 1:
        raise ValueError("concurrency must be a positive integer")
    if type(lock_timeout) not in (int, float):
        raise TypeError("lock_timeout must be a number")
    if not math.isfinite(lock_timeout) or lock_timeout < 0:
        raise ValueError("lock_timeout must be finite and non-negative")


def _frontier_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
) -> str:
    """Bind the activation to its closed typed meaning, not raw writes."""
    return semantic_hash(
        {
            "schema": _FINGERPRINT_SCHEMA,
            "action": _FRONTIER_COMMAND_NAME,
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "plan_id": plan_id,
        }
    )


def _raise_frontier_graph_invalid(view: ReadyFrontierView) -> None:
    """Refuse execution with the Plan's own graph diagnostics passing through."""
    diagnostic = next(
        (item for item in view.diagnostics if _validation_priority(item) is not None),
        None,
    )
    if diagnostic is None:  # pragma: no cover - graph_valid derives from these.
        raise AsgsError(
            ErrorCode.INVALID_REFERENCE,
            "The Plan's stage graph is invalid and cannot be scheduled.",
            details={"plan_id": view.plan_id, "reason": "invalid_graph"},
        )
    details: dict[str, object] = {
        "plan_id": view.plan_id,
        "reason": diagnostic.reason,
        "stage_ids": diagnostic.stage_ids,
    }
    if diagnostic.edge is not None:
        details["edge"] = {
            "dependency_stage_id": diagnostic.edge.dependency_stage_id,
            "dependent_stage_id": diagnostic.edge.dependent_stage_id,
        }
    raise AsgsError(
        diagnostic.code,
        "The Plan's stage graph is invalid and cannot be scheduled.",
        details=details,
    )


def _resolved_frontier_bundle(
    opened: AsgsApplication,
    *,
    context: ProjectContext,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
) -> RecordBundleCommand:
    """Resolve the one whole-frontier activation while the writer holds its lock.

    The frontier is recomputed from the locked records (never from caller
    input): plan ``active`` (otherwise ``plan_not_active``), the
    cancellation fence, and a valid graph gate exactly like the read
    endpoint.  Every ready stage gets exactly one ``planned → active``
    update with its current locked revision; an empty frontier raises
    :class:`_EmptyFrontierError` so the caller returns a successful no-op.
    """
    plan = opened.records.by_id.get(plan_id)
    if plan is None or plan.type != "Plan":
        raise AsgsError(
            ErrorCode.RECORD_NOT_FOUND,
            "Plan does not exist in the committed snapshot.",
            details={"plan_id": plan_id},
        )
    if plan.data.get("execution_status") != "active":
        raise AsgsError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "The ready frontier can only be activated for an active Plan.",
            details={
                "reason": "plan_not_active",
                "plan_id": plan_id,
                "execution_status": plan.data.get("execution_status"),
            },
        )
    _preflight_cancellation_fence(
        context,
        action=cast(ExecutionStatusAction, _FRONTIER_COMMAND_NAME),
        plan_id=plan_id,
    )
    view = compute_ready_frontier(opened.records, plan_id, mode="normal")
    if not view.graph_valid:
        _raise_frontier_graph_invalid(view)
    if not view.ready_stage_ids:
        raise _EmptyFrontierError(plan_id)
    commands = tuple(
        UpdateRecordCommand(
            workspace_id=workspace_id,
            request_id=request_id,
            record_type="PlanStage",
            record_id=stage_id,
            expected_revision=record_revision(opened.records.by_id[stage_id].data),
            operations=(SetOperation(field="status", value="active"),),
        )
        for stage_id in view.ready_stage_ids
    )
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=_FRONTIER_COMMAND_NAME,
        commands=commands,
    )


def _reconstruct_frontier_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
) -> RecordBundleCommand:
    """Reconstruct the whole-frontier activation proven by immutable v3 history.

    This matcher never reads live records or a Registry.  It rejects any
    effect that could not have been issued by the one typed activation
    (every mutation a PlanStage update, revisions consecutive, same Plan,
    ``planned → active`` with ``changed_fields == {status}``), then hands
    the reconstructed raw command back to the standard evidence validator.
    """
    cards = _decode_historical_mutation_cards(plan)
    if not cards:
        raise ValueError("frontier history must contain at least one update")
    commands: list[UpdateRecordCommand] = []
    for before, after in cards:
        if (
            before is None
            or after is None
            or before.record_type != "PlanStage"
            or after.record_type != "PlanStage"
        ):
            raise ValueError("frontier history must contain only PlanStage updates")
        if before.record_id != after.record_id or after.revision != before.revision + 1:
            raise ValueError("frontier history update does not match the stage revision")
        if (
            before.data.get("plan_id") != plan_id
            or after.data.get("plan_id") != plan_id
            or before.data.get("status") != "planned"
            or after.data.get("status") != "active"
        ):
            raise ValueError("frontier history does not match the planned→active transition")
        if _changed_lifecycle_fields(before.data, after.data) != frozenset({"status"}):
            raise ValueError("frontier history contains an unexpected record mutation")
        commands.append(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="PlanStage",
                record_id=before.record_id,
                expected_revision=before.revision,
                operations=(SetOperation(field="status", value="active"),),
            )
        )
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=_FRONTIER_COMMAND_NAME,
        commands=tuple(commands),
    )


def stage_test_bindings(records: RecordSet, stage_id: str) -> tuple["LoadedRecord", ...]:
    """Enumerate the TestBindings one Stage owns through its Task chain.

    The chain is ``Task.stage_id == stage_id`` →
    ``Task.implements_test_case_ids[]`` → ``TestBinding.test_case_id``;
    bindings are returned in stable record-id order.  The caller decides
    executability through :func:`asgs.execution.catalog.resolve_binding`.
    """
    task_cases: set[str] = set()
    for record in records.by_id.values():
        if record.type != "Task" or record.data.get("stage_id") != stage_id:
            continue
        ids = record.data.get("implements_test_case_ids")
        if not isinstance(ids, (list, tuple)):
            continue
        for test_case_id in ids:
            if type(test_case_id) is str:
                task_cases.add(test_case_id)
    return tuple(
        sorted(
            (
                record
                for record in records.by_id.values()
                if record.type == "TestBinding" and record.data.get("test_case_id") in task_cases
            ),
            key=lambda record: record.record_id,
        )
    )


def _binding_request_id(request_id: str, stage_id: str, binding_id: str) -> str:
    """One deterministic ≤128-character dispatch identity per stage/binding.

    ``execute_test_binding`` derives its run directory from this identity,
    so the same stage/binding of the same frontier request always replays
    the same run (the runner is skipped when durable artifacts exist).  When
    the concatenated form would exceed the request-id bound, only the
    request part is shortened by its own digest — stage and binding stay
    readable.
    """
    derived = f"{request_id}:{stage_id}:{binding_id}"
    if len(derived) <= _MAX_REQUEST_ID_LENGTH:
        return derived
    short_request = semantic_hash({"request_id": request_id})[7:31]
    return f"{short_request}:{stage_id}:{binding_id}"


def _binding_evidence_id(
    workspace_id: UUID, request_id: str, stage_id: str, binding_id: str
) -> str:
    """One deterministic TestEvidence id for one dispatched binding."""
    digest = semantic_hash(
        {
            "schema": _EVIDENCE_ID_SCHEMA,
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "stage_id": stage_id,
            "binding_id": binding_id,
        }
    )
    return "evidence." + digest[7:39]


def _binding_observed_at(
    workspace_id: UUID, request_id: str, stage_id: str, binding_id: str
) -> str:
    """One deterministic attestation timestamp for one dispatched binding.

    The timestamp is derived from the closed dispatch identity (never the
    wall clock), so an idempotent replay reconstructs the exact original
    execution request and the committed evidence replays without re-running.
    """
    digest = semantic_hash(
        {
            "schema": _OBSERVED_AT_SCHEMA,
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "stage_id": stage_id,
            "binding_id": binding_id,
        }
    )
    stamp = int(digest[-16:], 16) % 3_000_000_000
    return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat()


def _evidence_verdict(result: McpBundleCommitResult) -> tuple[str, str | None]:
    """Extract the attested outcome and failure class from one evidence commit."""
    if not result.changes:
        raise ValueError("frontier binding execution committed no changes")
    change = result.changes[0]
    after = change.after_record
    if after is None or change.record_type != "TestEvidence":
        raise ValueError("frontier binding execution must commit one TestEvidence create")
    outcome = after.data.get("outcome")
    failure_class = after.data.get("failure_class")
    if type(outcome) is not str:
        raise ValueError("frontier binding evidence carries no attested outcome")
    return outcome, failure_class if type(failure_class) is str else None


def _activated_stage_ids(changes: Sequence[DurableRecordChange]) -> tuple[str, ...]:
    """The PlanStage update targets of the committed frontier bundle, sorted."""
    return tuple(
        sorted(
            change.record_id
            for change in changes
            if change.operation == "update" and change.record_type == "PlanStage"
        )
    )


def _dispatch_stage_bindings(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    stage_ids: Sequence[str],
    concurrency: int,
) -> tuple[tuple[FrontierBindingResult, ...], tuple[str, ...]]:
    """Run every executable binding of the activated Stages in parallel.

    The write model stays serialized (each ``execute_test_binding`` takes
    the workspace write lock for its evidence commit); the executor only
    parallelizes the run-outside-the-lock phases.  A binding failure is the
    ordinary Phase 3A path (``outcome=failed`` evidence, the Stage stays
    ``active``); an executor-level exception is reported in ``errors`` and
    never rolls back the activated Stages.
    """
    if not stage_ids:
        return (), ()
    opened = AsgsApplication.open(context.root)
    tasks: list[tuple[str, str, int]] = []
    resolution_errors: list[str] = []
    for stage_id in stage_ids:
        for binding in stage_test_bindings(opened.records, stage_id):
            try:
                resolved = resolve_binding(binding, context)
            except (TypeError, ValueError) as error:
                resolution_errors.append(f"{stage_id}:{binding.record_id}: {error}")
                continue
            if not resolved.executable:
                continue
            tasks.append((stage_id, binding.record_id, record_revision(binding.data)))
    if not tasks:
        return (), tuple(resolution_errors)

    def _run_one(
        stage_id: str, binding_id: str, expected_revision: int
    ) -> tuple[FrontierBindingResult | None, str | None]:
        dispatch_request_id = _binding_request_id(request_id, stage_id, binding_id)
        evidence_id = _binding_evidence_id(workspace_id, request_id, stage_id, binding_id)
        observed_at = _binding_observed_at(workspace_id, request_id, stage_id, binding_id)
        try:
            committed = execute_test_binding(
                context,
                catalog,
                workspace_id,
                request_id=dispatch_request_id,
                binding_id=binding_id,
                expected_revision=expected_revision,
                evidence_id=evidence_id,
                observed_at=observed_at,
            )
        except Exception as error:  # noqa: BLE001 - one dispatch never blocks the frontier.
            return None, f"{stage_id}:{binding_id}: {error}"
        outcome, failure_class = _evidence_verdict(committed)
        return (
            FrontierBindingResult(
                stage_id=stage_id,
                binding_id=binding_id,
                evidence_id=evidence_id,
                outcome=outcome,
                failure_class=failure_class,
            ),
            None,
        )

    workers = min(max(concurrency, 1), len(tasks))
    results: list[FrontierBindingResult] = []
    errors = list(resolution_errors)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_run_one, stage_id, binding_id, revision): (stage_id, binding_id)
            for stage_id, binding_id, revision in tasks
        }
        for future in as_completed(futures):
            stage_id, binding_id = futures[future]
            try:
                binding_result, dispatch_error = future.result()
            except Exception as failure:  # noqa: BLE001 - defensive; _run_one catches everything.
                errors.append(f"{stage_id}:{binding_id}: {failure}")
                continue
            if dispatch_error is not None:
                errors.append(dispatch_error)
            elif binding_result is not None:
                results.append(binding_result)
    return (
        tuple(sorted(results, key=lambda item: (item.stage_id, item.binding_id))),
        tuple(errors),
    )


def start_frontier(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    plan_id: str,
    concurrency: int = 4,
    lock_timeout: float = 5.0,
) -> FrontierStartResult:
    """Activate the whole ready frontier of one Plan and run it in parallel.

    Under the write lock the frontier is recomputed from the locked records
    (plan active, cancellation fence, valid graph) and committed as one v3
    bundle — exactly one ``planned → active`` update per ready stage, one
    transaction id.  An empty frontier is a successful no-op
    (``empty_frontier=true``).  After the commit the executable TestBindings
    of the activated Stages run through a stdlib thread pool, each through
    the ordinary Phase 3A ``execute_test_binding`` path with the derived
    deterministic identity ``f"{request_id}:{stage_id}:{binding_id}"``.
    """
    _validate_call(
        workspace_id=workspace_id,
        request_id=request_id,
        plan_id=plan_id,
        concurrency=concurrency,
        lock_timeout=lock_timeout,
    )
    request_fingerprint = _frontier_fingerprint(
        workspace_id=workspace_id, request_id=request_id, plan_id=plan_id
    )
    semantic_action = SemanticBundleAction(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=_FRONTIER_COMMAND_NAME,
        request_fingerprint=request_fingerprint,
        resolve_bundle=lambda opened: _resolved_frontier_bundle(
            opened,
            context=context,
            workspace_id=workspace_id,
            request_id=request_id,
            plan_id=plan_id,
        ),
        historical_matcher=lambda plan: _reconstruct_frontier_historical_bundle(
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            plan_id=plan_id,
        ),
    )
    try:
        committed = commit_mcp_semantic_bundle_action(
            context,
            catalog,
            semantic_action,
            lock_timeout=lock_timeout,
        )
    except _EmptyFrontierError:
        return FrontierStartResult(
            transaction_id=derive_mcp_transaction_id(workspace_id, request_id),
            transaction_hash=None,
            activated_stage_ids=(),
            binding_results=(),
            empty_frontier=True,
            errors=(),
            idempotent=False,
        )
    activated_stage_ids = _activated_stage_ids(committed.changes)
    binding_results, errors = _dispatch_stage_bindings(
        context,
        catalog,
        workspace_id,
        request_id=request_id,
        stage_ids=activated_stage_ids,
        concurrency=concurrency,
    )
    return FrontierStartResult(
        transaction_id=committed.transaction_id,
        transaction_hash=committed.transaction_hash,
        activated_stage_ids=activated_stage_ids,
        binding_results=binding_results,
        empty_frontier=False,
        errors=errors,
        idempotent=committed.idempotent,
    )


__all__ = [
    "FrontierBindingResult",
    "FrontierStartResult",
    "start_frontier",
    "stage_test_bindings",
]
