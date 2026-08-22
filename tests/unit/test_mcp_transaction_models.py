"""Frozen v1/v2 and ordered MCP v3 transaction-plan contracts."""

from __future__ import annotations

import base64
import importlib
import json
from pathlib import Path
from types import ModuleType
from typing import Any, get_args
from uuid import UUID

import pytest
from pydantic import ValidationError

from asgs.commands import RecordBundleIntent, RecordMutationIntent
from asgs.records import RecordSet
from asgs.transactions import FileMutation, TransactionPlan
from asgs.transactions.hashing import blob_hash, semantic_hash


_GOLDEN_V1 = (
    Path(__file__).resolve().parents[1] / "fixtures" / "golden" / "transaction-plan-v1.json"
)
_MCP_ID = "mcp-" + "a" * 64
_V3_MCP_ID = "mcp-2f519360d9be98a14e5d0d05acae188120bbd6f247b2019fb37b99844597030e"
_FINGERPRINT = "sha256:" + "b" * 64
_REPO_PATH = ".agent-state/records/tasks/task.example.yaml"


def _mcp_models() -> ModuleType:
    return importlib.import_module("asgs.transactions.mcp_models")


def _context_kwargs(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "request_id": "request-1",
        "actor": "agent:test",
        "workspace_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
        "branch": "codex/bootstrap-read-model",
        "base_commit": "a" * 40,
        "engine_version": "0.1.0",
        "schema_revision": 1,
        "request_fingerprint": _FINGERPRINT,
    }
    values.update(overrides)
    return values


def _context(**overrides: object) -> Any:
    return _mcp_models().McpTransactionContextV2(**_context_kwargs(**overrides))


def _v3_context_kwargs(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "request_id": "bundle-request-1",
        "command_name": "records.bundle",
        "workspace_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
        "branch": "codex/bootstrap-read-model",
        "base_commit": "a" * 40,
        "engine_version": "0.1.0",
        "schema_revision": 1,
        "request_fingerprint": _FINGERPRINT,
    }
    values.update(overrides)
    return values


def _v3_context(**overrides: object) -> Any:
    return _mcp_models().McpTransactionContextV3(**_v3_context_kwargs(**overrides))


def _mutation(payload: bytes = b"after", *, repo_path: str = _REPO_PATH) -> FileMutation:
    return FileMutation(
        repo_path=repo_path,
        after_blob_hash=blob_hash(payload),
        after_bytes_b64=base64.b64encode(payload).decode("ascii"),
    )


def _intent(
    operation: str,
    before_bytes: bytes | None,
    after_bytes: bytes | None,
    *,
    record_id: str = "task.example",
    repo_path: str = _REPO_PATH,
) -> RecordMutationIntent:
    return RecordMutationIntent(
        operation=operation,  # type: ignore[arg-type]
        record_id=record_id,
        record_type="task",
        repo_path=repo_path,
        before_bytes=before_bytes,
        after_bytes=after_bytes,
        durable_data={
            "id": record_id,
            "type": "task",
            "_meta": {"revision": 1, "last_transaction": _MCP_ID},
        },
        durable_revision=1,
        durable_state="deleted" if operation == "delete" else "present",
    )


def _bundle_intent(*intents: RecordMutationIntent, **overrides: object) -> RecordBundleIntent:
    values: dict[str, object] = {
        "transaction_id": _V3_MCP_ID,
        "command_name": "records.bundle",
        "request_fingerprint": _FINGERPRINT,
        "intents": tuple(intents),
        "final_records": RecordSet({}),
    }
    values.update(overrides)
    return RecordBundleIntent(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("working_directory", ["tests", "temporary"])
def test_v1_wire_and_hash_are_frozen(
    transaction_plan: TransactionPlan,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    working_directory: str,
) -> None:
    target = Path(__file__).resolve().parents[1] if working_directory == "tests" else tmp_path
    monkeypatch.chdir(target)
    golden = json.loads(_GOLDEN_V1.read_text(encoding="utf-8"))

    wire = transaction_plan.model_dump_json(by_alias=True)

    assert wire == golden["wire"]
    assert "request_fingerprint" not in wire
    assert semantic_hash(json.loads(wire)) == golden["semantic_hash"]


def test_mcp_id_uses_canonical_unicode_identity_bytes() -> None:
    models = _mcp_models()
    workspace_id = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")

    assert (
        models.derive_mcp_transaction_id(workspace_id, "r\N{SNOWMAN}")
        == "mcp-dc79c2f07b6a6fb87714f7adfaadc6ae69ed725be95e1adee62c9321dee47a02"
    )


@pytest.mark.parametrize("workspace_id", ["3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517", True])
@pytest.mark.parametrize("request_id", ["request-1", 1, True])
def test_mcp_id_requires_an_exact_uuid_and_strict_request_id_type(
    workspace_id: object, request_id: object
) -> None:
    with pytest.raises(TypeError):
        _mcp_models().derive_mcp_transaction_id(workspace_id, request_id)


@pytest.mark.parametrize("request_id", ["", "r" * 129])
def test_mcp_id_requires_a_nonempty_bounded_request_id(request_id: str) -> None:
    with pytest.raises(ValueError):
        _mcp_models().derive_mcp_transaction_id(
            UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517"), request_id
        )


@pytest.mark.parametrize(
    "value",
    ["sha256:" + "B" * 64, "sha256:" + "b" * 63, "sha256:not-a-hash"],
)
def test_v2_context_rejects_noncanonical_request_fingerprints(value: str) -> None:
    with pytest.raises(ValidationError):
        _context(request_fingerprint=value)


def test_v2_context_forbids_extras_and_boolean_schema_revision() -> None:
    with pytest.raises(ValidationError) as extra:
        _context(unexpected=True)
    with pytest.raises(ValidationError) as boolean_revision:
        _context(schema_revision=True)

    assert any(error["loc"] == ("unexpected",) for error in extra.value.errors())
    assert any(error["loc"] == ("schema_revision",) for error in boolean_revision.value.errors())


@pytest.mark.parametrize("transaction_id", ["mcp-" + "A" * 64, "mcp-" + "a" * 63, "txn-1"])
def test_v2_plan_rejects_noncanonical_mcp_transaction_ids(transaction_id: str) -> None:
    with pytest.raises(ValidationError):
        _mcp_models().McpTransactionPlanV2(
            transaction_id=transaction_id,
            context=_context(),
            mutations=(_mutation(),),
        )


@pytest.mark.parametrize("mutations", [(), (_mutation(b"one"), _mutation(b"two"))])
def test_v2_plan_requires_exactly_one_tuple_mutation(mutations: tuple[FileMutation, ...]) -> None:
    with pytest.raises(ValidationError):
        _mcp_models().McpTransactionPlanV2(
            transaction_id=_MCP_ID,
            context=_context(),
            mutations=mutations,
        )


def test_v2_plan_forbids_extra_fields_and_serializes_schema_first() -> None:
    models = _mcp_models()
    plan = models.McpTransactionPlanV2(
        transaction_id=_MCP_ID,
        context=_context(),
        mutations=(_mutation(),),
    )

    assert plan.schema == "asgs-transaction-plan/v2"
    assert plan.model_dump_json(by_alias=True).startswith('{"schema":"asgs-transaction-plan/v2",')
    with pytest.raises(ValidationError):
        models.McpTransactionPlanV2(
            transaction_id=_MCP_ID,
            context=_context(),
            mutations=(_mutation(),),
            unexpected=True,
        )


def test_v2_plan_copies_context_and_mutation_inputs() -> None:
    models = _mcp_models()
    context = _context()
    mutation = _mutation()
    plan = models.McpTransactionPlanV2(
        transaction_id=_MCP_ID,
        context=context,
        mutations=(mutation,),
    )

    object.__setattr__(context, "actor", "changed")
    object.__setattr__(mutation, "repo_path", "changed.yaml")

    assert plan.context.actor == "agent:test"
    assert plan.mutations[0].repo_path == _REPO_PATH


def test_v3_context_replaces_actor_with_command_name_and_is_strict() -> None:
    models = _mcp_models()
    context = models.McpTransactionContextV3(**_v3_context_kwargs())

    assert context.command_name == "records.bundle"
    assert "actor" not in context.model_dump()
    assert tuple(context.model_dump()) == (
        "request_id",
        "workspace_id",
        "branch",
        "base_commit",
        "engine_version",
        "schema_revision",
        "request_fingerprint",
        "command_name",
    )

    for invalid in (
        _v3_context_kwargs(actor="agent:test"),
        _v3_context_kwargs(unexpected=True),
        _v3_context_kwargs(schema_revision=True),
    ):
        with pytest.raises(ValidationError):
            models.McpTransactionContextV3(**invalid)

    missing_command_name = _v3_context_kwargs()
    missing_command_name.pop("command_name")
    with pytest.raises(ValidationError) as missing:
        models.McpTransactionContextV3(**missing_command_name)
    assert any(error["loc"] == ("command_name",) for error in missing.value.errors())


def test_v3_plan_preserves_one_to_sixty_four_mutations_in_caller_order() -> None:
    models = _mcp_models()
    ordered = tuple(
        _mutation(f"payload-{index}".encode(), repo_path=f"records/item-{index:02d}.yaml")
        for index in reversed(range(64))
    )
    plan = models.McpTransactionPlanV3(
        transaction_id=_V3_MCP_ID,
        context=_v3_context(),
        mutations=ordered,
    )

    wire = plan.model_dump_json(by_alias=True)
    assert plan.schema == "asgs-transaction-plan/v3"
    assert type(plan.mutations) is tuple
    assert tuple(item["repo_path"] for item in json.loads(wire)["mutations"]) == tuple(
        mutation.repo_path for mutation in ordered
    )
    assert models.McpTransactionPlanV3.model_validate_json(wire) == plan

    one = plan.model_copy(update={"mutations": (ordered[0],)})
    assert models.McpTransactionPlanV3.model_validate(one.model_dump()).mutations == (ordered[0],)


def test_v3_plan_binds_create_path_policy_to_each_create_mutation() -> None:
    models = _mcp_models()
    create = _mutation(b"create", repo_path="records/create.yaml")
    update = FileMutation(
        repo_path="records/update.yaml",
        before_blob_hash=blob_hash(b"before"),
        after_blob_hash=blob_hash(b"after"),
        before_bytes_b64=base64.b64encode(b"before").decode("ascii"),
        after_bytes_b64=base64.b64encode(b"after").decode("ascii"),
    )
    plan = models.McpTransactionPlanV3(
        transaction_id=_V3_MCP_ID,
        context=_v3_context(),
        mutations=(create, update),
        create_path_policies=("generic", None),
    )

    assert plan.create_path_policies == ("generic", None)
    assert models.McpTransactionPlanV3.model_validate(plan.model_dump()).create_path_policies == (
        "generic",
        None,
    )
    for invalid in (
        ("generic",),
        (None, None),
        ("strict_core", "generic"),
    ):
        with pytest.raises(ValidationError):
            models.McpTransactionPlanV3(
                transaction_id=_V3_MCP_ID,
                context=_v3_context(),
                mutations=(create, update),
                create_path_policies=invalid,
            )


def test_v3_plan_defensively_copies_context_and_mutation_inputs() -> None:
    models = _mcp_models()
    context = _v3_context()
    mutation = _mutation()
    plan = models.McpTransactionPlanV3(
        transaction_id=_V3_MCP_ID,
        context=context,
        mutations=(mutation,),
    )

    object.__setattr__(context, "command_name", "changed")
    object.__setattr__(mutation, "repo_path", "changed.yaml")

    assert plan.context.command_name == "records.bundle"
    assert plan.mutations[0].repo_path == _REPO_PATH


@pytest.mark.parametrize(
    "mutations",
    [
        (),
        tuple(
            _mutation(b"payload", repo_path=f"records/too-many-{index:02d}.yaml")
            for index in range(65)
        ),
    ],
    ids=["zero", "sixty-five"],
)
def test_v3_plan_rejects_mutation_counts_outside_one_to_sixty_four(
    mutations: tuple[FileMutation, ...],
) -> None:
    with pytest.raises(ValidationError):
        _mcp_models().McpTransactionPlanV3(
            transaction_id=_V3_MCP_ID,
            context=_v3_context(),
            mutations=mutations,
        )


@pytest.mark.parametrize(
    ("repo_paths", "message"),
    [
        (("records/duplicate.yaml", "records/duplicate.yaml"), "duplicate mutation repo_path"),
        (
            ("records/Caf\N{LATIN SMALL LETTER E WITH ACUTE}.yaml", "records/cafe\u0301.YAML"),
            "Windows-equivalent mutation repo_path",
        ),
    ],
    ids=["exact", "windows-equivalent"],
)
def test_v3_plan_rejects_exact_and_windows_equivalent_mutation_paths(
    repo_paths: tuple[str, str], message: str
) -> None:
    mutations = tuple(
        _mutation(f"payload-{index}".encode(), repo_path=repo_path)
        for index, repo_path in enumerate(repo_paths)
    )

    with pytest.raises(ValidationError, match=message):
        _mcp_models().McpTransactionPlanV3(
            transaction_id=_V3_MCP_ID,
            context=_v3_context(),
            mutations=mutations,
        )


def test_v3_plan_transaction_id_is_derived_from_context_workspace_and_request() -> None:
    models = _mcp_models()
    context = _v3_context()

    assert (
        models.derive_mcp_transaction_id(UUID(context.workspace_id), context.request_id)
        == _V3_MCP_ID
    )
    with pytest.raises(ValidationError, match="workspace_id and request_id"):
        models.McpTransactionPlanV3(
            transaction_id=_MCP_ID,
            context=context,
            mutations=(_mutation(),),
        )


def test_durable_plan_is_a_runtime_union_alias() -> None:
    models = _mcp_models()

    assert get_args(models.DurablePlan) == (
        TransactionPlan,
        models.McpTransactionPlanV2,
        models.McpTransactionPlanV3,
    )


@pytest.mark.parametrize(
    ("operation", "before_bytes", "after_bytes"),
    [
        ("create", None, b"\x00created\xff"),
        ("update", b"\x00before\xff", b""),
        ("delete", b"\xffdeleted\x00", None),
    ],
)
def test_file_mutation_from_intent_preserves_exact_binary_states(
    operation: str, before_bytes: bytes | None, after_bytes: bytes | None
) -> None:
    mutation = _mcp_models().file_mutation_from_intent(
        _intent(operation, before_bytes, after_bytes)
    )

    assert mutation.repo_path == _REPO_PATH
    assert mutation.before_blob_hash == (None if before_bytes is None else blob_hash(before_bytes))
    assert mutation.after_blob_hash == (None if after_bytes is None else blob_hash(after_bytes))
    assert mutation.before_bytes_b64 == (
        None if before_bytes is None else base64.b64encode(before_bytes).decode("ascii")
    )
    assert mutation.after_bytes_b64 == (
        None if after_bytes is None else base64.b64encode(after_bytes).decode("ascii")
    )


def test_build_mcp_plan_consumes_one_intent_into_one_mutation() -> None:
    models = _mcp_models()
    intent = _intent("update", b"before", b"after")

    plan = models.build_mcp_plan(_MCP_ID, _context(), intent)

    assert isinstance(plan, models.McpTransactionPlanV2)
    assert plan.transaction_id == _MCP_ID
    assert type(plan.mutations) is tuple
    assert len(plan.mutations) == 1
    assert plan.mutations[0] == models.file_mutation_from_intent(intent)


def test_build_mcp_bundle_plan_binds_bundle_identity_and_preserves_intent_order() -> None:
    models = _mcp_models()
    first = _intent(
        "create",
        None,
        b"first",
        record_id="task.first",
        repo_path="records/Z-first.yaml",
    )
    second = _intent(
        "update",
        b"before",
        b"second",
        record_id="task.second",
        repo_path="records/a-second.yaml",
    )
    bundle_intent = _bundle_intent(first, second)

    plan = models.build_mcp_bundle_plan(_V3_MCP_ID, _v3_context(), bundle_intent)

    assert isinstance(plan, models.McpTransactionPlanV3)
    assert plan.transaction_id == bundle_intent.transaction_id
    assert plan.context.command_name == bundle_intent.command_name
    assert plan.context.request_fingerprint == bundle_intent.request_fingerprint
    assert plan.mutations == tuple(
        models.file_mutation_from_intent(intent) for intent in bundle_intent.intents
    )


@pytest.mark.parametrize(
    ("transaction_id", "context_overrides", "bundle_overrides", "message"),
    [
        (_MCP_ID, {}, {}, "transaction_id.*bundle"),
        (_V3_MCP_ID, {"command_name": "records.other"}, {}, "command_name"),
        (
            _V3_MCP_ID,
            {"request_fingerprint": "sha256:" + "c" * 64},
            {},
            "request_fingerprint",
        ),
        (
            _V3_MCP_ID,
            {},
            {"transaction_id": _MCP_ID},
            "transaction_id.*bundle",
        ),
    ],
    ids=["argument-id", "command-name", "fingerprint", "bundle-id"],
)
def test_build_mcp_bundle_plan_rejects_identity_disagreement(
    transaction_id: str,
    context_overrides: dict[str, object],
    bundle_overrides: dict[str, object],
    message: str,
) -> None:
    intent = _intent("create", None, b"created")

    with pytest.raises(ValueError, match=message):
        _mcp_models().build_mcp_bundle_plan(
            transaction_id,
            _v3_context(**context_overrides),
            _bundle_intent(intent, **bundle_overrides),
        )


def test_v3_models_and_builder_are_importable_from_transactions_package() -> None:
    package = importlib.import_module("asgs.transactions")
    models = _mcp_models()

    assert package.McpTransactionContextV3 is models.McpTransactionContextV3
    assert package.McpTransactionPlanV3 is models.McpTransactionPlanV3
    assert package.build_mcp_bundle_plan is models.build_mcp_bundle_plan
