"""Locked durable commit coordination for one MCP record bundle."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from typing_extensions import assert_never

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head
from asgs.commands.bundle import (
    RecordBundleIntent,
    fingerprint_record_bundle,
    plan_record_bundle,
)
from asgs.commands.models import RecordBundleCommand
from asgs.core_records.models import is_core_record_type, is_core_registry
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.schema.models import Registry
from asgs.transactions.bundle_evidence import (
    BundleEvidenceCommittedMatch,
    BundleEvidenceInspection,
    DurableRecordChange,
    EvidenceAbsent,
    EvidenceRecoveryRequired,
    EvidenceRequestReused,
    _rebuild_bundle_command,
    durable_change_from_intent_data,
    inspect_mcp_bundle_transaction_evidence,
    inspect_mcp_semantic_bundle_action_evidence,
)
from asgs.transactions.durable_apply import (
    DurableApplyBoundary,
    apply_durable_plan_locked,
)
from asgs.transactions.journal import TransactionJournal, _validated_hash, _validated_transaction_id
from asgs.transactions.locking import WorkspaceWriteLock
from asgs.transactions.mcp_models import (
    McpTransactionContextV3,
    McpTransactionPlanV3,
    build_mcp_bundle_plan,
    derive_mcp_transaction_id,
)
from asgs.transactions.mcp_writer import require_catalog_workspace
from asgs.transactions.preflight import preflight_durable_topology
from asgs.transactions.recovery import _recover_locked
from asgs.transactions.writer import _ensure_quarantined_transactions_do_not_overlap
from asgs.workspaces import Workspace, WorkspaceCatalog


@dataclass(frozen=True)
class McpBundleCommitResult:
    """The durable response for a new or exactly replayed MCP record bundle."""

    transaction_id: str
    transaction_hash: str
    recovered_transactions: Sequence[str]
    idempotent: bool
    changes: Sequence[DurableRecordChange]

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
        if isinstance(self.changes, (str, bytes)) or not isinstance(self.changes, Sequence):
            raise TypeError("changes must be a sequence of durable record changes")
        changes = tuple(self.changes)
        if not 1 <= len(changes) <= 64 or any(
            type(change) is not DurableRecordChange for change in changes
        ):
            raise TypeError("changes must contain one to sixty-four DurableRecordChange values")
        object.__setattr__(self, "recovered_transactions", recovered)
        object.__setattr__(self, "changes", changes)


@dataclass(frozen=True)
class SemanticBundleAction:
    """A closed high-level action whose raw bundle is resolved only under lock.

    This is deliberately an internal transaction boundary rather than a
    general-purpose bundle API.  Its callers define one typed semantic action,
    a resolver for a *new* action, and a historical matcher that can prove a
    replay from immutable v3 evidence without opening current workspace state.
    """

    workspace_id: UUID
    request_id: str
    command_name: str
    request_fingerprint: str
    resolve_bundle: Callable[[AsgsApplication], RecordBundleCommand]
    historical_matcher: Callable[[McpTransactionPlanV3], RecordBundleCommand]

    def __post_init__(self) -> None:
        if type(self.workspace_id) is not UUID:
            raise TypeError("semantic bundle action workspace_id must be an exact UUID")
        if type(self.request_id) is not str or not self.request_id:
            raise TypeError("semantic bundle action request_id must be a non-empty string")
        if type(self.command_name) is not str or not self.command_name:
            raise TypeError("semantic bundle action command_name must be a non-empty string")
        if not callable(self.resolve_bundle):
            raise TypeError("semantic bundle action resolver must be callable")
        if not callable(self.historical_matcher):
            raise TypeError("semantic bundle action historical_matcher must be callable")
        McpTransactionContextV3(
            request_id=self.request_id,
            workspace_id=str(self.workspace_id),
            branch="validation",
            base_commit="validation",
            engine_version="validation",
            schema_revision=1,
            request_fingerprint=self.request_fingerprint,
            command_name=self.command_name,
        )


def _bundle_checkpoint(boundary: DurableApplyBoundary) -> None:
    """Test seam for process termination at durable v3 boundaries."""
    del boundary


def build_bundle_plan_from_workspace(
    workspace: Workspace,
    context: ProjectContext,
    registry: Registry,
    command: RecordBundleCommand,
    intent: RecordBundleIntent,
    *,
    request_fingerprint: str | None = None,
) -> McpTransactionPlanV3:
    """Bind a live bundle intent only to authoritative workspace and manifest fields."""
    if request_fingerprint is not None:
        intent = RecordBundleIntent(
            transaction_id=intent.transaction_id,
            command_name=intent.command_name,
            request_fingerprint=request_fingerprint,
            intents=intent.intents,
            final_records=intent.final_records,
        )
    plan_context = McpTransactionContextV3(
        request_id=command.request_id,
        workspace_id=str(command.workspace_id),
        branch=workspace.branch,
        base_commit=git_head(context),
        engine_version=context.manifest.engine_version,
        schema_revision=context.manifest.registry_revision,
        request_fingerprint=intent.request_fingerprint,
        command_name=command.command_name,
    )
    create_path_policies: tuple[Literal["generic", "strict_core"] | None, ...] = tuple(
        "strict_core"
        if item.operation == "create"
        and is_core_registry(registry)
        and is_core_record_type(item.record_type)
        else "generic"
        if item.operation == "create"
        else None
        for item in intent.intents
    )
    return build_mcp_bundle_plan(
        intent.transaction_id,
        plan_context,
        intent,
        create_path_policies=(
            create_path_policies if any(item is not None for item in create_path_policies) else None
        ),
    )


def resolve_requested_bundle_evidence(
    decision: BundleEvidenceInspection,
    recovered_transactions: Sequence[str],
) -> McpBundleCommitResult | None:
    """Consume every closed bundle evidence decision without exposing a plan."""
    if isinstance(decision, EvidenceAbsent):
        return None
    if isinstance(decision, BundleEvidenceCommittedMatch):
        evidence = decision.evidence
        return McpBundleCommitResult(
            evidence.transaction_id,
            evidence.transaction_hash,
            recovered_transactions,
            True,
            evidence.changes,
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


def _changes_from_intent(intent: RecordBundleIntent) -> tuple[DurableRecordChange, ...]:
    return tuple(
        durable_change_from_intent_data(
            item.operation,
            item.record_id,
            item.record_type,
            item.durable_revision,
            item.durable_state,
            item.durable_data,
        )
        for item in intent.intents
    )


def _apply_new_bundle_plan_locked(
    context: ProjectContext,
    journal: TransactionJournal,
    plan: McpTransactionPlanV3,
    intent: RecordBundleIntent,
    recovered_transactions: Sequence[str],
) -> McpBundleCommitResult:
    """Apply one already-planned bundle while the caller holds the workspace lock."""
    transaction_hash = apply_durable_plan_locked(context, journal, plan, _bundle_checkpoint)
    return McpBundleCommitResult(
        plan.transaction_id,
        transaction_hash,
        recovered_transactions,
        False,
        _changes_from_intent(intent),
    )


def commit_mcp_record_bundle(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: RecordBundleCommand,
    *,
    request_fingerprint: str | None = None,
    preflight: Callable[[AsgsApplication], None] | None = None,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Recover, replay, or atomically commit one MCP record bundle under the shared lock.

    Ordinary record bundles use their own canonical command fingerprint.  A
    higher-level action may instead supply a semantic fingerprint plus a live
    preflight callback as one inseparable pair: durable evidence is checked
    first, and the callback runs only for a new action after the shared write
    lock has been obtained.  This prevents a stale outer snapshot from
    changing the meaning of an otherwise identical raw record bundle.
    """
    command = _rebuild_bundle_command(command)
    if (request_fingerprint is None) != (preflight is None):
        raise ValueError("request_fingerprint and preflight must be supplied together")
    if request_fingerprint is None:
        request_fingerprint = fingerprint_record_bundle(command)
    else:
        McpTransactionContextV3(
            request_id=command.request_id,
            workspace_id=str(command.workspace_id),
            branch="validation",
            base_commit="validation",
            engine_version="validation",
            schema_revision=1,
            request_fingerprint=request_fingerprint,
            command_name=command.command_name,
        )
    workspace = require_catalog_workspace(context, catalog, command.workspace_id)
    transaction_id = derive_mcp_transaction_id(command.workspace_id, command.request_id)
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"

    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        journal = TransactionJournal(context.state_root)
        preflight_durable_topology(context)
        recovery = _recover_locked(context, journal, excluded_transaction_id=transaction_id)
        topology = preflight_durable_topology(context)
        decision = inspect_mcp_bundle_transaction_evidence(
            context,
            topology.groups.get(transaction_id),
            command,
            transaction_id,
            request_fingerprint,
        )
        replay = resolve_requested_bundle_evidence(decision, recovery.committed_transactions)
        if replay is not None:
            return replay

        opened = AsgsApplication.open(context.root)
        if preflight is not None:
            preflight(opened)
        intent = plan_record_bundle(opened, command)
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
        final_decision = inspect_mcp_bundle_transaction_evidence(
            context,
            final_topology.groups.get(transaction_id),
            command,
            transaction_id,
            request_fingerprint,
        )
        resolved = resolve_requested_bundle_evidence(
            final_decision, recovery.committed_transactions
        )
        if resolved is not None:
            return resolved
        return _apply_new_bundle_plan_locked(
            context,
            journal,
            plan,
            intent,
            recovery.committed_transactions,
        )


def _resolve_semantic_bundle_command(
    action: SemanticBundleAction,
    opened: AsgsApplication,
) -> RecordBundleCommand:
    """Resolve a new semantic action and retain its closed outer identity."""
    command = action.resolve_bundle(opened)
    command = _rebuild_bundle_command(command)
    if (
        command.workspace_id != action.workspace_id
        or command.request_id != action.request_id
        or command.command_name != action.command_name
    ):
        raise ValueError("semantic action resolver returned a mismatched bundle identity")
    return command


def commit_mcp_semantic_bundle_action(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    action: SemanticBundleAction,
    *,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Commit one closed semantic action without opening state before replay wins.

    The fixed lock-held sequence is intentionally separate from
    :func:`commit_mcp_record_bundle`: recovery and durable replay use the
    semantic action's authenticated historical matcher first; a Registry is
    opened only when no matching transaction exists.  Keeping this path
    distinct prevents a future caller from accidentally turning an arbitrary
    raw bundle into a pre-state-free semantic action.
    """
    if type(action) is not SemanticBundleAction:
        raise TypeError("action must be an exact SemanticBundleAction")
    workspace = require_catalog_workspace(context, catalog, action.workspace_id)
    transaction_id = derive_mcp_transaction_id(action.workspace_id, action.request_id)
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"

    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        journal = TransactionJournal(context.state_root)
        preflight_durable_topology(context)
        recovery = _recover_locked(context, journal, excluded_transaction_id=transaction_id)
        topology = preflight_durable_topology(context)
        decision = inspect_mcp_semantic_bundle_action_evidence(
            context,
            topology.groups.get(transaction_id),
            workspace_id=action.workspace_id,
            request_id=action.request_id,
            command_name=action.command_name,
            request_fingerprint=action.request_fingerprint,
            transaction_id=transaction_id,
            historical_matcher=action.historical_matcher,
        )
        replay = resolve_requested_bundle_evidence(decision, recovery.committed_transactions)
        if replay is not None:
            return replay

        opened = AsgsApplication.open(context.root)
        command = _resolve_semantic_bundle_command(action, opened)
        intent = plan_record_bundle(opened, command)
        plan = build_bundle_plan_from_workspace(
            workspace,
            opened.context,
            opened.registry,
            command,
            intent,
            request_fingerprint=action.request_fingerprint,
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
            workspace_id=action.workspace_id,
            request_id=action.request_id,
            command_name=action.command_name,
            request_fingerprint=action.request_fingerprint,
            transaction_id=transaction_id,
            historical_matcher=action.historical_matcher,
        )
        resolved = resolve_requested_bundle_evidence(
            final_decision, recovery.committed_transactions
        )
        if resolved is not None:
            return resolved
        return _apply_new_bundle_plan_locked(
            context,
            journal,
            plan,
            intent,
            recovery.committed_transactions,
        )


__all__ = [
    "McpBundleCommitResult",
    "SemanticBundleAction",
    "commit_mcp_record_bundle",
    "commit_mcp_semantic_bundle_action",
]
