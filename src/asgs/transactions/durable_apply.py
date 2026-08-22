"""Apply one already-validated durable plan while its caller holds the write lock."""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.transactions._mutation_io import (
    TargetState,
    apply_mutation,
    classify_mutation,
    cleanup_mutation_artifact,
    stage_mutation_artifact,
)
from asgs.transactions.journal import TransactionJournal
from asgs.transactions.mcp_models import DurablePlan


class DurableApplyBoundary(str, Enum):
    """Stable internal boundaries shared by durable writer adapters."""

    AFTER_PREPARED = "after_prepared"
    AFTER_MUTATION = "after_mutation"
    AFTER_TARGETS_APPLIED = "after_targets_applied"
    AFTER_COMMITTED = "after_committed"


def _revision_conflict(transaction_id: str, repo_path: str) -> AsgsError:
    return AsgsError(
        ErrorCode.REVISION_CONFLICT,
        "Transaction target does not match its planned before bytes.",
        details={"transaction_id": transaction_id, "repo_path": repo_path},
    )


def apply_durable_plan_locked(
    context: ProjectContext,
    journal: TransactionJournal,
    plan: DurablePlan,
    checkpoint: Callable[[DurableApplyBoundary], None],
) -> str:
    """Apply ``plan`` after the caller performs locking, recovery, and replay checks."""
    mutations = tuple(sorted(plan.mutations, key=lambda mutation: mutation.repo_path))
    for mutation in mutations:
        state = classify_mutation(context.root, mutation, plan.transaction_id)
        if state is not TargetState.BEFORE:
            raise _revision_conflict(plan.transaction_id, mutation.repo_path)

    journal.prepare(plan)
    checkpoint(DurableApplyBoundary.AFTER_PREPARED)
    for mutation in mutations:
        stage_mutation_artifact(context.root, mutation, plan.transaction_id)
    for mutation in mutations:
        apply_mutation(context.root, mutation, plan.transaction_id)
        checkpoint(DurableApplyBoundary.AFTER_MUTATION)
    checkpoint(DurableApplyBoundary.AFTER_TARGETS_APPLIED)
    attestation = journal.attest(plan.transaction_id)
    journal.mark_committed(plan.transaction_id, attestation.transaction_hash)
    checkpoint(DurableApplyBoundary.AFTER_COMMITTED)
    for mutation in mutations:
        cleanup_mutation_artifact(context.root, mutation, plan.transaction_id)
    journal.cleanup_committed(plan.transaction_id)
    return attestation.transaction_hash
