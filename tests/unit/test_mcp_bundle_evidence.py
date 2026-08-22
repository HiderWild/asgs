"""Historical MCP bundle evidence is ordered and Registry-independent."""

from __future__ import annotations

import base64
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

import asgs.commands.operations as operation_helpers
from asgs.commands import (
    AppendOperation,
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordBundleCommand,
    RecordOperation,
    RemoveOperation,
    ReplaceOperation,
    SetOperation,
    UnsetOperation,
    UpdateRecordCommand,
    fingerprint_record_bundle,
)
from asgs.project import ProjectContext, load_project_context
from asgs.transactions.bundle_evidence import (
    BundleEvidenceCommittedMatch,
    BundleEvidenceInspection,
    DurableRecordChange,
    EvidenceRecoveryRequired,
    EvidenceRequestReused,
    inspect_mcp_bundle_transaction_evidence,
    validate_committed_mcp_bundle_evidence,
)
from asgs.transactions.evidence import DurableRecord, read_requested_artifacts
from asgs.transactions.hashing import blob_hash
from asgs.transactions.journal import (
    JournalEntry,
    JournalState,
    TransactionJournal,
    _journal_bytes,
)
from asgs.transactions.mcp_models import (
    McpTransactionContextV2,
    McpTransactionContextV3,
    McpTransactionPlanV2,
    McpTransactionPlanV3,
    derive_mcp_transaction_id,
)
from asgs.transactions.models import FileMutation, TransactionContext, TransactionPlan
from asgs.transactions.preflight import DurableArtifactGroup


WORKSPACE_ID = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")
REQUEST_ID = "bundle-evidence"
TRANSACTION_ID = derive_mcp_transaction_id(WORKSPACE_ID, REQUEST_ID)


def _record_bytes(
    record_id: str,
    revision: int,
    last_transaction: str,
    *,
    record_type: str = "task",
    summary: str | None = None,
) -> bytes:
    return (
        f"id: {record_id}\n"
        f"type: {record_type}\n"
        f"summary: {summary or f'Historical {record_id}'}\n"
        "status: active\n"
        "_meta:\n"
        f"  revision: {revision}\n"
        f"  last_transaction: {last_transaction}\n"
    ).encode("utf-8")


def _mutation(
    record_id: str,
    *,
    repo_path: str | None = None,
    before: bytes | None = None,
    after: bytes | None = None,
) -> FileMutation:
    return FileMutation(
        repo_path=repo_path or f".agent-state/records/task/{record_id}.yaml",
        before_blob_hash=None if before is None else blob_hash(before),
        after_blob_hash=None if after is None else blob_hash(after),
        before_bytes_b64=(None if before is None else base64.b64encode(before).decode("ascii")),
        after_bytes_b64=None if after is None else base64.b64encode(after).decode("ascii"),
    )


def _commands() -> RecordBundleCommand:
    create = CreateRecordCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        record_type="task",
        record_id="task.created",
        expected_revision=0,
        fields={"summary": "Created", "status": "active"},
    )
    update = UpdateRecordCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        record_type="task",
        record_id="task.updated",
        expected_revision=2,
        operations=(SetOperation(field="summary", value="Updated"),),
    )
    delete = DeleteRecordCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        record_type="task",
        record_id="task.deleted",
        expected_revision=5,
    )
    return RecordBundleCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="mixed_bundle",
        commands=(create, update, delete),
    )


def _mutations() -> tuple[FileMutation, ...]:
    create_after = _record_bytes("task.created", 1, TRANSACTION_ID, summary="Created")
    update_before = _record_bytes("task.updated", 2, "mcp-" + "1" * 64)
    update_after = _record_bytes("task.updated", 3, TRANSACTION_ID, summary="Updated")
    delete_before = _record_bytes("task.deleted", 5, "mcp-" + "2" * 64)
    return (
        _mutation("task.created", after=create_after),
        _mutation("task.updated", before=update_before, after=update_after),
        _mutation("task.deleted", before=delete_before),
    )


def _record_document_bytes(
    record_id: str,
    body: dict[str, object],
    *,
    metadata: dict[str, object] | None,
    record_type: str = "task",
) -> bytes:
    document: dict[str, object] = {
        "id": record_id,
        "type": record_type,
        **body,
    }
    if metadata is not None:
        document["_meta"] = metadata
    payload: str = yaml.safe_dump(
        document,
        sort_keys=False,
    )
    return payload.encode("utf-8")


def _single_update_command(
    command_name: str,
    operations: tuple[RecordOperation, ...],
    *,
    expected_revision: int = 2,
) -> RecordBundleCommand:
    return RecordBundleCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name=command_name,
        commands=(
            UpdateRecordCommand(
                workspace_id=WORKSPACE_ID,
                request_id=REQUEST_ID,
                record_type="task",
                record_id="task.updated",
                expected_revision=expected_revision,
                operations=operations,
            ),
        ),
    )


def _lifecycle_command(
    action: str,
    *,
    record_type: str = "Requirement",
    record_id: str = "requirement.lifecycle",
    expected_revision: int = 2,
    state_field: str = "lifecycle_status",
    state_value: str = "retired",
) -> RecordBundleCommand:
    return RecordBundleCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name=action,
        commands=(
            UpdateRecordCommand(
                workspace_id=WORKSPACE_ID,
                request_id=REQUEST_ID,
                record_type=record_type,
                record_id=record_id,
                expected_revision=expected_revision,
                operations=(SetOperation(field=state_field, value=state_value),),
            ),
        ),
    )


def _inspect_single_update(
    context: ProjectContext,
    command: RecordBundleCommand,
    before_body: dict[str, object],
    after_body: dict[str, object],
) -> BundleEvidenceInspection:
    return _inspect_single_update_with_metadata(
        context,
        command,
        before_body,
        after_body,
        before_metadata={
            "revision": 2,
            "last_transaction": "mcp-" + "1" * 64,
        },
        after_metadata={
            "revision": 3,
            "last_transaction": TRANSACTION_ID,
        },
    )


def _inspect_single_update_with_metadata(
    context: ProjectContext,
    command: RecordBundleCommand,
    before_body: dict[str, object],
    after_body: dict[str, object],
    *,
    before_metadata: dict[str, object] | None,
    after_metadata: dict[str, object],
) -> BundleEvidenceInspection:
    mutation = _mutation(
        "task.updated",
        repo_path=".agent-state/records/legacy/operation-target.yaml",
        before=_record_document_bytes(
            "task.updated",
            before_body,
            metadata=before_metadata,
        ),
        after=_record_document_bytes(
            "task.updated",
            after_body,
            metadata=after_metadata,
        ),
    )
    group = _persist(
        context.state_root,
        _v3_plan(command, mutations=(mutation,)),
        committed=True,
    )
    return _inspect(context, group, command)


def _bundle_with_mismatched_inner_identity(
    command: RecordBundleCommand,
    field: str,
) -> RecordBundleCommand:
    replacement: object
    if field == "workspace_id":
        replacement = UUID("7a9e57e1-8580-45bd-b8f7-eb43fda6fef1")
    elif field == "request_id":
        replacement = "another-request"
    else:  # pragma: no cover - fixed test parametrization.
        raise AssertionError(field)
    bad_inner = command.commands[0].model_copy(update={field: replacement})
    return command.model_copy(update={"commands": (bad_inner, *command.commands[1:])})


@pytest.mark.parametrize(
    "after_body",
    [
        {"summary": "Historical", "status": "active"},
        {"summary": "Created", "status": "active", "extra": "forged"},
        {"summary": "Created"},
    ],
    ids=["wrong-value", "extra-field", "missing-field"],
)
def test_committed_create_requires_exact_command_fields(
    fixture_project: Path,
    after_body: dict[str, object],
) -> None:
    context = load_project_context(fixture_project)
    mutations = list(_mutations())
    mutations[0] = _mutation(
        "task.created",
        after=_record_document_bytes(
            "task.created",
            after_body,
            metadata={
                "revision": 1,
                "last_transaction": TRANSACTION_ID,
            },
        ),
    )
    group = _persist(
        context.state_root,
        _v3_plan(mutations=tuple(mutations)),
        committed=True,
    )

    assert type(_inspect(context, group)) is EvidenceRecoveryRequired


@pytest.mark.parametrize(
    "after_body",
    [
        {"summary": "Forged", "status": "active"},
        {"summary": "Updated", "status": "unexpected"},
        {"summary": "Updated"},
    ],
    ids=["operated-field", "untouched-field", "missing-untouched-field"],
)
def test_committed_update_requires_exact_command_effect(
    fixture_project: Path,
    after_body: dict[str, object],
) -> None:
    context = load_project_context(fixture_project)
    command = _single_update_command(
        "exact_update_effect",
        (SetOperation(field="summary", value="Updated"),),
    )

    result = _inspect_single_update(
        context,
        command,
        {"summary": "Historical", "status": "active"},
        after_body,
    )

    assert type(result) is EvidenceRecoveryRequired


def test_committed_update_replays_all_operations_in_order(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    command = _single_update_command(
        "ordered_update_effect",
        (
            SetOperation(field="summary", value="Updated"),
            ReplaceOperation(field="replace_me", value="new"),
            UnsetOperation(field="unset_me"),
            AppendOperation(field="items", value="tail"),
            RemoveOperation(field="items", value=1),
        ),
    )

    result = _inspect_single_update(
        context,
        command,
        {
            "summary": "Historical",
            "status": "active",
            "replace_me": "old",
            "unset_me": "remove",
            "items": [True, 1, 2],
        },
        {
            "summary": "Updated",
            "status": "active",
            "replace_me": "new",
            "items": [True, 2, "tail"],
        },
    )

    assert type(result) is BundleEvidenceCommittedMatch


@pytest.mark.parametrize(
    ("operations", "before_body", "forged_after_body"),
    [
        (
            (RemoveOperation(field="items", value=1),),
            {"items": [True, 1, 2]},
            {"items": [1, 2]},
        ),
        (
            (SetOperation(field="flag", value=True),),
            {"flag": False},
            {"flag": 1},
        ),
        (
            (SetOperation(field="number", value=1),),
            {"number": 0},
            {"number": 1.0},
        ),
    ],
    ids=["remove-bool-not-int", "bool-not-int", "int-not-float"],
)
def test_committed_update_effect_comparison_is_type_sensitive(
    fixture_project: Path,
    operations: tuple[RecordOperation, ...],
    before_body: dict[str, object],
    forged_after_body: dict[str, object],
) -> None:
    context = load_project_context(fixture_project)
    command = _single_update_command("type_sensitive_update", operations)

    result = _inspect_single_update(
        context,
        command,
        before_body,
        forged_after_body,
    )

    assert type(result) is EvidenceRecoveryRequired


def test_committed_update_remove_uses_recursive_strict_equality(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    boolean_item = {"example.com": {"flag": True}}
    integer_item = {"example.com": {"flag": 1}}
    command = _single_update_command(
        "nested_type_sensitive_remove",
        (RemoveOperation(field="payloads", value=integer_item),),
    )

    result = _inspect_single_update(
        context,
        command,
        {"payloads": [boolean_item, integer_item]},
        {"payloads": [boolean_item]},
    )

    assert type(result) is BundleEvidenceCommittedMatch


def test_historical_remove_tags_the_target_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from asgs.transactions import bundle_evidence

    boolean_item = {"example.com": {"flag": True}}
    integer_item = {"example.com": {"flag": 1}}
    command = _single_update_command(
        "bounded_nested_remove",
        (RemoveOperation(field="payloads", value=integer_item),),
    )
    inner = command.commands[0]
    assert type(inner) is UpdateRecordCommand
    before = DurableRecord(
        "task.updated",
        "task",
        2,
        "present",
        {
            "id": "task.updated",
            "type": "task",
            "payloads": [boolean_item, integer_item],
            "_meta": {
                "revision": 2,
                "last_transaction": "mcp-" + "1" * 64,
            },
        },
    )
    original = operation_helpers.tag_json
    calls = 0

    def counted_tag(value: object) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return original(value)  # type: ignore[arg-type]

    monkeypatch.setattr(operation_helpers, "tag_json", counted_tag)

    result = bundle_evidence._apply_historical_update_operations(before, inner)

    assert result["payloads"][0]["example.com"]["flag"] is True  # type: ignore[index]
    assert calls == 3


@pytest.mark.parametrize(
    ("operation", "before_body"),
    [
        (ReplaceOperation(field="missing", value="new"), {"kept": "value"}),
        (UnsetOperation(field="missing"), {"kept": "value"}),
        (AppendOperation(field="items", value="new"), {"items": "not-a-list"}),
        (RemoveOperation(field="items", value="missing"), {"items": ["kept"]}),
    ],
    ids=["replace-missing", "unset-missing", "append-scalar", "remove-absent"],
)
def test_committed_update_rejects_impossible_operation_preconditions(
    fixture_project: Path,
    operation: RecordOperation,
    before_body: dict[str, object],
) -> None:
    context = load_project_context(fixture_project)
    command = _single_update_command("invalid_update_precondition", (operation,))

    result = _inspect_single_update(
        context,
        command,
        before_body,
        before_body,
    )

    assert type(result) is EvidenceRecoveryRequired


def test_committed_update_rejects_forged_protected_field_operation(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    operation = SetOperation.model_construct(op="set", field="id", value="forged")
    inner = UpdateRecordCommand.model_construct(
        operation="update",
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        record_type="task",
        record_id="task.updated",
        expected_revision=2,
        operations=(operation,),
    )
    command = RecordBundleCommand.model_construct(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="protected_update_field",
        commands=(inner,),
    )

    with pytest.raises(ValueError):
        _inspect_single_update(
            context,
            command,
            {"summary": "Historical"},
            {"summary": "Historical"},
        )


def test_committed_update_uses_wire_discriminator_after_model_bypass(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    operation = SetOperation.model_construct(op="remove", field="items", value=1)
    inner = UpdateRecordCommand.model_construct(
        operation="update",
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        record_type="task",
        record_id="task.updated",
        expected_revision=2,
        operations=(operation,),
    )
    command = RecordBundleCommand.model_construct(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="wire_discriminator_update",
        commands=(inner,),
    )

    result = _inspect_single_update(
        context,
        command,
        {"items": [1, 2]},
        {"items": 1},
    )

    assert type(result) is EvidenceRecoveryRequired


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
        },
        {
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
        },
    ],
    ids=["base", "schema-version"],
)
def test_committed_create_accepts_only_writer_metadata_shapes(
    fixture_project: Path,
    metadata: dict[str, object],
) -> None:
    context = load_project_context(fixture_project)
    mutations = list(_mutations())
    mutations[0] = _mutation(
        "task.created",
        after=_record_document_bytes(
            "task.created",
            {"summary": "Created", "status": "active"},
            metadata=metadata,
        ),
    )
    group = _persist(
        context.state_root,
        _v3_plan(mutations=tuple(mutations)),
        committed=True,
    )

    assert type(_inspect(context, group)) is BundleEvidenceCommittedMatch


def test_committed_create_rejects_metadata_not_produced_by_writer(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    mutations = list(_mutations())
    mutations[0] = _mutation(
        "task.created",
        after=_record_document_bytes(
            "task.created",
            {"summary": "Created", "status": "active"},
            metadata={
                "revision": 1,
                "last_transaction": TRANSACTION_ID,
                "schema_version": "asgs-record/task/v1",
                "migration_state": "complete",
                "missing_fields": [],
                "migration_notes": ["not produced during create"],
            },
        ),
    )
    group = _persist(
        context.state_root,
        _v3_plan(mutations=tuple(mutations)),
        committed=True,
    )

    assert type(_inspect(context, group)) is EvidenceRecoveryRequired


def test_committed_update_accepts_base_metadata_for_unversioned_before(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    command = _single_update_command(
        "unversioned_update_metadata",
        (SetOperation(field="summary", value="Updated"),),
        expected_revision=0,
    )

    result = _inspect_single_update_with_metadata(
        context,
        command,
        {"summary": "Historical", "status": "active"},
        {"summary": "Updated", "status": "active"},
        before_metadata=None,
        after_metadata={
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
        },
    )

    assert type(result) is BundleEvidenceCommittedMatch


def test_committed_update_preserves_non_transaction_metadata(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    command = _single_update_command(
        "preserved_update_metadata",
        (SetOperation(field="summary", value="Updated"),),
    )
    before_metadata = {
        "revision": 2,
        "last_transaction": "mcp-" + "1" * 64,
        "schema_version": "asgs-record/task/v1",
        "migration_state": "complete",
        "missing_fields": [],
        "migration_notes": ["preserve"],
    }
    after_metadata = {
        **before_metadata,
        "revision": 3,
        "last_transaction": TRANSACTION_ID,
    }

    result = _inspect_single_update_with_metadata(
        context,
        command,
        {"summary": "Historical", "status": "active"},
        {"summary": "Updated", "status": "active"},
        before_metadata=before_metadata,
        after_metadata=after_metadata,
    )

    assert type(result) is BundleEvidenceCommittedMatch


@pytest.mark.parametrize(
    "after_metadata",
    [
        {
            "revision": 3,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
            "migration_state": "complete",
            "missing_fields": [],
            "migration_notes": ["forged"],
        },
        {
            "revision": 3,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
        },
    ],
    ids=["altered-field", "dropped-fields"],
)
def test_committed_update_rejects_changed_non_transaction_metadata(
    fixture_project: Path,
    after_metadata: dict[str, object],
) -> None:
    context = load_project_context(fixture_project)
    command = _single_update_command(
        "forged_update_metadata",
        (SetOperation(field="summary", value="Updated"),),
    )
    before_metadata = {
        "revision": 2,
        "last_transaction": "mcp-" + "1" * 64,
        "schema_version": "asgs-record/task/v1",
        "migration_state": "complete",
        "missing_fields": [],
        "migration_notes": ["preserve"],
    }

    result = _inspect_single_update_with_metadata(
        context,
        command,
        {"summary": "Historical", "status": "active"},
        {"summary": "Updated", "status": "active"},
        before_metadata=before_metadata,
        after_metadata=after_metadata,
    )

    assert type(result) is EvidenceRecoveryRequired


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_committed_existing_change_rejects_legacy_incomplete_before(
    fixture_project: Path,
    operation: str,
) -> None:
    context = load_project_context(fixture_project)
    incomplete_before_metadata = {
        "revision": 2,
        "last_transaction": "mcp-" + "1" * 64,
        "schema_version": "asgs-record/task/legacy-incomplete/v0",
        "migration_state": "legacy_incomplete",
        "missing_fields": ["description"],
        "migration_notes": [],
    }
    before = _record_document_bytes(
        f"task.{operation}",
        {"summary": "Historical", "status": "active"},
        metadata=incomplete_before_metadata,
    )
    if operation == "update":
        inner: UpdateRecordCommand | DeleteRecordCommand = UpdateRecordCommand(
            workspace_id=WORKSPACE_ID,
            request_id=REQUEST_ID,
            record_type="task",
            record_id="task.update",
            expected_revision=2,
            operations=(SetOperation(field="summary", value="Updated"),),
        )
        after_metadata = {
            **incomplete_before_metadata,
            "revision": 3,
            "last_transaction": TRANSACTION_ID,
        }
        after = _record_document_bytes(
            "task.update",
            {"summary": "Updated", "status": "active"},
            metadata=after_metadata,
        )
    else:
        inner = DeleteRecordCommand(
            workspace_id=WORKSPACE_ID,
            request_id=REQUEST_ID,
            record_type="task",
            record_id="task.delete",
            expected_revision=2,
        )
        after = None
    command = RecordBundleCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name=f"incomplete_{operation}",
        commands=(inner,),
    )
    mutation = _mutation(
        inner.record_id,
        repo_path=f".agent-state/records/legacy/{operation}.yaml",
        before=before,
        after=after,
    )
    group = _persist(
        context.state_root,
        _v3_plan(command, mutations=(mutation,)),
        committed=True,
    )

    assert type(_inspect(context, group, command)) is EvidenceRecoveryRequired


def _v3_plan(
    command: RecordBundleCommand | None = None,
    *,
    mutations: tuple[FileMutation, ...] | None = None,
    fingerprint: str | None = None,
    command_name: str | None = None,
    create_path_policies: tuple[str | None, ...] | None = None,
) -> McpTransactionPlanV3:
    selected = command or _commands()
    return McpTransactionPlanV3(
        transaction_id=TRANSACTION_ID,
        context=McpTransactionContextV3(
            request_id=REQUEST_ID,
            workspace_id=str(WORKSPACE_ID),
            branch="codex/bundle-evidence",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
            request_fingerprint=fingerprint or fingerprint_record_bundle(selected),
            command_name=command_name or selected.command_name,
        ),
        mutations=mutations or _mutations(),
        create_path_policies=create_path_policies,
    )


def _v2_plan() -> McpTransactionPlanV2:
    selected = _record_bytes("task.created", 1, TRANSACTION_ID)
    return McpTransactionPlanV2(
        transaction_id=TRANSACTION_ID,
        context=McpTransactionContextV2(
            request_id=REQUEST_ID,
            actor="agent:evidence",
            workspace_id=str(WORKSPACE_ID),
            branch="codex/bundle-evidence",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
            request_fingerprint="sha256:" + "b" * 64,
        ),
        mutations=(_mutation("task.created", after=selected),),
    )


def _v1_plan() -> TransactionPlan:
    selected = _record_bytes("task.created", 1, TRANSACTION_ID)
    return TransactionPlan(
        transaction_id=TRANSACTION_ID,
        context=TransactionContext(
            request_id=REQUEST_ID,
            actor="agent:evidence",
            workspace_id=str(WORKSPACE_ID),
            branch="codex/bundle-evidence",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
        ),
        mutations=(_mutation("task.created", after=selected),),
    )


def _group(root: Path) -> DurableArtifactGroup:
    return DurableArtifactGroup(
        TRANSACTION_ID,
        root / "tmp" / "transactions" / f"{TRANSACTION_ID}.yaml",
        root / "transactions" / "attestations" / f"{TRANSACTION_ID}.yaml",
        root / "transactions" / "recovery" / f"{TRANSACTION_ID}.yaml",
        root / "transactions" / "commits" / f"{TRANSACTION_ID}.yaml",
    )


def _persist(
    root: Path,
    plan: TransactionPlan | McpTransactionPlanV2 | McpTransactionPlanV3,
    *,
    committed: bool,
) -> DurableArtifactGroup:
    journal = TransactionJournal(root)
    journal.prepare(plan)
    group = _group(root)
    if not committed:
        return DurableArtifactGroup(TRANSACTION_ID, group.journal, None, None, None)
    attestation = journal.attest(TRANSACTION_ID)
    journal.mark_committed(TRANSACTION_ID, attestation.transaction_hash)
    return group


def _inspect(
    context: ProjectContext,
    group: DurableArtifactGroup | None,
    command: RecordBundleCommand | None = None,
) -> BundleEvidenceInspection:
    selected = command or _commands()
    return inspect_mcp_bundle_transaction_evidence(
        context,
        group,
        selected,
        TRANSACTION_ID,
        fingerprint_record_bundle(selected),
    )


def test_semantic_lifecycle_inspector_reuses_historical_raw_bundle_validation(
    fixture_project: Path,
) -> None:
    """A typed lifecycle retry validates durable bytes without a live Registry."""
    from asgs.core_records.service import _reconstruct_lifecycle_historical_bundle
    from asgs.transactions.bundle_evidence import inspect_mcp_semantic_bundle_action_evidence
    from asgs.transactions.hashing import semantic_hash

    context = load_project_context(fixture_project)
    command = _lifecycle_command("retire_requirement")
    before = _record_document_bytes(
        "requirement.lifecycle",
        {"summary": "Retire it", "lifecycle_status": "active"},
        record_type="Requirement",
        metadata={"revision": 2, "last_transaction": "mcp-" + "1" * 64},
    )
    after = _record_document_bytes(
        "requirement.lifecycle",
        {"summary": "Retire it", "lifecycle_status": "retired"},
        record_type="Requirement",
        metadata={"revision": 3, "last_transaction": TRANSACTION_ID},
    )
    semantic_fingerprint = semantic_hash(
        {
            "schema": "asgs-mcp-definition-lifecycle-action/v1",
            "action": "retire_requirement",
            "workspace_id": str(WORKSPACE_ID),
            "request_id": REQUEST_ID,
            "record_id": "requirement.lifecycle",
            "expected_revision": 2,
        }
    )
    group = _persist(
        context.state_root,
        _v3_plan(
            command,
            mutations=(
                _mutation(
                    "requirement.lifecycle",
                    repo_path=".agent-state/records/Requirement/requirement.lifecycle.yaml",
                    before=before,
                    after=after,
                ),
            ),
            fingerprint=semantic_fingerprint,
        ),
        committed=True,
    )

    result = inspect_mcp_semantic_bundle_action_evidence(
        context,
        group,
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="retire_requirement",
        request_fingerprint=semantic_fingerprint,
        transaction_id=TRANSACTION_ID,
        historical_matcher=lambda plan: _reconstruct_lifecycle_historical_bundle(
            plan,
            workspace_id=WORKSPACE_ID,
            request_id=REQUEST_ID,
            action="retire_requirement",
            record_id="requirement.lifecycle",
            expected_revision=2,
        ),
    )

    assert type(result) is BundleEvidenceCommittedMatch
    assert result.evidence.changes[0].record_id == "requirement.lifecycle"
    assert result.evidence.changes[0].after_record is not None


@pytest.mark.parametrize(
    ("record_id", "after_body", "extra_mutation"),
    [
        (
            "requirement.other",
            {"summary": "Retire it", "lifecycle_status": "retired"},
            False,
        ),
        (
            "requirement.lifecycle",
            {"summary": "Retire it", "lifecycle_status": "active"},
            False,
        ),
        (
            "requirement.lifecycle",
            {"summary": "Unexpected rewrite", "lifecycle_status": "retired"},
            False,
        ),
        (
            "requirement.lifecycle",
            {"summary": "Retire it", "lifecycle_status": "retired"},
            True,
        ),
    ],
    ids=["wrong-target", "wrong-status", "extra-field", "more-than-one-update"],
)
def test_semantic_lifecycle_inspector_requires_exact_historical_action_shape(
    fixture_project: Path,
    record_id: str,
    after_body: dict[str, object],
    extra_mutation: bool,
) -> None:
    """A matching outer action is never enough to replay a different raw effect."""
    from asgs.core_records.service import _reconstruct_lifecycle_historical_bundle
    from asgs.transactions.bundle_evidence import inspect_mcp_semantic_bundle_action_evidence
    from asgs.transactions.hashing import semantic_hash

    context = load_project_context(fixture_project)
    semantic_fingerprint = semantic_hash(
        {
            "schema": "asgs-mcp-definition-lifecycle-action/v1",
            "action": "retire_requirement",
            "workspace_id": str(WORKSPACE_ID),
            "request_id": REQUEST_ID,
            "record_id": "requirement.lifecycle",
            "expected_revision": 2,
        }
    )
    before = _record_document_bytes(
        record_id,
        {"summary": "Retire it", "lifecycle_status": "active"},
        record_type="Requirement",
        metadata={"revision": 2, "last_transaction": "mcp-" + "1" * 64},
    )
    after = _record_document_bytes(
        record_id,
        after_body,
        record_type="Requirement",
        metadata={"revision": 3, "last_transaction": TRANSACTION_ID},
    )
    mutation = _mutation(
        record_id,
        repo_path=f".agent-state/records/Requirement/{record_id}.yaml",
        before=before,
        after=after,
    )
    if extra_mutation:
        extra_before = _record_document_bytes(
            "requirement.extra",
            {"summary": "Unrelated", "lifecycle_status": "active"},
            record_type="Requirement",
            metadata={"revision": 2, "last_transaction": "mcp-" + "2" * 64},
        )
        extra_after = _record_document_bytes(
            "requirement.extra",
            {"summary": "Unrelated", "lifecycle_status": "retired"},
            record_type="Requirement",
            metadata={"revision": 3, "last_transaction": TRANSACTION_ID},
        )
        mutations = (
            mutation,
            _mutation(
                "requirement.extra",
                repo_path=".agent-state/records/Requirement/requirement.extra.yaml",
                before=extra_before,
                after=extra_after,
            ),
        )
    else:
        mutations = (mutation,)
    group = _persist(
        context.state_root,
        _v3_plan(
            _lifecycle_command("retire_requirement"),
            mutations=mutations,
            fingerprint=semantic_fingerprint,
        ),
        committed=True,
    )

    result = inspect_mcp_semantic_bundle_action_evidence(
        context,
        group,
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="retire_requirement",
        request_fingerprint=semantic_fingerprint,
        transaction_id=TRANSACTION_ID,
        historical_matcher=lambda plan: _reconstruct_lifecycle_historical_bundle(
            plan,
            workspace_id=WORKSPACE_ID,
            request_id=REQUEST_ID,
            action="retire_requirement",
            record_id="requirement.lifecycle",
            expected_revision=2,
        ),
    )

    assert type(result) is EvidenceRecoveryRequired


def test_committed_mixed_bundle_decodes_create_update_delete_history(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    group = _persist(context.state_root, _v3_plan(), committed=True)

    result = _inspect(context, group)

    assert type(result) is BundleEvidenceCommittedMatch
    evidence = result.evidence
    assert evidence.transaction_id == TRANSACTION_ID
    assert evidence.transaction_hash.startswith("sha256:")
    assert tuple(change.operation for change in evidence.changes) == (
        "create",
        "update",
        "delete",
    )
    assert tuple(change.record_id for change in evidence.changes) == (
        "task.created",
        "task.updated",
        "task.deleted",
    )
    assert tuple(change.revision for change in evidence.changes) == (1, 3, 5)
    assert tuple(change.state for change in evidence.changes) == (
        "present",
        "present",
        "deleted",
    )
    assert evidence.changes[0].after_record is not None
    assert evidence.changes[1].after_record is not None
    assert evidence.changes[2].after_record is None


def test_bundle_evidence_accepts_root_level_update_and_delete_paths_seen_by_loader(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    update_before = _record_bytes("task.updated", 2, "mcp-" + "1" * 64)
    update_after = _record_bytes("task.updated", 3, TRANSACTION_ID, summary="Updated")
    delete_before = _record_bytes("task.deleted", 5, "mcp-" + "2" * 64)
    mutations = (
        _mutations()[0],
        _mutation(
            "task.updated",
            repo_path=".agent-state/records/archive.yaml",
            before=update_before,
            after=update_after,
        ),
        _mutation(
            "task.deleted",
            repo_path=".agent-state/records/unusual-delete.yaml",
            before=delete_before,
        ),
    )
    group = _persist(context.state_root, _v3_plan(mutations=mutations), committed=True)

    result = _inspect(context, group)

    assert type(result) is BundleEvidenceCommittedMatch
    assert tuple(change.operation for change in result.evidence.changes) == (
        "create",
        "update",
        "delete",
    )


@pytest.mark.parametrize(
    ("record_type", "record_id", "fields", "repo_path"),
    [
        (
            "Plan",
            "plan.core",
            {"summary": "Core Plan", "execution_status": "not_started"},
            ".agent-state/records/plans/plan.core.yaml",
        ),
        (
            "PlanStage",
            "stage.core",
            {"plan_id": "plan.core", "status": "planned"},
            ".agent-state/records/plan_stages/plan--plan.core/stage.core.yaml",
        ),
    ],
    ids=["plan", "plan-stage"],
)
def test_bundle_evidence_replays_strict_core_create_at_its_canonical_path(
    fixture_project: Path,
    record_type: str,
    record_id: str,
    fields: dict[str, object],
    repo_path: str,
) -> None:
    context = load_project_context(fixture_project)
    command = RecordBundleCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="strict_core_create",
        commands=(
            CreateRecordCommand(
                workspace_id=WORKSPACE_ID,
                request_id=REQUEST_ID,
                record_type=record_type,
                record_id=record_id,
                expected_revision=0,
                fields=fields,
            ),
        ),
    )
    after = _record_document_bytes(
        record_id,
        fields,
        metadata={
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": f"asgs-record/{record_type}/v1",
        },
        record_type=record_type,
    )
    group = _persist(
        context.state_root,
        _v3_plan(
            command,
            mutations=(_mutation(record_id, repo_path=repo_path, after=after),),
            create_path_policies=("strict_core",),
        ),
        committed=True,
    )

    assert type(_inspect(context, group, command)) is BundleEvidenceCommittedMatch


def test_bundle_evidence_replays_a_custom_v2_core_named_create_at_its_persisted_path(
    fixture_project: Path,
) -> None:
    """Replay trusts the attested mutation path, not a mutable core-name heuristic."""
    context = load_project_context(fixture_project)
    command = RecordBundleCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="custom_plan_create",
        commands=(
            CreateRecordCommand(
                workspace_id=WORKSPACE_ID,
                request_id=REQUEST_ID,
                record_type="Plan",
                record_id="plan.custom",
                expected_revision=0,
                fields={"summary": "Custom Plan", "execution_status": "not_started"},
            ),
        ),
    )
    after = _record_document_bytes(
        "plan.custom",
        {"summary": "Custom Plan", "execution_status": "not_started"},
        metadata={
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/Plan/v1",
        },
        record_type="Plan",
    )
    group = _persist(
        context.state_root,
        _v3_plan(
            command,
            mutations=(
                _mutation(
                    "plan.custom",
                    repo_path=".agent-state/records/Plan/plan.custom.yaml",
                    after=after,
                ),
            ),
            create_path_policies=("generic",),
        ),
        committed=True,
    )

    assert type(_inspect(context, group, command)) is BundleEvidenceCommittedMatch


@pytest.mark.parametrize(
    "repo_path",
    [
        ".agent-state/records/Plan/plan.legacy.yaml",
        ".agent-state/records/plans/plan.legacy.yaml",
    ],
    ids=["generic", "strict-core-canonical"],
)
def test_bundle_evidence_replays_an_unmarked_historical_core_named_create_at_known_paths(
    fixture_project: Path,
    repo_path: str,
) -> None:
    """Old v3 evidence predates the durable create-path provenance marker."""
    context = load_project_context(fixture_project)
    command = RecordBundleCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="historical_plan_create",
        commands=(
            CreateRecordCommand(
                workspace_id=WORKSPACE_ID,
                request_id=REQUEST_ID,
                record_type="Plan",
                record_id="plan.legacy",
                expected_revision=0,
                fields={"summary": "Historical Plan", "execution_status": "not_started"},
            ),
        ),
    )
    after = _record_document_bytes(
        "plan.legacy",
        {"summary": "Historical Plan", "execution_status": "not_started"},
        metadata={
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/Plan/v1",
        },
        record_type="Plan",
    )
    group = _persist(
        context.state_root,
        _v3_plan(
            command,
            mutations=(_mutation("plan.legacy", repo_path=repo_path, after=after),),
        ),
        committed=True,
    )

    assert type(_inspect(context, group, command)) is BundleEvidenceCommittedMatch


def test_bundle_evidence_rejects_a_generic_path_for_strict_core_create(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    command = RecordBundleCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="strict_core_create",
        commands=(
            CreateRecordCommand(
                workspace_id=WORKSPACE_ID,
                request_id=REQUEST_ID,
                record_type="Plan",
                record_id="plan.core",
                expected_revision=0,
                fields={"summary": "Core Plan", "execution_status": "not_started"},
            ),
        ),
    )
    after = _record_document_bytes(
        "plan.core",
        {"summary": "Core Plan", "execution_status": "not_started"},
        metadata={
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/Plan/v1",
        },
        record_type="Plan",
    )
    group = _persist(
        context.state_root,
        _v3_plan(
            command,
            mutations=(
                _mutation(
                    "plan.core",
                    repo_path=".agent-state/records/Plan/plan.core.yaml",
                    after=after,
                ),
            ),
            create_path_policies=("strict_core",),
        ),
        committed=True,
    )

    assert type(_inspect(context, group, command)) is EvidenceRecoveryRequired


@pytest.mark.parametrize(
    "repo_path",
    [
        ".agent-state/records/archive/unusual-name.yaml",
        ".agent-state/records/nested/archive/unusual-name.yaml",
        ".agent-state/records/legacy/unusual-name.yml",
    ],
    ids=["archive-at-root", "archive-nested", "wrong-suffix"],
)
def test_bundle_evidence_rejects_paths_not_visible_to_record_loader(
    fixture_project: Path,
    repo_path: str,
) -> None:
    context = load_project_context(fixture_project)
    update_before = _record_bytes("task.updated", 2, "mcp-" + "1" * 64)
    update_after = _record_bytes("task.updated", 3, TRANSACTION_ID, summary="Updated")
    mutations = (
        _mutations()[0],
        _mutation(
            "task.updated",
            repo_path=repo_path,
            before=update_before,
            after=update_after,
        ),
        _mutations()[2],
    )
    group = _persist(context.state_root, _v3_plan(mutations=mutations), committed=True)

    assert type(_inspect(context, group)) is EvidenceRecoveryRequired


def test_record_change_rejects_fabricated_or_inconsistent_after_state() -> None:
    after = DurableRecord(
        "task.created",
        "task",
        1,
        "present",
        {
            "id": "task.created",
            "type": "task",
            "summary": "Created",
            "status": "active",
            "_meta": {"revision": 1, "last_transaction": TRANSACTION_ID},
        },
    )

    with pytest.raises((TypeError, ValueError)):
        DurableRecordChange("delete", "task.created", "task", 1, "deleted", after)
    with pytest.raises((TypeError, ValueError)):
        DurableRecordChange("create", "task.created", "task", 1, "present", None)
    with pytest.raises((TypeError, ValueError)):
        DurableRecordChange("update", "another-id", "task", 1, "present", after)


def test_record_change_rejects_create_revision_other_than_one() -> None:
    after = DurableRecord(
        "task.created",
        "task",
        2,
        "present",
        {
            "id": "task.created",
            "type": "task",
            "summary": "Impossible create revision",
            "status": "active",
            "_meta": {"revision": 2, "last_transaction": TRANSACTION_ID},
        },
    )

    with pytest.raises(ValueError, match="create changes require revision one"):
        DurableRecordChange("create", "task.created", "task", 2, "present", after)


@pytest.mark.parametrize(
    "bad_mutations",
    [
        (
            FileMutation(
                repo_path=".agent-state/records/task/wrong-file.yaml",
                after_blob_hash=blob_hash(_record_bytes("task.created", 1, TRANSACTION_ID)),
                after_bytes_b64=base64.b64encode(
                    _record_bytes("task.created", 1, TRANSACTION_ID)
                ).decode("ascii"),
            ),
            *_mutations()[1:],
        ),
        (
            _mutations()[0],
            _mutation(
                "task.updated",
                repo_path="docs/unusual-name.yaml",
                before=_record_bytes("task.updated", 2, "mcp-" + "1" * 64),
                after=_record_bytes("task.updated", 3, TRANSACTION_ID, summary="Updated"),
            ),
            _mutations()[2],
        ),
        (
            _mutation("task.created", after=b"not-a-record\n"),
            *_mutations()[1:],
        ),
        (
            _mutation(
                "task.created",
                after=_record_bytes("wrong-id", 1, TRANSACTION_ID),
            ),
            *_mutations()[1:],
        ),
        (
            _mutation(
                "task.created",
                after=_record_bytes("task.created", 2, TRANSACTION_ID),
            ),
            *_mutations()[1:],
        ),
    ],
    ids=[
        "create-repo-path",
        "update-outside-records",
        "selected-bytes",
        "record-identity",
        "record-revision",
    ],
)
def test_committed_bundle_rejects_invalid_selected_history(
    fixture_project: Path,
    bad_mutations: tuple[FileMutation, ...],
) -> None:
    context = load_project_context(fixture_project)
    group = _persist(context.state_root, _v3_plan(mutations=bad_mutations), committed=True)

    assert type(_inspect(context, group)) is EvidenceRecoveryRequired


@pytest.mark.parametrize(
    "bad_before",
    [
        _record_bytes("wrong-id", 2, "mcp-" + "1" * 64),
        _record_bytes(
            "task.updated",
            2,
            "mcp-" + "1" * 64,
            record_type="plan",
        ),
        _record_bytes("task.updated", 1, "mcp-" + "1" * 64),
        b"not-a-record\n",
    ],
    ids=["record-id", "record-type", "revision", "invalid-record"],
)
def test_committed_update_rejects_invalid_historical_before_state(
    fixture_project: Path,
    bad_before: bytes,
) -> None:
    context = load_project_context(fixture_project)
    update_after = _record_bytes("task.updated", 3, TRANSACTION_ID, summary="Updated")
    mutations = (
        _mutations()[0],
        _mutation("task.updated", before=bad_before, after=update_after),
        _mutations()[2],
    )
    group = _persist(context.state_root, _v3_plan(mutations=mutations), committed=True)

    assert type(_inspect(context, group)) is EvidenceRecoveryRequired


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_committed_existing_change_rejects_before_owned_by_current_transaction(
    fixture_project: Path,
    operation: str,
) -> None:
    context = load_project_context(fixture_project)
    mutations = list(_mutations())
    if operation == "update":
        mutations[1] = _mutation(
            "task.updated",
            before=_record_bytes("task.updated", 2, TRANSACTION_ID),
            after=_record_bytes("task.updated", 3, TRANSACTION_ID, summary="Updated"),
        )
    else:
        mutations[2] = _mutation(
            "task.deleted",
            before=_record_bytes("task.deleted", 5, TRANSACTION_ID),
        )
    group = _persist(
        context.state_root,
        _v3_plan(mutations=tuple(mutations)),
        committed=True,
    )

    assert type(_inspect(context, group)) is EvidenceRecoveryRequired


def test_committed_bundle_rejects_tampered_recovery_payload(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    group = _persist(context.state_root, _v3_plan(), committed=True)
    assert group.recovery is not None
    group.recovery.write_bytes(group.recovery.read_bytes() + b"# tampered\n")

    assert type(_inspect(context, group)) is EvidenceRecoveryRequired


@pytest.mark.parametrize("plan_factory", [_v1_plan, _v2_plan], ids=["v1", "v2"])
@pytest.mark.parametrize("committed", [False, True], ids=["prepared", "committed"])
def test_v3_inspector_classifies_other_valid_plan_versions_as_request_reused(
    fixture_project: Path,
    plan_factory: Callable[[], TransactionPlan | McpTransactionPlanV2],
    committed: bool,
) -> None:
    context = load_project_context(fixture_project)
    group = _persist(context.state_root, plan_factory(), committed=committed)

    assert type(_inspect(context, group)) is EvidenceRequestReused


def test_v3_inspector_checks_request_identity_before_pending_state(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    group = _persist(
        context.state_root,
        _v3_plan(command_name="different-command"),
        committed=False,
    )

    assert type(_inspect(context, group)) is EvidenceRequestReused


def test_v3_inspector_requires_recovery_for_matching_prepared_plan(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    group = _persist(context.state_root, _v3_plan(), committed=False)

    assert type(_inspect(context, group)) is EvidenceRecoveryRequired


def test_bundle_inspector_rechecks_request_identity_after_its_fresh_read(
    fixture_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from asgs.transactions import bundle_evidence

    context = load_project_context(fixture_project)
    command = _commands()
    group = _persist(context.state_root, _v3_plan(command), committed=True)
    observed = bundle_evidence.read_requested_artifacts(context, group, TRANSACTION_ID)
    assert observed.transaction_hash is not None
    changed = _v3_plan(
        command,
        fingerprint="sha256:" + "c" * 64,
        command_name="changed_after_first_read",
    )
    changed_fresh = bundle_evidence._RequestedArtifacts(
        context,
        group,
        TRANSACTION_ID,
        JournalEntry(JournalState.COMMITTED, changed, observed.transaction_hash),
        _journal_bytes(JournalEntry(JournalState.PREPARED, changed)),
    )
    reads = iter((observed, changed_fresh))
    monkeypatch.setattr(
        bundle_evidence,
        "read_requested_artifacts",
        lambda *_args, **_kwargs: next(reads),
    )

    result = bundle_evidence.inspect_mcp_bundle_transaction_evidence(
        context,
        group,
        command,
        TRANSACTION_ID,
        fingerprint_record_bundle(command),
    )

    assert type(result) is EvidenceRecoveryRequired


@pytest.mark.parametrize("field", ["workspace_id", "request_id"])
@pytest.mark.parametrize("consumer", ["inspector", "validator"])
def test_bundle_evidence_revalidates_bypassed_inner_transport_identity(
    fixture_project: Path,
    field: str,
    consumer: str,
) -> None:
    context = load_project_context(fixture_project)
    valid = _commands()
    group = _persist(context.state_root, _v3_plan(valid), committed=True)
    malformed = _bundle_with_mismatched_inner_identity(valid, field)

    with pytest.raises(ValueError):
        if consumer == "inspector":
            inspect_mcp_bundle_transaction_evidence(
                context,
                group,
                malformed,
                TRANSACTION_ID,
                fingerprint_record_bundle(malformed),
            )
        else:
            observed = read_requested_artifacts(context, group, TRANSACTION_ID)
            validate_committed_mcp_bundle_evidence(
                observed,
                malformed,
                TRANSACTION_ID,
            )


def test_committed_bundle_rejects_duplicate_command_record_ids(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    first = UpdateRecordCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        record_type="task",
        record_id="task.updated",
        expected_revision=2,
        operations=(SetOperation(field="summary", value="Updated"),),
    )
    second = UpdateRecordCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        record_type="task",
        record_id="task.updated",
        expected_revision=2,
        operations=(SetOperation(field="summary", value="Updated"),),
    )
    command = RecordBundleCommand(
        workspace_id=WORKSPACE_ID,
        request_id=REQUEST_ID,
        command_name="duplicate_record_ids",
        commands=(first, second),
    )
    before = _record_bytes("task.updated", 2, "mcp-" + "1" * 64)
    after = _record_bytes("task.updated", 3, TRANSACTION_ID, summary="Updated")
    mutations = (
        _mutation(
            "task.updated",
            repo_path=".agent-state/records/legacy/first.yaml",
            before=before,
            after=after,
        ),
        _mutation(
            "task.updated",
            repo_path=".agent-state/records/legacy/second.yaml",
            before=before,
            after=after,
        ),
    )
    group = _persist(
        context.state_root,
        _v3_plan(command, mutations=mutations),
        committed=True,
    )

    assert type(_inspect(context, group, command)) is EvidenceRecoveryRequired
