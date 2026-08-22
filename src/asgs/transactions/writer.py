"""Durable local commits for immutable transaction plans."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.transactions._mutation_io import _resolved_target_key
from asgs.transactions.durable_apply import (
    DurableApplyBoundary,
    apply_durable_plan_locked,
)
from asgs.transactions.journal import (
    JournalState,
    TransactionJournal,
    _validated_transaction_id,
    durable_plan_document,
    durable_plan_from_document,
)
from asgs.transactions.locking import WorkspaceWriteLock
from asgs.transactions.mcp_models import DurablePlan
from asgs.transactions.models import TransactionPlan
from asgs.transactions.recovery import _recover_locked


@dataclass(frozen=True)
class TransactionResult:
    """The stable result of committing one transaction plan."""

    transaction_id: str
    transaction_hash: str
    recovered_transactions: tuple[str, ...]
    idempotent: bool


class _CommitBoundary(str, Enum):
    """Private business boundaries used only by process-crash tests."""

    AFTER_PREPARED = "after_prepared"
    AFTER_MUTATION = "after_mutation"
    AFTER_TARGETS_APPLIED = "after_targets_applied"
    AFTER_COMMITTED = "after_committed"


def _checkpoint(boundary: _CommitBoundary) -> None:
    """Mark a private commit boundary without altering normal production behavior."""
    del boundary


def _writer_checkpoint(boundary: DurableApplyBoundary) -> None:
    """Map shared apply boundaries through the historical writer test seam."""
    _checkpoint(_CommitBoundary(boundary.value))


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _same_or_descendant(candidate: str, root: str) -> bool:
    return candidate == root or candidate.startswith(root.rstrip(os.sep) + os.sep)


def _control_namespace_error(transaction_id: str, repo_path: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REPO_PATH,
        "Transaction plan targets a control namespace.",
        details={"transaction_id": transaction_id, "repo_path": repo_path},
    )


def _validated_plan(context: ProjectContext, plan: DurablePlan) -> DurablePlan:
    """Reparse and validate all caller data before locking or recovery."""
    validated = durable_plan_from_document(durable_plan_document(plan))
    _validated_transaction_id(validated.transaction_id)

    paths = tuple(mutation.repo_path for mutation in validated.mutations)
    targets = tuple(
        (repo_path, _resolved_target_key(context.root, repo_path)) for repo_path in paths
    )
    if len({target_key for _, target_key in targets}) != len(targets):
        raise ValueError("transaction plan contains duplicate mutation repo_path values")

    state_prefix = context.state_root.relative_to(context.root).as_posix()
    resolved_state = (context.root / state_prefix).resolve()
    state_key = _path_key(resolved_state)
    control_keys = tuple(
        _path_key((resolved_state / category).resolve()) for category in ("tmp", "transactions")
    )
    for repo_path, target_key in targets:
        if target_key == state_key or any(
            _same_or_descendant(target_key, control_key) for control_key in control_keys
        ):
            raise _control_namespace_error(validated.transaction_id, repo_path)
    return validated


def _request_id_reused(transaction_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.REQUEST_ID_REUSED,
        "Transaction request ID is already bound to a different durable plan.",
        details={"transaction_id": transaction_id},
    )


def _recovery_required(transaction_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.RECOVERY_REQUIRED,
        "Transaction request is not durably committed.",
        details={"transaction_id": transaction_id},
    )


def _quarantined_overlap(
    transaction_id: str, conflicting_transaction_id: str, repo_path: str
) -> AsgsError:
    return AsgsError(
        ErrorCode.RECOVERY_REQUIRED,
        "A quarantined transaction overlaps the requested plan.",
        details={
            "transaction_id": transaction_id,
            "conflicting_transaction_id": conflicting_transaction_id,
            "repo_path": repo_path,
        },
    )


def _ensure_quarantined_transactions_do_not_overlap(
    context: ProjectContext,
    journal: TransactionJournal,
    plan: DurablePlan,
    quarantined_transaction_ids: tuple[str, ...],
) -> None:
    new_paths = {
        _resolved_target_key(context.root, mutation.repo_path): mutation.repo_path
        for mutation in plan.mutations
    }
    for transaction_id in quarantined_transaction_ids:
        if transaction_id == plan.transaction_id:
            continue
        entry = journal.load(transaction_id)
        for mutation in sorted(entry.plan.mutations, key=lambda item: item.repo_path):
            repo_path = new_paths.get(_resolved_target_key(context.root, mutation.repo_path))
            if repo_path is not None:
                raise _quarantined_overlap(plan.transaction_id, transaction_id, repo_path)


class TransactionWriter:
    """Commit one exact transaction plan under the workspace write lock."""

    def __init__(self, context: ProjectContext, *, lock_timeout: float = 5.0) -> None:
        self._context = context
        self._lock_timeout = lock_timeout

    def commit(self, plan: DurablePlan) -> TransactionResult:
        validated = _validated_plan(self._context, plan)
        journal = TransactionJournal(self._context.state_root)
        lock_path = self._context.state_root / "tmp" / "locks" / "write.lock"

        with WorkspaceWriteLock(lock_path, timeout=self._lock_timeout):
            recovery = _recover_locked(self._context, journal)
            _ensure_quarantined_transactions_do_not_overlap(
                self._context,
                journal,
                validated,
                recovery.quarantined_transactions,
            )
            existing = journal.try_load(validated.transaction_id)
            if existing is not None:
                if existing.plan != validated:
                    raise _request_id_reused(validated.transaction_id)
                if (
                    existing.state is not JournalState.COMMITTED
                    or existing.transaction_hash is None
                ):
                    raise _recovery_required(validated.transaction_id)
                return TransactionResult(
                    transaction_id=validated.transaction_id,
                    transaction_hash=existing.transaction_hash,
                    recovered_transactions=recovery.committed_transactions,
                    idempotent=True,
                )

            transaction_hash = apply_durable_plan_locked(
                self._context,
                journal,
                validated,
                _writer_checkpoint,
            )
            return TransactionResult(
                transaction_id=validated.transaction_id,
                transaction_hash=transaction_hash,
                recovered_transactions=recovery.committed_transactions,
                idempotent=False,
            )


def commit_transaction(
    context: ProjectContext, plan: TransactionPlan, *, lock_timeout: float = 5.0
) -> TransactionResult:
    """Commit one plan through a short-lived transaction writer."""
    return TransactionWriter(context, lock_timeout=lock_timeout).commit(plan)


__all__ = ["TransactionResult", "TransactionWriter", "commit_transaction"]
