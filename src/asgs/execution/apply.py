"""Apply one recorded test-fix proposal to its TestBinding (Task 4).

``test_fix_apply`` is the closed repair action of the TestFixer loop: it
consumes the proposal recorded by ``test_fix_analyze`` (proposal_id derived
from the workspace/request identity, located by ``proposal_digest``) and
applies exactly one mechanical modification to the TestBinding record, then
proves the repaired binding resolves before the commit lands.  The fixed
order mirrors ``execute_test_binding``'s read-outside-lock /
decide-inside-lock shape (plan §6):

1. outside the lock the proposal is read (a missing document maps to
   ``proposal_not_found``, a corrupt one to ``proposal_corrupt``) and the
   HEAD precheck runs: both the ``expected_checkpoint`` and the proposal's
   ``source_commit`` must equal the current HEAD, otherwise ``GIT_HEAD_CHANGED``
   (``head_changed``, spec §17) — zero writes;
2. outside the lock the recomputable bound values (``index_tree_or_digest`` /
   ``worktree_fingerprint`` / ``catalog_digest`` / ``history_scope``) are
   recomputed and compared against the proposal: any drift is
   ``TEST_FIX_STALE`` (``test_fix_stale``) before the lock is ever taken —
   early refusal saves the lock.  A request that already carries durable
   artifacts (an interrupted commit or a replay) skips this fast path: the
   durable replay check owns those requests, and the mid-commit worktree
   mutation of the binding record must never be mistaken for a stale state;
3. under the workspace write lock the durable replay wins first (the same
   request-fingerprint + historical-matcher shape as ``execute_test_binding``,
   with the matcher reconstructing the single TestBinding update from
   immutable v3 history);
4. under the lock the authoritative recheck reruns step 2, then the
   mechanical judgment applies: any non-applicable modification (or none at
   all) is ``TEST_FIX_AMBIGUOUS`` with the candidate list (spec §17
   ``test_fix_ambiguous``), and a forbidden update field inside the
   mechanical delta is refused as ``INVALID_RECORD``
   (``forbidden_update_field``);
5. the one TestBinding update is planned (``command_name="test_fix_apply"``,
   ``expected_revision`` = the proposal's ``binding_revision``, SetOperations
   built from the mechanical ``binding_delta``) and the repaired record is
   re-resolved from the planned final record set: an unresolvable repair is
   refused as ``INVALID_RECORD`` (``fix_not_resolvable``) — TestFixer never
   lowers the bar;
6. the bundle commits through the same durable v3 machinery (fault-injection
   checkpoint seam included) and returns the ``McpBundleCommitResult``.

Apply never produces evidence (§10 of the plan): the repaired binding is
re-attested by a fresh ``execute_test_binding`` run, and a replay returns the
original transaction unchanged.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping, Sequence
import math
from typing import cast
from uuid import UUID

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head
from asgs.commands import (
    JsonValue,
    RecordBundleCommand,
    SetOperation,
    UnsetOperation,
    UpdateRecordCommand,
)
from asgs.commands.bundle import RecordBundleIntent, plan_record_bundle
from asgs.core_records.mutation_policy import _FORBIDDEN_UPDATE_FIELDS
from asgs.errors import AsgsError, ErrorCode
from asgs.execution.catalog import ResolvedBinding, catalog_digest, resolve_binding
from asgs.execution.git_probe import HistoryScope, history_scope, index_digest, worktree_fingerprint
from asgs.execution.proposals import (
    ProposalDocument,
    ProposalError,
    ProposalHistoryScope,
    ProposalModification,
    read_proposal,
)
from asgs.local_store import CorruptLocalDataError
from asgs.project import ProjectContext
from asgs.records import LoadedRecord
from asgs.records.meta import thaw_json
from asgs.transactions.bundle_evidence import (
    durable_change_from_intent_data,
    inspect_mcp_semantic_bundle_action_evidence,
)
from asgs.transactions.bundle_writer import (
    McpBundleCommitResult,
    build_bundle_plan_from_workspace,
    resolve_requested_bundle_evidence,
)
from asgs.transactions.durable_apply import DurableApplyBoundary, apply_durable_plan_locked
from asgs.transactions.evidence import decode_historical_record
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.journal import TransactionJournal
from asgs.transactions.locking import WorkspaceWriteLock
from asgs.transactions.mcp_models import McpTransactionPlanV3, derive_mcp_transaction_id
from asgs.transactions.mcp_writer import require_catalog_workspace
from asgs.transactions.preflight import preflight_durable_topology
from asgs.transactions.recovery import _recover_locked
from asgs.transactions.writer import _ensure_quarantined_transactions_do_not_overlap
from asgs.workspaces import WorkspaceCatalog

# The binding repair is the one closed TestBinding update bundle of the
# TestFixer loop, authorized under its own command name (mutation_policy
# gates nothing for TestBinding); the request fingerprint remains this
# action's closed identity.
_APPLY_COMMAND_NAME = "test_fix_apply"
_FINGERPRINT_SCHEMA = "asgs-test-fix-apply-action/v1"
_IDENTITY_FIELDS = frozenset({"id", "type", "_meta"})
_MISSING = object()


def _stale(proposal: ProposalDocument, field: str, detail: str | None = None) -> AsgsError:
    """One stable bound-value conflict: nothing is committed."""
    details: dict[str, object] = {
        "proposal_id": proposal.proposal_id,
        "binding_id": proposal.binding_id,
        "reason": "test_fix_stale",
        "field": field,
    }
    if detail is not None:
        details["detail"] = detail
    return AsgsError(
        ErrorCode.TEST_FIX_STALE,
        "Test-fix proposal bound values changed since the analysis.",
        details=details,
    )


def _ambiguous(proposal: ProposalDocument, reason: str) -> AsgsError:
    """One stable non-mechanical refusal carrying the candidate list."""
    return AsgsError(
        ErrorCode.TEST_FIX_AMBIGUOUS,
        "Test-fix proposal cannot be applied automatically.",
        details={
            "proposal_id": proposal.proposal_id,
            "binding_id": proposal.binding_id,
            "reason": reason,
            "candidates": [
                {"kind": item.kind, "auto_applicable": item.auto_applicable, "detail": item.detail}
                for item in proposal.modifications
            ],
        },
    )


def _proposal_unavailable(proposal_id: str, reason: str, detail: str | None = None) -> AsgsError:
    details: dict[str, object] = {"proposal_id": proposal_id, "reason": reason}
    if detail is not None:
        details["detail"] = detail
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Test-fix proposal is not available.",
        details=details,
    )


def _fix_not_resolvable(binding_id: str, reason: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Test-fix repair does not resolve to an executable binding.",
        details={"binding_id": binding_id, "reason": "fix_not_resolvable", "detail": reason},
    )


def _validate_call(
    *,
    workspace_id: UUID,
    request_id: str,
    proposal_digest: str,
    expected_checkpoint: str,
    lock_timeout: float,
) -> None:
    if type(workspace_id) is not UUID:
        raise TypeError("workspace_id must be an exact UUID")
    if type(request_id) is not str or not request_id or len(request_id) > 128:
        raise ValueError("request_id must be a non-empty string of at most 128 characters")
    if type(proposal_digest) is not str or not proposal_digest:
        raise TypeError("proposal_digest must be a non-empty string")
    if type(expected_checkpoint) is not str or not expected_checkpoint:
        raise TypeError("expected_checkpoint must be a non-empty string")
    if type(lock_timeout) not in (int, float):
        raise TypeError("lock_timeout must be a number")
    if not math.isfinite(lock_timeout) or lock_timeout < 0:
        raise ValueError("lock_timeout must be finite and non-negative")


def _read_proposal(
    context: ProjectContext,
    proposal_id: str,
    proposal_digest: str,
) -> ProposalDocument:
    """Read the proposal located by the request identity, mapping failures.

    A missing document is ``proposal_not_found``, a corrupt one is
    ``proposal_corrupt``, and a digest that does not match the stored
    document means the caller asked for a different proposal than the one
    this workspace/request identity maps to (``proposal_not_found``).  All
    three refuse with zero writes.
    """
    try:
        document = read_proposal(context.state_root, proposal_id)
    except ProposalError:
        raise _proposal_unavailable(proposal_id, "proposal_not_found") from None
    except CorruptLocalDataError:
        raise _proposal_unavailable(proposal_id, "proposal_corrupt") from None
    if document.proposal_digest != proposal_digest:
        raise _proposal_unavailable(proposal_id, "proposal_not_found", "proposal_digest_mismatch")
    return document


def _head_precheck(
    context: ProjectContext, proposal: ProposalDocument, expected_checkpoint: str
) -> None:
    """U1: the checkpoint must equal both the current HEAD and the analysis."""
    head = git_head(context)
    if head != expected_checkpoint or head != proposal.source_commit:
        raise AsgsError(
            ErrorCode.GIT_HEAD_CHANGED,
            "Repository HEAD moved since the test-fix analysis.",
            details={
                "proposal_id": proposal.proposal_id,
                "binding_id": proposal.binding_id,
                "reason": "head_changed",
                "expected_checkpoint": expected_checkpoint,
                "source_commit": proposal.source_commit,
                "head": head,
            },
        )


def _declared_view(binding: LoadedRecord, binding_id: str) -> ResolvedBinding:
    """Declared-path resolution view for records whose path rules fail to parse.

    Mirrors ``test_fixer._declared_resolution`` so the apply-time
    ``catalog_digest`` recomputation is byte-identical to the analysis-time
    one: the digest covers only the resolved paths (empty for a missing
    binding), so both views hash the same record fields.
    """
    data = binding.data

    def optional(field: str) -> str | None:
        value = data.get(field)
        return value if type(value) is str else None

    paths_value = data.get("paths")
    declared = (
        tuple(value for value in paths_value if type(value) is str)
        if isinstance(paths_value, (list, tuple))
        else ()
    )
    return ResolvedBinding(
        binding_id=binding_id,
        test_case_id=optional("test_case_id") or "",
        test_method=optional("test_method") or "",
        runner_id=optional("runner_id"),
        paths=(),
        missing_paths=declared,
        selector=optional("selector"),
        native_test_id=optional("native_test_id"),
        build_command_id=optional("build_command_id"),
        evidence_kinds=(),
        executable=False,
        reason="paths_missing",
    )


def _current_catalog_digest(
    opened: AsgsApplication, context: ProjectContext, proposal: ProposalDocument
) -> str:
    """Recompute the proposal's ``catalog_digest`` from the live binding."""
    binding = opened.records.by_id.get(proposal.binding_id)
    if binding is None or binding.type != "TestBinding":
        raise _stale(proposal, "catalog_digest", "binding_missing")
    try:
        resolved = resolve_binding(binding, context)
    except AsgsError:
        resolved = _declared_view(binding, proposal.binding_id)
    return catalog_digest(resolved)


def _scope_matches(current: HistoryScope, proposal_scope: ProposalHistoryScope) -> bool:
    """The five history-scope booleans must all agree with the proposal."""
    return (
        current.shallow == proposal_scope.shallow
        and current.sparse == proposal_scope.sparse
        and current.submodules_uninitialized == proposal_scope.submodules_uninitialized
        and current.lfs_objects_missing == proposal_scope.lfs_objects_missing
        and current.remote_refs_present == proposal_scope.remote_refs_present
    )


def _check_bound_values(
    opened: AsgsApplication, context: ProjectContext, proposal: ProposalDocument
) -> None:
    """Recompute the four bound values and compare them against the proposal."""
    tree_or_digest = index_digest(context)
    if tree_or_digest != proposal.index_tree_or_digest:
        raise _stale(proposal, "index_tree_or_digest")
    fingerprint = worktree_fingerprint(context)
    if fingerprint != proposal.worktree_fingerprint:
        raise _stale(proposal, "worktree_fingerprint")
    digest = _current_catalog_digest(opened, context, proposal)
    if digest != proposal.catalog_digest:
        raise _stale(proposal, "catalog_digest")
    scope = history_scope(context)
    if not _scope_matches(scope, proposal.history_scope):
        raise _stale(proposal, "history_scope")


def _durable_group_present(context: ProjectContext, transaction_id: str) -> bool:
    """Return True when this request already has any durable transaction artifacts.

    A read-only probe mirroring ``service._durable_group_present``: a request
    with durable artifacts (a replay or an interrupted commit) skips the
    bound-value fast path, because the durable replay check owns it — the
    mid-commit worktree mutation of the binding record must not read as a
    stale state.
    """
    try:
        TransactionJournal(context.state_root).load(transaction_id)
    except (OSError, ValueError):
        return False
    return True


def _mechanical_modification(proposal: ProposalDocument) -> ProposalModification:
    """Select the one mechanical modification, refusing anything else.

    Per plan §2.4 a proposal carries either the single first mechanical hit
    or the candidate list; any non-applicable modification (or none at all)
    is ``TEST_FIX_AMBIGUOUS`` with the candidate list.
    """
    if not proposal.modifications:
        raise _ambiguous(proposal, "no_applicable_modification")
    selected = None
    for modification in proposal.modifications:
        if not modification.auto_applicable:
            raise _ambiguous(proposal, "non_applicable_modification_present")
        if selected is None:
            selected = modification
    assert selected is not None
    return selected


def _apply_command(
    workspace_id: UUID,
    request_id: str,
    proposal: ProposalDocument,
    modification: ProposalModification,
) -> RecordBundleCommand:
    """Build the single TestBinding update from the mechanical delta.

    ``binding_delta`` may only carry declared fields; a forbidden update
    field (``binding_state``, per ``_FORBIDDEN_UPDATE_FIELDS``) is refused
    before the command is constructed.
    """
    forbidden = _FORBIDDEN_UPDATE_FIELDS.get("TestBinding", frozenset())
    operations: list[SetOperation] = []
    for field, value in modification.binding_delta.items():
        if field in forbidden:
            raise AsgsError(
                ErrorCode.INVALID_RECORD,
                "Test-fix proposal targets a forbidden update field.",
                details={
                    "proposal_id": proposal.proposal_id,
                    "binding_id": proposal.binding_id,
                    "reason": "forbidden_update_field",
                    "field": field,
                },
            )
        # The proposal document validated the delta as JSON on read.
        operations.append(SetOperation(field=field, value=cast(JsonValue, value)))
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=_APPLY_COMMAND_NAME,
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="TestBinding",
                record_id=proposal.binding_id,
                expected_revision=proposal.binding_revision,
                operations=tuple(operations),
            ),
        ),
    )


def _validate_fix_resolvable(
    intent: RecordBundleIntent, binding_id: str, context: ProjectContext
) -> None:
    """Re-resolve the repaired binding from the planned final record set.

    TestFixer never lowers the bar: the repair must make the binding
    executable, otherwise the commit is refused with zero writes.
    """
    after = intent.final_records.by_id.get(binding_id)
    if after is None or after.type != "TestBinding":
        raise _fix_not_resolvable(binding_id, "binding_missing")
    try:
        resolved = resolve_binding(after, context)
    except AsgsError:
        raise _fix_not_resolvable(binding_id, "paths_invalid") from None
    if not resolved.executable:
        raise _fix_not_resolvable(binding_id, resolved.reason or "not_executable")


def _apply_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    proposal_digest: str,
    expected_checkpoint: str,
) -> str:
    """Bind durable idempotency to the closed request identity."""
    return semantic_hash(
        {
            "schema": _FINGERPRINT_SCHEMA,
            "action": "test_fix_apply",
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "proposal_digest": proposal_digest,
            "expected_checkpoint": expected_checkpoint,
        }
    )


def _record_body(data: Mapping[str, object]) -> dict[str, object]:
    """The declared-field view of one historical record (identity excluded)."""
    return {key: value for key, value in data.items() if key not in _IDENTITY_FIELDS}


def _diff_update_operations(
    before_body: Mapping[str, object],
    after_body: Mapping[str, object],
) -> tuple[SetOperation | UnsetOperation, ...]:
    """Reconstruct the update operations proven by one before/after pair.

    Historical record bodies keep their durable YAML shapes (lists arrive as
    tuples), while command values must be exact JSON types — every value is
    thawed before comparison and use.
    """
    operations: list[SetOperation | UnsetOperation] = []
    for field, value in sorted(after_body.items()):
        previous = before_body.get(field, _MISSING)
        if previous is _MISSING or thaw_json(previous) != thaw_json(value):
            operations.append(SetOperation(field=field, value=cast(JsonValue, thaw_json(value))))
    for field in sorted(before_body):
        if field not in after_body:
            operations.append(UnsetOperation(field=field))
    return tuple(operations)


def _reconstruct_apply_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    binding_id: str,
) -> RecordBundleCommand:
    """Reconstruct the one TestBinding update proven by immutable v3 history."""
    if type(plan) is not McpTransactionPlanV3 or len(plan.mutations) != 1:
        raise ValueError("test-fix apply history must be one v3 update mutation")
    mutation = plan.mutations[0]
    if mutation.before_bytes_b64 is None or mutation.after_bytes_b64 is None:
        raise ValueError("test-fix apply history must contain one update mutation")
    try:
        before_raw = base64.b64decode(mutation.before_bytes_b64.encode("ascii"), validate=True)
        after_raw = base64.b64decode(mutation.after_bytes_b64.encode("ascii"), validate=True)
    except (UnicodeError, binascii.Error, ValueError) as error:
        raise ValueError("test-fix apply history contains invalid record bytes") from error
    before = decode_historical_record(before_raw, mutation.repo_path, state="present")
    after = decode_historical_record(after_raw, mutation.repo_path, state="present")
    if before.record_id != binding_id or before.record_type != "TestBinding":
        raise ValueError("test-fix apply history update does not match the binding")
    if after.record_id != binding_id or after.record_type != "TestBinding":
        raise ValueError("test-fix apply history update does not match the binding")
    if after.revision != before.revision + 1:
        raise ValueError("test-fix apply history update must advance the binding revision by one")
    operations = _diff_update_operations(_record_body(before.data), _record_body(after.data))
    if not operations:
        raise ValueError("test-fix apply history update must change at least one declared field")
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=_APPLY_COMMAND_NAME,
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="TestBinding",
                record_id=binding_id,
                expected_revision=before.revision,
                operations=operations,
            ),
        ),
    )


def _apply_checkpoint(boundary: DurableApplyBoundary) -> None:
    """Test seam for process termination at durable v3 boundaries."""
    del boundary


def _apply_apply_plan(
    context: ProjectContext,
    journal: TransactionJournal,
    plan: McpTransactionPlanV3,
    intent: RecordBundleIntent,
    recovered_transactions: Sequence[str],
) -> McpBundleCommitResult:
    """Apply one already-planned binding update while the lock is held."""
    transaction_hash = apply_durable_plan_locked(
        context,
        journal,
        plan,
        _apply_checkpoint,
    )
    return McpBundleCommitResult(
        plan.transaction_id,
        transaction_hash,
        recovered_transactions,
        False,
        tuple(
            durable_change_from_intent_data(
                item.operation,
                item.record_id,
                item.record_type,
                item.durable_revision,
                item.durable_state,
                item.durable_data,
            )
            for item in intent.intents
        ),
    )


def test_fix_apply(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    proposal_digest: str,
    expected_checkpoint: str,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Apply one recorded mechanical test-fix proposal to its TestBinding.

    The closed action accepts only the proposal digest and the product
    checkpoint: no raw paths, mutations, or record editing.  See the module
    docstring for the fixed read-outside-lock / decide-inside-lock order and
    the stale / head-changed contract.
    """
    _validate_call(
        workspace_id=workspace_id,
        request_id=request_id,
        proposal_digest=proposal_digest,
        expected_checkpoint=expected_checkpoint,
        lock_timeout=lock_timeout,
    )
    transaction_id = derive_mcp_transaction_id(workspace_id, request_id)
    request_fingerprint = _apply_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        proposal_digest=proposal_digest,
        expected_checkpoint=expected_checkpoint,
    )

    # Phase 1 (no lock, no writes): read the proposal and pre-check the HEAD.
    proposal = _read_proposal(context, transaction_id, proposal_digest)
    _head_precheck(context, proposal, expected_checkpoint)

    # Phase 2 (no lock): the bound-value fast path.  A request that already
    # has durable artifacts (replay or interrupted commit) skips this — the
    # durable replay check owns it.
    opened = AsgsApplication.open(context.root)
    if not _durable_group_present(context, transaction_id):
        _check_bound_values(opened, context, proposal)

    # Phase 3 (lock held): durable replay first, then the authoritative
    # recheck and the single mechanical update, mirroring
    # commit_mcp_semantic_bundle_action.
    workspace = require_catalog_workspace(context, catalog, workspace_id)
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"
    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        journal = TransactionJournal(context.state_root)
        preflight_durable_topology(context)
        recovery = _recover_locked(context, journal, excluded_transaction_id=transaction_id)
        topology = preflight_durable_topology(context)
        historical_matcher = lambda plan: _reconstruct_apply_historical_bundle(  # noqa: E731
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            binding_id=proposal.binding_id,
        )
        decision = inspect_mcp_semantic_bundle_action_evidence(
            context,
            topology.groups.get(transaction_id),
            workspace_id=workspace_id,
            request_id=request_id,
            command_name=_APPLY_COMMAND_NAME,
            request_fingerprint=request_fingerprint,
            transaction_id=transaction_id,
            historical_matcher=historical_matcher,
        )
        replay = resolve_requested_bundle_evidence(decision, recovery.committed_transactions)
        if replay is not None:
            return replay

        opened = AsgsApplication.open(context.root)
        _check_bound_values(opened, context, proposal)
        modification = _mechanical_modification(proposal)
        command = _apply_command(workspace_id, request_id, proposal, modification)
        intent = plan_record_bundle(opened, command)
        _validate_fix_resolvable(intent, proposal.binding_id, context)
        plan = build_bundle_plan_from_workspace(
            workspace,
            opened.context,
            opened.registry,
            command,
            intent,
            request_fingerprint=request_fingerprint,
        )
        _ensure_quarantined_transactions_do_not_overlap(
            context,
            journal,
            plan,
            recovery.quarantined_transactions,
        )
        final_topology = preflight_durable_topology(context)
        final_decision = inspect_mcp_semantic_bundle_action_evidence(
            context,
            final_topology.groups.get(transaction_id),
            workspace_id=workspace_id,
            request_id=request_id,
            command_name=_APPLY_COMMAND_NAME,
            request_fingerprint=request_fingerprint,
            transaction_id=transaction_id,
            historical_matcher=historical_matcher,
        )
        replayed = resolve_requested_bundle_evidence(
            final_decision, recovery.committed_transactions
        )
        if replayed is not None:
            return replayed
        return _apply_apply_plan(
            context,
            journal,
            plan,
            intent,
            recovery.committed_transactions,
        )


__all__ = ["test_fix_apply"]
