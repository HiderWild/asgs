"""Per-item legacy ``test_case`` preview and conversion (Phase 3A Task 6).

Phase 3A migrates one legacy lowercase ``test_case`` record onto the core
static schema in one durable bundle, following the fixed conversion mapping
(plan §2.4): ``level == "module"`` becomes a ``ModuleTestCase`` and
``level in {"product", "user_journey"}`` becomes a ``UserJourneyTestCase``.
The conversion is explicit and per item (``asgs_migrate_test_case``); the
generic per-plan migration path never auto-migrates ``test_case`` records
(``mapping.LEGACY_FAMILIES`` supplies the one-to-two family used only here).

Preview is strictly read-only: it lists every lowercase ``test_case`` record
with its verdict and the reason when a record is not convertible, without
touching the repository.  Convert reuses the Phase 1D durable bundle shape
from :mod:`asgs.migration.planner`: one delete mutation for the legacy
lowercase file plus one create mutation for the core record at its canonical
path (migration metadata via ``with_migrated_meta``), applied under the
shared workspace write lock, with idempotent fingerprint replay.

Note on statuses: §2.4 maps a legacy status other than ``active``/``retired``
to ``provisional``, but the core ``definition_status`` enum declares only
``active`` and ``retired``.  Writing ``provisional`` would produce a record
the registry cannot read, so such records are reported as unmappable
(``unmappable_fields`` / ``status``) instead of being converted.

Note on empty list fields: §2.4 defaults ``setup``, ``fixtures``, ``cleanup``,
and ``required_evidence_kinds`` to empty lists, but the core schema declares
them non-empty (``nonempty_text_list`` / ``nonempty_evidence_kind_list``), so
empty lists cannot be written.  The legacy v1 record carries no such content,
so those fields are omitted from the projection and the conversion lands in
the Phase 1D ``legacy_incomplete`` state with the omitted fields listed as
missing (readable, but frozen until a later completion transaction fills
them).  Journey steps keep the fixed evidence kind ``backend_effect`` because
the step observes exactly ``expected_backend_effect`` and the schema forbids
empty step evidence kinds.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head
from asgs.core_records.validation import validate_core_final_record_set
from asgs.errors import AsgsError, ErrorCode
from asgs.migration.mapping import canonical_migration_path, legacy_family_core_types
from asgs.migration.planner import (
    _apply_migration_plan,
    _changes_from_plan_mutations,
    _create_mutation,
    _delete_mutation,
    _migration_registry,
)
from asgs.project import ProjectContext
from asgs.records import LoadedRecord, RecordSet
from asgs.records.canonical import canonical_record_bytes
from asgs.records.meta import migration_missing_fields, with_migrated_meta
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.models import Registry
from asgs.transactions.bundle_evidence import (
    BundleEvidenceCommittedMatch,
    BundleEvidenceInspection,
    DurableRecordChange,
    EvidenceAbsent,
    EvidenceRecoveryRequired,
    EvidenceRequestReused,
    McpBundleDurableEvidence,
)
from asgs.transactions.bundle_writer import (
    McpBundleCommitResult,
    resolve_requested_bundle_evidence,
)
from asgs.transactions.evidence import read_requested_artifacts
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.journal import JournalState, TransactionJournal
from asgs.transactions.locking import WorkspaceWriteLock
from asgs.transactions.mcp_models import (
    McpTransactionContextV3,
    McpTransactionPlanV3,
    derive_mcp_transaction_id,
)
from asgs.transactions.mcp_writer import require_catalog_workspace
from asgs.transactions.preflight import DurableArtifactGroup, preflight_durable_topology
from asgs.transactions.recovery import _recover_locked
from asgs.transactions.writer import _ensure_quarantined_transactions_do_not_overlap
from asgs.workspaces import Workspace, WorkspaceCatalog


_TEST_CASE_MIGRATE_COMMAND_NAME = "asgs_migrate_test_case"
_TEST_CASE_MIGRATE_FINGERPRINT_SCHEMA = "asgs-record-test-case-migration-action/v1"
_MIGRATION_NOTE = "migrated from legacy lowercase record"

# §2.4 fixed level -> core type family.  ``_TEST_CASE_CORE_TYPES`` derives
# from ``mapping.LEGACY_FAMILIES`` so the conversion stays tied to the table.
_MODULE_LEVELS = frozenset({"module"})
_JOURNEY_LEVELS = frozenset({"product", "user_journey"})
_TEST_CASE_CORE_TYPES: frozenset[str] = frozenset(legacy_family_core_types("test_case") or ())

_ACTIVE_STATUS = "active"
_RETIRED_STATUS = "retired"


@dataclass(frozen=True)
class TestCasePreviewItem:
    """One per-item preview verdict for a legacy lowercase ``test_case`` record."""

    legacy_id: str
    level: str | None
    verdict: Literal["module", "journey", "ambiguous"]
    core_type: str | None
    definition_status: str | None
    projected_fields: Mapping[str, object] | None
    invalid_fields: tuple[str, ...]
    reason: str | None


@dataclass(frozen=True)
class TestCasePreviewResult:
    """The read-only per-item preview for every legacy ``test_case`` record."""

    items: tuple[TestCasePreviewItem, ...]
    all_convertible: bool


@dataclass(frozen=True)
class MigrateTestCaseCommand:
    """A closed semantic action: convert one legacy ``test_case`` atomically."""

    workspace_id: UUID
    request_id: str
    test_case_id: str

    def __post_init__(self) -> None:
        if type(self.workspace_id) is not UUID:
            raise TypeError("migrate test_case command workspace_id must be an exact UUID")
        if type(self.request_id) is not str or not self.request_id:
            raise TypeError("migrate test_case command request_id must be a non-empty string")
        if type(self.test_case_id) is not str or not self.test_case_id:
            raise TypeError("migrate test_case command test_case_id must be a non-empty string")


@dataclass(frozen=True)
class TestCaseMigrationResult:
    """The durable outcome of one converted (or exactly replayed) test_case."""

    transaction_id: str
    transaction_hash: str
    idempotent: bool
    test_case_id: str
    core_type: str
    repo_path: str
    changes: tuple[DurableRecordChange, ...]


def _mapped_definition_status(status: object) -> str | None:
    """Map a legacy status onto the core ``definition_status`` enum.

    The core enum declares only ``active`` and ``retired``; any other legacy
    status is unmappable and is reported instead of writing a record the
    schema cannot read.
    """
    if status == _ACTIVE_STATUS:
        return "active"
    if status == _RETIRED_STATUS:
        return "retired"
    return None


def _mappable_list_field(value: object) -> bool:
    """Return whether a legacy list field maps onto a non-empty core list.

    An absent field is mappable (it becomes a ``legacy_incomplete`` hole); a
    present value must be a non-empty list of strings because the core target
    fields are ``nonempty_text_list``.
    """
    if value is None:
        return True
    if not isinstance(value, (list, tuple)):
        return False
    return len(value) > 0 and all(type(item) is str for item in value)


def _test_case_mapping(
    legacy: LoadedRecord,
) -> tuple[Literal["module", "journey", "ambiguous"], str | None, tuple[str, ...]]:
    """Compute the §2.4 verdict, reason, and invalid fields for one record."""
    level = legacy.data.get("level")
    if level == "module":
        verdict: Literal["module", "journey", "ambiguous"] = "module"
    elif level in _JOURNEY_LEVELS:
        verdict = "journey"
    else:
        reason = "level_missing" if type(level) is not str or not level else "level_unknown"
        return "ambiguous", reason, ()

    invalid: list[str] = []
    if _mapped_definition_status(legacy.data.get("status")) is None:
        invalid.append("status")
    if type(legacy.data.get("summary")) is not str:
        invalid.append("summary")
    if verdict == "module":
        if not _mappable_list_field(legacy.data.get("inputs")):
            invalid.append("inputs")
        if not _mappable_list_field(legacy.data.get("expected_outputs")):
            invalid.append("expected_outputs")
        if not _mappable_list_field(legacy.data.get("required_properties")):
            invalid.append("required_properties")
    elif not _mappable_list_field(legacy.data.get("expected_outputs")):
        # A journey step is built per expected output and ``steps`` is a
        # non-empty list, so a journey needs at least one expected output.
        invalid.append("expected_outputs")
    if invalid:
        return verdict, "unmappable_fields", tuple(invalid)
    return verdict, None, ()


def _project_module_test_case(legacy: LoadedRecord, definition_status: str) -> dict[str, object]:
    """Project one module-level test_case onto its ModuleTestCase fields.

    ``setup``, ``fixtures``, ``cleanup``, and ``required_evidence_kinds`` are
    omitted: the core schema requires non-empty lists but the legacy record
    carries no such content, so the converted record is marked
    ``legacy_incomplete`` with those fields listed as missing (see the module
    docstring).
    """
    inputs = legacy.data.get("inputs")
    expected_outputs = legacy.data.get("expected_outputs")
    required_properties = legacy.data.get("required_properties")
    core_data: dict[str, object] = {
        "id": legacy.record_id,
        "type": "ModuleTestCase",
        "summary": legacy.data["summary"],
        "purpose": legacy.data["summary"],
        "definition_status": definition_status,
        "verifies_criterion_ids": [],
        "required_platforms": [],
    }
    module_id = legacy.data.get("module_id")
    if type(module_id) is str:
        core_data["target_module_id"] = module_id
    if isinstance(inputs, (list, tuple)):
        core_data["inputs"] = list(inputs)
    if isinstance(expected_outputs, (list, tuple)):
        core_data["expected_outputs"] = list(expected_outputs)
    if isinstance(required_properties, (list, tuple)):
        core_data["assertions"] = list(required_properties)
    return core_data


def _project_journey_test_case(legacy: LoadedRecord, definition_status: str) -> dict[str, object]:
    """Project one journey-level test_case onto its UserJourneyTestCase fields.

    ``cleanup`` and ``required_evidence_kinds`` are omitted (the core schema
    requires non-empty lists and the legacy record carries no such content),
    so converted journey records are marked ``legacy_incomplete`` with those
    fields listed as missing.  Each step's ``required_evidence_kinds`` is the
    fixed ``("backend_effect",)`` because the step observes exactly the
    ``expected_backend_effect`` and the core schema forbids empty evidence
    kinds.
    """
    inputs = legacy.data.get("inputs")
    expected_outputs = legacy.data.get("expected_outputs")
    starting_state = ""
    if isinstance(inputs, (list, tuple)) and inputs and type(inputs[0]) is str:
        starting_state = inputs[0]
    steps: list[dict[str, object]] = []
    if isinstance(expected_outputs, (list, tuple)):
        steps = [
            {
                "step_id": f"step-{index}",
                "action": "verify_expected_output",
                "execution_method": "manual",
                "required_evidence_kinds": ["backend_effect"],
                "expected_backend_effect": expected_output,
            }
            for index, expected_output in enumerate(expected_outputs, start=1)
        ]
    return {
        "id": legacy.record_id,
        "type": "UserJourneyTestCase",
        "summary": legacy.data["summary"],
        "purpose": legacy.data["summary"],
        "definition_status": definition_status,
        "verifies_criterion_ids": [],
        "required_platforms": [],
        "actor": "user",
        "starting_state": starting_state,
        "steps": steps,
    }


def _project_test_case_record(
    legacy: LoadedRecord,
    core_registry: Registry,
    transaction_id: str,
    state_root: str,
) -> tuple[str, LoadedRecord]:
    """Project one legacy test_case onto its core record with migrated metadata."""
    verdict, reason, invalid = _test_case_mapping(legacy)
    if verdict == "ambiguous":
        raise _unmappable_test_case(
            legacy, reason, (), "Legacy test_case level is not convertible."
        )
    if invalid:
        raise _unmappable_test_case(
            legacy, "unmappable_fields", invalid, "Legacy test_case fields are not mappable."
        )
    definition_status = _mapped_definition_status(legacy.data.get("status"))
    if definition_status is None:  # pragma: no cover - guarded by _test_case_mapping
        raise _unmappable_test_case(
            legacy, "unmappable_status", ("status",), "Legacy test_case status is not convertible."
        )

    family = legacy_family_core_types("test_case")
    if family is None:  # pragma: no cover - the family table is static
        raise ValueError("test_case legacy family is not declared")
    core_type = family[0] if verdict == "module" else family[1]
    core_data = (
        _project_module_test_case(legacy, definition_status)
        if verdict == "module"
        else _project_journey_test_case(legacy, definition_status)
    )
    core_record_type = core_registry.record_types[core_type]

    missing = migration_missing_fields(core_data, core_record_type, core_registry)
    migration_state: Literal["complete", "legacy_incomplete"]
    schema_version: str
    notes: tuple[str, ...]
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


def _unmappable_test_case(
    legacy: LoadedRecord,
    reason: str | None,
    invalid_fields: Sequence[str],
    message: str,
) -> AsgsError:
    """Build the stable diagnostic for a test_case that cannot be converted."""
    details: dict[str, object] = {
        "record_id": legacy.record_id,
        "record_type": legacy.type,
        "reason": reason,
    }
    if invalid_fields:
        details["invalid_fields"] = list(invalid_fields)
    return AsgsError(ErrorCode.INVALID_RECORD, message, details=details)


def _preview_item(record: LoadedRecord) -> TestCasePreviewItem:
    """Project one legacy test_case into its read-only preview item."""
    level = record.data.get("level")
    level_value: str | None = level if type(level) is str else None
    verdict, reason, invalid = _test_case_mapping(record)
    if verdict == "ambiguous":
        return TestCasePreviewItem(
            legacy_id=record.record_id,
            level=level_value,
            verdict=verdict,
            core_type=None,
            definition_status=None,
            projected_fields=None,
            invalid_fields=(),
            reason=reason,
        )
    family = legacy_family_core_types("test_case")
    if family is None:  # pragma: no cover - the family table is static
        raise ValueError("test_case legacy family is not declared")
    core_type = family[0] if verdict == "module" else family[1]
    definition_status = _mapped_definition_status(record.data.get("status"))
    projected: Mapping[str, object] | None = None
    if reason is None and definition_status is not None:
        projected = (
            _project_module_test_case(record, definition_status)
            if verdict == "module"
            else _project_journey_test_case(record, definition_status)
        )
    return TestCasePreviewItem(
        legacy_id=record.record_id,
        level=level_value,
        verdict=verdict,
        core_type=core_type,
        definition_status=definition_status,
        projected_fields=projected,
        invalid_fields=invalid,
        reason=reason,
    )


def preview_test_case_migration(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
) -> TestCasePreviewResult:
    """List every legacy lowercase ``test_case`` record with its §2.4 verdict.

    Strictly read-only: nothing is written and no conversion runs.  ``catalog``
    is accepted for the shared ``(context, catalog)`` call shape; records are
    project-scoped, so the preview reads only the opened project at
    ``context.root``.  Record IDs are unique by construction (the loader
    rejects duplicate IDs), so each item corresponds to exactly one record.
    """
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(catalog) is not WorkspaceCatalog:
        raise TypeError("catalog must be an exact WorkspaceCatalog")
    opened = AsgsApplication.open(context.root)
    items = [
        _preview_item(record)
        for record in sorted(opened.records.by_id.values(), key=lambda item: item.record_id)
        if record.type == "test_case"
    ]
    return TestCasePreviewResult(
        items=tuple(items),
        all_convertible=all(
            item.verdict != "ambiguous" and item.invalid_fields == () for item in items
        ),
    )


def _test_case_migration_fingerprint(command: MigrateTestCaseCommand) -> str:
    """Bind durable idempotency to the complete typed migration command."""
    return semantic_hash(
        {
            "schema": _TEST_CASE_MIGRATE_FINGERPRINT_SCHEMA,
            "workspace_id": str(command.workspace_id),
            "request_id": command.request_id,
            "test_case_id": command.test_case_id,
        }
    )


def _test_case_plan_context(
    workspace: Workspace,
    context: ProjectContext,
    command: MigrateTestCaseCommand,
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
        command_name=_TEST_CASE_MIGRATE_COMMAND_NAME,
    )


def _inspect_test_case_migration_evidence(
    context: ProjectContext,
    group: DurableArtifactGroup | None,
    command: MigrateTestCaseCommand,
    transaction_id: str,
    request_fingerprint: str,
) -> BundleEvidenceInspection:
    """Return one closed replay decision for a finished test_case migration."""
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
        or plan.context.command_name != _TEST_CASE_MIGRATE_COMMAND_NAME
        or plan.context.request_fingerprint != request_fingerprint
    ):
        return EvidenceRequestReused(transaction_id)
    if observed.state is not JournalState.COMMITTED:
        return EvidenceRecoveryRequired(transaction_id)
    try:
        if observed.transaction_hash is None:
            raise ValueError("committed test_case migration evidence is incomplete")
        changes = _changes_from_plan_mutations(plan.mutations)
        evidence = McpBundleDurableEvidence(transaction_id, observed.transaction_hash, changes)
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        return EvidenceRecoveryRequired(transaction_id)
    return BundleEvidenceCommittedMatch(evidence)


def _collect_legacy_test_case(opened: AsgsApplication, test_case_id: str) -> LoadedRecord:
    """Return the single legacy lowercase record requested for conversion."""
    record = opened.records.by_id.get(test_case_id)
    if record is None:
        raise AsgsError(
            ErrorCode.RECORD_NOT_FOUND,
            "Legacy test_case record not found.",
            details={"test_case_id": test_case_id},
        )
    if record.type in _TEST_CASE_CORE_TYPES:
        raise AsgsError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "Test case is already migrated to a core record.",
            details={"test_case_id": test_case_id, "reason": "already_migrated"},
        )
    if record.type != "test_case":
        raise AsgsError(
            ErrorCode.INVALID_RECORD,
            "Requested record is not a migratable legacy test_case.",
            details={"test_case_id": test_case_id, "type": record.type},
        )
    return record


def _build_test_case_migration_plan(
    opened: AsgsApplication,
    workspace: Workspace,
    command: MigrateTestCaseCommand,
    transaction_id: str,
    request_fingerprint: str,
) -> McpTransactionPlanV3:
    """Plan one test_case migration once against the opened legacy snapshot."""
    core_registry = _migration_registry(opened)
    state_root = opened.context.state_root.relative_to(opened.context.root).as_posix()
    legacy = _collect_legacy_test_case(opened, command.test_case_id)

    delete = _delete_mutation(legacy)
    repo_path, migrated = _project_test_case_record(
        legacy, core_registry, transaction_id, state_root
    )
    create = _create_mutation(repo_path, migrated.raw_bytes)
    mutations = (delete, create)

    final_records = RecordSet({migrated.record_id: migrated})
    validate_core_final_record_set(
        final_records,
        core_registry,
        changed_record_ids=frozenset({legacy.record_id}),
    )

    create_path_policies: tuple[Literal["strict_core"] | None, ...] = tuple(
        "strict_core" if mutation.before_bytes_b64 is None else None for mutation in mutations
    )
    return McpTransactionPlanV3(
        transaction_id=transaction_id,
        context=_test_case_plan_context(workspace, opened.context, command, request_fingerprint),
        mutations=mutations,
        create_path_policies=create_path_policies,
    )


def _test_case_migration_result(
    command: MigrateTestCaseCommand,
    durable: McpBundleCommitResult,
    state_root: str,
) -> TestCaseMigrationResult:
    """Assemble the closed result from a new or exactly replayed bundle."""
    core_type = next(
        (change.record_type for change in durable.changes if change.operation == "create"),
        None,
    )
    if core_type is None:  # pragma: no cover - every conversion creates one core record.
        raise ValueError("test_case migration produced no created core record")
    repo_path = canonical_record_repo_path(state_root, core_type, command.test_case_id, {})
    return TestCaseMigrationResult(
        transaction_id=durable.transaction_id,
        transaction_hash=durable.transaction_hash,
        idempotent=durable.idempotent,
        test_case_id=command.test_case_id,
        core_type=core_type,
        repo_path=repo_path,
        changes=tuple(durable.changes),
    )


def migrate_test_case(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    *,
    workspace_id: UUID,
    request_id: str,
    test_case_id: str,
    lock_timeout: float = 5.0,
) -> TestCaseMigrationResult:
    """Recover, replay, or atomically convert one legacy ``test_case``.

    The fixed lock-held sequence mirrors :func:`asgs.migration.planner.migrate_plan`:
    durable replay via immutable v3 evidence is checked first, and a Registry is
    opened only when no matching transaction exists.  The single-item raw file
    mutations (delete the legacy lowercase file, create the core record at its
    canonical path) are then built directly and durably applied under the
    shared workspace write lock.
    """
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(catalog) is not WorkspaceCatalog:
        raise TypeError("catalog must be an exact WorkspaceCatalog")
    command = MigrateTestCaseCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        test_case_id=test_case_id,
    )
    workspace = require_catalog_workspace(context, catalog, command.workspace_id)
    transaction_id = derive_mcp_transaction_id(command.workspace_id, command.request_id)
    request_fingerprint = _test_case_migration_fingerprint(command)
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"
    state_root = context.state_root.relative_to(context.root).as_posix()

    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        journal = TransactionJournal(context.state_root)
        preflight_durable_topology(context)
        recovery = _recover_locked(context, journal, excluded_transaction_id=transaction_id)
        topology = preflight_durable_topology(context)
        decision = _inspect_test_case_migration_evidence(
            context,
            topology.groups.get(transaction_id),
            command,
            transaction_id,
            request_fingerprint,
        )
        replay = resolve_requested_bundle_evidence(decision, recovery.committed_transactions)
        if replay is not None:
            return _test_case_migration_result(command, replay, state_root)

        opened = AsgsApplication.open(context.root)
        plan = _build_test_case_migration_plan(
            opened, workspace, command, transaction_id, request_fingerprint
        )
        _ensure_quarantined_transactions_do_not_overlap(
            context,
            journal,
            plan,
            recovery.quarantined_transactions,
        )
        final_topology = preflight_durable_topology(context)
        final_decision = _inspect_test_case_migration_evidence(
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
            return _test_case_migration_result(command, resolved, state_root)
        applied = _apply_migration_plan(context, journal, plan, recovery.committed_transactions)
        return _test_case_migration_result(command, applied, state_root)


__all__ = [
    "TestCaseMigrationResult",
    "TestCasePreviewItem",
    "TestCasePreviewResult",
    "migrate_test_case",
    "preview_test_case_migration",
]
