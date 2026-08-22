"""Strict immutable command and transaction contract behavior."""

from __future__ import annotations

import importlib
import hashlib
import math
from collections.abc import Mapping
from types import ModuleType
from typing import Any
from uuid import UUID

import pytest
from pydantic import TypeAdapter, ValidationError

from asgs.errors import ErrorCode


def _blob_hash(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


_HASH = _blob_hash(b"x")
_WORKSPACE_ID = UUID("11111111-1111-4111-8111-111111111111")


def _module(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError:
        pytest.fail(f"{name} is not implemented", pytrace=False)


def _commands() -> ModuleType:
    return _module("asgs.commands")


def _transactions() -> ModuleType:
    return _module("asgs.transactions")


def _assert_validation_error(
    caught: pytest.ExceptionInfo[ValidationError],
    *,
    location: tuple[str | int, ...],
    error_type: str,
) -> None:
    errors = caught.value.errors(include_url=False)
    assert any(error["loc"] == location and error["type"] == error_type for error in errors), errors


def _operation(*, value: object = "updated") -> Any:
    commands = _commands()
    return commands.SetOperation(field="summary", value=value)


def _context() -> Any:
    transactions = _transactions()
    return transactions.TransactionContext(
        request_id="request-1",
        actor="agent:test",
        workspace_id="workspace-1",
        branch="codex/bootstrap-read-model",
        base_commit="4519203ec97212a4b3b1290931a9422b051b1dc7",
        engine_version="0.1.0",
        schema_revision=1,
    )


def _mutation() -> Any:
    transactions = _transactions()
    return transactions.FileMutation(
        repo_path=".agent-state/records/tasks/task.example.yaml",
        before_blob_hash=_blob_hash(b"before"),
        after_blob_hash=_blob_hash(b"after"),
        before_bytes_b64="YmVmb3Jl",
        after_bytes_b64="YWZ0ZXI=",
    )


def test_record_operation_variants_have_the_fixed_wire_values() -> None:
    commands = _commands()

    operations = [
        commands.SetOperation(field="summary", value="set"),
        commands.UnsetOperation(field="summary"),
        commands.AppendOperation(field="links", value="task.one"),
        commands.RemoveOperation(field="links", value="task.one"),
        commands.ReplaceOperation(field="summary", value="replace"),
    ]

    assert [operation.op for operation in operations] == [
        "set",
        "unset",
        "append",
        "remove",
        "replace",
    ]
    assert len({type(operation) for operation in operations}) == 5


def test_valid_update_context_and_transaction_plan_round_trip() -> None:
    commands = _commands()
    transactions = _transactions()
    operation = _operation(value={"tags": ["contract"]})

    update = commands.RecordUpdateCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="request-1",
        record_type="task",
        record_id="task.example",
        expected_revision=0,
        operations=(operation,),
    )
    context = _context()
    plan = transactions.TransactionPlan(
        transaction_id="transaction-1",
        context=context,
        mutations=(_mutation(),),
    )

    assert update.expected_revision == 0
    assert update.operations[0].op == "set"
    serialized_operation = update.model_dump(mode="json")["operations"][0]
    assert serialized_operation["op"] == "set"
    assert "kind" not in serialized_operation
    assert context.schema_revision == 1
    assert plan.schema == "asgs-transaction-plan/v1"
    assert plan.model_dump(mode="json")["schema"] == "asgs-transaction-plan/v1"
    assert transactions.TransactionPlan.model_validate_json(plan.model_dump_json()).model_dump(
        mode="json"
    ) == plan.model_dump(mode="json")


def test_valid_create_command_deep_freezes_fields_and_serializes_them() -> None:
    commands = _commands()
    tags = ["stable"]
    fields = {"summary": "Example", "annotations": {"tags": tags}}

    command = commands.RecordCreateCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="request-create",
        record_type="task",
        record_id="task.example",
        expected_revision=0,
        fields=fields,
    )
    tags.append("mutated")
    fields["summary"] = "Changed"

    assert command.fields["summary"] == "Example"
    annotations = command.fields["annotations"]
    assert isinstance(annotations, Mapping)
    assert annotations["tags"] == ("stable",)
    with pytest.raises(TypeError):
        command.fields["new"] = "blocked"  # type: ignore[index]
    assert command.model_dump(mode="json")["fields"] == {
        "summary": "Example",
        "annotations": {"tags": ["stable"]},
    }


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf], ids=["nan", "inf", "neg_inf"])
def test_field_operation_rejects_non_finite_float_payloads(value: float) -> None:
    commands = _commands()

    with pytest.raises(ValidationError) as caught:
        commands.SetOperation(field="score", value=value)

    _assert_validation_error(caught, location=("value",), error_type="value_error")


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf], ids=["nan", "inf", "neg_inf"])
def test_record_create_rejects_nested_non_finite_float_payloads(value: float) -> None:
    commands = _commands()

    with pytest.raises(ValidationError) as caught:
        commands.RecordCreateCommand(
            workspace_id=_WORKSPACE_ID,
            request_id="request-create",
            record_type="task",
            record_id="task.example",
            expected_revision=0,
            fields={"metrics": {"score": [value]}},
        )

    _assert_validation_error(caught, location=("fields",), error_type="value_error")


def test_command_payloads_preserve_finite_floats() -> None:
    commands = _commands()

    operation = commands.SetOperation(field="score", value=1.25)
    create = commands.RecordCreateCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="request-create",
        record_type="task",
        record_id="task.example",
        expected_revision=0,
        fields={"score": -2.5},
    )

    assert operation.value == 1.25
    assert create.fields["score"] == -2.5


@pytest.mark.parametrize(
    ("factory", "extra_location"),
    [
        (
            lambda: _commands().SetOperation(
                field="summary",
                value="x",
                unexpected=True,
            ),
            ("unexpected",),
        ),
        (
            lambda: _commands().RecordCreateCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="r",
                record_type="task",
                record_id="task.example",
                expected_revision=0,
                fields={},
                unexpected=True,
            ),
            ("unexpected",),
        ),
        (
            lambda: _transactions().TransactionContext(
                request_id="r",
                actor="agent:test",
                workspace_id="workspace-1",
                branch="main",
                base_commit="abc",
                engine_version="0.1.0",
                schema_revision=1,
                unexpected=True,
            ),
            ("unexpected",),
        ),
        (
            lambda: _transactions().FileMutation(
                repo_path="record.yaml",
                after_blob_hash=_HASH,
                after_bytes_b64="eA==",
                unexpected=True,
            ),
            ("unexpected",),
        ),
        (
            lambda: _transactions().TransactionPlan(
                transaction_id="transaction-1",
                context=_context(),
                mutations=(_mutation(),),
                unexpected=True,
            ),
            ("unexpected",),
        ),
    ],
)
def test_contract_models_forbid_unknown_fields(
    factory: Any, extra_location: tuple[str, ...]
) -> None:
    with pytest.raises(ValidationError) as caught:
        factory()

    _assert_validation_error(caught, location=extra_location, error_type="extra_forbidden")


@pytest.mark.parametrize(
    ("request_id", "error_type"),
    [("", "string_too_short"), ("r" * 129, "string_too_long")],
)
def test_commands_reject_invalid_request_ids(request_id: str, error_type: str) -> None:
    commands = _commands()

    with pytest.raises(ValidationError) as caught:
        commands.RecordUpdateCommand(
            workspace_id=_WORKSPACE_ID,
            request_id=request_id,
            record_type="task",
            record_id="task.example",
            expected_revision=0,
            operations=(_operation(),),
        )

    _assert_validation_error(caught, location=("request_id",), error_type=error_type)


def test_update_requires_request_id_and_non_negative_revision() -> None:
    commands = _commands()

    with pytest.raises(ValidationError) as missing_request:
        commands.RecordUpdateCommand(
            workspace_id=_WORKSPACE_ID,
            record_type="task",
            record_id="task.example",
            expected_revision=0,
            operations=(_operation(),),
        )
    with pytest.raises(ValidationError) as invalid_revision:
        commands.RecordUpdateCommand(
            workspace_id=_WORKSPACE_ID,
            request_id="request-1",
            record_type="task",
            record_id="task.example",
            expected_revision=-1,
            operations=(_operation(),),
        )

    _assert_validation_error(missing_request, location=("request_id",), error_type="missing")
    _assert_validation_error(
        invalid_revision, location=("expected_revision",), error_type="greater_than_equal"
    )


def test_operation_fields_are_nonempty_and_unset_forbids_a_value_member() -> None:
    commands = _commands()

    with pytest.raises(ValidationError) as invalid_field:
        commands.SetOperation(field="", value="x")
    unset = commands.UnsetOperation(field="summary")

    _assert_validation_error(invalid_field, location=("field",), error_type="string_too_short")
    for supplied_value in (None, "unexpected"):
        with pytest.raises(ValidationError) as unset_value:
            commands.UnsetOperation(field="summary", value=supplied_value)
        _assert_validation_error(unset_value, location=("value",), error_type="extra_forbidden")
    assert "value" not in unset.model_fields_set


def test_record_operation_uses_the_op_discriminator_and_command_aliases_are_exact() -> None:
    commands = _commands()
    operation_adapter = TypeAdapter(commands.RecordOperation)

    with pytest.raises(ValidationError) as caught:
        operation_adapter.validate_python({"kind": "set", "field": "summary", "value": "x"})

    _assert_validation_error(caught, location=(), error_type="union_tag_not_found")
    assert commands.RecordCreateCommand is commands.CreateRecordCommand
    assert commands.RecordUpdateCommand is commands.UpdateRecordCommand


def test_update_and_plan_require_non_empty_tuples() -> None:
    commands = _commands()
    transactions = _transactions()

    with pytest.raises(ValidationError) as empty_operations:
        commands.RecordUpdateCommand(
            workspace_id=_WORKSPACE_ID,
            request_id="request-1",
            record_type="task",
            record_id="task.example",
            expected_revision=0,
            operations=(),
        )
    with pytest.raises(ValidationError) as empty_mutations:
        transactions.TransactionPlan(
            transaction_id="transaction-1", context=_context(), mutations=()
        )

    _assert_validation_error(empty_operations, location=("operations",), error_type="too_short")
    _assert_validation_error(empty_mutations, location=("mutations",), error_type="too_short")


def test_context_requires_request_and_positive_schema_revision() -> None:
    transactions = _transactions()
    valid = {
        "actor": "agent:test",
        "workspace_id": "workspace-1",
        "branch": "main",
        "base_commit": "abc",
        "engine_version": "0.1.0",
    }

    with pytest.raises(ValidationError) as missing_request:
        transactions.TransactionContext(**valid, schema_revision=1)
    with pytest.raises(ValidationError) as invalid_schema_revision:
        transactions.TransactionContext(**valid, request_id="r", schema_revision=0)

    _assert_validation_error(missing_request, location=("request_id",), error_type="missing")
    _assert_validation_error(
        invalid_schema_revision,
        location=("schema_revision",),
        error_type="greater_than_equal",
    )


def test_transaction_plan_rejects_wrong_schema() -> None:
    transactions = _transactions()

    with pytest.raises(ValidationError) as caught:
        transactions.TransactionPlan(
            schema="asgs-transaction-plan/v2",
            transaction_id="transaction-1",
            context=_context(),
            mutations=(_mutation(),),
        )

    _assert_validation_error(caught, location=("schema",), error_type="literal_error")


@pytest.mark.parametrize(
    "repo_path",
    [
        "/absolute.yaml",
        "../escape.yaml",
        "records/../../escape.yaml",
        r"records\task.yaml",
        "C:/escape.yaml",
        "C:relative.yaml",
        "./records/task.yaml",
        "records//task.yaml",
        "records/",
        "records/CON.yaml",
        "records/file?.yaml",
        "records/control\x01.yaml",
        "records/file ",
        "records/file.",
    ],
)
def test_file_mutation_rejects_non_canonical_repo_relative_posix_paths(repo_path: str) -> None:
    transactions = _transactions()

    with pytest.raises(ValidationError) as caught:
        transactions.FileMutation(
            repo_path=repo_path,
            after_blob_hash=_HASH,
            after_bytes_b64="eA==",
        )

    _assert_validation_error(caught, location=("repo_path",), error_type="value_error")


def test_file_mutation_accepts_a_portable_repo_path_without_normalizing_it() -> None:
    transactions = _transactions()

    mutation = transactions.FileMutation(
        repo_path=".agent-state/records/tasks/task.example.yaml",
        after_blob_hash=_HASH,
        after_bytes_b64="eA==",
    )

    assert mutation.repo_path == ".agent-state/records/tasks/task.example.yaml"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("before_blob_hash", "a" * 64),
        ("after_blob_hash", "sha256:" + "A" * 64),
        ("before_bytes_b64", "not base64!"),
        ("after_bytes_b64", "abc"),
    ],
)
def test_file_mutation_validates_hashes_and_base64(field: str, value: str) -> None:
    transactions = _transactions()
    values: dict[str, object] = {
        "repo_path": "record.yaml",
        "before_blob_hash": _HASH,
        "before_bytes_b64": "eA==",
    }
    values[field] = value

    with pytest.raises(ValidationError) as caught:
        transactions.FileMutation(**values)

    _assert_validation_error(caught, location=(field,), error_type="value_error")


def test_file_mutation_rejects_an_empty_before_and_after_state() -> None:
    transactions = _transactions()

    with pytest.raises(ValidationError) as caught:
        transactions.FileMutation(repo_path="record.yaml")

    _assert_validation_error(caught, location=(), error_type="value_error")


@pytest.mark.parametrize(
    "state",
    [
        {"before_blob_hash": _HASH},
        {"before_bytes_b64": "eA=="},
        {"after_blob_hash": _HASH},
        {"after_bytes_b64": "eA=="},
    ],
    ids=["before_hash_only", "before_bytes_only", "after_hash_only", "after_bytes_only"],
)
def test_file_mutation_rejects_incomplete_before_or_after_sides(
    state: dict[str, str],
) -> None:
    transactions = _transactions()

    with pytest.raises(ValidationError) as caught:
        transactions.FileMutation(repo_path="record.yaml", **state)

    _assert_validation_error(caught, location=(), error_type="value_error")


@pytest.mark.parametrize(
    "state",
    [
        {"before_blob_hash": _blob_hash(b"wrong"), "before_bytes_b64": "eA=="},
        {"after_blob_hash": _blob_hash(b"wrong"), "after_bytes_b64": "eA=="},
    ],
    ids=["before", "after"],
)
def test_file_mutation_rejects_blob_hashes_that_do_not_match_decoded_bytes(
    state: dict[str, str],
) -> None:
    transactions = _transactions()

    with pytest.raises(ValidationError) as caught:
        transactions.FileMutation(repo_path="record.yaml", **state)

    _assert_validation_error(caught, location=(), error_type="value_error")


def test_create_and_delete_file_mutations_allow_one_missing_side() -> None:
    transactions = _transactions()

    created = transactions.FileMutation(
        repo_path="created.yaml",
        after_blob_hash=_HASH,
        after_bytes_b64="eA==",
    )
    deleted = transactions.FileMutation(
        repo_path="deleted.yaml",
        before_blob_hash=_HASH,
        before_bytes_b64="eA==",
    )
    updated = _mutation()

    assert created.before_blob_hash is None
    assert created.before_bytes_b64 is None
    assert deleted.after_blob_hash is None
    assert deleted.after_bytes_b64 is None
    assert updated.before_blob_hash == _blob_hash(b"before")
    assert updated.after_blob_hash == _blob_hash(b"after")


def test_nested_commands_and_transaction_models_are_caller_independent_and_frozen() -> None:
    commands = _commands()
    transactions = _transactions()
    nested = {"items": ["one"]}
    operation = _operation(value=nested)
    update = commands.RecordUpdateCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="request-1",
        record_type="task",
        record_id="task.example",
        expected_revision=0,
        operations=(operation,),
    )
    context = _context()
    mutation = _mutation()
    plan = transactions.TransactionPlan(
        transaction_id="transaction-1",
        context=context,
        mutations=(mutation,),
    )

    nested["items"].append("retained")
    object.__setattr__(operation, "field", "changed")
    object.__setattr__(context, "branch", "changed")
    object.__setattr__(mutation, "repo_path", "changed.yaml")

    assert update.operations[0].field == "summary"
    assert update.operations[0].value["items"] == ("one",)
    assert plan.context.branch == "codex/bootstrap-read-model"
    assert plan.mutations[0].repo_path == ".agent-state/records/tasks/task.example.yaml"
    with pytest.raises(ValidationError) as frozen_update:
        update.record_id = "changed"  # type: ignore[misc]
    with pytest.raises(ValidationError) as frozen_plan:
        plan.transaction_id = "changed"  # type: ignore[misc]
    _assert_validation_error(frozen_update, location=("record_id",), error_type="frozen_instance")
    _assert_validation_error(
        frozen_plan, location=("transaction_id",), error_type="frozen_instance"
    )


def test_transaction_error_codes_have_stable_values() -> None:
    assert {
        code.name: code.value
        for code in ErrorCode
        if code.name
        in {
            "INVALID_REFERENCE",
            "REFERENCE_TYPE_MISMATCH",
            "REFERENCE_ANCHOR_MISSING",
            "INVALID_STATE_TRANSITION",
            "REFERENCE_VIOLATION",
            "REVISION_CONFLICT",
            "WRITE_LOCKED",
            "DAEMON_UNAVAILABLE",
            "SCHEMA_VERSION_MISMATCH",
            "RECOVERY_REQUIRED",
            "UNTRUSTED_CONTENT",
            "REQUEST_ID_REUSED",
        }
    } == {
        "INVALID_REFERENCE": "invalid_reference",
        "REFERENCE_TYPE_MISMATCH": "reference_type_mismatch",
        "REFERENCE_ANCHOR_MISSING": "reference_anchor_missing",
        "INVALID_STATE_TRANSITION": "invalid_state_transition",
        "REFERENCE_VIOLATION": "REFERENCE_VIOLATION",
        "REVISION_CONFLICT": "REVISION_CONFLICT",
        "WRITE_LOCKED": "WRITE_LOCKED",
        "DAEMON_UNAVAILABLE": "DAEMON_UNAVAILABLE",
        "SCHEMA_VERSION_MISMATCH": "SCHEMA_VERSION_MISMATCH",
        "RECOVERY_REQUIRED": "RECOVERY_REQUIRED",
        "UNTRUSTED_CONTENT": "UNTRUSTED_CONTENT",
        "REQUEST_ID_REUSED": "REQUEST_ID_REUSED",
    }
