"""Per-Plan atomic migration planner.

Phase 1D migrates one legacy Plan (its ``plan`` record, its ``planstage``
records, and the ``task`` records owned by those stages) into the core static
planning schema in one durable v3 bundle.  The planner deliberately does **not**
go through the generic :func:`asgs.commands.bundle.plan_record_bundle` because
that planner's ``_require_unique_record_ids`` forbids a delete and a create of
the same business ID in one bundle.  Migration instead builds the raw
``FileMutation`` set directly and hands it to the durable layer, so the
"delete old lowercase file, create new canonical core file" transition is
atomically persisted under the shared workspace write lock.

The durable bundle is reusable: committed v3 evidence is replayed
idempotently from its immutable mutations, without opening current workspace
state, so a repeated request returns the original result without bumping any
revision.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import files
from typing import Literal
from uuid import UUID

import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head
from asgs.core_records.validation import validate_core_final_record_set
from asgs.errors import AsgsError, ErrorCode
from asgs.migration.mapping import canonical_migration_path, project_legacy_record_to_core
from asgs.project import ProjectContext
from asgs.records import LoadedRecord, RecordSet
from asgs.records.canonical import canonical_record_bytes
from asgs.records.meta import migration_missing_fields, with_migrated_meta
from asgs.schema.models import Registry
from asgs.schema.registry import load_registry_bytes
from asgs.transactions.bundle_evidence import (
    BundleEvidenceCommittedMatch,
    BundleEvidenceInspection,
    DurableRecordChange,
    EvidenceAbsent,
    EvidenceRecoveryRequired,
    EvidenceRequestReused,
    McpBundleDurableEvidence,
    durable_change_from_intent_data,
)
from asgs.transactions.bundle_writer import (
    McpBundleCommitResult,
    resolve_requested_bundle_evidence,
)
from asgs.transactions.durable_apply import (
    DurableApplyBoundary,
    apply_durable_plan_locked,
)
from asgs.transactions.evidence import decode_historical_record, read_requested_artifacts
from asgs.transactions.hashing import blob_hash, semantic_hash
from asgs.transactions.journal import JournalState, TransactionJournal
from asgs.transactions.locking import WorkspaceWriteLock
from asgs.transactions.mcp_models import (
    McpTransactionContextV3,
    McpTransactionPlanV3,
    derive_mcp_transaction_id,
)
from asgs.transactions.mcp_writer import require_catalog_workspace
from asgs.transactions.models import FileMutation
from asgs.transactions.preflight import DurableArtifactGroup, preflight_durable_topology
from asgs.transactions.recovery import _recover_locked
from asgs.transactions.writer import _ensure_quarantined_transactions_do_not_overlap
from asgs.workspaces import Workspace, WorkspaceCatalog


_MIGRATE_COMMAND_NAME = "asgs_migrate_plan"
_MIGRATE_FINGERPRINT_SCHEMA = "asgs-record-migration-action/v1"
_MIGRATION_NOTE = "migrated from legacy lowercase record"


@dataclass(frozen=True)
class MigratePlanCommand:
    """A closed semantic action: migrate one entire legacy Plan atomically."""

    workspace_id: UUID
    request_id: str
    plan_id: str

    def __post_init__(self) -> None:
        if type(self.workspace_id) is not UUID:
            raise TypeError("migrate plan command workspace_id must be an exact UUID")
        if type(self.request_id) is not str or not self.request_id:
            raise TypeError("migrate plan command request_id must be a non-empty string")
        if type(self.plan_id) is not str or not self.plan_id:
            raise TypeError("migrate plan command plan_id must be a non-empty string")


def _migration_checkpoint(boundary: DurableApplyBoundary) -> None:
    """Test seam for process termination at durable v3 boundaries."""
    del boundary


def _core_registry() -> Registry:
    """Load the canonical core static-planning registry from the package template."""
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _migration_registry(opened: AsgsApplication) -> Registry:
    """Return a core registry that can project and validate migrated records.

    A project already on the core schema declares the transitional
    ``legacy-incomplete`` schemas that migrated records use.  A v1 project must
    be projected through the packaged core template instead.
    """
    registry = opened.registry
    if registry.format_version == 2 and all(
        core_type in registry.record_types for core_type in ("Plan", "PlanStage", "Task")
    ):
        return registry
    return _core_registry()


def _migration_fingerprint(command: MigratePlanCommand) -> str:
    """Bind durable idempotency to the complete typed migration command."""
    return semantic_hash(
        {
            "schema": _MIGRATE_FINGERPRINT_SCHEMA,
            "workspace_id": str(command.workspace_id),
            "request_id": command.request_id,
            "plan_id": command.plan_id,
        }
    )


def _plan_context(
    workspace: Workspace,
    context: ProjectContext,
    command: MigratePlanCommand,
    request_fingerprint: str,
) -> McpTransactionContextV3:
    return McpTransactionContextV3(
        request_id=command.request_id,
        workspace_id=str(command.workspace_id),
        branch=workspace.branch,
        base_commit=git_head(context),
        engine_version=context.manifest.engine_version,
        schema_revision=context.manifest.registry_revision,
        request_fingerprint=request_fingerprint,
        command_name=_MIGRATE_COMMAND_NAME,
    )


def _mutation_bytes(mutation: FileMutation, *, after: bool) -> bytes:
    encoded = mutation.after_bytes_b64 if after else mutation.before_bytes_b64
    expected_hash = mutation.after_blob_hash if after else mutation.before_blob_hash
    if encoded is None or expected_hash is None:
        raise ValueError("migration mutation side is incomplete")
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeError, binascii.Error, ValueError) as error:
        raise ValueError("migration mutation base64 is invalid") from error
    if blob_hash(raw) != expected_hash:
        raise ValueError("migration mutation blob hash does not match")
    return raw


def _changes_from_plan_mutations(
    mutations: Sequence[FileMutation],
) -> tuple[DurableRecordChange, ...]:
    """Reconstruct the ordered durable reply directly from immutable mutations."""
    changes: list[DurableRecordChange] = []
    for mutation in mutations:
        create = mutation.before_bytes_b64 is None and mutation.after_bytes_b64 is not None
        delete = mutation.before_bytes_b64 is not None and mutation.after_bytes_b64 is None
        if create:
            raw = _mutation_bytes(mutation, after=True)
            record = decode_historical_record(raw, mutation.repo_path, state="present")
            changes.append(
                durable_change_from_intent_data(
                    "create",
                    record.record_id,
                    record.record_type,
                    record.revision,
                    "present",
                    record.data,
                )
            )
            continue
        if delete:
            raw = _mutation_bytes(mutation, after=False)
            record = decode_historical_record(raw, mutation.repo_path, state="deleted")
            changes.append(
                durable_change_from_intent_data(
                    "delete",
                    record.record_id,
                    record.record_type,
                    record.revision,
                    "deleted",
                    record.data,
                )
            )
            continue
        raise ValueError("migration plan requires only create and delete mutations")
    return tuple(changes)


def _inspect_migration_evidence(
    context: ProjectContext,
    group: DurableArtifactGroup | None,
    command: MigratePlanCommand,
    transaction_id: str,
    request_fingerprint: str,
) -> BundleEvidenceInspection:
    """Return one closed replay decision for a finished migration transaction."""
    if group is None:
        return EvidenceAbsent()
    try:
        observed = read_requested_artifacts(context, group, transaction_id)
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        return EvidenceRecoveryRequired(transaction_id)
    plan = observed.plan
    if type(plan) is not McpTransactionPlanV3:
        return EvidenceRequestReused(transaction_id)
    if (
        plan.context.request_id != command.request_id
        or plan.context.workspace_id != str(command.workspace_id)
        or plan.context.command_name != _MIGRATE_COMMAND_NAME
        or plan.context.request_fingerprint != request_fingerprint
    ):
        return EvidenceRequestReused(transaction_id)
    if observed.state is not JournalState.COMMITTED:
        return EvidenceRecoveryRequired(transaction_id)
    try:
        if observed.transaction_hash is None:
            raise ValueError("committed migration evidence is incomplete")
        changes = _changes_from_plan_mutations(plan.mutations)
        evidence = McpBundleDurableEvidence(transaction_id, observed.transaction_hash, changes)
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        return EvidenceRecoveryRequired(transaction_id)
    return BundleEvidenceCommittedMatch(evidence)


def _collect_legacy_plan_records(opened: AsgsApplication, plan_id: str) -> tuple[LoadedRecord, ...]:
    """Return the legacy lowercase records owned by one Plan, in stable order."""
    plan = opened.records.by_id.get(plan_id)
    if plan is None:
        raise AsgsError(
            ErrorCode.RECORD_NOT_FOUND,
            "Legacy plan record not found.",
            details={"plan_id": plan_id},
        )
    if plan.type == "Plan":
        raise AsgsError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "Plan is already migrated to core records.",
            details={"plan_id": plan_id, "reason": "already_migrated"},
        )
    if plan.type != "plan":
        raise AsgsError(
            ErrorCode.INVALID_RECORD,
            "Requested record is not a migratable legacy plan.",
            details={"plan_id": plan_id, "type": plan.type},
        )
    stages = tuple(
        sorted(
            (
                record
                for record in opened.records.by_id.values()
                if record.type == "planstage" and record.data.get("plan_id") == plan_id
            ),
            key=lambda record: record.record_id,
        )
    )
    stage_ids = {record.record_id for record in stages}
    tasks = tuple(
        sorted(
            (
                record
                for record in opened.records.by_id.values()
                if record.type == "task" and record.data.get("stage_id") in stage_ids
            ),
            key=lambda record: record.record_id,
        )
    )
    return (plan,) + stages + tasks


def _delete_mutation(record: LoadedRecord) -> FileMutation:
    return FileMutation(
        repo_path=record.repo_path,
        before_blob_hash=blob_hash(record.raw_bytes),
        after_blob_hash=None,
        before_bytes_b64=base64.b64encode(record.raw_bytes).decode("ascii"),
        after_bytes_b64=None,
    )


def _create_mutation(repo_path: str, after_bytes: bytes) -> FileMutation:
    return FileMutation(
        repo_path=repo_path,
        before_blob_hash=None,
        after_blob_hash=blob_hash(after_bytes),
        before_bytes_b64=None,
        after_bytes_b64=base64.b64encode(after_bytes).decode("ascii"),
    )


def _projected_migrated_record(
    legacy: LoadedRecord,
    core_registry: Registry,
    transaction_id: str,
    state_root: str,
) -> tuple[str, LoadedRecord]:
    """Project one legacy record onto its core record with migrated metadata."""
    core_type, core_data = project_legacy_record_to_core(legacy, core_registry)
    core_record_type = core_registry.record_types[core_type]
    missing = migration_missing_fields(core_data, core_record_type, core_registry)
    migration_state: Literal["complete", "legacy_incomplete"]
    notes: tuple[str, ...]
    schema_version: str
    if missing:
        schema_version = f"asgs-record/{core_type}/legacy-incomplete/v0"
        migration_state = "legacy_incomplete"
        notes = (_MIGRATION_NOTE,)
    else:
        current_schema = core_record_type.current_schema
        if current_schema is None:
            raise ValueError(f"core record type {core_type!r} has no current schema")
        schema_version = current_schema
        migration_state = "complete"
        notes = ()
    migrated_data = with_migrated_meta(
        core_data,
        1,
        transaction_id,
        schema_version=schema_version,
        migration_state=migration_state,
        missing_fields=missing,
        migration_notes=notes,
    )
    repo_path = canonical_migration_path(state_root, core_type, legacy.record_id, migrated_data)
    after_bytes = canonical_record_bytes(core_type, migrated_data, core_registry)
    record = LoadedRecord(legacy.record_id, core_type, repo_path, migrated_data, after_bytes)
    return repo_path, record


def _requirement_core_record(legacy: LoadedRecord, core_registry: Registry) -> LoadedRecord:
    """Project a legacy Requirement record onto its core type for final-set checks."""
    core_type = "Requirement"
    core_record_type = core_registry.record_types[core_type]
    core_fields = set(core_record_type.required) | set(core_record_type.optional)
    projected: dict[str, object] = {}
    for key, value in legacy.data.items():
        if key == "_meta":
            continue
        if key in core_fields:
            projected[key] = value
    projected["type"] = core_type
    return LoadedRecord(legacy.record_id, core_type, legacy.repo_path, projected, legacy.raw_bytes)


def _migration_final_record_set(
    opened: AsgsApplication,
    migrated_records: Sequence[LoadedRecord],
    core_registry: Registry,
) -> RecordSet:
    """Build the migration's final RecordSet for post-state core validation."""
    by_id: dict[str, LoadedRecord] = {record.record_id: record for record in migrated_records}
    plan = next((record for record in migrated_records if record.type == "Plan"), None)
    if plan is not None:
        requirement_ids = plan.data.get("requirement_ids", ())
        if not isinstance(requirement_ids, (list, tuple)):
            requirement_ids = ()
        for requirement_id in requirement_ids:
            if type(requirement_id) is not str:
                continue
            source = opened.records.by_id.get(requirement_id)
            if source is None:
                continue
            if source.type == "Requirement":
                by_id[requirement_id] = source
            else:
                by_id[requirement_id] = _requirement_core_record(source, core_registry)
    return RecordSet(by_id)


def _build_migration_plan(
    opened: AsgsApplication,
    workspace: Workspace,
    command: MigratePlanCommand,
    transaction_id: str,
    request_fingerprint: str,
) -> McpTransactionPlanV3:
    """Plan the whole-Plan migration once against the opened legacy snapshot."""
    core_registry = _migration_registry(opened)
    state_root = opened.context.state_root.relative_to(opened.context.root).as_posix()
    legacy_records = _collect_legacy_plan_records(opened, command.plan_id)
    mutations: list[FileMutation] = []
    migrated_records: list[LoadedRecord] = []
    for legacy in legacy_records:
        mutations.append(_delete_mutation(legacy))
        repo_path, migrated = _projected_migrated_record(
            legacy, core_registry, transaction_id, state_root
        )
        mutations.append(_create_mutation(repo_path, migrated.raw_bytes))
        migrated_records.append(migrated)

    final_records = _migration_final_record_set(opened, migrated_records, core_registry)
    validate_core_final_record_set(
        final_records,
        core_registry,
        changed_record_ids=frozenset(record.record_id for record in migrated_records),
    )

    create_path_policies: tuple[Literal["strict_core"] | None, ...] = tuple(
        "strict_core" if mutation.before_bytes_b64 is None else None for mutation in mutations
    )
    return McpTransactionPlanV3(
        transaction_id=transaction_id,
        context=_plan_context(workspace, opened.context, command, request_fingerprint),
        mutations=tuple(mutations),
        create_path_policies=create_path_policies,
    )


def _apply_migration_plan(
    context: ProjectContext,
    journal: TransactionJournal,
    plan: McpTransactionPlanV3,
    recovered_transactions: Sequence[str],
) -> McpBundleCommitResult:
    """Apply one already-planned migration while the caller holds the workspace lock."""
    transaction_hash = apply_durable_plan_locked(
        context,
        journal,
        plan,
        _migration_checkpoint,
    )
    return McpBundleCommitResult(
        plan.transaction_id,
        transaction_hash,
        recovered_transactions,
        False,
        _changes_from_plan_mutations(plan.mutations),
    )


def migrate_plan(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: MigratePlanCommand,
    *,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Recover, replay, or atomically migrate one legacy Plan under the shared lock.

    The fixed lock-held sequence mirrors :func:`commit_mcp_semantic_bundle_action`:
    durable replay via immutable v3 evidence is checked first, and a Registry is
    opened only when no matching transaction exists.  The raw file mutations are
    then built directly (never through the generic bundle planner) and durably
    applied.
    """
    if type(command) is not MigratePlanCommand:
        raise TypeError("command must be an exact MigratePlanCommand")
    workspace = require_catalog_workspace(context, catalog, command.workspace_id)
    transaction_id = derive_mcp_transaction_id(command.workspace_id, command.request_id)
    request_fingerprint = _migration_fingerprint(command)
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"

    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        journal = TransactionJournal(context.state_root)
        preflight_durable_topology(context)
        recovery = _recover_locked(context, journal, excluded_transaction_id=transaction_id)
        topology = preflight_durable_topology(context)
        decision = _inspect_migration_evidence(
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
        plan = _build_migration_plan(
            opened, workspace, command, transaction_id, request_fingerprint
        )
        _ensure_quarantined_transactions_do_not_overlap(
            context,
            journal,
            plan,
            recovery.quarantined_transactions,
        )
        final_topology = preflight_durable_topology(context)
        final_decision = _inspect_migration_evidence(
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
        return _apply_migration_plan(context, journal, plan, recovery.committed_transactions)


__all__ = [
    "MigratePlanCommand",
    "migrate_plan",
]
