"""Strict durable transaction wire schemas and content-kind hashing."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

import asgs.transactions.journal as journal_module
import asgs.transactions as transactions
from asgs.transactions import McpTransactionContextV2, McpTransactionPlanV2
from asgs.transactions.hashing import blob_hash, semantic_hash
from asgs.transactions.journal import TransactionJournal
from asgs.transactions.models import FileMutation, TransactionPlan


_V3_GOLDEN = Path(__file__).parents[1] / "fixtures" / "transactions" / "v3" / "plan.yaml"


def _journal_path(root: Path, transaction_id: str) -> Path:
    return root / "tmp" / "transactions" / f"{transaction_id}.yaml"


def _attestation_path(root: Path, transaction_id: str) -> Path:
    return root / "transactions" / "attestations" / f"{transaction_id}.yaml"


def _marker_path(root: Path, transaction_id: str) -> Path:
    return root / "transactions" / "commits" / f"{transaction_id}.yaml"


def _rewrite_mapping(path: Path, update: dict[str, object]) -> None:
    payload: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    payload.update(update)
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
        newline="\n",
    )


def _commit(root: Path, plan: TransactionPlan) -> TransactionJournal:
    journal = TransactionJournal(root)
    journal.prepare(plan)
    attestation = journal.attest(plan.transaction_id)
    journal.mark_committed(plan.transaction_id, attestation.transaction_hash)
    return journal


def _v2_plan(transaction_id: str, mutation: FileMutation) -> McpTransactionPlanV2:
    return McpTransactionPlanV2(
        transaction_id=transaction_id,
        context=McpTransactionContextV2(
            request_id="request-v2",
            actor="agent:test",
            workspace_id="workspace-v2",
            branch="codex/bootstrap-read-model",
            base_commit="a" * 40,
            engine_version="0.1.0",
            schema_revision=1,
            request_fingerprint="sha256:" + "b" * 64,
        ),
        mutations=(mutation,),
    )


def test_durable_plan_reader_discriminates_v1_and_v2_documents(
    transaction_plan: TransactionPlan,
) -> None:
    v2 = _v2_plan(
        "mcp-" + "a" * 64,
        FileMutation(
            repo_path="records/v2-plan.yaml",
            after_blob_hash=blob_hash(b"v2 plan"),
            after_bytes_b64=base64.b64encode(b"v2 plan").decode("ascii"),
        ),
    )

    assert (
        journal_module.durable_plan_from_document(
            transaction_plan.model_dump(mode="json", by_alias=True)
        )
        == transaction_plan
    )
    assert (
        journal_module.durable_plan_from_document(v2.model_dump(mode="json", by_alias=True)) == v2
    )


def test_v3_plan_golden_is_static_canonical_yaml_and_round_trips_in_request_order() -> None:
    golden = _V3_GOLDEN.read_bytes()
    document: dict[str, Any] = yaml.safe_load(golden.decode("utf-8"))

    plan = journal_module.durable_plan_from_document(document)

    assert isinstance(plan, transactions.McpTransactionPlanV3)
    assert plan.model_dump(mode="json", by_alias=True) == document
    assert [mutation.repo_path for mutation in plan.mutations] == [
        "records/zeta.yaml",
        "records/alpha.yaml",
    ]
    assert (
        journal_module._canonical_yaml_bytes(  # noqa: SLF001
            journal_module.durable_plan_document(plan)
        )
        == golden
    )
    assert (
        blob_hash(golden)
        == "sha256:8479e2f51b849426155d1804d885d36e33d679cf5c2f952effaba10344d9e0cb"
    )
    assert semantic_hash(document) == (
        "sha256:e67049a4cce598ad2125d9fb86c79771785e35c75c0341a0573ccf62a0fe13e0"
    )


def test_durable_plan_reader_explicitly_rejects_unknown_v4_schema() -> None:
    document: dict[str, Any] = yaml.safe_load(_V3_GOLDEN.read_text(encoding="utf-8"))
    document["schema"] = "asgs-transaction-plan/v4"

    with pytest.raises(ValueError, match="unsupported durable transaction plan schema"):
        journal_module.durable_plan_from_document(document)


def test_v2_wire_journal_and_attestation_hashes_remain_byte_frozen(tmp_path: Path) -> None:
    plan = _v2_plan(
        "mcp-" + "a" * 64,
        FileMutation(
            repo_path="records/v2-plan.yaml",
            after_blob_hash=blob_hash(b"v2 plan"),
            after_bytes_b64=base64.b64encode(b"v2 plan").decode("ascii"),
        ),
    )
    expected_wire = (
        '{"schema":"asgs-transaction-plan/v2",'
        '"transaction_id":"mcp-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
        '"context":{"request_id":"request-v2","actor":"agent:test",'
        '"workspace_id":"workspace-v2","branch":"codex/bootstrap-read-model",'
        '"base_commit":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","engine_version":"0.1.0",'
        '"schema_revision":1,"request_fingerprint":"sha256:'
        + "b"
        * 64
        + '"},"mutations":[{"repo_path":"records/v2-plan.yaml","before_blob_hash":null,'
        '"after_blob_hash":"sha256:82d36bffe26fc75abd63b35b45aea7e95494a3b33cec06bc4523cdec11b69e79",'
        '"before_bytes_b64":null,"after_bytes_b64":"djIgcGxhbg=="}]}'
    )
    expected_journal = (
        b"schema: asgs-transaction-journal/v1\n"
        b"transaction_id: mcp-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        b"state: PREPARED\n"
        b"plan:\n"
        b"  schema: asgs-transaction-plan/v2\n"
        b"  transaction_id: mcp-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        b"  context:\n"
        b"    request_id: request-v2\n"
        b"    actor: agent:test\n"
        b"    workspace_id: workspace-v2\n"
        b"    branch: codex/bootstrap-read-model\n"
        b"    base_commit: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        b"    engine_version: 0.1.0\n"
        b"    schema_revision: 1\n"
        b"    request_fingerprint: sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n"
        b"  mutations:\n"
        b"  - repo_path: records/v2-plan.yaml\n"
        b"    before_blob_hash: null\n"
        b"    after_blob_hash: sha256:82d36bffe26fc75abd63b35b45aea7e95494a3b33cec06bc4523cdec11b69e79\n"
        b"    before_bytes_b64: null\n"
        b"    after_bytes_b64: djIgcGxhbg==\n"
    )
    expected_attestation = (
        b"schema: asgs-transaction-attestation/v1\n"
        b"transaction_id: mcp-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        b"parent_transactions: []\n"
        b"context:\n"
        b"  request_id: request-v2\n"
        b"  actor: agent:test\n"
        b"  workspace_id: workspace-v2\n"
        b"  branch: codex/bootstrap-read-model\n"
        b"  base_commit: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        b"  engine_version: 0.1.0\n"
        b"  schema_revision: 1\n"
        b"  request_fingerprint: sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n"
        b"operations:\n"
        b"- repo_path: records/v2-plan.yaml\n"
        b"  before_blob_hash: null\n"
        b"  before_semantic_hash: null\n"
        b"  after_blob_hash: sha256:82d36bffe26fc75abd63b35b45aea7e95494a3b33cec06bc4523cdec11b69e79\n"
        b"  after_semantic_hash: sha256:e0787472617cfa618d152f150d9bfb2ee910c3896d707f2cdebf56860482ebd4\n"
        b"recovery_payload_hash: sha256:ac89aaaa233fd5f33fe056947702606d4597a0fbc1327b986fa297ebff9e8f2b\n"
        b"transaction_hash: sha256:ba1e9e26354375e8df50aa2cf2d065762c835c30ef1dd6f766c0a8d7e26bcb36\n"
    )

    assert plan.model_dump_json(by_alias=True) == expected_wire
    assert semantic_hash(json.loads(expected_wire)) == (
        "sha256:d0ba1bce8a4c1fd36c67fc869a92fe5ea3a9bd234cff9212b9c954a5c13f555b"
    )
    journal = TransactionJournal(tmp_path)
    journal.prepare(plan)
    assert _journal_path(tmp_path, plan.transaction_id).read_bytes() == expected_journal

    attestation = journal.attest(plan.transaction_id)

    assert _attestation_path(tmp_path, plan.transaction_id).read_bytes() == expected_attestation
    assert attestation.recovery_payload_hash == (
        "sha256:ac89aaaa233fd5f33fe056947702606d4597a0fbc1327b986fa297ebff9e8f2b"
    )
    assert attestation.transaction_hash == (
        "sha256:ba1e9e26354375e8df50aa2cf2d065762c835c30ef1dd6f766c0a8d7e26bcb36"
    )


def test_v1_journal_bytes_remain_frozen(tmp_path: Path) -> None:
    payload = b"after"
    plan = TransactionPlan(
        transaction_id="txn.v1.frozen",
        context={
            "request_id": "request-v1",
            "actor": "agent:test",
            "workspace_id": "workspace-1",
            "branch": "codex/bootstrap-read-model",
            "base_commit": "a" * 40,
            "engine_version": "0.1.0",
            "schema_revision": 1,
        },
        mutations=(
            FileMutation(
                repo_path="records/example.yaml",
                after_blob_hash=blob_hash(payload),
                after_bytes_b64=base64.b64encode(payload).decode("ascii"),
            ),
        ),
    )

    TransactionJournal(tmp_path).prepare(plan)

    assert _journal_path(tmp_path, plan.transaction_id).read_bytes() == (
        b"schema: asgs-transaction-journal/v1\n"
        b"transaction_id: txn.v1.frozen\n"
        b"state: PREPARED\n"
        b"plan:\n"
        b"  schema: asgs-transaction-plan/v1\n"
        b"  transaction_id: txn.v1.frozen\n"
        b"  context:\n"
        b"    request_id: request-v1\n"
        b"    actor: agent:test\n"
        b"    workspace_id: workspace-1\n"
        b"    branch: codex/bootstrap-read-model\n"
        b"    base_commit: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        b"    engine_version: 0.1.0\n"
        b"    schema_revision: 1\n"
        b"  mutations:\n"
        b"  - repo_path: records/example.yaml\n"
        b"    before_blob_hash: null\n"
        b"    after_blob_hash: sha256:f39592393ef0859cb196a52693d2cea00fb2df784b3c04ae54aa7cadb8e562f8\n"
        b"    before_bytes_b64: null\n"
        b"    after_bytes_b64: YWZ0ZXI=\n"
    )


def test_prepared_journal_rejects_unknown_top_level_field_before_attest(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    _rewrite_mapping(
        _journal_path(tmp_path, transaction_plan.transaction_id),
        {"agent_note": "direct pollution"},
    )

    with pytest.raises(ValueError, match="journal.*fields"):
        journal.load(transaction_plan.transaction_id)
    with pytest.raises(ValueError, match="journal.*fields"):
        journal.attest(transaction_plan.transaction_id)

    assert not _attestation_path(tmp_path, transaction_plan.transaction_id).exists()


@pytest.mark.parametrize(
    ("illegal_field", "value"),
    [
        ("transaction_hash", "sha256:" + "c" * 64),
        ("quarantine_reason", "not quarantined"),
    ],
)
def test_prepared_journal_rejects_terminal_state_metadata(
    tmp_path: Path,
    transaction_plan: TransactionPlan,
    illegal_field: str,
    value: str,
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    _rewrite_mapping(
        _journal_path(tmp_path, transaction_plan.transaction_id),
        {illegal_field: value},
    )

    with pytest.raises(ValueError, match="PREPARED journal fields"):
        journal.load(transaction_plan.transaction_id)


def test_committed_tmp_journal_without_marker_is_never_accepted(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    _rewrite_mapping(
        _journal_path(tmp_path, transaction_plan.transaction_id),
        {"state": "COMMITTED"},
    )

    with pytest.raises(ValueError, match="COMMITTED.*marker"):
        journal.load(transaction_plan.transaction_id)


def test_commit_marker_rejects_unknown_top_level_fields(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = _commit(tmp_path, transaction_plan)
    _rewrite_mapping(
        _marker_path(tmp_path, transaction_plan.transaction_id),
        {"agent_note": "direct pollution"},
    )

    with pytest.raises(ValueError, match="commit marker fields"):
        journal.load(transaction_plan.transaction_id)


def test_duplicate_journal_key_is_rejected(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    path = _journal_path(tmp_path, transaction_plan.transaction_id)
    path.write_text(
        path.read_text(encoding="utf-8") + "state: PREPARED\n",
        encoding="utf-8",
        newline="\n",
    )

    with pytest.raises(ValueError, match="duplicate YAML key"):
        journal.load(transaction_plan.transaction_id)


def test_duplicate_attestation_key_is_rejected_before_commit(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = TransactionJournal(tmp_path)
    journal.prepare(transaction_plan)
    attestation = journal.attest(transaction_plan.transaction_id)
    path = _attestation_path(tmp_path, transaction_plan.transaction_id)
    path.write_text(
        path.read_text(encoding="utf-8") + f"transaction_id: {transaction_plan.transaction_id}\n",
        encoding="utf-8",
        newline="\n",
    )

    with pytest.raises(ValueError, match="duplicate YAML key"):
        journal.mark_committed(transaction_plan.transaction_id, attestation.transaction_hash)

    assert not _marker_path(tmp_path, transaction_plan.transaction_id).exists()


def test_duplicate_marker_key_is_rejected_on_committed_load(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    journal = _commit(tmp_path, transaction_plan)
    path = _marker_path(tmp_path, transaction_plan.transaction_id)
    path.write_text(
        path.read_text(encoding="utf-8") + "state: COMMITTED\n",
        encoding="utf-8",
        newline="\n",
    )

    with pytest.raises(ValueError, match="duplicate YAML key"):
        journal.load(transaction_plan.transaction_id)


def test_markdown_front_matter_hashes_as_normalized_utf8_text_without_attested_bytes(
    tmp_path: Path, transaction_plan: TransactionPlan
) -> None:
    before = b"---\r\ntitle: Warm card\r\n---\r\nA human note.\r\n"
    after = before.replace(b"\r\n", b"\n")
    mutation = FileMutation(
        repo_path=".agent-state/docs/task-packs/T999_warm_card.md",
        before_blob_hash=blob_hash(before),
        before_bytes_b64=base64.b64encode(before).decode("ascii"),
        after_blob_hash=blob_hash(after),
        after_bytes_b64=base64.b64encode(after).decode("ascii"),
    )
    plan = TransactionPlan(
        transaction_id="txn.test.markdown",
        context=transaction_plan.context,
        mutations=(mutation,),
    )
    journal = TransactionJournal(tmp_path)
    journal.prepare(plan)

    journal.attest(plan.transaction_id)

    rendered = _attestation_path(tmp_path, plan.transaction_id).read_bytes()
    payload = yaml.safe_load(rendered.decode("utf-8"))
    operation = payload["operations"][0]
    assert operation["before_blob_hash"] != operation["after_blob_hash"]
    assert operation["before_semantic_hash"] == operation["after_semantic_hash"]
    assert operation["after_semantic_hash"] == semantic_hash(after.decode("utf-8"))
    assert b"before_bytes" not in rendered
    assert b"after_bytes" not in rendered
