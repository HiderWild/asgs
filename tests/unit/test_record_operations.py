"""Strict command, fingerprint, and record-operation contracts."""

from __future__ import annotations

import json
import math
from collections import OrderedDict
from collections.abc import Mapping
from decimal import Decimal
from enum import IntEnum
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

import asgs.commands.operations as operation_helpers
from asgs.commands import (
    AppendOperation,
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordOperation,
    RemoveOperation,
    ReplaceOperation,
    SetOperation,
    UnsetOperation,
    UpdateRecordCommand,
    apply_record_operations,
    fingerprint_record_command,
    presence,
    tag_json,
    tag_record_command,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.schema.models import (
    FieldSpec,
    FieldType,
    ObjectType,
    RecordType,
    Registry,
    StoredRecordShape,
    TaggedUnionType,
    TaggedUnionVariant,
)
from asgs.transactions.hashing import semantic_hash


_REPO_PATH = "records/tasks/task.example.yaml"
_WORKSPACE_ID = uuid4()
_OPERATION_ADAPTER = TypeAdapter(RecordOperation)
_GOLDEN_VECTORS = Path(__file__).parents[1] / "fixtures" / "golden" / "mcp-fingerprint-vectors.json"


class _NumericEnum(IntEnum):
    ONE = 1


class _JsonListSubclass(list[object]):
    pass


class _JsonDictSubclass(dict[str, object]):
    pass


@pytest.fixture
def registry() -> Registry:
    return Registry(
        {},
        {
            "id": FieldSpec("id", "string", "string"),
            "type": FieldSpec("type", "string", "string"),
            "summary": FieldSpec("summary", "string", "string"),
            "status": FieldSpec("status", "string", "string"),
            "note": FieldSpec("note", "string", "string"),
            "links": FieldSpec("links", "references", "list", "reference"),
            "values": FieldSpec("values", "numbers", "list", "number"),
            "payloads": FieldSpec("payloads", "annotation-list", "list", "annotations"),
        },
        {
            "task": RecordType(
                "task",
                ("id", "type", "summary", "status"),
                ("note", "links", "values", "payloads"),
            )
        },
    )


def _resolved_field(name: str, type_name: str, field_type: FieldType) -> FieldSpec:
    return FieldSpec(
        name,
        type_name,
        field_type.kind,
        field_type.item_kind,
        field_type.enum_values,
        field_type.item_type,
        field_type.object_type,
        field_type.union_type,
        field_type.target_types,
        field_type.anchor_mode,
        field_type.min_items,
        field_type.max_items,
        field_type.unique_items,
    )


def _v2_registry(*, require_change_on_update: bool = False) -> Registry:
    field_types = {
        "text": FieldType("text", "string"),
        "state": FieldType("state", "enum", enum_values=("active", "complete")),
        "detail": FieldType("detail", "object", object_type="detail"),
        "detail_list": FieldType(
            "detail_list",
            "list",
            item_type="detail",
            min_items=1,
            max_items=2,
            unique_items=True,
        ),
        "change": FieldType("change", "tagged_union", union_type="change"),
    }
    fields = {
        "id": _resolved_field("id", "text", field_types["text"]),
        "type": _resolved_field("type", "text", field_types["text"]),
        "state": _resolved_field("state", "state", field_types["state"]),
        "label": _resolved_field("label", "text", field_types["text"]),
        "note": _resolved_field("note", "text", field_types["text"]),
        "details": _resolved_field("details", "detail", field_types["detail"]),
        "items": _resolved_field("items", "detail_list", field_types["detail_list"]),
        "change_kind": _resolved_field("change_kind", "text", field_types["text"]),
        "path": _resolved_field("path", "text", field_types["text"]),
        "reason": _resolved_field("reason", "text", field_types["text"]),
        "change": _resolved_field("change", "change", field_types["change"]),
        "legacy_note": _resolved_field("legacy_note", "text", field_types["text"]),
        "current_note": _resolved_field("current_note", "text", field_types["text"]),
        "display": _resolved_field("display", "text", field_types["text"]),
    }
    legacy_shape = StoredRecordShape(("id", "type"), ("legacy_note",))
    return Registry(
        field_types,
        fields,
        {
            "task": RecordType(
                "task",
                ("id", "type", "state"),
                ("details", "items", "change", "current_note"),
                computed=("display",),
                required_by_operation=({"update": ("change",)} if require_change_on_update else {}),
                current_schema="asgs-record/task/v1",
                legacy_read={
                    "legacy/unversioned": legacy_shape,
                    "asgs-record/legacy-registry/v0": legacy_shape,
                },
                transitional_schema="asgs-record/task/legacy-incomplete/v0",
            )
        },
        format_version=2,
        object_types={"detail": ObjectType("detail", ("label",), ("note",))},
        tagged_unions={
            "change": TaggedUnionType(
                "change",
                "change_kind",
                {
                    "add": TaggedUnionVariant("add", ("change_kind", "path"), ("reason",)),
                    "remove": TaggedUnionVariant("remove", ("change_kind", "path"), ()),
                },
            )
        },
    )


def _strict_v2_record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "id": "task.example",
        "type": "task",
        "state": "active",
        "_meta": {
            "revision": 3,
            "last_transaction": "mcp-" + "a" * 64,
            "schema_version": "asgs-record/task/v1",
        },
    }
    record.update(overrides)
    return record


@pytest.fixture
def record_data() -> dict[str, object]:
    return {
        "id": "task.example",
        "type": "task",
        "summary": "Example task",
        "status": "active",
        "note": "existing note",
        "links": ["task.one", "task.two", "task.one"],
        "values": [1.0, 1, 1],
    }


def _apply(
    data: dict[str, object], operations: tuple[RecordOperation, ...], registry: Registry
) -> dict[str, object]:
    return apply_record_operations(data, operations, registry, "task", _REPO_PATH)


def _assert_invalid_record(caught: pytest.ExceptionInfo[AsgsError]) -> None:
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert str(caught.value) == "Invalid ASGS record."
    assert caught.value.details == {"record": _REPO_PATH}


def _command_kwargs(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "workspace_id": _WORKSPACE_ID,
        "request_id": "request-1",
        "record_type": "task",
        "record_id": "task.one",
        "expected_revision": 7,
    }
    values.update(overrides)
    return values


def _compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def test_record_operation_is_a_strict_discriminated_union() -> None:
    variants = {
        "set": SetOperation,
        "replace": ReplaceOperation,
        "unset": UnsetOperation,
        "append": AppendOperation,
        "remove": RemoveOperation,
    }

    for name, model in variants.items():
        payload: dict[str, object] = {"op": name, "field": "note"}
        if name != "unset":
            payload["value"] = "value"
        operation = _OPERATION_ADAPTER.validate_python(payload)
        assert type(operation) is model

    with pytest.raises(ValidationError):
        _OPERATION_ADAPTER.validate_python({"op": "set", "field": "note"})
    with pytest.raises(ValidationError):
        _OPERATION_ADAPTER.validate_python({"op": "unknown", "field": "note", "value": "x"})
    with pytest.raises(ValidationError):
        _OPERATION_ADAPTER.validate_python({"op": "set", "field": 1, "value": "x"})


def test_unset_forbids_a_value_member_even_when_null() -> None:
    with pytest.raises(ValidationError):
        _OPERATION_ADAPTER.validate_python({"op": "unset", "field": "status", "value": None})


@pytest.mark.parametrize("field", ["id", "type", "_meta"])
@pytest.mark.parametrize("op", ["set", "replace", "unset", "append", "remove"])
def test_every_operation_dto_rejects_protected_field_targets(op: str, field: str) -> None:
    payload: dict[str, object] = {"op": op, "field": field}
    if op != "unset":
        payload["value"] = "changed"

    with pytest.raises(ValidationError):
        _OPERATION_ADAPTER.validate_python(payload)


@pytest.mark.parametrize("field", ["id", "type", "_meta"])
def test_create_dto_rejects_protected_field_names(field: str) -> None:
    with pytest.raises(ValidationError):
        CreateRecordCommand(**_command_kwargs(expected_revision=0, fields={field: "client value"}))


def test_operation_models_reject_empty_fields_extras_and_non_finite_values() -> None:
    with pytest.raises(ValidationError):
        SetOperation(field="", value="x")
    with pytest.raises(ValidationError):
        SetOperation(field="note", value="x", unexpected=True)
    with pytest.raises(ValidationError):
        SetOperation(field="note", value=math.nan)


@pytest.mark.parametrize(
    "operation_type",
    [SetOperation, ReplaceOperation, AppendOperation, RemoveOperation],
)
@pytest.mark.parametrize(
    "value",
    [
        Decimal("1.0"),
        _NumericEnum.ONE,
        {"nested": [Decimal("1.0")]},
        {"nested": [_NumericEnum.ONE]},
        _JsonListSubclass([1]),
        {"nested": _JsonListSubclass([1])},
        _JsonDictSubclass({"nested": 1}),
        {"nested": _JsonDictSubclass({"value": 1})},
        OrderedDict((("nested", 1),)),
        {"nested": OrderedDict((("value", 1),))},
    ],
    ids=[
        "decimal",
        "int-enum",
        "nested-decimal",
        "nested-int-enum",
        "list-subclass",
        "nested-list-subclass",
        "dict-subclass",
        "nested-dict-subclass",
        "ordered-dict",
        "nested-ordered-dict",
    ],
)
def test_json_operation_values_reject_non_json_runtime_types_before_parsing(
    operation_type: type[SetOperation]
    | type[ReplaceOperation]
    | type[AppendOperation]
    | type[RemoveOperation],
    value: object,
) -> None:
    with pytest.raises(ValidationError):
        operation_type(field="note", value=value)


@pytest.mark.parametrize(
    "fields",
    [
        {"score": Decimal("1.0")},
        {"score": _NumericEnum.ONE},
        {"payload": {"nested": [Decimal("1.0")]}},
        {"payload": {"nested": [_NumericEnum.ONE]}},
        {"payload": _JsonListSubclass([1])},
        {"payload": {"nested": _JsonListSubclass([1])}},
        _JsonDictSubclass({"payload": 1}),
        {"payload": _JsonDictSubclass({"nested": 1})},
        OrderedDict((("payload", 1),)),
        {"payload": OrderedDict((("nested", 1),))},
    ],
    ids=[
        "decimal",
        "int-enum",
        "nested-decimal",
        "nested-int-enum",
        "list-subclass",
        "nested-list-subclass",
        "dict-subclass",
        "nested-dict-subclass",
        "ordered-dict",
        "nested-ordered-dict",
    ],
)
def test_create_fields_reject_non_json_runtime_types_before_parsing(fields: object) -> None:
    with pytest.raises(ValidationError):
        CreateRecordCommand(**_command_kwargs(expected_revision=0, fields=fields))


def test_json_boundaries_preserve_builtin_numeric_types_and_freeze_nested_inputs() -> None:
    nested: dict[str, object] = {"values": [True, 1, 1.0]}

    operation = SetOperation(field="note", value=nested)
    create = CreateRecordCommand(**_command_kwargs(expected_revision=0, fields={"payload": nested}))
    cast_operation_values = operation.value["values"]
    cast_create_values = create.fields["payload"]["values"]
    nested["values"].append("mutated")

    assert tuple(type(value) for value in cast_operation_values) == (bool, int, float)
    assert tuple(type(value) for value in cast_create_values) == (bool, int, float)
    assert cast_operation_values == (True, 1, 1.0)
    assert cast_create_values == (True, 1, 1.0)


def test_all_domain_commands_require_type_id_revision_and_request_identity() -> None:
    with pytest.raises(ValidationError):
        DeleteRecordCommand.model_validate(
            {
                "workspace_id": str(_WORKSPACE_ID),
                "request_id": "delete-1",
                "record_id": "task.one",
                "expected_revision": 1,
            }
        )
    with pytest.raises(ValidationError):
        DeleteRecordCommand(**_command_kwargs(request_id=""))
    with pytest.raises(ValidationError):
        DeleteRecordCommand(**_command_kwargs(workspace_id="not-a-uuid"))
    with pytest.raises(ValidationError):
        DeleteRecordCommand(**_command_kwargs(expected_revision=-1))


def test_create_update_and_delete_commands_preserve_strict_identity_shapes() -> None:
    create = CreateRecordCommand(**_command_kwargs(expected_revision=0, fields={"note": None}))
    update = UpdateRecordCommand(
        **_command_kwargs(operations=[SetOperation(field="note", value="changed")])
    )
    delete = DeleteRecordCommand(**_command_kwargs())

    assert create.operation == "create"
    assert create.fields == {"note": None}
    assert update.operation == "update"
    assert isinstance(update.operations, tuple)
    assert delete.operation == "delete"
    with pytest.raises(ValidationError):
        CreateRecordCommand(**_command_kwargs(expected_revision=1, fields={}))
    with pytest.raises(ValidationError):
        CreateRecordCommand(**_command_kwargs(expected_revision=False, fields={}))
    with pytest.raises(ValidationError):
        UpdateRecordCommand(**_command_kwargs(operations=()))
    with pytest.raises(ValidationError):
        DeleteRecordCommand(**_command_kwargs(unexpected=True))


def test_update_operations_copy_nested_json_values() -> None:
    nested = {"items": ["one"]}
    operation = SetOperation(field="note", value=nested)

    update = UpdateRecordCommand(**_command_kwargs(operations=(operation,)))
    nested["items"].append("mutated")
    object.__setattr__(operation, "field", "changed")

    value = update.operations[0].value
    assert update.operations[0].field == "note"
    assert isinstance(value, Mapping)
    assert value["items"] == ("one",)


def test_set_upserts_a_declared_optional_field_without_mutating_input(
    registry: Registry, record_data: dict[str, object]
) -> None:
    record_data.pop("note")

    result = _apply(record_data, (SetOperation(field="note", value="new note"),), registry)

    assert result["note"] == "new note"
    assert "note" not in record_data


def test_replace_requires_an_existing_field(
    registry: Registry, record_data: dict[str, object]
) -> None:
    replaced = _apply(record_data, (ReplaceOperation(field="note", value="new note"),), registry)
    assert replaced["note"] == "new note"

    record_data.pop("note")
    with pytest.raises(AsgsError) as caught:
        _apply(record_data, (ReplaceOperation(field="note", value="new note"),), registry)
    _assert_invalid_record(caught)


def test_unset_only_removes_existing_optional_fields(
    registry: Registry, record_data: dict[str, object]
) -> None:
    result = _apply(record_data, (UnsetOperation(field="note"),), registry)
    assert "note" not in result

    with pytest.raises(AsgsError) as caught:
        _apply(record_data, (UnsetOperation(field="status"),), registry)
    _assert_invalid_record(caught)


def test_operations_remain_sequential_after_unset(
    registry: Registry, record_data: dict[str, object]
) -> None:
    with pytest.raises(AsgsError) as caught:
        _apply(
            record_data,
            (
                UnsetOperation(field="links"),
                AppendOperation(field="links", value="task.three"),
            ),
            registry,
        )
    _assert_invalid_record(caught)


@pytest.mark.parametrize(
    "operation",
    [
        AppendOperation(field="links", value="task.three"),
        RemoveOperation(field="links", value="task.one"),
        AppendOperation(field="note", value="task.three"),
        RemoveOperation(field="note", value="task.one"),
    ],
)
def test_append_and_remove_require_an_existing_concrete_list_field(
    registry: Registry, record_data: dict[str, object], operation: RecordOperation
) -> None:
    if operation.field == "links":
        record_data.pop("links")

    with pytest.raises(AsgsError) as caught:
        _apply(record_data, (operation,), registry)
    _assert_invalid_record(caught)


def test_remove_deletes_the_first_strictly_equal_item(
    registry: Registry, record_data: dict[str, object]
) -> None:
    result = _apply(record_data, (RemoveOperation(field="values", value=1),), registry)

    assert result["values"] == [1.0, 1]


def test_remove_compares_nested_json_types_strictly(
    registry: Registry,
    record_data: dict[str, object],
) -> None:
    boolean_item = {"example.com": {"flag": True}}
    integer_item = {"example.com": {"flag": 1}}
    record_data["payloads"] = [boolean_item, integer_item]

    result = _apply(
        record_data,
        (RemoveOperation(field="payloads", value=integer_item),),
        registry,
    )

    assert tag_json(result["payloads"]) == tag_json([boolean_item])


def test_remove_tags_the_target_only_once(
    registry: Registry,
    record_data: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boolean_item = {"example.com": {"flag": True}}
    integer_item = {"example.com": {"flag": 1}}
    record_data["payloads"] = [boolean_item, integer_item]
    original = operation_helpers.tag_json
    calls = 0

    def counted_tag(value: object) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return original(value)  # type: ignore[arg-type]

    monkeypatch.setattr(operation_helpers, "tag_json", counted_tag)

    _apply(
        record_data,
        (RemoveOperation(field="payloads", value=integer_item),),
        registry,
    )

    assert calls == 3


@pytest.mark.parametrize("field", ["id", "type", "_meta"])
def test_apply_operations_defends_against_bypassed_protected_field_models(
    registry: Registry, record_data: dict[str, object], field: str
) -> None:
    with pytest.raises(AsgsError) as caught:
        _apply(
            record_data,
            (SetOperation.model_construct(field=field, value="changed"),),
            registry,
        )
    _assert_invalid_record(caught)


def test_operations_reject_null_when_the_declared_kind_does_not_allow_it(
    registry: Registry, record_data: dict[str, object]
) -> None:
    with pytest.raises(AsgsError) as caught:
        _apply(record_data, (SetOperation(field="note", value=None),), registry)
    _assert_invalid_record(caught)


def test_operations_require_exact_field_specs_and_declared_list_item_kinds(
    record_data: dict[str, object],
) -> None:
    invalid_spec_registry = Registry(
        {},
        {"note": {"kind": "string"}},
        {"task": RecordType("task", ("id", "type", "summary", "status"), ("note",))},
    )
    missing_item_kind_registry = Registry(
        {},
        {
            "id": FieldSpec("id", "string", "string"),
            "type": FieldSpec("type", "string", "string"),
            "summary": FieldSpec("summary", "string", "string"),
            "status": FieldSpec("status", "string", "string"),
            "links": FieldSpec("links", "links", "list"),
        },
        {"task": RecordType("task", ("id", "type", "summary", "status"), ("links",))},
    )

    with pytest.raises(AsgsError) as spec_error:
        _apply(record_data, (SetOperation(field="note", value="x"),), invalid_spec_registry)
    _assert_invalid_record(spec_error)
    with pytest.raises(AsgsError) as item_kind_error:
        _apply(
            record_data,
            (AppendOperation(field="links", value="task.three"),),
            missing_item_kind_registry,
        )
    _assert_invalid_record(item_kind_error)


def test_repeated_operations_observe_prior_same_field_results(
    registry: Registry, record_data: dict[str, object]
) -> None:
    result = _apply(
        record_data,
        (
            SetOperation(field="note", value="first"),
            ReplaceOperation(field="note", value="second"),
            AppendOperation(field="links", value="task.three"),
            RemoveOperation(field="links", value="task.one"),
        ),
        registry,
    )

    assert result["note"] == "second"
    assert result["links"] == ["task.two", "task.one", "task.three"]


def test_operations_preserve_valid_system_metadata_for_the_service_to_refresh(
    registry: Registry, record_data: dict[str, object]
) -> None:
    metadata = {"revision": 1, "last_transaction": "mcp-" + "a" * 64}
    record_data["_meta"] = metadata

    result = _apply(record_data, (SetOperation(field="note", value="fresh"),), registry)

    assert result["_meta"] == metadata


def test_v2_set_and_replace_use_recursive_object_and_union_validation() -> None:
    registry = _v2_registry()
    data = _strict_v2_record(change={"change_kind": "add", "path": "old", "reason": "because"})

    result = _apply(
        data,
        (
            SetOperation(field="details", value={"label": "ready", "note": "checked"}),
            ReplaceOperation(field="change", value={"change_kind": "remove", "path": "old"}),
        ),
        registry,
    )
    assert result["details"] == {"label": "ready", "note": "checked"}
    assert result["change"] == {"change_kind": "remove", "path": "old"}

    for operation in (
        SetOperation(field="details", value={"label": "ready", "extra": "no"}),
        ReplaceOperation(
            field="change",
            value={"change_kind": "remove", "path": "old", "reason": "wrong variant"},
        ),
    ):
        with pytest.raises(AsgsError) as caught:
            _apply(data, (operation,), registry)
        _assert_invalid_record(caught)


def test_v2_set_and_replace_enforce_enum_values() -> None:
    registry = _v2_registry()
    data = _strict_v2_record()

    assert (
        _apply(data, (SetOperation(field="state", value="complete"),), registry)["state"]
        == "complete"
    )
    with pytest.raises(AsgsError) as caught:
        _apply(data, (ReplaceOperation(field="state", value="unknown"),), registry)
    _assert_invalid_record(caught)


def test_v2_append_validates_named_object_items_and_final_list_constraints() -> None:
    registry = _v2_registry()
    data = _strict_v2_record(items=[{"label": "one"}])

    appended = _apply(
        data,
        (AppendOperation(field="items", value={"label": "two", "note": "ok"}),),
        registry,
    )
    assert appended["items"] == [
        {"label": "one"},
        {"label": "two", "note": "ok"},
    ]

    for candidate in (
        {"label": 2},
        {"label": "one"},
    ):
        with pytest.raises(AsgsError) as caught:
            _apply(data, (AppendOperation(field="items", value=candidate),), registry)
        _assert_invalid_record(caught)

    with pytest.raises(AsgsError) as caught:
        _apply(
            _strict_v2_record(items=[{"label": "one"}, {"label": "two"}]),
            (AppendOperation(field="items", value={"label": "three"}),),
            registry,
        )
    _assert_invalid_record(caught)


@pytest.mark.parametrize(
    "operation",
    [
        SetOperation(field="display", value="new"),
        ReplaceOperation(field="display", value="new"),
        UnsetOperation(field="display"),
    ],
)
def test_v2_computed_fields_are_never_mutation_targets(operation: RecordOperation) -> None:
    with pytest.raises(AsgsError) as caught:
        _apply(_strict_v2_record(display="old"), (operation,), _v2_registry())
    _assert_invalid_record(caught)


def test_v2_legacy_updates_use_the_legacy_profile_instead_of_current_shape() -> None:
    registry = _v2_registry()
    legacy = {"id": "task.example", "type": "task"}

    updated = _apply(
        legacy,
        (
            SetOperation(field="legacy_note", value="temporary"),
            UnsetOperation(field="legacy_note"),
        ),
        registry,
    )
    assert updated == legacy

    with pytest.raises(AsgsError) as caught:
        _apply(legacy, (SetOperation(field="current_note", value="not legacy"),), registry)
    _assert_invalid_record(caught)


def test_strict_update_required_fields_are_checked_after_all_operations() -> None:
    registry = _v2_registry(require_change_on_update=True)
    data = _strict_v2_record()

    with pytest.raises(AsgsError) as caught:
        _apply(data, (SetOperation(field="current_note", value="still incomplete"),), registry)
    _assert_invalid_record(caught)

    result = _apply(
        data,
        (SetOperation(field="change", value={"change_kind": "add", "path": "new"}),),
        registry,
    )
    assert result["change"] == {"change_kind": "add", "path": "new"}


def test_final_record_validation_rejects_an_untouched_invalid_declared_scalar(
    registry: Registry, record_data: dict[str, object]
) -> None:
    record_data["status"] = True

    with pytest.raises(AsgsError) as caught:
        _apply(record_data, (SetOperation(field="note", value="fresh"),), registry)

    _assert_invalid_record(caught)


def test_final_record_validation_rejects_an_untouched_invalid_list_item(
    registry: Registry, record_data: dict[str, object]
) -> None:
    record_data["links"] = ["task.one", False]

    with pytest.raises(AsgsError) as caught:
        _apply(record_data, (SetOperation(field="note", value="fresh"),), registry)

    _assert_invalid_record(caught)


def test_tag_json_and_presence_have_explicit_type_and_omission_envelopes() -> None:
    assert tag_json(None) == {"type": "null"}
    assert tag_json(True) == {"type": "boolean", "value": True}
    assert tag_json(1) == {"type": "integer", "value": 1}
    assert tag_json(1.0) == {"type": "float-number", "value": 1.0}
    assert tag_json("x") == {"type": "string", "value": "x"}
    assert tag_json({"b": 1, "a": [None]}) == {
        "type": "object",
        "value": [
            ["a", {"type": "array", "value": [{"type": "null"}]}],
            ["b", {"type": "integer", "value": 1}],
        ],
    }
    assert presence(False) == {"present": False}
    assert presence(True, None) == {"present": True, "value": {"type": "null"}}
    with pytest.raises(ValueError):
        tag_json(math.inf)
    with pytest.raises(TypeError):
        tag_json({1: "not-a-string-key"})


def test_tagged_fingerprint_excludes_transport_identity_and_preserves_update_order() -> None:
    first = UpdateRecordCommand(
        **_command_kwargs(
            request_id="request-1",
            operations=[
                SetOperation(field="note", value="one"),
                ReplaceOperation(field="note", value="two"),
            ],
        )
    )
    second = UpdateRecordCommand(
        **_command_kwargs(
            workspace_id=uuid4(),
            request_id="request-2",
            operations=[
                SetOperation(field="note", value="one"),
                ReplaceOperation(field="note", value="two"),
            ],
        )
    )
    reordered = UpdateRecordCommand(
        **_command_kwargs(
            operations=[
                ReplaceOperation(field="note", value="two"),
                SetOperation(field="note", value="one"),
            ],
        )
    )

    tagged = tag_record_command(first)
    assert tagged["fields"] == {"present": False}
    assert tagged["operations"]["present"] is True
    assert fingerprint_record_command(first) == fingerprint_record_command(second)
    assert fingerprint_record_command(first) != fingerprint_record_command(reordered)


def test_golden_tagged_bytes_and_digests_are_stable() -> None:
    vectors = json.loads(_GOLDEN_VECTORS.read_text(encoding="utf-8"))

    for vector in vectors["tag_json"]:
        tagged = tag_json(json.loads(vector["input"]))
        assert _compact(tagged) == vector["tagged"]
        assert semantic_hash(tagged) == vector["sha256"]

    commands = {
        "absent_fields_operations": DeleteRecordCommand(**_command_kwargs(expected_revision=7)),
        "present_null_fields": CreateRecordCommand(
            **_command_kwargs(expected_revision=0, fields={"note": None})
        ),
    }
    for vector in vectors["commands"]:
        command = commands[vector["name"]]
        tagged = tag_record_command(command)
        assert _compact(tagged) == vector["tagged"]
        assert fingerprint_record_command(command) == vector["sha256"]
