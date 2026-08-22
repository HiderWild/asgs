"""Recovery of prepared local transaction journals."""

from __future__ import annotations

from dataclasses import dataclass

import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.transactions._mutation_io import (
    TargetState,
    _resolved_target_key,
    apply_mutation,
    classify_mutation,
    cleanup_mutation_artifact,
)
from asgs.transactions.journal import JournalEntry, JournalState, TransactionJournal
from asgs.transactions.locking import WorkspaceWriteLock
from asgs.transactions.preflight import preflight_durable_topology


_UNKNOWN_TARGET_REASON = "Transaction target is not at its planned before or after bytes."


@dataclass(frozen=True)
class RecoveryResult:
    """The stable outcome of processing all pending transaction evidence."""

    committed_transactions: tuple[str, ...]
    cleaned_transactions: tuple[str, ...]
    quarantined_transactions: tuple[str, ...]


def _invalid_pending_evidence(transaction_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.RECOVERY_REQUIRED,
        "Pending transaction evidence is invalid.",
        details={"transaction_id": transaction_id},
    )


def _load_pending_entries(journal: TransactionJournal) -> list[tuple[str, JournalEntry]]:
    entries: list[tuple[str, JournalEntry]] = []
    for transaction_id in journal.pending_transaction_ids():
        try:
            entries.append((transaction_id, journal.load(transaction_id)))
        except AsgsError:
            raise
        except (OSError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
            raise _invalid_pending_evidence(transaction_id) from None
    return entries


def _ensure_pending_paths_do_not_overlap(
    context: ProjectContext, entries: list[tuple[str, JournalEntry]]
) -> None:
    owners: dict[str, list[tuple[str, str]]] = {}
    for transaction_id, entry in entries:
        if entry.state not in {JournalState.PREPARED, JournalState.QUARANTINED}:
            continue
        for mutation in entry.plan.mutations:
            key = _resolved_target_key(context.root, mutation.repo_path)
            owners.setdefault(key, []).append((transaction_id, mutation.repo_path))

    for key in sorted(owners):
        entries_for_target = owners[key]
        if len(entries_for_target) > 1:
            transaction_ids = tuple(sorted(item[0] for item in entries_for_target))
            repo_path = sorted(item[1] for item in entries_for_target)[0]
            raise AsgsError(
                ErrorCode.RECOVERY_REQUIRED,
                "Prepared transactions overlap on a repository path.",
                details={"repo_path": repo_path, "transaction_ids": transaction_ids},
            )


def _cleanup_artifacts(context: ProjectContext, entry: JournalEntry) -> None:
    for mutation in sorted(entry.plan.mutations, key=lambda item: item.repo_path):
        cleanup_mutation_artifact(context.root, mutation, entry.plan.transaction_id)


def _recover_validated_entries_locked(
    context: ProjectContext,
    journal: TransactionJournal,
    entries: list[tuple[str, JournalEntry]],
) -> RecoveryResult:
    """Recover caller-selected pending evidence while the workspace lock is held."""
    committed: list[str] = []
    cleaned: list[str] = []
    quarantined: list[str] = []

    for transaction_id, entry in entries:
        if entry.state is JournalState.QUARANTINED:
            quarantined.append(transaction_id)
            continue

        if entry.state is JournalState.COMMITTED:
            _cleanup_artifacts(context, entry)
            journal.cleanup_committed(transaction_id)
            cleaned.append(transaction_id)
            continue

        states = tuple(
            classify_mutation(context.root, mutation, transaction_id)
            for mutation in entry.plan.mutations
        )
        if TargetState.UNKNOWN in states:
            journal.mark_quarantined(transaction_id, _UNKNOWN_TARGET_REASON)
            quarantined.append(transaction_id)
            continue

        for mutation in sorted(entry.plan.mutations, key=lambda item: item.repo_path):
            apply_mutation(context.root, mutation, transaction_id)
        attestation = journal.attest(transaction_id)
        journal.mark_committed(transaction_id, attestation.transaction_hash)
        _cleanup_artifacts(context, entry)
        journal.cleanup_committed(transaction_id)
        committed.append(transaction_id)

    return RecoveryResult(tuple(committed), tuple(cleaned), tuple(quarantined))


def _recover_locked(
    context: ProjectContext,
    journal: TransactionJournal,
    *,
    excluded_transaction_id: str | None = None,
) -> RecoveryResult:
    """Recover all pending journals while the workspace write lock is held."""
    preflight_durable_topology(context)
    entries = _load_pending_entries(journal)
    _ensure_pending_paths_do_not_overlap(context, entries)
    if excluded_transaction_id is not None:
        entries = [
            (transaction_id, entry)
            for transaction_id, entry in entries
            if transaction_id != excluded_transaction_id
        ]
    return _recover_validated_entries_locked(context, journal, entries)


def recover_transactions(context: ProjectContext, *, lock_timeout: float = 5.0) -> RecoveryResult:
    """Recover all pending transaction journals under the workspace write lock."""
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"
    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        return _recover_locked(context, TransactionJournal(context.state_root))


__all__ = ["RecoveryResult", "recover_transactions"]
