"""Durable prepared journal, attestation, and commit-marker contracts."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

import asgs.transactions as transactions
from asgs.transactions.hashing import blob_hash, semantic_hash
from asgs.transactions.journal import (
    JournalEntry,
    JournalState,
    TransactionAttestation,
    TransactionJournal,
)
from asgs.transactions.models import FileMutation, TransactionPlan


_PARENT_HASH = "sha256:" + "b" * 64
_V3_MCP_ID = "mcp-2f519360d9be98a14e5d0d05acae188120bbd6f247b2019fb37b99844597030e"


def _v3_mutation(repo_path: str, payload: bytes) -> FileMutation:
    return FileMutation(
        repo_path=repo_path,
        after_blob_hash=blob_hash(payload),
        after_bytes_b64=base64.b64encode(payload).decode("ascii"),
    )


def _v3_plan(*mutations: FileMutation) -> Any:
    return transactions.McpTransactionPlanV3(
        transaction_id=_V3_MCP_ID,
        context=transactions.McpTransactionContextV3(
            request_id="bundle-request-1",
            workspace_id="3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            branch="codex/bootstrap-read-model",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
            request_fingerprint="sha256:" + "b" * 64,
            command_name="records.bundle",
        ),
        mutations=mutations,
    )


def _attest_and_commit(
    journal: TransactionJournal, plan: TransactionPlan
) -> tuple[TransactionAttestation, JournalEntry]:
    journal.prepare(plan)
    attestation = journal.attest(plan.transaction_id, parent_transactions=(_PARENT_HASH,))
    committed = journal.mark_committed(plan.transaction_id, attestation.transaction_hash)
    return attestation, committed


def _self_hash_forged_attestation(path: Path) -> str:
    payload: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    payload["context"]["actor"] = "agent:forged"
    payload["operations"][0]["repo_path"] = "/absolute/forged.yaml"
    payload.pop("transaction_hash")
    forged_hash = semantic_hash(payload)
    payload["transaction_hash"] = forged_hash
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
        newline="\n",
    )
    return forged_hash


def test_pending_transaction_ids_lists_valid_journals_in_sorted_order(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan.model_copy(update={"transaction_id": "txn.z"}))
    journal.prepare(transaction_plan.model_copy(update={"transaction_id": "txn.a"}))
    (tmp_path / "tmp" / "transactions" / "README.txt").write_text(
        "transient transaction journals\n", encoding="utf-8"
    )

    assert journal.pending_transaction_ids() == ("txn.a", "txn.z")


def test_pending_transaction_ids_includes_malformed_valid_journal_candidates(
    tmp_path: Path,
) -> None:
    journals_path = tmp_path / "tmp" / "transactions"
    journals_path.mkdir(parents=True)
    (journals_path / "broken.yaml").write_text("journal: [\n", encoding="utf-8")

    assert TransactionJournal(tmp_path).pending_transaction_ids() == ("broken",)


def test_pending_transaction_ids_propagates_journal_directory_structure_error(
    tmp_path: Path,
) -> None:
    journals_path = tmp_path / "tmp" / "transactions"
    journals_path.parent.mkdir(parents=True)
    journals_path.write_text("not a directory\n", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        TransactionJournal(tmp_path).pending_transaction_ids()


def test_try_load_returns_none_only_when_journal_and_commit_marker_are_absent(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)

    assert journal.try_load("txn.missing") is None

    _, committed = _attest_and_commit(journal, transaction_plan)
    assert journal.try_load(transaction_plan.transaction_id) == committed


def test_try_load_propagates_journal_directory_structure_error(tmp_path: Path) -> None:
    journals_path = tmp_path / "tmp" / "transactions"
    journals_path.parent.mkdir(parents=True)
    journals_path.write_text("not a directory\n", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        TransactionJournal(tmp_path).try_load("txn.test")


def test_try_load_propagates_malformed_journal_evidence(tmp_path: Path) -> None:
    journals_path = tmp_path / "tmp" / "transactions"
    journals_path.mkdir(parents=True)
    (journals_path / "broken.yaml").write_text("journal: [\n", encoding="utf-8")

    with pytest.raises(yaml.YAMLError):
        TransactionJournal(tmp_path).try_load("broken")


def test_journal_round_trips_the_full_plan_and_commits_only_after_attestation(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)

    prepared = journal.prepare(transaction_plan)

    assert prepared.state is JournalState.PREPARED
    assert prepared.plan == transaction_plan
    assert journal.load(transaction_plan.transaction_id) == prepared
    prepared_path = tmp_path / "tmp" / "transactions" / "txn.test.0001.yaml"
    assert prepared_path.is_file()
    prepared_bytes = prepared_path.read_bytes()
    assert b"\r" not in prepared_bytes
    assert b"before_bytes_b64:" in prepared_bytes
    assert b"after_bytes_b64:" in prepared_bytes

    attestation = journal.attest(transaction_plan.transaction_id)
    assert prepared_path.is_file(), "attestation must not hide PREPARED crash recovery"
    committed = journal.mark_committed(
        transaction_plan.transaction_id, attestation.transaction_hash
    )

    assert committed.state is JournalState.COMMITTED
    assert committed.plan == transaction_plan
    assert committed.transaction_hash == attestation.transaction_hash
    assert journal.load(transaction_plan.transaction_id) == committed
    assert prepared_path.is_file(), "COMMITTED recovery must remain discoverable for cleanup"
    assert journal.pending_transaction_ids() == (transaction_plan.transaction_id,)
    journal.cleanup_committed(transaction_plan.transaction_id)
    assert not prepared_path.exists()
    assert journal.pending_transaction_ids() == ()


def test_v3_prepare_load_attest_and_recovery_round_trip_preserves_request_order(
    tmp_path: Path,
) -> None:
    plan = _v3_plan(
        _v3_mutation("records/zeta.yaml", b"zeta\n"),
        _v3_mutation("records/alpha.yaml", b"alpha\n"),
    )
    journal = TransactionJournal(tmp_path)

    prepared = journal.prepare(plan)
    prepared_path = tmp_path / "tmp" / "transactions" / f"{plan.transaction_id}.yaml"
    prepared_bytes = prepared_path.read_bytes()

    assert prepared.state is JournalState.PREPARED
    assert journal.load(plan.transaction_id) == prepared
    assert prepared_bytes.startswith(b"schema: asgs-transaction-journal/v1\n")
    assert b"  schema: asgs-transaction-plan/v3\n" in prepared_bytes

    attestation = journal.attest(plan.transaction_id)
    attestation_path = tmp_path / "transactions" / "attestations" / f"{plan.transaction_id}.yaml"
    attestation_document = yaml.safe_load(attestation_path.read_text(encoding="utf-8"))
    assert [operation["repo_path"] for operation in attestation_document["operations"]] == [
        "records/alpha.yaml",
        "records/zeta.yaml",
    ]

    committed = journal.mark_committed(plan.transaction_id, attestation.transaction_hash)
    recovery_path = tmp_path / "transactions" / "recovery" / f"{plan.transaction_id}.yaml"
    recovery_bytes = recovery_path.read_bytes()
    recovery_document = yaml.safe_load(recovery_bytes.decode("utf-8"))

    assert recovery_bytes == prepared_bytes
    assert [item["repo_path"] for item in recovery_document["plan"]["mutations"]] == [
        "records/zeta.yaml",
        "records/alpha.yaml",
    ]
    assert committed.plan == plan
    assert journal.load(plan.transaction_id) == committed


def test_reversing_v3_request_order_changes_recovery_and_transaction_hashes(
    tmp_path: Path,
) -> None:
    first = _v3_mutation("records/zeta.yaml", b"zeta\n")
    second = _v3_mutation("records/alpha.yaml", b"alpha\n")
    forward = _v3_plan(first, second)
    reverse = _v3_plan(second, first)
    attestations: list[TransactionAttestation] = []
    documents: list[dict[str, Any]] = []

    for name, plan in (("forward", forward), ("reverse", reverse)):
        root = tmp_path / name
        journal = TransactionJournal(root)
        journal.prepare(plan)
        attestations.append(journal.attest(plan.transaction_id))
        path = root / "transactions" / "attestations" / f"{plan.transaction_id}.yaml"
        documents.append(yaml.safe_load(path.read_text(encoding="utf-8")))

    assert documents[0]["operations"] == documents[1]["operations"]
    assert attestations[0].recovery_payload_hash != attestations[1].recovery_payload_hash
    assert attestations[0].transaction_hash != attestations[1].transaction_hash


def test_prepare_requires_mcp_transaction_ids_for_v2_and_v3(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    v2 = transactions.McpTransactionPlanV2(
        transaction_id="mcp-" + "c" * 64,
        context=transactions.McpTransactionContextV2(
            request_id="request-v2",
            actor="agent:test",
            workspace_id="workspace-v2",
            branch="codex/bootstrap-read-model",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
            request_fingerprint="sha256:" + "d" * 64,
        ),
        mutations=(transaction_plan.mutations[0],),
    ).model_copy(update={"transaction_id": "txn.not-mcp-v2"})
    v3 = _v3_plan(transaction_plan.mutations[0]).model_copy(
        update={"transaction_id": "txn.not-mcp-v3"}
    )

    for plan in (v2, v3):
        with pytest.raises(ValueError, match="mcp-"):
            TransactionJournal(tmp_path).prepare(plan)

    assert not list(tmp_path.rglob("*.yaml"))


@pytest.mark.parametrize(
    ("corruption", "message"),
    [
        ("empty-mutations", "mutations"),
        ("windows-equivalent-paths", "Windows-equivalent mutation repo_path"),
        ("context-identity", "workspace_id and request_id"),
        ("unknown-schema", "unsupported durable transaction plan schema"),
    ],
)
def test_prepare_revalidates_copied_v3_plans_before_creating_any_artifact(
    tmp_path: Path, corruption: str, message: str
) -> None:
    valid = _v3_plan(_v3_mutation("records/original.yaml", b"original\n"))
    if corruption == "empty-mutations":
        corrupted = valid.model_copy(update={"mutations": ()})
    elif corruption == "windows-equivalent-paths":
        corrupted = valid.model_copy(
            update={
                "mutations": (
                    _v3_mutation("records/Caf\N{LATIN SMALL LETTER E WITH ACUTE}.yaml", b"one\n"),
                    _v3_mutation("records/cafe\u0301.YAML", b"two\n"),
                )
            }
        )
    elif corruption == "context-identity":
        corrupted = valid.model_copy(
            update={"context": valid.context.model_copy(update={"request_id": "other-request"})}
        )
    else:
        corrupted = valid.model_copy(update={"plan_schema": "asgs-transaction-plan/v4"})

    with pytest.raises(ValueError, match=message):
        TransactionJournal(tmp_path).prepare(corrupted)

    assert not list(tmp_path.rglob("*"))


def test_durable_writes_fsync_a_same_directory_temp_before_replace(
    tmp_path: Path,
    transaction_plan: TransactionPlan,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replacements: list[tuple[Path, Path]] = []
    fsync_calls: list[int] = []
    original_replace = os.replace
    original_fsync = os.fsync

    def recording_replace(
        source: str | os.PathLike[str], destination: str | os.PathLike[str]
    ) -> None:
        source_path = Path(source)
        destination_path = Path(destination)
        replacements.append((source_path, destination_path))
        original_replace(source_path, destination_path)

    def recording_fsync(file_descriptor: int) -> None:
        fsync_calls.append(file_descriptor)
        original_fsync(file_descriptor)

    monkeypatch.setattr(os, "replace", recording_replace)
    monkeypatch.setattr(os, "fsync", recording_fsync)

    TransactionJournal(tmp_path).prepare(transaction_plan)

    assert replacements
    assert all(source.parent == destination.parent for source, destination in replacements)
    assert fsync_calls
    assert not list((tmp_path / "tmp" / "transactions").glob("*.tmp"))


@pytest.mark.parametrize(
    "transaction_id",
    [
        "../escape",
        "nested/escape",
        r"nested\escape",
        "/absolute",
        "C:/absolute",
        "C:relative",
        ".",
        "..",
        "CON",
        "unsafe?name",
        "nul\x00name",
    ],
)
def test_transaction_id_cannot_escape_or_create_a_nonportable_journal_path(
    tmp_path: Path, transaction_plan: TransactionPlan, transaction_id: str
) -> None:
    unsafe = transaction_plan.model_copy(update={"transaction_id": transaction_id})

    with pytest.raises(ValueError, match="transaction_id"):
        TransactionJournal(tmp_path).prepare(unsafe)

    assert not list(tmp_path.rglob("*.yaml"))


def test_only_prepared_journals_can_enter_a_terminal_state(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    quarantined = journal.mark_quarantined(transaction_plan.transaction_id, "unknown target bytes")

    assert quarantined.state is JournalState.QUARANTINED
    with pytest.raises(ValueError, match="PREPARED"):
        journal.mark_committed(transaction_plan.transaction_id, "sha256:" + "c" * 64)
    with pytest.raises(ValueError, match="already exists"):
        journal.prepare(transaction_plan)


def test_attested_prepared_quarantine_preserves_the_hash_addressed_recovery_payload(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    prepared = journal.prepare(transaction_plan)
    attestation = journal.attest(
        transaction_plan.transaction_id, parent_transactions=(_PARENT_HASH,)
    )
    prepared_path = tmp_path / "tmp" / "transactions" / f"{transaction_plan.transaction_id}.yaml"
    recovery_path = (
        tmp_path / "transactions" / "recovery" / f"{transaction_plan.transaction_id}.yaml"
    )
    attestation_path = (
        tmp_path / "transactions" / "attestations" / f"{transaction_plan.transaction_id}.yaml"
    )
    original_prepared_bytes = prepared_path.read_bytes()
    original_attestation_bytes = attestation_path.read_bytes()

    quarantined = journal.mark_quarantined(transaction_plan.transaction_id, "unknown target bytes")

    assert prepared.state is JournalState.PREPARED
    assert quarantined.state is JournalState.QUARANTINED
    assert journal.load(transaction_plan.transaction_id) == quarantined
    assert recovery_path.read_bytes() == original_prepared_bytes
    assert blob_hash(recovery_path.read_bytes()) == attestation.recovery_payload_hash
    assert attestation_path.read_bytes() == original_attestation_bytes
    assert not (
        tmp_path / "transactions" / "commits" / f"{transaction_plan.transaction_id}.yaml"
    ).exists()


def test_quarantine_never_overwrites_conflicting_recovery_evidence(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    journal.attest(transaction_plan.transaction_id)
    recovery_path = (
        tmp_path / "transactions" / "recovery" / f"{transaction_plan.transaction_id}.yaml"
    )
    recovery_path.parent.mkdir(parents=True)
    conflicting_evidence = b"immutable conflicting evidence\n"
    recovery_path.write_bytes(conflicting_evidence)

    with pytest.raises(ValueError, match="durable transaction artifact differs"):
        journal.mark_quarantined(transaction_plan.transaction_id, "unknown target bytes")

    assert recovery_path.read_bytes() == conflicting_evidence
    assert journal.load(transaction_plan.transaction_id).state is JournalState.PREPARED


def test_renamed_prepared_journal_fails_path_identity_before_attestation_or_marker(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    original_path = tmp_path / "tmp" / "transactions" / "txn.test.0001.yaml"
    renamed_path = original_path.with_name("txn.renamed.yaml")
    original_path.rename(renamed_path)

    with pytest.raises(ValueError, match="transaction_id.*path"):
        journal.load("txn.renamed")
    with pytest.raises(ValueError, match="transaction_id.*path"):
        journal.attest("txn.renamed")
    with pytest.raises(ValueError, match="transaction_id.*path"):
        journal.mark_committed("txn.renamed", "sha256:" + "c" * 64)

    assert not (tmp_path / "transactions" / "attestations" / "txn.renamed.yaml").exists()
    assert not (tmp_path / "transactions" / "commits" / "txn.renamed.yaml").exists()


def test_attestation_is_exact_canonical_yaml_without_record_bytes_and_hashes_recompute(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    attestation, committed = _attest_and_commit(journal, transaction_plan)
    attestation_path = (
        tmp_path / "transactions" / "attestations" / f"{transaction_plan.transaction_id}.yaml"
    )
    recovery_path = (
        tmp_path / "transactions" / "recovery" / f"{transaction_plan.transaction_id}.yaml"
    )
    marker_path = tmp_path / "transactions" / "commits" / f"{transaction_plan.transaction_id}.yaml"
    rendered = attestation_path.read_bytes()
    golden = (
        Path(__file__).parents[1] / "fixtures" / "golden" / "attestation-v1.yaml"
    ).read_bytes()

    assert rendered == golden
    assert b"\r" not in rendered
    assert b"before_bytes" not in rendered
    assert b"after_bytes" not in rendered
    assert str(tmp_path).encode() not in rendered
    assert recovery_path.is_file()
    assert marker_path.is_file()

    payload = yaml.safe_load(rendered.decode("utf-8"))
    transaction_hash = payload.pop("transaction_hash")
    assert transaction_hash == semantic_hash(payload) == attestation.transaction_hash
    assert transaction_hash == (
        "sha256:c4f98ded9198937ff17f3f987c76552fcff5f8e846c32315431c3d243caa3bf7"
    )
    assert blob_hash(recovery_path.read_bytes()) == attestation.recovery_payload_hash
    assert committed.transaction_hash == transaction_hash

    operation = payload["operations"][0]
    mutation = transaction_plan.mutations[0]
    for side in ("before", "after"):
        encoded = getattr(mutation, f"{side}_bytes_b64")
        assert encoded is not None
        data = yaml.safe_load(base64.b64decode(encoded).decode("utf-8"))
        assert operation[f"{side}_blob_hash"] == getattr(mutation, f"{side}_blob_hash")
        assert operation[f"{side}_semantic_hash"] == semantic_hash(data)

    recovery = yaml.safe_load(recovery_path.read_text(encoding="utf-8"))
    assert recovery["plan"] == transaction_plan.model_dump(mode="json", by_alias=True)


def test_commit_marker_failure_leaves_prepared_journal_discoverable(
    tmp_path: Path,
    transaction_plan: TransactionPlan,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    attestation = journal.attest(transaction_plan.transaction_id)
    original_replace = os.replace

    def fail_marker_replace(
        source: str | os.PathLike[str], destination: str | os.PathLike[str]
    ) -> None:
        destination_path = Path(destination)
        if destination_path.parent.name == "commits":
            raise OSError("injected marker failure")
        original_replace(source, destination_path)

    monkeypatch.setattr(os, "replace", fail_marker_replace)

    with pytest.raises(OSError, match="injected marker failure"):
        journal.mark_committed(transaction_plan.transaction_id, attestation.transaction_hash)

    assert journal.load(transaction_plan.transaction_id).state is JournalState.PREPARED
    assert (tmp_path / "tmp" / "transactions" / f"{transaction_plan.transaction_id}.yaml").is_file()
    assert (
        tmp_path / "transactions" / "recovery" / f"{transaction_plan.transaction_id}.yaml"
    ).is_file()


def test_cleanup_failure_after_marker_still_returns_and_loads_committed(
    tmp_path: Path,
    transaction_plan: TransactionPlan,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    attestation = journal.attest(transaction_plan.transaction_id)
    prepared_path = tmp_path / "tmp" / "transactions" / f"{transaction_plan.transaction_id}.yaml"
    original_unlink = Path.unlink

    def fail_prepared_cleanup(path: Path, *args: object, **kwargs: object) -> None:
        if path == prepared_path:
            raise PermissionError("injected cleanup failure")
        original_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "unlink", fail_prepared_cleanup)

    committed = journal.mark_committed(
        transaction_plan.transaction_id, attestation.transaction_hash
    )

    assert committed.state is JournalState.COMMITTED
    assert journal.load(transaction_plan.transaction_id).state is JournalState.COMMITTED
    assert prepared_path.is_file(), "stale PREPARED is harmless once the marker validates"


def test_cleanup_committed_verifies_marker_before_removing_only_its_stale_journal(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    attestation, _ = _attest_and_commit(journal, transaction_plan)
    stale_path = tmp_path / "tmp" / "transactions" / f"{transaction_plan.transaction_id}.yaml"
    recovery_path = (
        tmp_path / "transactions" / "recovery" / f"{transaction_plan.transaction_id}.yaml"
    )
    neighbor = stale_path.with_name(f"{stale_path.name}.neighbor")
    stale_path.write_bytes(recovery_path.read_bytes())
    neighbor.write_text("keep\n", encoding="utf-8")
    marker_path = tmp_path / "transactions" / "commits" / f"{transaction_plan.transaction_id}.yaml"
    marker = marker_path.read_bytes()
    marker_path.write_text("marker: [\n", encoding="utf-8")

    with pytest.raises(yaml.YAMLError):
        journal.cleanup_committed(transaction_plan.transaction_id)

    assert stale_path.is_file()
    assert neighbor.read_text(encoding="utf-8") == "keep\n"
    marker_path.write_bytes(marker)

    journal.cleanup_committed(transaction_plan.transaction_id)

    assert (
        attestation.transaction_hash
        == journal.load(transaction_plan.transaction_id).transaction_hash
    )
    assert not stale_path.exists()
    assert neighbor.read_text(encoding="utf-8") == "keep\n"


def test_cleanup_committed_rejects_prepared_journal_without_removing_it(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    prepared_path = tmp_path / "tmp" / "transactions" / f"{transaction_plan.transaction_id}.yaml"

    with pytest.raises(ValueError, match="COMMITTED"):
        journal.cleanup_committed(transaction_plan.transaction_id)

    assert prepared_path.is_file()


def test_committed_load_requires_marker_attestation_and_recovery_hash_links_to_agree(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    _attest_and_commit(journal, transaction_plan)
    marker_path = tmp_path / "transactions" / "commits" / f"{transaction_plan.transaction_id}.yaml"
    marker = yaml.safe_load(marker_path.read_text(encoding="utf-8"))
    marker["transaction_hash"] = "sha256:" + "c" * 64
    marker_path.write_text(yaml.safe_dump(marker, sort_keys=False), encoding="utf-8", newline="\n")

    with pytest.raises(ValueError, match="marker.*attestation"):
        journal.load(transaction_plan.transaction_id)


def test_self_hashed_forged_attestation_cannot_become_committed(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    journal.attest(transaction_plan.transaction_id)
    attestation_path = (
        tmp_path / "transactions" / "attestations" / f"{transaction_plan.transaction_id}.yaml"
    )
    forged_hash = _self_hash_forged_attestation(attestation_path)

    with pytest.raises(ValueError, match="attestation.*recovery plan"):
        journal.mark_committed(transaction_plan.transaction_id, forged_hash)

    assert journal.load(transaction_plan.transaction_id).state is JournalState.PREPARED
    assert not (
        tmp_path / "transactions" / "commits" / f"{transaction_plan.transaction_id}.yaml"
    ).exists()


def test_committed_load_rejects_self_hashed_attestation_and_matching_forged_marker(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    _attest_and_commit(journal, transaction_plan)
    attestation_path = (
        tmp_path / "transactions" / "attestations" / f"{transaction_plan.transaction_id}.yaml"
    )
    marker_path = tmp_path / "transactions" / "commits" / f"{transaction_plan.transaction_id}.yaml"
    forged_hash = _self_hash_forged_attestation(attestation_path)
    marker: dict[str, Any] = yaml.safe_load(marker_path.read_text(encoding="utf-8"))
    marker["transaction_hash"] = forged_hash
    marker_path.write_text(yaml.safe_dump(marker, sort_keys=False), encoding="utf-8", newline="\n")

    with pytest.raises(ValueError, match="attestation.*recovery plan"):
        journal.load(transaction_plan.transaction_id)


def test_attestation_rejects_invalid_or_duplicate_parent_transaction_hashes(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)

    for parents in (("sha256:not-a-hash",), (_PARENT_HASH, _PARENT_HASH)):
        with pytest.raises(ValueError, match="parent_transactions"):
            journal.attest(transaction_plan.transaction_id, parent_transactions=parents)


def test_mark_committed_requires_the_durable_attestations_exact_hash(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    journal.attest(transaction_plan.transaction_id)

    with pytest.raises(ValueError, match="transaction_hash"):
        journal.mark_committed(transaction_plan.transaction_id, "sha256:" + "d" * 64)

    assert journal.load(transaction_plan.transaction_id).state is JournalState.PREPARED


def test_identical_evidence_is_idempotent_and_different_attestation_is_never_overwritten(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    first = journal.attest(transaction_plan.transaction_id, parent_transactions=(_PARENT_HASH,))
    attestation_path = (
        tmp_path / "transactions" / "attestations" / f"{transaction_plan.transaction_id}.yaml"
    )
    original_attestation = attestation_path.read_bytes()
    original_attestation_mtime = attestation_path.stat().st_mtime_ns

    repeated = journal.attest(transaction_plan.transaction_id, parent_transactions=(_PARENT_HASH,))

    assert repeated == first
    assert attestation_path.read_bytes() == original_attestation
    assert attestation_path.stat().st_mtime_ns == original_attestation_mtime

    with pytest.raises(ValueError, match="durable transaction artifact differs"):
        journal.attest(
            transaction_plan.transaction_id,
            parent_transactions=("sha256:" + "e" * 64,),
        )
    assert attestation_path.read_bytes() == original_attestation

    journal.mark_committed(transaction_plan.transaction_id, first.transaction_hash)
    recovery_path = (
        tmp_path / "transactions" / "recovery" / f"{transaction_plan.transaction_id}.yaml"
    )
    marker_path = tmp_path / "transactions" / "commits" / f"{transaction_plan.transaction_id}.yaml"
    evidence = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in (attestation_path, recovery_path, marker_path)
    }

    journal.mark_committed(transaction_plan.transaction_id, first.transaction_hash)

    assert {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in (attestation_path, recovery_path, marker_path)
    } == evidence


def test_duplicate_mutation_paths_are_rejected_before_a_journal_is_written(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    duplicate = transaction_plan.model_copy(
        update={"mutations": transaction_plan.mutations + transaction_plan.mutations}
    )

    with pytest.raises(ValueError, match="duplicate mutation repo_path"):
        TransactionJournal(tmp_path).prepare(duplicate)

    assert not list(tmp_path.rglob("*.yaml"))


def test_committed_marker_contains_only_hash_identity_and_no_recovery_bytes(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    attestation, _ = _attest_and_commit(journal, transaction_plan)
    marker_path = tmp_path / "transactions" / "commits" / f"{transaction_plan.transaction_id}.yaml"
    marker: dict[str, Any] = yaml.safe_load(marker_path.read_text(encoding="utf-8"))

    assert marker == {
        "schema": "asgs-transaction-commit/v1",
        "transaction_id": transaction_plan.transaction_id,
        "state": "COMMITTED",
        "transaction_hash": attestation.transaction_hash,
        "recovery_payload_hash": attestation.recovery_payload_hash,
    }
    assert "bytes" not in marker_path.read_text(encoding="utf-8")
