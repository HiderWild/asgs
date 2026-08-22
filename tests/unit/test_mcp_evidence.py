"""Historical MCP transaction evidence is closed and registry-independent."""

from __future__ import annotations

import base64
from pathlib import Path
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.commands.models import CreateRecordCommand
from asgs.commands.models import DeleteRecordCommand, SetOperation, UpdateRecordCommand
from asgs.project import ProjectContext, load_project_context
from asgs.transactions.evidence import (
    _recovery_mutation,
    DurableRecord,
    EvidenceAbsent,
    EvidenceCommittedMatch,
    EvidenceInspection,
    EvidenceRecoveryRequired,
    EvidenceRequestReused,
    decode_historical_record,
    inspect_mcp_transaction_evidence,
)
from asgs.transactions.hashing import blob_hash
from asgs.transactions.journal import JournalState, TransactionJournal
from asgs.transactions.mcp_models import (
    McpTransactionContextV2,
    McpTransactionContextV3,
    McpTransactionPlanV2,
    McpTransactionPlanV3,
    derive_mcp_transaction_id,
)
from asgs.transactions.models import FileMutation, TransactionContext, TransactionPlan
from asgs.transactions.preflight import DurableArtifactGroup


MCP_TRANSACTION_ID = "mcp-" + "a" * 64
MATCHING_FINGERPRINT = "sha256:" + "b" * 64
RECORD_ID = "task.old"
RECORD_TYPE = "retired"
REPO_PATH = f".agent-state/records/{RECORD_TYPE}/{RECORD_ID}.yaml"


def _historical_bytes(*, revision: int = 1, last_transaction: str = MCP_TRANSACTION_ID) -> bytes:
    return (
        f"id: {RECORD_ID}\n"
        f"type: {RECORD_TYPE}\n"
        "removed_field: keep\n"
        "nested:\n"
        "  values: [one, two]\n"
        "_meta:\n"
        f"  revision: {revision}\n"
        f"  last_transaction: {last_transaction}\n"
    ).encode("utf-8")


def _historical_bytes_with_metadata(metadata: dict[str, object]) -> bytes:
    return yaml.safe_dump(
        {
            "id": RECORD_ID,
            "type": RECORD_TYPE,
            "removed_field": "keep",
            "nested": {"values": ["one", "two"]},
            "_meta": metadata,
        },
        sort_keys=False,
    ).encode("utf-8")


def _command() -> CreateRecordCommand:
    return CreateRecordCommand(
        workspace_id=UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517"),
        request_id="historical-evidence",
        record_type=RECORD_TYPE,
        record_id=RECORD_ID,
        expected_revision=0,
        fields={},
    )


def _mcp_plan(
    *,
    fingerprint: str = MATCHING_FINGERPRINT,
    mutation: FileMutation | None = None,
) -> McpTransactionPlanV2:
    selected = _historical_bytes()
    return McpTransactionPlanV2(
        transaction_id=MCP_TRANSACTION_ID,
        context=McpTransactionContextV2(
            request_id="historical-evidence",
            actor="agent:evidence",
            workspace_id="workspace-evidence",
            branch="codex/bootstrap-read-model",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
            request_fingerprint=fingerprint,
        ),
        mutations=(
            mutation
            or FileMutation(
                repo_path=REPO_PATH,
                after_blob_hash=blob_hash(selected),
                after_bytes_b64=base64.b64encode(selected).decode("ascii"),
            ),
        ),
    )


def _group(root: Path) -> DurableArtifactGroup:
    return _group_for(root, MCP_TRANSACTION_ID)


def _group_for(root: Path, transaction_id: str) -> DurableArtifactGroup:
    return DurableArtifactGroup(
        transaction_id,
        root / "tmp" / "transactions" / f"{transaction_id}.yaml",
        root / "transactions" / "attestations" / f"{transaction_id}.yaml",
        root / "transactions" / "recovery" / f"{transaction_id}.yaml",
        root / "transactions" / "commits" / f"{transaction_id}.yaml",
    )


def _commit(root: Path, plan: McpTransactionPlanV2) -> DurableArtifactGroup:
    journal = TransactionJournal(root)
    journal.prepare(plan)
    attestation = journal.attest(plan.transaction_id)
    journal.mark_committed(plan.transaction_id, attestation.transaction_hash)
    return _group(root)


def _v1_plan() -> TransactionPlan:
    selected = _historical_bytes()
    return TransactionPlan(
        transaction_id=MCP_TRANSACTION_ID,
        context=TransactionContext(
            request_id="historical-evidence",
            actor="agent:evidence",
            workspace_id="workspace-evidence",
            branch="codex/bootstrap-read-model",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
        ),
        mutations=(
            FileMutation(
                repo_path=REPO_PATH,
                after_blob_hash=blob_hash(selected),
                after_bytes_b64=base64.b64encode(selected).decode("ascii"),
            ),
        ),
    )


def _v3_plan() -> McpTransactionPlanV3:
    command = _command()
    transaction_id = derive_mcp_transaction_id(command.workspace_id, command.request_id)
    selected = _historical_bytes(last_transaction=transaction_id)
    return McpTransactionPlanV3(
        transaction_id=transaction_id,
        context=McpTransactionContextV3(
            request_id=command.request_id,
            workspace_id=str(command.workspace_id),
            branch="codex/bootstrap-read-model",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
            request_fingerprint="sha256:" + "e" * 64,
            command_name="historical_bundle",
        ),
        mutations=(
            FileMutation(
                repo_path=REPO_PATH,
                after_blob_hash=blob_hash(selected),
                after_bytes_b64=base64.b64encode(selected).decode("ascii"),
            ),
        ),
    )


def _persist_v3(root: Path, *, committed: bool) -> tuple[str, DurableArtifactGroup]:
    plan = _v3_plan()
    journal = TransactionJournal(root)
    journal.prepare(plan)
    group = _group_for(root, plan.transaction_id)
    if not committed:
        return plan.transaction_id, DurableArtifactGroup(
            plan.transaction_id, group.journal, None, None, None
        )
    attestation = journal.attest(plan.transaction_id)
    journal.mark_committed(plan.transaction_id, attestation.transaction_hash)
    return plan.transaction_id, group


@pytest.mark.parametrize("committed", [False, True], ids=["prepared", "committed"])
def test_v2_inspector_treats_valid_v3_occupant_as_request_reused(
    fixture_project: Path,
    committed: bool,
) -> None:
    context = load_project_context(fixture_project)
    transaction_id, group = _persist_v3(context.state_root, committed=committed)

    result = inspect_mcp_transaction_evidence(
        context,
        group,
        _command(),
        transaction_id,
        MATCHING_FINGERPRINT,
    )

    assert type(result) is EvidenceRequestReused


def test_v2_inspector_requires_recovery_for_malformed_v3_occupant(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    plan = _v3_plan()
    journal_path = context.state_root / "tmp" / "transactions" / f"{plan.transaction_id}.yaml"
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema": "asgs-transaction-journal/v1",
        "transaction_id": plan.transaction_id,
        "state": JournalState.PREPARED.value,
        "plan": {
            **plan.model_dump(mode="json", by_alias=True),
            "mutations": [],
        },
    }
    journal_path.write_text(
        yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="\n"
    )
    group = DurableArtifactGroup(plan.transaction_id, journal_path, None, None, None)

    result = inspect_mcp_transaction_evidence(
        context,
        group,
        _command(),
        plan.transaction_id,
        MATCHING_FINGERPRINT,
    )

    assert type(result) is EvidenceRecoveryRequired


def test_v2_historical_evidence_decoder_still_requires_exactly_one_raw_mutation() -> None:
    mutation = _mcp_plan().mutations[0].model_dump(mode="json")
    payload = yaml.safe_dump(
        {
            "schema": "asgs-transaction-journal/v1",
            "transaction_id": MCP_TRANSACTION_ID,
            "state": JournalState.PREPARED.value,
            "plan": {
                "schema": "asgs-transaction-plan/v2",
                "transaction_id": MCP_TRANSACTION_ID,
                "mutations": [mutation, mutation],
            },
        },
        sort_keys=False,
    ).encode("utf-8")

    with pytest.raises(ValueError, match="exactly one mutation"):
        _recovery_mutation(payload, MCP_TRANSACTION_ID)


def test_historical_card_survives_removed_type_and_field() -> None:
    card = decode_historical_record(_historical_bytes(revision=2), REPO_PATH)

    assert card.record_id == RECORD_ID
    assert card.record_type == RECORD_TYPE
    assert card.revision == 2
    assert card.state == "present"
    assert card.data["removed_field"] == "keep"
    assert card.data["nested"] == {"values": ("one", "two")}
    with pytest.raises(TypeError):
        card.data["removed_field"] = "rewrite"  # type: ignore[index]


@pytest.mark.parametrize(
    "bad",
    [
        b"id: x\nid: y\ntype: task\n",
        b"id: x\ntype: task\nvalue: .nan\n",
        b"[]\n",
        b"id: \ntype: task\n",
        b"id: x\ntype: \n",
        b"id: x\ntype: task\n_meta: {revision: 1}\n",
        b"id: x\ntype: task\n_meta: {revision: 1, last_transaction: tx}\n",
        b"id: x\ntype: task\n? [not, string]\n: value\n",
        b"id: x\ntype: task\nvalue: !!set {one: null}\n",
        b"id: x\ntype: task\nvalue: &loop [*loop]\n",
        b"\xff\n",
    ],
)
def test_historical_card_rejects_invalid_yaml_or_non_json_shapes(bad: bytes) -> None:
    with pytest.raises(ValueError):
        decode_historical_record(bad, REPO_PATH)


def test_historical_card_requires_exact_metadata_and_freezes_nested_values() -> None:
    raw = (
        f"id: {RECORD_ID}\n"
        f"type: {RECORD_TYPE}\n"
        "_meta:\n"
        "  revision: 0\n"
        f"  last_transaction: {MCP_TRANSACTION_ID}\n"
    ).encode("ascii")

    with pytest.raises(ValueError):
        decode_historical_record(raw, REPO_PATH)

    extra_metadata = (
        f"id: {RECORD_ID}\n"
        f"type: {RECORD_TYPE}\n"
        "_meta:\n"
        "  revision: 1\n"
        f"  last_transaction: {MCP_TRANSACTION_ID}\n"
        "  unexpected: false\n"
    ).encode("ascii")
    with pytest.raises(ValueError):
        decode_historical_record(extra_metadata, REPO_PATH)

    cyclic: dict[str, object] = {"id": RECORD_ID, "type": RECORD_TYPE}
    cyclic["cycle"] = cyclic
    with pytest.raises((TypeError, ValueError)):
        DurableRecord(RECORD_ID, RECORD_TYPE, 0, "present", cyclic)


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": f"asgs-record/{RECORD_TYPE}/v1",
        },
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": f"asgs-record/{RECORD_TYPE}/v1",
            "migration_state": "complete",
            "missing_fields": [],
            "migration_notes": [],
        },
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": f"asgs-record/{RECORD_TYPE}/legacy-incomplete/v0",
            "migration_state": "legacy_incomplete",
            "missing_fields": ["removed_required_field"],
            "migration_notes": ["field did not exist in the historical record"],
        },
    ],
    ids=["strict", "migration-complete", "legacy-incomplete"],
)
def test_historical_card_uses_only_structural_metadata_validation(
    metadata: dict[str, object],
) -> None:
    card = decode_historical_record(_historical_bytes_with_metadata(metadata), REPO_PATH)

    assert card.record_type == RECORD_TYPE
    assert card.data["removed_field"] == "keep"
    assert card.data["_meta"] == {
        key: tuple(value) if isinstance(value, list) else value for key, value in metadata.items()
    }


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": f"asgs-record/{RECORD_TYPE}/v1",
            "unknown": True,
        },
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": None,
        },
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
        },
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": f"asgs-record/{RECORD_TYPE}/legacy-incomplete/v0",
            "migration_state": "legacy_incomplete",
            "missing_fields": [],
            "migration_notes": [],
        },
    ],
    ids=["unknown", "explicit-null", "schema-type-mismatch", "illegal-migration"],
)
def test_historical_card_fails_closed_on_invalid_versioned_metadata(
    metadata: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="invalid historical record"):
        decode_historical_record(_historical_bytes_with_metadata(metadata), REPO_PATH)


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": f"asgs-record/{RECORD_TYPE}/v1",
            "unknown": True,
        },
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": None,
        },
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
        },
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": f"asgs-record/{RECORD_TYPE}/legacy-incomplete/v0",
            "migration_state": "legacy_incomplete",
            "missing_fields": [],
            "migration_notes": [],
        },
    ],
    ids=["unknown", "explicit-null", "schema-type-mismatch", "illegal-migration"],
)
def test_committed_invalid_versioned_metadata_requires_recovery(
    fixture_project: Path,
    metadata: dict[str, object],
) -> None:
    context = load_project_context(fixture_project)
    selected = _historical_bytes_with_metadata(metadata)
    group = _commit(
        context.state_root,
        _mcp_plan(
            mutation=FileMutation(
                repo_path=REPO_PATH,
                after_blob_hash=blob_hash(selected),
                after_bytes_b64=base64.b64encode(selected).decode("ascii"),
            )
        ),
    )

    result = inspect_mcp_transaction_evidence(
        context, group, _command(), MCP_TRANSACTION_ID, MATCHING_FINGERPRINT
    )

    assert type(result) is EvidenceRecoveryRequired


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": f"asgs-record/{RECORD_TYPE}/v1",
            "migration_state": "complete",
            "missing_fields": [],
            "migration_notes": [],
        },
        {
            "revision": 1,
            "last_transaction": MCP_TRANSACTION_ID,
            "schema_version": f"asgs-record/{RECORD_TYPE}/legacy-incomplete/v0",
            "migration_state": "legacy_incomplete",
            "missing_fields": ["removed_required_field"],
            "migration_notes": [],
        },
    ],
    ids=["complete", "legacy-incomplete"],
)
def test_committed_create_returns_all_valid_historical_metadata(
    fixture_project: Path,
    metadata: dict[str, object],
) -> None:
    context = load_project_context(fixture_project)
    selected = _historical_bytes_with_metadata(metadata)
    group = _commit(
        context.state_root,
        _mcp_plan(
            mutation=FileMutation(
                repo_path=REPO_PATH,
                after_blob_hash=blob_hash(selected),
                after_bytes_b64=base64.b64encode(selected).decode("ascii"),
            )
        ),
    )

    result = inspect_mcp_transaction_evidence(
        context, group, _command(), MCP_TRANSACTION_ID, MATCHING_FINGERPRINT
    )

    assert type(result) is EvidenceCommittedMatch
    assert result.evidence.record.data["_meta"] == {
        key: tuple(value) if isinstance(value, list) else value for key, value in metadata.items()
    }


def test_legacy_two_key_evidence_inspection_does_not_rewrite_durable_artifacts(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    selected = _historical_bytes()
    plan = _mcp_plan()
    mutation = plan.mutations[0]
    assert base64.b64decode(mutation.after_bytes_b64 or "", validate=True) == selected
    assert mutation.after_blob_hash == blob_hash(selected)
    group = _commit(context.state_root, plan)
    paths = tuple(
        path
        for path in (group.journal, group.attestation, group.recovery, group.commit)
        if path is not None and path.is_file()
    )
    before = {path: path.read_bytes() for path in paths}

    result = inspect_mcp_transaction_evidence(
        context, group, _command(), MCP_TRANSACTION_ID, MATCHING_FINGERPRINT
    )

    assert type(result) is EvidenceCommittedMatch
    assert {path: path.read_bytes() for path in paths} == before


def _scenario_group(context: ProjectContext, scenario: str) -> DurableArtifactGroup | None:
    root = context.state_root
    if scenario == "absent":
        return None
    if scenario == "committed_match":
        return _commit(root, _mcp_plan())
    if scenario == "v1_occupant":
        journal = TransactionJournal(root)
        plan = _v1_plan()
        journal.prepare(plan)
        attestation = journal.attest(plan.transaction_id)
        journal.mark_committed(plan.transaction_id, attestation.transaction_hash)
        return _group(root)
    if scenario == "fingerprint_mismatch":
        return _commit(root, _mcp_plan(fingerprint="sha256:" + "c" * 64))
    if scenario == "pending":
        TransactionJournal(root).prepare(_mcp_plan())
        group = _group(root)
        return DurableArtifactGroup(MCP_TRANSACTION_ID, group.journal, None, None, None)
    if scenario == "quarantined":
        journal = TransactionJournal(root)
        journal.prepare(_mcp_plan())
        journal.mark_quarantined(MCP_TRANSACTION_ID, "test quarantine")
        group = _group(root)
        return DurableArtifactGroup(MCP_TRANSACTION_ID, group.journal, None, None, None)
    if scenario == "malformed":
        TransactionJournal(root).prepare(_mcp_plan())
        group = _group(root)
        assert group.journal is not None
        group.journal.write_bytes(b"not: [valid\n")
        return DurableArtifactGroup(MCP_TRANSACTION_ID, group.journal, None, None, None)
    if scenario == "shape_mismatch":
        selected = _historical_bytes()
        mutation = FileMutation(
            repo_path=REPO_PATH,
            before_blob_hash=blob_hash(selected),
            before_bytes_b64=base64.b64encode(selected).decode("ascii"),
            after_blob_hash=blob_hash(selected),
            after_bytes_b64=base64.b64encode(selected).decode("ascii"),
        )
        return _commit(root, _mcp_plan(mutation=mutation))
    if scenario == "blob_hash_mismatch":
        group = _commit(root, _mcp_plan())
        assert group.recovery is not None
        recovery = group.recovery.read_bytes()
        group.recovery.write_bytes(recovery + b"# tampered\n")
        return group
    if scenario == "attestation_mismatch":
        group = _commit(root, _mcp_plan())
        assert group.attestation is not None
        document = yaml.safe_load(group.attestation.read_text(encoding="utf-8"))
        assert type(document) is dict
        document["transaction_hash"] = "sha256:" + "d" * 64
        group.attestation.write_text(
            yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="\n"
        )
        return group
    if scenario == "orphaned":
        orphan = root / "transactions" / "commits" / f"{MCP_TRANSACTION_ID}.yaml"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_text("schema: asgs-transaction-commit/v1\n", encoding="utf-8")
        return DurableArtifactGroup(MCP_TRANSACTION_ID, None, None, None, orphan)
    raise AssertionError(f"unknown evidence scenario: {scenario}")


@pytest.mark.parametrize(
    ("scenario", "expected_type"),
    [
        ("absent", EvidenceAbsent),
        ("committed_match", EvidenceCommittedMatch),
        ("v1_occupant", EvidenceRequestReused),
        ("fingerprint_mismatch", EvidenceRequestReused),
        ("pending", EvidenceRecoveryRequired),
        ("quarantined", EvidenceRecoveryRequired),
        ("malformed", EvidenceRecoveryRequired),
        ("shape_mismatch", EvidenceRecoveryRequired),
        ("blob_hash_mismatch", EvidenceRecoveryRequired),
        ("attestation_mismatch", EvidenceRecoveryRequired),
        ("orphaned", EvidenceRecoveryRequired),
    ],
)
def test_inspector_returns_closed_decision(
    fixture_project: Path, scenario: str, expected_type: type[EvidenceInspection]
) -> None:
    context = load_project_context(fixture_project)
    group = _scenario_group(context, scenario)

    result = inspect_mcp_transaction_evidence(
        context,
        group,
        _command(),
        MCP_TRANSACTION_ID,
        MATCHING_FINGERPRINT,
    )

    assert type(result) is expected_type
    if isinstance(result, EvidenceCommittedMatch):
        assert result.evidence.transaction_id == MCP_TRANSACTION_ID
        assert result.evidence.record.record_id == RECORD_ID
        assert result.evidence.record.record_type == RECORD_TYPE
        assert result.evidence.record.revision == 1
        assert result.evidence.record.state == "present"
    else:
        assert not hasattr(result, "plan")


def test_committed_create_requires_revision_one(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    invalid_after = _historical_bytes(revision=2)
    group = _commit(
        context.state_root,
        _mcp_plan(
            mutation=FileMutation(
                repo_path=REPO_PATH,
                after_blob_hash=blob_hash(invalid_after),
                after_bytes_b64=base64.b64encode(invalid_after).decode("ascii"),
            )
        ),
    )

    result = inspect_mcp_transaction_evidence(
        context, group, _command(), MCP_TRANSACTION_ID, MATCHING_FINGERPRINT
    )

    assert type(result) is EvidenceRecoveryRequired


def test_committed_create_requires_last_transaction_binding(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    invalid_after = _historical_bytes(
        revision=1,
        last_transaction="mcp-" + "d" * 64,
    )
    group = _commit(
        context.state_root,
        _mcp_plan(
            mutation=FileMutation(
                repo_path=REPO_PATH,
                after_blob_hash=blob_hash(invalid_after),
                after_bytes_b64=base64.b64encode(invalid_after).decode("ascii"),
            )
        ),
    )

    result = inspect_mcp_transaction_evidence(
        context, group, _command(), MCP_TRANSACTION_ID, MATCHING_FINGERPRINT
    )

    assert type(result) is EvidenceRecoveryRequired


def test_committed_update_requires_incremented_revision(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    previous_transaction = "mcp-" + "c" * 64
    before = _historical_bytes(revision=2, last_transaction=previous_transaction)
    invalid_after = _historical_bytes(revision=2)
    mutation = FileMutation(
        repo_path=REPO_PATH,
        before_blob_hash=blob_hash(before),
        before_bytes_b64=base64.b64encode(before).decode("ascii"),
        after_blob_hash=blob_hash(invalid_after),
        after_bytes_b64=base64.b64encode(invalid_after).decode("ascii"),
    )
    group = _commit(context.state_root, _mcp_plan(mutation=mutation))
    command = UpdateRecordCommand(
        workspace_id=UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517"),
        request_id="historical-evidence",
        record_type=RECORD_TYPE,
        record_id=RECORD_ID,
        expected_revision=2,
        operations=(SetOperation(field="removed_field", value="new"),),
    )

    result = inspect_mcp_transaction_evidence(
        context, group, command, MCP_TRANSACTION_ID, MATCHING_FINGERPRINT
    )

    assert type(result) is EvidenceRecoveryRequired


def test_committed_update_requires_last_transaction_binding(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    previous_transaction = "mcp-" + "c" * 64
    before = _historical_bytes(revision=2, last_transaction=previous_transaction)
    invalid_after = _historical_bytes(
        revision=3,
        last_transaction=previous_transaction,
    )
    mutation = FileMutation(
        repo_path=REPO_PATH,
        before_blob_hash=blob_hash(before),
        before_bytes_b64=base64.b64encode(before).decode("ascii"),
        after_blob_hash=blob_hash(invalid_after),
        after_bytes_b64=base64.b64encode(invalid_after).decode("ascii"),
    )
    group = _commit(context.state_root, _mcp_plan(mutation=mutation))
    command = UpdateRecordCommand(
        workspace_id=UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517"),
        request_id="historical-evidence",
        record_type=RECORD_TYPE,
        record_id=RECORD_ID,
        expected_revision=2,
        operations=(SetOperation(field="removed_field", value="new"),),
    )

    result = inspect_mcp_transaction_evidence(
        context, group, command, MCP_TRANSACTION_ID, MATCHING_FINGERPRINT
    )

    assert type(result) is EvidenceRecoveryRequired


def test_committed_delete_returns_before_card_at_the_expected_revision(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    before = _historical_bytes(revision=2, last_transaction="mcp-" + "d" * 64)
    mutation = FileMutation(
        repo_path=REPO_PATH,
        before_blob_hash=blob_hash(before),
        before_bytes_b64=base64.b64encode(before).decode("ascii"),
    )
    group = _commit(context.state_root, _mcp_plan(mutation=mutation))
    command = DeleteRecordCommand(
        workspace_id=UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517"),
        request_id="historical-evidence",
        record_type=RECORD_TYPE,
        record_id=RECORD_ID,
        expected_revision=2,
    )

    result = inspect_mcp_transaction_evidence(
        context, group, command, MCP_TRANSACTION_ID, MATCHING_FINGERPRINT
    )

    assert type(result) is EvidenceCommittedMatch
    assert result.evidence.record.state == "deleted"
    assert result.evidence.record.revision == command.expected_revision
