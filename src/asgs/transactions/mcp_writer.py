"""Locked, durable commit coordination for one MCP record command."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from uuid import UUID

from typing_extensions import assert_never

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head
from asgs.commands import (
    RecordCommandValue,
    RecordMutationIntent,
    fingerprint_record_command,
    plan_record_mutation,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.transactions.durable_apply import (
    DurableApplyBoundary,
    apply_durable_plan_locked,
)
from asgs.transactions.evidence import (
    DurableRecord,
    EvidenceAbsent,
    EvidenceCommittedMatch,
    EvidenceInspection,
    EvidenceRecoveryRequired,
    EvidenceRequestReused,
    inspect_mcp_transaction_evidence,
)
from asgs.transactions.journal import TransactionJournal, _validated_hash, _validated_transaction_id
from asgs.transactions.locking import WorkspaceWriteLock
from asgs.transactions.mcp_models import (
    McpTransactionContextV2,
    McpTransactionPlanV2,
    build_mcp_plan,
    derive_mcp_transaction_id,
)
from asgs.transactions.preflight import preflight_durable_topology
from asgs.transactions.recovery import RecoveryResult, _recover_locked
from asgs.transactions.writer import _ensure_quarantined_transactions_do_not_overlap
from asgs.workspaces import Workspace, WorkspaceCatalog


@dataclass(frozen=True)
class McpCommitResult:
    """The durable response for a new or exactly replayed MCP record command."""

    transaction_id: str
    transaction_hash: str
    recovered_transactions: Sequence[str]
    idempotent: bool
    record: DurableRecord

    def __post_init__(self) -> None:
        _validated_transaction_id(self.transaction_id, require_mcp_id=True)
        _validated_hash(self.transaction_hash, "transaction_hash")
        if isinstance(self.recovered_transactions, (str, bytes)) or not isinstance(
            self.recovered_transactions, Sequence
        ):
            raise TypeError("recovered_transactions must be a sequence of transaction IDs")
        recovered = tuple(self.recovered_transactions)
        for transaction_id in recovered:
            _validated_transaction_id(transaction_id)
        if type(self.idempotent) is not bool:
            raise TypeError("idempotent must be a boolean")
        if type(self.record) is not DurableRecord:
            raise TypeError("record must be a DurableRecord")
        object.__setattr__(self, "recovered_transactions", recovered)


class McpCommitBoundary(str, Enum):
    """Durable V2 record-commit boundaries used by crash recovery tests."""

    AFTER_PREPARED = "after_prepared"
    AFTER_MUTATION = "after_mutation"
    AFTER_TARGETS_APPLIED = "after_targets_applied"
    AFTER_COMMITTED = "after_committed"


def _mcp_checkpoint(boundary: McpCommitBoundary) -> None:
    """Test seam for process-crash injection at durable V2 boundaries."""
    del boundary


def _mcp_durable_checkpoint(boundary: DurableApplyBoundary) -> None:
    """Map shared apply boundaries through the historical MCP test seam."""
    _mcp_checkpoint(McpCommitBoundary(boundary.value))


def _invalid_workspace(workspace_id: UUID) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_WORKSPACE,
        "Invalid ASGS workspace identity.",
        details={"workspace_id": str(workspace_id), "operation": "fixed_root"},
    )


def require_catalog_workspace(
    context: ProjectContext, catalog: WorkspaceCatalog, workspace_id: UUID
) -> Workspace:
    """Return only a catalog workspace that is the caller's exact project root."""
    workspace = catalog.get(context.manifest.project_id, workspace_id)
    try:
        roots_match = workspace.root.resolve() == context.root.resolve()
    except (OSError, RuntimeError):
        raise _invalid_workspace(workspace_id) from None
    if (
        workspace.project_id != context.manifest.project_id
        or workspace.workspace_id != workspace_id
        or not roots_match
    ):
        raise _invalid_workspace(workspace_id)
    return workspace


def build_plan_from_workspace(
    workspace: Workspace,
    context: ProjectContext,
    command: RecordCommandValue,
    actor: str,
    request_fingerprint: str,
    transaction_id: str,
    intent: RecordMutationIntent,
) -> McpTransactionPlanV2:
    """Bind one live intent to only authoritative MCP transaction metadata."""
    plan_context = McpTransactionContextV2(
        request_id=command.request_id,
        actor=actor,
        workspace_id=str(command.workspace_id),
        branch=workspace.branch,
        base_commit=git_head(context),
        engine_version=context.manifest.engine_version,
        schema_revision=context.manifest.registry_revision,
        request_fingerprint=request_fingerprint,
    )
    return build_mcp_plan(transaction_id, plan_context, intent)


def resolve_requested_evidence(
    decision: EvidenceInspection, recovered_transactions: Sequence[str]
) -> McpCommitResult | None:
    """Consume every closed evidence decision without exposing a durable plan."""
    if isinstance(decision, EvidenceAbsent):
        return None
    if isinstance(decision, EvidenceCommittedMatch):
        evidence = decision.evidence
        return McpCommitResult(
            evidence.transaction_id,
            evidence.transaction_hash,
            recovered_transactions,
            True,
            evidence.record,
        )
    if isinstance(decision, EvidenceRequestReused):
        raise AsgsError(
            ErrorCode.REQUEST_ID_REUSED,
            "Transaction request ID was reused.",
            details={"transaction_id": decision.transaction_id},
        )
    if isinstance(decision, EvidenceRecoveryRequired):
        raise AsgsError(
            ErrorCode.RECOVERY_REQUIRED,
            "Transaction recovery is required.",
            details={"transaction_id": decision.transaction_id},
        )
    assert_never(decision)


def _durable_record(intent: RecordMutationIntent) -> DurableRecord:
    return DurableRecord(
        intent.record_id,
        intent.record_type,
        intent.durable_revision,
        intent.durable_state,
        intent.durable_data,
    )


def _apply_new_mcp_plan_locked(
    context: ProjectContext,
    journal: TransactionJournal,
    plan: McpTransactionPlanV2,
    intent: RecordMutationIntent,
    recovered_transactions: Sequence[str],
) -> McpCommitResult:
    """Durably apply one newly planned MCP mutation while the caller holds the lock."""
    transaction_hash = apply_durable_plan_locked(
        context,
        journal,
        plan,
        _mcp_durable_checkpoint,
    )
    return McpCommitResult(
        plan.transaction_id,
        transaction_hash,
        recovered_transactions,
        False,
        _durable_record(intent),
    )


def commit_mcp_record_command(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: RecordCommandValue,
    actor: str,
    *,
    lock_timeout: float = 5.0,
) -> McpCommitResult:
    """Recover, replay, or durably apply one MCP record command under the V1 lock."""
    workspace = require_catalog_workspace(context, catalog, command.workspace_id)
    transaction_id = derive_mcp_transaction_id(command.workspace_id, command.request_id)
    request_fingerprint = fingerprint_record_command(command)
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"

    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        journal = TransactionJournal(context.state_root)
        preflight_durable_topology(context)
        recovery = _recover_locked(context, journal, excluded_transaction_id=transaction_id)
        topology = preflight_durable_topology(context)
        decision = inspect_mcp_transaction_evidence(
            context,
            topology.groups.get(transaction_id),
            command,
            transaction_id,
            request_fingerprint,
        )
        replay = resolve_requested_evidence(decision, recovery.committed_transactions)
        if replay is not None:
            return replay

        opened = AsgsApplication.open(context.root)
        intent = plan_record_mutation(opened, command, transaction_id)
        plan = build_plan_from_workspace(
            workspace,
            opened.context,
            command,
            actor,
            request_fingerprint,
            transaction_id,
            intent,
        )
        _ensure_quarantined_transactions_do_not_overlap(
            context,
            journal,
            plan,
            recovery.quarantined_transactions,
        )
        final_topology = preflight_durable_topology(context)
        final_decision = inspect_mcp_transaction_evidence(
            context,
            final_topology.groups.get(transaction_id),
            command,
            transaction_id,
            request_fingerprint,
        )
        resolved = resolve_requested_evidence(final_decision, recovery.committed_transactions)
        if resolved is not None:
            return resolved
        return _apply_new_mcp_plan_locked(
            context, journal, plan, intent, recovery.committed_transactions
        )


def recover_mcp_transactions(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    lock_timeout: float = 5.0,
) -> RecoveryResult:
    """Recover all durable MCP transaction work under the exact shared V1 lock."""
    require_catalog_workspace(context, catalog, workspace_id)
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"
    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        preflight_durable_topology(context)
        return _recover_locked(context, TransactionJournal(context.state_root))


__all__ = [
    "McpCommitResult",
    "commit_mcp_record_command",
    "recover_mcp_transactions",
    "require_catalog_workspace",
]
