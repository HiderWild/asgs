"""Durable MCP transaction topology preflight."""

from __future__ import annotations

import base64
from pathlib import Path
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import load_project_context
from asgs.transactions import (
    McpTransactionContextV2,
    McpTransactionContextV3,
    McpTransactionPlanV2,
    McpTransactionPlanV3,
    derive_mcp_transaction_id,
)
from asgs.transactions.hashing import blob_hash
from asgs.transactions.journal import TransactionJournal
from asgs.transactions.models import FileMutation
from asgs.transactions.preflight import (
    DurableArtifactGroup,
    DurableTopology,
    preflight_durable_topology,
)
from asgs.transactions.recovery import recover_transactions


MCP_TRANSACTION_ID = "mcp-" + "a" * 64


def _plan() -> McpTransactionPlanV2:
    payload = b"after"
    return McpTransactionPlanV2(
        transaction_id=MCP_TRANSACTION_ID,
        context=McpTransactionContextV2(
            request_id="preflight-request",
            actor="agent:preflight",
            workspace_id="workspace-preflight",
            branch="codex/bootstrap-read-model",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
            request_fingerprint="sha256:" + "b" * 64,
        ),
        mutations=(
            FileMutation(
                repo_path="records/preflight-matrix.bin",
                after_blob_hash=blob_hash(payload),
                after_bytes_b64="YWZ0ZXI=",
            ),
        ),
    )


def _v3_plan(request_id: str, repo_path: str) -> McpTransactionPlanV3:
    workspace_id = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    payload = request_id.encode("utf-8")
    return McpTransactionPlanV3(
        transaction_id=derive_mcp_transaction_id(workspace_id, request_id),
        context=McpTransactionContextV3(
            request_id=request_id,
            workspace_id=str(workspace_id),
            branch="codex/architecture-cache-design",
            base_commit="e" * 40,
            engine_version="0.1.0",
            schema_revision=1,
            request_fingerprint="sha256:" + "f" * 64,
            command_name="apply_record_bundle",
        ),
        mutations=(
            FileMutation(
                repo_path=repo_path,
                after_blob_hash=blob_hash(payload),
                after_bytes_b64=base64.b64encode(payload).decode("ascii"),
            ),
        ),
    )


def _path(root: Path, category: str) -> Path:
    if category == "J":
        return root / "tmp" / "transactions" / f"{MCP_TRANSACTION_ID}.yaml"
    directories = {"A": "attestations", "R": "recovery", "C": "commits"}
    return root / "transactions" / directories[category] / f"{MCP_TRANSACTION_ID}.yaml"


def _materialize_presence(root: Path, presence: str) -> None:
    journal = TransactionJournal(root)
    plan = _plan()
    journal.prepare(plan)
    attestation = journal.attest(plan.transaction_id)
    journal.mark_committed(plan.transaction_id, attestation.transaction_hash)
    payloads = {category: _path(root, category).read_bytes() for category in "JARC"}
    for category in "JARC":
        _path(root, category).unlink()
    for category, present in zip("JARC", presence, strict=True):
        if present == "1":
            path = _path(root, category)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payloads[category])


def _replace_journal_state(root: Path, state: str, *, reason: str | None = None) -> None:
    path = _path(root, "J")
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    document["state"] = state
    if reason is None:
        document.pop("quarantine_reason", None)
    else:
        document["quarantine_reason"] = reason
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="\n")


@pytest.mark.parametrize(
    ("presence", "permitted"),
    [
        ("0000", True),
        ("0001", False),
        ("0010", False),
        ("0011", False),
        ("0100", False),
        ("0101", False),
        ("0110", False),
        ("0111", True),
        ("1000", True),
        ("1001", False),
        ("1010", False),
        ("1011", False),
        ("1100", True),
        ("1101", False),
        ("1110", True),
        ("1111", True),
    ],
)
def test_mcp_durable_presence_matrix_is_validated_before_target_writes(
    fixture_project: Path, presence: str, permitted: bool
) -> None:
    context = load_project_context(fixture_project)
    target = context.root / "records" / "preflight-matrix.bin"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"target-before")
    before = target.read_bytes()
    _materialize_presence(context.state_root, presence)

    if permitted:
        topology = preflight_durable_topology(context)
        if presence == "0000":
            assert topology.groups == {}
        else:
            assert set(topology.groups) == {MCP_TRANSACTION_ID}
    else:
        with pytest.raises(AsgsError) as caught:
            preflight_durable_topology(context)
        assert caught.value.code is ErrorCode.RECOVERY_REQUIRED

    assert target.read_bytes() == before


def test_v3_preflight_accepts_prepared_and_cleaned_committed_groups(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    journal = TransactionJournal(context.state_root)
    prepared = _v3_plan("preflight-v3-prepared", "records/v3-prepared.bin")
    committed = _v3_plan("preflight-v3-committed", "records/v3-committed.bin")
    journal.prepare(prepared)
    journal.prepare(committed)
    attestation = journal.attest(committed.transaction_id)
    journal.mark_committed(committed.transaction_id, attestation.transaction_hash)
    journal.cleanup_committed(committed.transaction_id)

    topology = preflight_durable_topology(context)

    assert topology.groups[prepared.transaction_id].presence == (True, False, False, False)
    assert topology.groups[committed.transaction_id].presence == (False, True, True, True)


@pytest.mark.parametrize(
    ("presence", "state"),
    [
        ("0111", "COMMITTED"),
        ("1000", "PREPARED"),
        ("1000", "QUARANTINED"),
        ("1100", "PREPARED"),
        ("1110", "PREPARED"),
        ("1110", "QUARANTINED"),
        ("1111", "PREPARED"),
    ],
)
def test_permitted_mcp_presence_rows_have_their_required_journal_state(
    fixture_project: Path, presence: str, state: str
) -> None:
    context = load_project_context(fixture_project)
    _materialize_presence(context.state_root, presence)
    if state == "QUARANTINED":
        _replace_journal_state(context.state_root, state, reason="preflight test")

    topology = preflight_durable_topology(context)

    assert topology.groups[MCP_TRANSACTION_ID].presence == tuple(bit == "1" for bit in presence)


@pytest.mark.parametrize("presence", ["1000", "1100", "1110"])
def test_committed_journal_is_rejected_without_a_complete_committed_topology(
    fixture_project: Path, presence: str
) -> None:
    context = load_project_context(fixture_project)
    target = context.root / "records" / "preflight-invalid-state.bin"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"target-before")
    _materialize_presence(context.state_root, presence)
    _replace_journal_state(context.state_root, "COMMITTED")

    with pytest.raises(AsgsError) as caught:
        preflight_durable_topology(context)

    assert caught.value.code is ErrorCode.RECOVERY_REQUIRED
    assert target.read_bytes() == b"target-before"


def test_quarantined_journal_with_a_commit_marker_is_rejected(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    _materialize_presence(context.state_root, "1111")
    _replace_journal_state(context.state_root, "QUARANTINED", reason="must not commit")

    with pytest.raises(AsgsError) as caught:
        preflight_durable_topology(context)

    assert caught.value.code is ErrorCode.RECOVERY_REQUIRED


@pytest.mark.parametrize("state", ["COMMITTED", "QUARANTINED"])
def test_complete_mcp_topology_requires_a_prepared_journal(
    fixture_project: Path, state: str
) -> None:
    context = load_project_context(fixture_project)
    _materialize_presence(context.state_root, "1111")
    _replace_journal_state(
        context.state_root,
        state,
        reason=None if state == "COMMITTED" else "must not commit",
    )

    with pytest.raises(AsgsError) as caught:
        preflight_durable_topology(context)

    assert caught.value.code is ErrorCode.RECOVERY_REQUIRED


@pytest.mark.parametrize("category", list("JARC"))
def test_exact_owned_temp_is_removed_and_never_becomes_durable_evidence(
    fixture_project: Path, category: str
) -> None:
    context = load_project_context(fixture_project)
    final = _path(context.state_root, category)
    owned_temp = final.parent / f".{MCP_TRANSACTION_ID}.yaml.ab12_cd3.tmp"
    owned_temp.parent.mkdir(parents=True, exist_ok=True)
    owned_temp.write_text("not durable yaml", encoding="utf-8")

    topology = preflight_durable_topology(context)

    assert not owned_temp.exists()
    assert topology.groups == {}


@pytest.mark.parametrize("category", list("JARC"))
def test_near_miss_temp_is_rejected_instead_of_being_deleted(
    fixture_project: Path, category: str
) -> None:
    context = load_project_context(fixture_project)
    final = _path(context.state_root, category)
    near_miss = final.parent / f".{MCP_TRANSACTION_ID}.yaml.short.tmp"
    near_miss.parent.mkdir(parents=True, exist_ok=True)
    near_miss.write_text("not durable yaml", encoding="utf-8")

    with pytest.raises(AsgsError) as caught:
        preflight_durable_topology(context)

    assert caught.value.code is ErrorCode.RECOVERY_REQUIRED
    assert near_miss.exists()


def test_unknown_direct_child_is_rejected_without_deleting_it(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    unknown = context.state_root / "tmp" / "transactions" / "README.txt"
    unknown.parent.mkdir(parents=True, exist_ok=True)
    unknown.write_text("not durable evidence", encoding="utf-8")

    with pytest.raises(AsgsError) as caught:
        preflight_durable_topology(context)

    assert caught.value.code is ErrorCode.RECOVERY_REQUIRED
    assert unknown.exists()


def test_journal_mutation_blob_hash_is_verified_without_an_attestation(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    _materialize_presence(context.state_root, "1000")
    path = _path(context.state_root, "J")
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    document["plan"]["mutations"][0]["after_blob_hash"] = "sha256:" + "c" * 64
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="\n")

    with pytest.raises(AsgsError) as caught:
        preflight_durable_topology(context)

    assert caught.value.code is ErrorCode.RECOVERY_REQUIRED


@pytest.mark.parametrize("artifact", ["R", "A", "C"])
def test_committed_durable_artifact_hash_tampering_is_rejected(
    fixture_project: Path, artifact: str
) -> None:
    context = load_project_context(fixture_project)
    _materialize_presence(context.state_root, "0111")
    path = _path(context.state_root, artifact)
    if artifact == "R":
        path.write_bytes(path.read_bytes() + b"# tampered recovery payload\n")
    else:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(document, dict)
        field = "transaction_hash" if artifact == "A" else "recovery_payload_hash"
        document[field] = "sha256:" + "d" * 64
        path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="\n")

    with pytest.raises(AsgsError) as caught:
        preflight_durable_topology(context)

    assert caught.value.code is ErrorCode.RECOVERY_REQUIRED


def test_durable_topology_groups_are_immutable() -> None:
    group = DurableArtifactGroup(MCP_TRANSACTION_ID, None, None, None, None)
    topology = DurableTopology({MCP_TRANSACTION_ID: group})

    with pytest.raises(TypeError):
        topology.groups[MCP_TRANSACTION_ID] = group  # type: ignore[index]


def test_recovery_preflights_unrelated_invalid_evidence_before_target_writes(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    target = context.root / "records" / "preflight-blocked.bin"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"before")
    _materialize_presence(context.state_root, "0001")
    valid_transaction_id = "mcp-" + "c" * 64
    valid_plan = McpTransactionPlanV2(
        transaction_id=valid_transaction_id,
        context=_plan().context,
        mutations=(
            FileMutation(
                repo_path="records/preflight-blocked.bin",
                before_blob_hash=blob_hash(b"before"),
                before_bytes_b64="YmVmb3Jl",
                after_blob_hash=blob_hash(b"after"),
                after_bytes_b64="YWZ0ZXI=",
            ),
        ),
    )
    TransactionJournal(context.state_root).prepare(valid_plan)

    with pytest.raises(AsgsError) as caught:
        recover_transactions(context)

    assert caught.value.code is ErrorCode.RECOVERY_REQUIRED
    assert target.read_bytes() == b"before"
