"""ExtremePreparation service: prepare, add-mock, inspect and start (6B B2/B3).

``extreme_prepare`` analyzes one Plan's direct dependency edges under the B1
per-node rules (§2.3 ④) and persists one preparation per Plan; ``mock`` gaps
become ``mock_needed`` issues for non-forbidden consumers, while a
``speculative_start_forbidden=true`` Stage without a real result becomes a
``waiting_for_dependency`` issue — never a mock proposal and never
``not_supported`` (design §11).  ``extreme_add_mock`` binds one content
addressed mock artifact to one exact gap.  ``extreme_inspect`` returns a
read-only per-stage classification.  All three require
``ProjectManifest.extreme_parallel`` (``INVALID_STATE_TRANSITION``,
``extreme_parallel_not_enabled`` otherwise).

``extreme_start`` (B3) is the closed extreme activation: under the workspace
write lock it CAS-checks the preparation revision, requires ``ready``,
computes the B1 extreme claim set, freezes one ``WorkerAssignment`` per
claimed Stage (every direct dependency exactly once: a current-valid result,
or a bound mock for a non-forbidden consumer — §2.3 ⑤), writes the StartAction
document, and advances the preparation to ``starting``; the one record
transaction then activates the claimed Stages ``planned → active`` through
the shared A3 frontier validator, and the executable bindings dispatch
through A3's scheduler outside the lock.  A failed record transaction marks
the action ``failed`` and repairs the preparation, leaving no Stage changed.
The frozen assignment is authoritative at completion: ``complete_stage``
reads the latest action claiming the Stage and writes
``StageResult.dependency_inputs`` item-for-item identical to it.

Lock order is fixed workspace → local (the plan snapshot and digest are read
under the workspace write lock, then the local object is written), matching
the approval/steer precedent.  Local objects never enter the v3 journal or
Git.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import cast
from uuid import UUID

import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head
from asgs.commands import RecordBundleCommand, SetOperation, UpdateRecordCommand
from asgs.core_records.completion_service import (
    _decode_historical_mutation_cards,
    _stage_current_valid_result,
)
from asgs.core_records.service import _changed_lifecycle_fields
from asgs.definitions.digest import plan_aggregate_digest
from asgs.errors import AsgsError, ErrorCode
from asgs.execution.scheduler import (
    FrontierBindingResult,
    _activated_stage_ids,
    _dispatch_stage_bindings,
)
from asgs.extreme.models import (
    CorruptExtremePreparationError,
    DependencyInput,
    ExtremePreparationError,
    InspectionIssue,
    InspectionView,
    IssueKind,
    MockArtifact,
    MockBindingInfo,
    PreparationIssue,
    PreparationStatus,
    PreparationView,
    START_ACTION_ACTIVE_STATUSES,
    START_ACTION_TERMINAL_STATUSES,
    StartActionStatus,
    StartActionView,
    TERMINAL_STATUSES,
    WorkerAssignment,
)
from asgs.extreme.store import ExtremePreparationStore
from asgs.local_store.locking import local_store_lock
from asgs.local_store.store import LocalStore
from asgs.paths import normalize_repo_path
from asgs.plans.dependency_graph import (
    _validation_priority,
    build_plan_stage_dependency_graph,
)
from asgs.plans.frontier import (
    PreparationView as FrontierPreparationView,
)
from asgs.plans.frontier import (
    ReadyFrontierView,
    _node_plan_id,
    _string_dependency_ids,
    compute_ready_frontier,
)
from asgs.plans.models import PlanStageDependencyGraph, PlanStageDependencyNode
from asgs.project import ProjectContext
from asgs.records import LoadedRecord, RecordSet
from asgs.transactions.bundle_writer import (
    SemanticBundleAction,
    commit_mcp_semantic_bundle_action,
)
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.locking import WorkspaceWriteLock, record_revision
from asgs.transactions.mcp_models import McpTransactionPlanV3, derive_mcp_transaction_id
from asgs.workspaces import WorkspaceCatalog

_WRITE_LOCK_REL = Path("tmp") / "locks" / "write.lock"

#: Content-addressed mock payloads are limited to 64 KiB of canonical YAML.
_MAX_MOCK_PAYLOAD_BYTES = 64 * 1024

#: The design §10 semantics every preparation records as assumptions: mock
#: inputs are frozen at activation and completed work is never invalidated by
#: a later real upstream that differs from its mock.
_ASSUMPTIONS: tuple[str, ...] = (
    "mock inputs are frozen at activation and never hot-swapped",
    "a later real upstream result that differs from a mock does not invalidate completed work",
)

_NOTE_WAITING = "等待直接依赖"
_NOTE_MOCK = "缺少 mock;调用 extreme_add_mock 增补"
_NOTE_READY = "无缺口"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_extreme_parallel(context: ProjectContext) -> None:
    """Reject every operation unless the repository opted into extreme mode."""
    if context.manifest.extreme_parallel is not True:
        raise ExtremePreparationError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "Extreme parallelism is not enabled for this repository.",
            details={"reason": "extreme_parallel_not_enabled"},
        )


def _require_safe_id(field: str, value: str) -> str:
    """Validate one id and return its portable path-safe form.

    ``normalize_repo_path`` rejects ``..`` segments, absolute paths, Windows
    drives, reserved device names, and control characters — the same
    ``resolve_repo_path`` semantics ``LocalStore`` enforces on the rel, but
    surfaced before any store access.
    """
    if type(value) is not str or not value:
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            f"{field} must be a non-empty string.",
            details={"field": field},
        )
    return normalize_repo_path(value)


def _require_contract_digest(contract_digest: object) -> str | None:
    if contract_digest is None:
        return None
    if type(contract_digest) is not str or not contract_digest.strip():
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            "contract_digest must be a non-empty string or null.",
            details={"contract_digest": contract_digest},
        )
    return contract_digest


def _canonical_mock_bytes(payload: Mapping[str, object]) -> bytes:
    """The canonical YAML bytes a mock digest is computed over."""
    dumped = yaml.safe_dump(payload, allow_unicode=True, sort_keys=True)
    if not isinstance(dumped, str):
        raise TypeError("mock payload could not be canonicalized to YAML")
    return dumped.encode("utf-8")


def _mock_digest(payload: Mapping[str, object]) -> str:
    """``sha256(canonical_yaml)`` — deterministic across processes."""
    return hashlib.sha256(_canonical_mock_bytes(payload)).hexdigest()


@contextmanager
def _workspace_locked(
    context: ProjectContext, local_store: LocalStore, lock_timeout: float
) -> Iterator[tuple[AsgsApplication, ExtremePreparationStore]]:
    """Open a fresh snapshot and extreme store under the workspace lock.

    Lock order is fixed as workspace write lock → local store lock: the plan
    snapshot and digest are read inside the workspace lock and the local
    object is then written to the local area.  The v3 bundle writer and the
    architecture adapters take the same order, so extreme writes can never
    deadlock against them.
    """
    lock_path = context.state_root / _WRITE_LOCK_REL
    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        opened = AsgsApplication.open(context.root)
        yield opened, ExtremePreparationStore(local_store, context.state_root)


def _plan_stage_graph(records: RecordSet) -> PlanStageDependencyGraph:
    """The full PlanStage graph with the same guards as ``frontier.py``."""
    return build_plan_stage_dependency_graph(
        PlanStageDependencyNode(
            stage_id=record.record_id,
            plan_id=_node_plan_id(record),
            dependency_ids=_string_dependency_ids(record.data.get("depends_on_stage_ids")),
        )
        for record in records.by_id.values()
        if record.type == "PlanStage"
    )


def _plan_stages(records: RecordSet, plan_id: str) -> tuple[LoadedRecord, ...]:
    """Every PlanStage of one Plan in stable record-id order."""
    return tuple(
        sorted(
            (
                record
                for record in records.by_id.values()
                if record.type == "PlanStage" and _node_plan_id(record) == plan_id
            ),
            key=lambda record: record.record_id,
        )
    )


def _predecessor_ids(graph: PlanStageDependencyGraph, stage_id: str) -> tuple[str, ...]:
    """The direct dependency stage IDs of one Stage in graph-stable order."""
    return tuple(
        edge.dependency_stage_id for edge in graph.edges if edge.dependent_stage_id == stage_id
    )


def _stage_forbidden(stage: LoadedRecord) -> bool:
    return stage.data.get("speculative_start_forbidden") is True


def _gap_issues(
    records: RecordSet, stages: tuple[LoadedRecord, ...], graph: PlanStageDependencyGraph
) -> tuple[PreparationIssue, ...]:
    """One issue per direct dependency edge without a current-valid result.

    §2.3 ④ / design §11: a forbidden consumer gets ``waiting_for_dependency``
    (never a mock proposal); any other consumer gets ``mock_needed``.
    """
    issues: list[PreparationIssue] = []
    for stage in stages:
        stage_id = stage.record_id
        forbidden = _stage_forbidden(stage)
        for dependency_stage_id in _predecessor_ids(graph, stage_id):
            if _stage_current_valid_result(records, dependency_stage_id) is not None:
                continue
            kind: IssueKind = "waiting_for_dependency" if forbidden else "mock_needed"
            issues.append(PreparationIssue(stage_id, dependency_stage_id, kind))
    return tuple(issues)


def _forbidden_blocked_stages(
    records: RecordSet, stages: tuple[LoadedRecord, ...], graph: PlanStageDependencyGraph
) -> frozenset[str]:
    """The forbidden Stages that still lack a real direct dependency.

    design §11: ``allowed_task_ids[]`` must not contain an execution Task of
    such a Stage.
    """
    excluded: set[str] = set()
    for stage in stages:
        if not _stage_forbidden(stage):
            continue
        if any(
            _stage_current_valid_result(records, dependency_stage_id) is None
            for dependency_stage_id in _predecessor_ids(graph, stage.record_id)
        ):
            excluded.add(stage.record_id)
    return frozenset(excluded)


def _allowed_task_ids(
    records: RecordSet,
    stage_ids: frozenset[str],
    excluded_stage_ids: frozenset[str],
) -> tuple[str, ...]:
    """Every Task of the Plan minus those of forbidden, still-blocked Stages."""
    allowed = (
        task.record_id
        for task in records.by_id.values()
        if task.type == "Task"
        and (task.data.get("stage_id") in stage_ids)
        and (task.data.get("stage_id") not in excluded_stage_ids)
    )
    return tuple(sorted(allowed))


def _preparation_status(issues: tuple[PreparationIssue, ...]) -> PreparationStatus:
    """``ready`` once every mock gap is satisfied; else ``repair_needed``.

    A ``waiting_for_dependency`` issue never blocks readiness — that Stage is
    excluded from extreme claims until its real result arrives, and mocks
    cannot repair it (design §11).
    """
    return "ready" if not any(issue.kind == "mock_needed" for issue in issues) else "repair_needed"


def _view_with_bindings(
    preparation: PreparationView, store: ExtremePreparationStore
) -> PreparationView:
    """Verify a stored preparation's mock references and return it read-ready.

    ``mock_bindings`` is persisted with the preparation (edge identity never
    lives in the shared, content-addressed artifacts), so the view is the
    stored object itself.  Every referenced mock digest must still resolve to
    a readable artifact; a missing file means the preparation is corrupt and
    refuses to be read.
    """
    for digest in preparation.mock_digests:
        if store.get_mock(digest) is None:
            raise CorruptExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "ExtremePreparation references a missing mock artifact.",
                details={"preparation_id": preparation.preparation_id, "mock_digest": digest},
            )
    return preparation


def _inspection_rows(
    records: RecordSet,
    stages: tuple[LoadedRecord, ...],
    graph: PlanStageDependencyGraph,
    preparation: PreparationView,
) -> tuple[InspectionIssue, ...]:
    """The per-stage gap classification of the live snapshot (design §15.4).

    A direct dependency is satisfied by a current-valid result, or — for a
    non-forbidden consumer — by a bound mock.  A Stage with no open gap
    classifies ``ready``; an open gap classifies ``repairable`` with the
    add-mock guidance or the "等待直接依赖" note.  ``not_supported`` is
    reserved for real resource problems and is never emitted this phase.
    """
    rows: list[InspectionIssue] = []
    for stage in stages:
        stage_id = stage.record_id
        forbidden = _stage_forbidden(stage)
        gaps: list[tuple[str, IssueKind]] = []
        for dependency_stage_id in _predecessor_ids(graph, stage_id):
            if _stage_current_valid_result(records, dependency_stage_id) is not None:
                continue
            if (
                not forbidden
                and preparation.mock_bindings.get((stage_id, dependency_stage_id)) is not None
            ):
                continue
            kind: IssueKind = "waiting_for_dependency" if forbidden else "mock_needed"
            gaps.append((dependency_stage_id, kind))
        if not gaps:
            rows.append(InspectionIssue(stage_id, None, "ready", None, _NOTE_READY))
            continue
        for dependency_stage_id, kind in gaps:
            note = _NOTE_WAITING if kind == "waiting_for_dependency" else _NOTE_MOCK
            rows.append(InspectionIssue(stage_id, dependency_stage_id, "repairable", kind, note))
    return tuple(rows)


def extreme_prepare(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    plan_id: str,
    max_concurrent_agents: int = 4,
    lock_timeout: float = 5.0,
) -> PreparationView:
    """Analyze one Plan's extreme gaps and persist its preparation.

    Idempotent: a Plan with an open preparation returns the original result
    (with derived mock bindings attached) and writes nothing.  An invalid
    Plan graph is diagnosable but not executable — the analysis refuses with
    the diagnostics surfaced.  ``allowed_task_ids`` excludes the execution
    Tasks of forbidden Stages that still lack a real direct dependency
    (design §11).  ``plan_digest`` is ``plan_aggregate_digest`` and
    ``source_commit`` is the current HEAD.
    """
    _require_extreme_parallel(context)
    safe_plan_id = _require_safe_id("plan_id", plan_id)
    if type(max_concurrent_agents) is not int or max_concurrent_agents < 1:
        raise ValueError("max_concurrent_agents must be a positive integer")
    with _workspace_locked(context, local_store, lock_timeout) as (opened, store):
        plan = opened.records.by_id.get(safe_plan_id)
        if plan is None or plan.type != "Plan":
            raise ExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "ExtremePreparation plan does not exist.",
                details={"plan_id": safe_plan_id},
            )
        current = store.get_preparation(safe_plan_id)
        if current is not None and current.status not in TERMINAL_STATUSES:
            return _view_with_bindings(current, store)
        try:
            plan_digest = plan_aggregate_digest(opened.records, safe_plan_id, opened.registry)
        except ValueError as error:
            raise ExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Plan is not resolvable for an extreme preparation.",
                details={"plan_id": safe_plan_id, "reason": str(error)},
            ) from error
        graph = _plan_stage_graph(opened.records)
        plan_diagnostics = tuple(
            diagnostic for diagnostic in graph.diagnostics if diagnostic.plan_id == safe_plan_id
        )
        if any(_validation_priority(diagnostic) is not None for diagnostic in plan_diagnostics):
            raise ExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Plan dependency graph is invalid; the extreme frontier is not executable.",
                details={"reason": "preparation_graph_invalid", "plan_id": safe_plan_id},
            )
        stages = _plan_stages(opened.records, safe_plan_id)
        stage_ids = frozenset(stage.record_id for stage in stages)
        issues = _gap_issues(opened.records, stages, graph)
        excluded = _forbidden_blocked_stages(opened.records, stages, graph)
        now = _utc_now()
        preparation = PreparationView(
            preparation_id=safe_plan_id,
            plan_id=safe_plan_id,
            plan_digest=plan_digest,
            source_commit=git_head(context),
            revision=0,
            status=_preparation_status(issues),
            issues=issues,
            assumptions=_ASSUMPTIONS,
            contract_digests=(),
            mock_digests=(),
            allowed_task_ids=_allowed_task_ids(opened.records, stage_ids, excluded),
            max_concurrent_agents=max_concurrent_agents,
            created_at=now,
            updated_at=now,
            expires_at=None,
        )
        store.put_preparation(preparation, expected_revision=0)
        return _view_with_bindings(preparation, store)


def extreme_add_mock(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    preparation_id: str,
    consumer_stage_id: str,
    dependency_stage_id: str,
    payload: Mapping[str, object],
    contract_digest: str | None = None,
    lock_timeout: float = 5.0,
) -> PreparationView:
    """Bind one content-addressed mock artifact to one exact mock gap.

    The ``(consumer_stage_id, dependency_stage_id)`` edge must be a
    ``mock_needed`` issue of the preparation (a forbidden Stage's
    ``waiting_for_dependency`` gap is never mockable), the edge must not be
    bound yet, and the canonical-YAML payload must not exceed 64 KiB.  The
    mock is written to ``mocks/{digest}.yaml`` and the preparation appends
    the digest, drops the bound issue, and recomputes its status (all mock
    gaps satisfied → ``ready``).  Idempotent: re-adding the same
    (consumer, dependency, payload) returns the existing view and writes
    nothing.
    """
    _require_extreme_parallel(context)
    safe_preparation_id = _require_safe_id("preparation_id", preparation_id)
    safe_consumer = _require_safe_id("consumer_stage_id", consumer_stage_id)
    safe_dependency = _require_safe_id("dependency_stage_id", dependency_stage_id)
    contract = _require_contract_digest(contract_digest)
    if not isinstance(payload, Mapping):
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            "mock payload must be a mapping.",
            details={"payload_type": type(payload).__name__},
        )
    canonical = _canonical_mock_bytes(payload)
    if len(canonical) > _MAX_MOCK_PAYLOAD_BYTES:
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            "mock payload exceeds the 64 KiB canonical-YAML limit.",
            details={"bytes": len(canonical), "limit": _MAX_MOCK_PAYLOAD_BYTES},
        )
    digest = _mock_digest(payload)
    store = ExtremePreparationStore(local_store, context.state_root)
    current = store.get_preparation(safe_preparation_id)
    if current is None:
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            "No extreme preparation exists for this plan.",
            details={"reason": "preparation_not_found", "preparation_id": safe_preparation_id},
        )
    view = _view_with_bindings(current, store)
    existing = view.mock_bindings.get((safe_consumer, safe_dependency))
    if existing is not None:
        if existing.mock_digest == digest:
            return view
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            "This dependency edge already has a mock bound.",
            details={
                "reason": "mock_already_bound",
                "consumer_stage_id": safe_consumer,
                "dependency_stage_id": safe_dependency,
                "existing_digest": existing.mock_digest,
                "requested_digest": digest,
            },
        )
    gap = next(
        (
            issue
            for issue in current.issues
            if issue.consumer_stage_id == safe_consumer
            and issue.dependency_stage_id == safe_dependency
        ),
        None,
    )
    if gap is None or gap.kind != "mock_needed":
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            "The consumer's dependency edge is not a mock gap of this preparation.",
            details={
                "reason": "mock_not_needed",
                "consumer_stage_id": safe_consumer,
                "dependency_stage_id": safe_dependency,
            },
        )
    now = _utc_now()
    store.put_mock(
        MockArtifact(
            digest=digest,
            consumer_stage_id=safe_consumer,
            dependency_stage_id=safe_dependency,
            contract_digest=contract,
            payload=dict(payload),
            created_at=now,
        )
    )
    remaining_issues = tuple(
        issue
        for issue in current.issues
        if not (
            issue.consumer_stage_id == safe_consumer
            and issue.dependency_stage_id == safe_dependency
        )
    )
    mock_digests = (
        current.mock_digests if digest in current.mock_digests else current.mock_digests + (digest,)
    )
    contract_digests = current.contract_digests
    if contract is not None and contract not in contract_digests:
        contract_digests = contract_digests + (contract,)
    bindings = dict(current.mock_bindings)
    bindings[(safe_consumer, safe_dependency)] = MockBindingInfo(
        dependency_stage_id=safe_dependency,
        mock_digest=digest,
        contract_digest=contract,
    )
    updated = replace(
        current,
        issues=remaining_issues,
        mock_digests=mock_digests,
        contract_digests=contract_digests,
        status=_preparation_status(remaining_issues),
        revision=current.revision + 1,
        updated_at=now,
        mock_bindings=bindings,
    )
    store.put_preparation(updated, expected_revision=current.revision)
    return _view_with_bindings(updated, store)


# -- StartAction documents (B3) ------------------------------------------------

_EXTREME_START_COMMAND = "extreme_start"
_EXTREME_START_FINGERPRINT_SCHEMA = "asgs-mcp-extreme-start-action/v1"
_ACTIONS_REL_DIR = "extreme/actions"
_MAX_REQUEST_ID_LENGTH = 128


@dataclass(frozen=True)
class ExtremeStartResult:
    """The durable outcome of one extreme activation with frozen inputs.

    ``claimed_stage_ids`` is the extreme claim set frozen by the StartAction;
    ``activated_stage_ids`` is the set the single record transaction moved to
    ``active`` (identical to the claims on a fresh activation); the frozen
    ``worker_assignments`` are authoritative for every later StageResult of
    the claimed Stages.  ``empty_frontier`` is a successful no-op (nothing
    was claimed, so no action, no preparation transition and no transaction
    hash); ``errors`` lists only executor-level dispatch failures —
    activated Stages are never rolled back.
    """

    transaction_id: str
    transaction_hash: str | None
    start_action_id: str
    preparation_id: str
    preparation_revision: int
    claimed_stage_ids: tuple[str, ...]
    activated_stage_ids: tuple[str, ...]
    worker_assignments: tuple[WorkerAssignment, ...]
    binding_results: tuple[FrontierBindingResult, ...]
    empty_frontier: bool
    errors: tuple[str, ...]
    idempotent: bool


def _validate_extreme_start_call(
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
    preparation_id: str,
    expected_preparation_revision: int,
    concurrency: int,
    lock_timeout: float,
) -> None:
    if type(workspace_id) is not UUID:
        raise TypeError("workspace_id must be an exact UUID")
    if type(request_id) is not str or not request_id or len(request_id) > _MAX_REQUEST_ID_LENGTH:
        raise ValueError("request_id must be a non-empty string of at most 128 characters")
    if type(plan_id) is not str or not plan_id:
        raise TypeError("plan_id must be a non-empty string")
    if type(preparation_id) is not str or not preparation_id:
        raise TypeError("preparation_id must be a non-empty string")
    if type(expected_preparation_revision) is not int or expected_preparation_revision < 0:
        raise ValueError("expected_preparation_revision must be a non-negative integer")
    if type(concurrency) is not int or concurrency < 1:
        raise ValueError("concurrency must be a positive integer")
    if type(lock_timeout) not in (int, float):
        raise TypeError("lock_timeout must be a number")
    if not math.isfinite(lock_timeout) or lock_timeout < 0:
        raise ValueError("lock_timeout must be finite and non-negative")


def _extreme_start_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
    preparation_id: str,
    expected_preparation_revision: int,
) -> str:
    """Bind the extreme activation to its closed typed meaning, not raw writes."""
    return semantic_hash(
        {
            "schema": _EXTREME_START_FINGERPRINT_SCHEMA,
            "action": _EXTREME_START_COMMAND,
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "plan_id": plan_id,
            "preparation_id": preparation_id,
            "expected_preparation_revision": expected_preparation_revision,
        }
    )


def _start_action_id(workspace_id: UUID, request_id: str) -> str:
    """One deterministic action document id per closed request identity."""
    digest = semantic_hash(
        {
            "schema": _EXTREME_START_FINGERPRINT_SCHEMA,
            "workspace_id": str(workspace_id),
            "request_id": request_id,
        }
    )
    return "action." + digest[7:39]


def _action_rel(action_id: str) -> str:
    return f"{_ACTIONS_REL_DIR}/{_require_safe_id('start_action_id', action_id)}.yaml"


def _read_start_action(
    local_store: LocalStore, state_root: Path, action_id: str
) -> StartActionView | None:
    """Read one StartAction document inside the local lock, or None."""
    rel = _action_rel(action_id)
    with local_store_lock(state_root):
        data = local_store.read_yaml(rel)
        if data is None:
            return None
        if not isinstance(data, Mapping):
            raise CorruptExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Local extreme start action data is missing or malformed.",
                details={"rel": rel},
            )
        try:
            return StartActionView.from_data(data)
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise CorruptExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Local extreme start action data is malformed.",
                details={"rel": rel},
            ) from None


def _list_start_actions(local_store: LocalStore, state_root: Path) -> tuple[StartActionView, ...]:
    """Every StartAction document in stable filename order."""
    actions_dir = state_root / "local" / _ACTIONS_REL_DIR
    with local_store_lock(state_root):
        if not actions_dir.is_dir():
            return ()
        views: list[StartActionView] = []
        for path in sorted(actions_dir.glob("*.yaml")):
            rel = f"{_ACTIONS_REL_DIR}/{path.name}"
            data = local_store.read_yaml(rel)
            if data is None or not isinstance(data, Mapping):
                raise CorruptExtremePreparationError(
                    ErrorCode.INVALID_RECORD,
                    "Local extreme start action data is missing or malformed.",
                    details={"rel": rel},
                )
            try:
                views.append(StartActionView.from_data(data))
            except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
                raise CorruptExtremePreparationError(
                    ErrorCode.INVALID_RECORD,
                    "Local extreme start action data is malformed.",
                    details={"rel": rel},
                ) from None
        return tuple(views)


def _write_start_action(local_store: LocalStore, state_root: Path, action: StartActionView) -> None:
    """Atomically persist one StartAction document with a self-check."""
    if type(action) is not StartActionView:
        raise TypeError("action must be an exact StartActionView")
    rel = _action_rel(action.start_action_id)
    with local_store_lock(state_root):
        payload = action.to_data()
        target = local_store._resolve_target(rel)
        local_store._atomic_write(target, payload)
        if local_store.read_yaml(rel) != payload:
            raise ExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "StartAction write failed its post-write self-check.",
                details={"rel": rel},
            )
        state = local_store.read_state_document()
        revision = state["revision"]
        if not isinstance(revision, int):
            raise ExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Local state revision is malformed.",
                details={"rel": "state.yaml"},
            )
        local_store._write_state(revision + 1)


def _transition_start_action(
    local_store: LocalStore,
    state_root: Path,
    action_id: str,
    status: StartActionStatus,
) -> StartActionView:
    """Advance one StartAction document's status (CAS-free, single writer)."""
    current = _read_start_action(local_store, state_root, action_id)
    if current is None:
        raise ExtremePreparationError(
            ErrorCode.INVALID_RECORD,
            "StartAction is missing for its status transition.",
            details={"start_action_id": action_id},
        )
    now = _utc_now()
    updated = replace(current, status=status, revision=current.revision + 1, updated_at=now)
    _write_start_action(local_store, state_root, updated)
    return updated


def _repair_preparation_after_failure(
    local_store: LocalStore, state_root: Path, preparation_id: str
) -> None:
    """Return a failed start's preparation to ``repair_needed`` (atomicity)."""
    store = ExtremePreparationStore(local_store, state_root)
    current = store.get_preparation(preparation_id)
    if current is None:
        return
    now = _utc_now()
    store.put_preparation(
        replace(
            current,
            status="repair_needed",
            revision=current.revision + 1,
            updated_at=now,
        ),
        expected_revision=current.revision,
    )


def _frontier_preparation_view(preparation: PreparationView) -> FrontierPreparationView:
    """The B1 duck-typed read view of a stored preparation.

    ``plans/frontier.py`` never imports the extreme package: it declares a
    read-only protocol over ``mock_bindings``, which this module satisfies
    structurally (the mypy Protocol check is bypassed at this one boundary,
    exactly as B1's design intends).
    """
    return cast(FrontierPreparationView, preparation)


def _frozen_worker_assignments(
    records: RecordSet,
    graph: PlanStageDependencyGraph,
    preparation: PreparationView,
    claimed_stage_ids: Sequence[str],
) -> tuple[WorkerAssignment, ...]:
    """Freeze one assignment per claimed Stage (§2.3 ⑤).

    Every direct dependency appears exactly once: a current-valid result
    binds ``source=result`` with its record id; otherwise a non-forbidden
    consumer binds its preparation mock, and a forbidden consumer — or a
    consumer without any mock — is refused (``SPECULATIVE_START_FORBIDDEN``
    / ``MOCK_UNAVAILABLE``).  The computed claim set never reaches those
    branches; they defend the freeze against any caller-supplied claims.
    """
    assignments: list[WorkerAssignment] = []
    for stage_id in claimed_stage_ids:
        stage = records.by_id.get(stage_id)
        if stage is None or stage.type != "PlanStage":
            raise ExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "A claimed stage is missing from the snapshot.",
                details={"stage_id": stage_id},
            )
        inputs: list[DependencyInput] = []
        for dependency_stage_id in _predecessor_ids(graph, stage_id):
            result = _stage_current_valid_result(records, dependency_stage_id)
            if result is not None:
                inputs.append(
                    DependencyInput(
                        dependency_stage_id=dependency_stage_id,
                        source="result",
                        result_id=result.record_id,
                    )
                )
                continue
            if _stage_forbidden(stage):
                raise ExtremePreparationError(
                    ErrorCode.SPECULATIVE_START_FORBIDDEN,
                    "A forbidden stage cannot start without its real dependency results.",
                    details={
                        "stage_id": stage_id,
                        "dependency_stage_id": dependency_stage_id,
                    },
                )
            binding = preparation.mock_bindings.get((stage_id, dependency_stage_id))
            if binding is None:
                raise ExtremePreparationError(
                    ErrorCode.MOCK_UNAVAILABLE,
                    "No mock is bound for this dependency edge.",
                    details={
                        "stage_id": stage_id,
                        "dependency_stage_id": dependency_stage_id,
                    },
                )
            inputs.append(
                DependencyInput(
                    dependency_stage_id=dependency_stage_id,
                    source="mock",
                    mock_digest=binding.mock_digest,
                    contract_digest=binding.contract_digest,
                )
            )
        status = stage.data.get("status")
        assignments.append(
            WorkerAssignment(
                consumer_stage_id=stage_id,
                status_before=status if type(status) is str else "planned",
                dependency_inputs=tuple(inputs),
            )
        )
    return tuple(assignments)


def _raise_extreme_graph_invalid(view: ReadyFrontierView) -> None:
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


def _resolved_extreme_bundle(
    opened: AsgsApplication,
    *,
    context: ProjectContext,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
    preparation_id: str,
    action_id: str,
) -> RecordBundleCommand:
    """Resolve the one extreme activation while the writer holds its lock.

    The frozen StartAction is authoritative, but the frontier is recomputed
    from the locked snapshot and must still match it exactly — any
    interleaved write (a stage completed, the graph changed) rejects the
    bundle instead of activating a stale claim set.  Plan ``active`` and the
    valid-graph gate mirror the A3 frontier resolver.
    """
    local_store = LocalStore(context.state_root)
    action = _read_start_action(local_store, context.state_root, action_id)
    if action is None or action.status != "starting":
        raise AsgsError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "The frozen extreme start action is missing or no longer starting.",
            details={"reason": "action_not_starting", "start_action_id": action_id},
        )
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
            "The extreme frontier can only be activated for an active Plan.",
            details={
                "reason": "plan_not_active",
                "plan_id": plan_id,
                "execution_status": plan.data.get("execution_status"),
            },
        )
    preparation = ExtremePreparationStore(local_store, context.state_root).get_preparation(
        preparation_id
    )
    if preparation is None:
        raise AsgsError(
            ErrorCode.INVALID_RECORD,
            "The frozen extreme preparation no longer exists.",
            details={"reason": "preparation_not_found", "preparation_id": preparation_id},
        )
    view = compute_ready_frontier(
        opened.records,
        plan_id,
        mode="extreme",
        preparation=_frontier_preparation_view(preparation),
        extreme_parallel_enabled=context.manifest.extreme_parallel is True,
    )
    if not view.graph_valid:
        _raise_extreme_graph_invalid(view)
    if view.extreme_ready_stage_ids != action.claimed_stage_ids:
        raise AsgsError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "The extreme frontier changed after the freeze.",
            details={
                "reason": "frontier_changed",
                "plan_id": plan_id,
                "frozen": list(action.claimed_stage_ids),
                "current": list(view.extreme_ready_stage_ids),
            },
        )
    commands = tuple(
        UpdateRecordCommand(
            workspace_id=workspace_id,
            request_id=request_id,
            record_type="PlanStage",
            record_id=stage_id,
            expected_revision=record_revision(opened.records.by_id[stage_id].data),
            operations=(SetOperation(field="status", value="active"),),
        )
        for stage_id in action.claimed_stage_ids
    )
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=_EXTREME_START_COMMAND,
        commands=commands,
    )


def _reconstruct_extreme_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
) -> RecordBundleCommand:
    """Reconstruct the extreme activation proven by immutable v3 history.

    This matcher mirrors the A3 frontier matcher under the ``extreme_start``
    command name: it rejects any effect that could not have been issued by
    the one typed activation (every mutation a PlanStage update, revisions
    consecutive, same Plan, ``planned → active`` with ``changed_fields ==
    {status}``), then hands the reconstructed raw command back to the
    standard evidence validator.
    """
    cards = _decode_historical_mutation_cards(plan)
    if not cards:
        raise ValueError("extreme start history must contain at least one update")
    commands: list[UpdateRecordCommand] = []
    for before, after in cards:
        if (
            before is None
            or after is None
            or before.record_type != "PlanStage"
            or after.record_type != "PlanStage"
        ):
            raise ValueError("extreme start history must contain only PlanStage updates")
        if before.record_id != after.record_id or after.revision != before.revision + 1:
            raise ValueError("extreme start history update does not match the stage revision")
        if (
            before.data.get("plan_id") != plan_id
            or after.data.get("plan_id") != plan_id
            or before.data.get("status") != "planned"
            or after.data.get("status") != "active"
        ):
            raise ValueError("extreme start history does not match the planned→active transition")
        if _changed_lifecycle_fields(before.data, after.data) != frozenset({"status"}):
            raise ValueError("extreme start history contains an unexpected record mutation")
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
        command_name=_EXTREME_START_COMMAND,
        commands=tuple(commands),
    )


def extreme_start(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    plan_id: str,
    preparation_id: str,
    expected_preparation_revision: int,
    concurrency: int = 4,
    lock_timeout: float = 5.0,
) -> ExtremeStartResult:
    """Start the extreme frontier of one Plan on frozen dependency inputs.

    Under the write lock the preparation is CAS-checked (stale →
    ``REVISION_CONFLICT``) and must be ``ready``; the B1 extreme claim set is
    computed and frozen into one ``StartAction`` document (every direct
    dependency exactly once — ``source=result`` for a current-valid result,
    ``source=mock`` for a bound mock of a non-forbidden consumer), and the
    preparation advances to ``starting``.  The one record transaction then
    activates every claimed Stage ``planned → active`` through the shared A3
    frontier validator — on any failure the action becomes ``failed``, the
    preparation returns to ``repair_needed``, and no Stage changed.  The
    executable TestBindings dispatch outside the lock through A3's scheduler
    with the derived identity ``f"{request_id}:{stage_id}:{binding_id}"``;
    the action then becomes ``running``.  An empty claim set is a successful
    no-op (``empty_frontier=true``, nothing written); a retry of the same
    request returns the durable original result without re-activating.
    """
    _require_extreme_parallel(context)
    _validate_extreme_start_call(
        workspace_id=workspace_id,
        request_id=request_id,
        plan_id=plan_id,
        preparation_id=preparation_id,
        expected_preparation_revision=expected_preparation_revision,
        concurrency=concurrency,
        lock_timeout=lock_timeout,
    )
    local_store = LocalStore(context.state_root)
    request_fingerprint = _extreme_start_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        plan_id=plan_id,
        preparation_id=preparation_id,
        expected_preparation_revision=expected_preparation_revision,
    )
    action_id = _start_action_id(workspace_id, request_id)

    def _semantic_action() -> SemanticBundleAction:
        return SemanticBundleAction(
            workspace_id=workspace_id,
            request_id=request_id,
            command_name=_EXTREME_START_COMMAND,
            request_fingerprint=request_fingerprint,
            resolve_bundle=lambda opened: _resolved_extreme_bundle(
                opened,
                context=context,
                workspace_id=workspace_id,
                request_id=request_id,
                plan_id=plan_id,
                preparation_id=preparation_id,
                action_id=action_id,
            ),
            historical_matcher=lambda plan: _reconstruct_extreme_historical_bundle(
                plan,
                workspace_id=workspace_id,
                request_id=request_id,
                plan_id=plan_id,
            ),
        )

    # Idempotent replay: this exact request already froze an action whose
    # activation committed — return the durable original through the journal
    # replay without touching the preparation or the action document again.
    existing = _read_start_action(local_store, context.state_root, action_id)
    if existing is not None and existing.status in START_ACTION_ACTIVE_STATUSES:
        committed = commit_mcp_semantic_bundle_action(
            context, catalog, _semantic_action(), lock_timeout=lock_timeout
        )
        activated = _activated_stage_ids(committed.changes)
        binding_results, errors = _dispatch_stage_bindings(
            context,
            catalog,
            workspace_id,
            request_id=request_id,
            stage_ids=activated,
            concurrency=concurrency,
        )
        return ExtremeStartResult(
            transaction_id=committed.transaction_id,
            transaction_hash=committed.transaction_hash,
            start_action_id=action_id,
            preparation_id=preparation_id,
            preparation_revision=existing.preparation_revision,
            claimed_stage_ids=existing.claimed_stage_ids,
            activated_stage_ids=activated,
            worker_assignments=existing.worker_assignments,
            binding_results=binding_results,
            empty_frontier=False,
            errors=errors,
            idempotent=committed.idempotent,
        )

    lock_path = context.state_root / _WRITE_LOCK_REL
    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        opened = AsgsApplication.open(context.root)
        store = ExtremePreparationStore(local_store, context.state_root)
        preparation = store.get_preparation(preparation_id)
        if preparation is None:
            raise ExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "No extreme preparation exists for this plan.",
                details={"reason": "preparation_not_found", "preparation_id": preparation_id},
            )
        if preparation.revision != expected_preparation_revision:
            raise ExtremePreparationError(
                ErrorCode.REVISION_CONFLICT,
                "ExtremePreparation revision does not match the expected revision.",
                details={
                    "preparation_id": preparation_id,
                    "expected": expected_preparation_revision,
                    "actual": preparation.revision,
                },
            )
        if preparation.status != "ready":
            raise ExtremePreparationError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "The extreme frontier can only be started from a ready preparation.",
                details={
                    "reason": "preparation_not_ready",
                    "preparation_id": preparation_id,
                    "status": preparation.status,
                },
            )
        plan = opened.records.by_id.get(plan_id)
        if plan is None or plan.type != "Plan":
            raise ExtremePreparationError(
                ErrorCode.INVALID_RECORD,
                "Extreme start plan does not exist.",
                details={"plan_id": plan_id},
            )
        if plan.data.get("execution_status") != "active":
            raise ExtremePreparationError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "The extreme frontier can only be activated for an active Plan.",
                details={
                    "reason": "plan_not_active",
                    "plan_id": plan_id,
                    "execution_status": plan.data.get("execution_status"),
                },
            )
        graph = _plan_stage_graph(opened.records)
        frontier = compute_ready_frontier(
            opened.records,
            plan_id,
            mode="extreme",
            preparation=_frontier_preparation_view(preparation),
            extreme_parallel_enabled=context.manifest.extreme_parallel is True,
        )
        if not frontier.graph_valid:
            _raise_extreme_graph_invalid(frontier)
        claimed = frontier.extreme_ready_stage_ids
        if not claimed:
            return ExtremeStartResult(
                transaction_id=derive_mcp_transaction_id(workspace_id, request_id),
                transaction_hash=None,
                start_action_id=action_id,
                preparation_id=preparation_id,
                preparation_revision=expected_preparation_revision,
                claimed_stage_ids=(),
                activated_stage_ids=(),
                worker_assignments=(),
                binding_results=(),
                empty_frontier=True,
                errors=(),
                idempotent=False,
            )
        # One Stage is claimed by at most one non-terminal action.
        for other in _list_start_actions(local_store, context.state_root):
            if other.start_action_id == action_id or other.status in START_ACTION_TERMINAL_STATUSES:
                continue
            overlap = set(other.claimed_stage_ids) & set(claimed)
            if overlap:
                raise ExtremePreparationError(
                    ErrorCode.INVALID_STATE_TRANSITION,
                    "A stage is already claimed by another extreme start action.",
                    details={
                        "reason": "stage_already_claimed",
                        "start_action_id": other.start_action_id,
                        "stage_ids": sorted(overlap),
                    },
                )
        assignments = _frozen_worker_assignments(opened.records, graph, preparation, claimed)
        now = _utc_now()
        action = StartActionView(
            start_action_id=action_id,
            preparation_id=preparation_id,
            preparation_revision=expected_preparation_revision,
            request_id=request_id,
            claimed_stage_ids=claimed,
            worker_assignments=assignments,
            status="starting",
            revision=0,
            created_at=now,
            updated_at=now,
        )
        _write_start_action(local_store, context.state_root, action)
        store.put_preparation(
            replace(
                preparation,
                status="starting",
                revision=preparation.revision + 1,
                updated_at=now,
            ),
            expected_revision=preparation.revision,
        )

    try:
        committed = commit_mcp_semantic_bundle_action(
            context, catalog, _semantic_action(), lock_timeout=lock_timeout
        )
    except AsgsError:
        # Atomic fallout: the record transaction never committed, so no Stage
        # changed; the action is failed and the preparation repaired.
        _transition_start_action(local_store, context.state_root, action_id, "failed")
        _repair_preparation_after_failure(local_store, context.state_root, preparation_id)
        raise
    activated_stage_ids = _activated_stage_ids(committed.changes)
    binding_results, errors = _dispatch_stage_bindings(
        context,
        catalog,
        workspace_id,
        request_id=request_id,
        stage_ids=activated_stage_ids,
        concurrency=concurrency,
    )
    _transition_start_action(local_store, context.state_root, action_id, "running")
    return ExtremeStartResult(
        transaction_id=committed.transaction_id,
        transaction_hash=committed.transaction_hash,
        start_action_id=action_id,
        preparation_id=preparation_id,
        preparation_revision=expected_preparation_revision,
        claimed_stage_ids=action.claimed_stage_ids,
        activated_stage_ids=activated_stage_ids,
        worker_assignments=action.worker_assignments,
        binding_results=binding_results,
        empty_frontier=False,
        errors=errors,
        idempotent=committed.idempotent,
    )


def extreme_inspect(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    plan_id: str,
) -> InspectionView | None:
    """Return the read-only inspection view of one Plan's preparation.

    Read-only: no workspace lock is taken; the store's own
    ``local_store_lock`` keeps the read consistent and the snapshot is opened
    without any lock (mirroring the approval read precedent).  Stages are
    classified against the live snapshot with the preparation's mock bindings
    closing non-forbidden gaps.  Returns None when the Plan has no
    preparation.
    """
    _require_extreme_parallel(context)
    safe_plan_id = _require_safe_id("plan_id", plan_id)
    store = ExtremePreparationStore(local_store, context.state_root)
    current = store.get_preparation(safe_plan_id)
    if current is None:
        return None
    view = _view_with_bindings(current, store)
    opened = AsgsApplication.open(context.root)
    graph = _plan_stage_graph(opened.records)
    stages = _plan_stages(opened.records, safe_plan_id)
    return InspectionView(
        preparation_id=view.preparation_id,
        plan_id=view.plan_id,
        status=view.status,
        issues=_inspection_rows(opened.records, stages, graph, view),
        mock_bindings=view.mock_bindings,
    )


__all__ = [
    "ExtremeStartResult",
    "extreme_add_mock",
    "extreme_inspect",
    "extreme_prepare",
    "extreme_start",
]
