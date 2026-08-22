"""Canonical record serialization and content hashing contracts."""

from __future__ import annotations

import hashlib
import json
import math
from types import MappingProxyType
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.schema.models import FieldSpec, FieldType, RecordType, Registry, StoredRecordShape


def _registry() -> Registry:
    field_types = {
        "string": FieldType("string", "string"),
        "string_list": FieldType("string_list", "list", "string"),
        "annotations": FieldType("annotations", "annotations"),
    }
    fields = {
        "id": FieldSpec("id", "string", "string"),
        "type": FieldSpec("type", "string", "string"),
        "summary": FieldSpec("summary", "string", "string"),
        "status": FieldSpec("status", "string", "string"),
        "notes": FieldSpec("notes", "string", "string"),
        "tags": FieldSpec("tags", "string_list", "list", "string"),
        "metadata": FieldSpec("metadata", "annotations", "annotations"),
    }
    return Registry(
        field_types,
        fields,
        {
            "task": RecordType(
                "task",
                ("id", "type", "summary", "status"),
                ("notes", "tags", "metadata"),
            )
        },
    )


def _v2_registry() -> Registry:
    text = FieldType("text", "string")
    fields = {
        name: FieldSpec(name, "text", "string")
        for name in (
            "id",
            "type",
            "new_required",
            "optional_value",
            "old_field",
            "computed_display",
        )
    }
    legacy = StoredRecordShape(("id", "type", "old_field"), ())
    return Registry(
        {"text": text},
        fields,
        {
            "demo": RecordType(
                "demo",
                ("id", "type", "new_required"),
                ("optional_value",),
                computed=("computed_display",),
                current_schema="asgs-record/demo/v1",
                legacy_read={
                    "legacy/unversioned": legacy,
                    "asgs-record/legacy-registry/v0": legacy,
                },
                transitional_schema="asgs-record/demo/legacy-incomplete/v0",
            )
        },
        format_version=2,
    )


def _record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "status": "active",
        "summary": "Example task",
        "type": "task",
        "id": "task.example",
    }
    record.update(overrides)
    return record


def test_blob_hash_uses_prefixed_lowercase_sha256_and_preserves_line_endings() -> None:
    from asgs.transactions.hashing import blob_hash

    payload = b"first\nsecond\n"

    assert blob_hash(payload) == "sha256:" + hashlib.sha256(payload).hexdigest()
    assert blob_hash(payload) != blob_hash(b"first\r\nsecond\r\n")


@pytest.mark.parametrize("value", ["text", bytearray(b"bytes"), memoryview(b"bytes")])
def test_blob_hash_rejects_non_bytes_without_coercion(value: object) -> None:
    from asgs.transactions.hashing import blob_hash

    with pytest.raises(TypeError):
        blob_hash(value)  # type: ignore[arg-type]


def test_semantic_hash_uses_canonical_json_key_order_and_utf8() -> None:
    from asgs.transactions.hashing import semantic_hash

    value = {"z": ["研究🧪", 2], "a": {"enabled": True}}
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")

    assert semantic_hash(value) == "sha256:" + hashlib.sha256(serialized).hexdigest()


def test_semantic_hash_ignores_mapping_order_but_preserves_list_order() -> None:
    from asgs.transactions.hashing import semantic_hash

    assert semantic_hash({"a": 1, "b": 2}) == semantic_hash({"b": 2, "a": 1})
    assert semantic_hash(["a", "b"]) != semantic_hash(["b", "a"])


@pytest.mark.parametrize(
    "value",
    [
        math.nan,
        math.inf,
        -math.inf,
        b"bytes",
        {1: "non-string key"},
        object(),
    ],
    ids=["nan", "inf", "negative_inf", "bytes", "non_string_key", "custom_object"],
)
def test_semantic_hash_rejects_non_json_values(value: object) -> None:
    from asgs.transactions.hashing import semantic_hash

    with pytest.raises((TypeError, ValueError)):
        semantic_hash(value)


def test_semantic_hash_rejects_cycles() -> None:
    from asgs.transactions.hashing import semantic_hash

    value: list[Any] = []
    value.append(value)

    with pytest.raises((TypeError, ValueError)):
        semantic_hash(value)


def test_canonical_record_uses_registry_order_lf_and_one_trailing_newline() -> None:
    from asgs.records.canonical import canonical_record_bytes

    rendered = canonical_record_bytes("task", _record(), _registry())

    assert rendered.splitlines()[:2] == [b"id: task.example", b"type: task"]
    assert b"\r" not in rendered
    assert rendered.endswith(b"\n")
    assert not rendered.endswith(b"\n\n")


def test_canonical_record_omits_absent_optional_fields_and_preserves_explicit_empty_values() -> (
    None
):
    from asgs.records.canonical import canonical_record_bytes

    rendered = canonical_record_bytes(
        "task",
        _record(notes="", tags=[], metadata={}),
        _registry(),
    )
    loaded = yaml.safe_load(rendered.decode("utf-8"))

    assert list(loaded) == ["id", "type", "summary", "status", "notes", "tags", "metadata"]
    assert loaded["notes"] == ""
    assert loaded["tags"] == []
    assert loaded["metadata"] == {}

    without_optional = yaml.safe_load(
        canonical_record_bytes("task", _record(), _registry()).decode("utf-8")
    )
    assert list(without_optional) == ["id", "type", "summary", "status"]


def test_canonical_record_appends_valid_system_metadata_after_declared_fields() -> None:
    from asgs.records.canonical import canonical_record_bytes

    transaction_id = "mcp-" + "a" * 64
    rendered = canonical_record_bytes(
        "task",
        _record(_meta={"revision": 1, "last_transaction": transaction_id}),
        _registry(),
    )
    loaded = yaml.safe_load(rendered.decode("utf-8"))

    assert list(loaded) == ["id", "type", "summary", "status", "_meta"]
    assert loaded["_meta"] == {"revision": 1, "last_transaction": transaction_id}


def test_canonical_record_round_trips_nested_unicode_and_yaml_11_like_strings() -> None:
    from asgs.records.canonical import canonical_record_bytes

    record = _record(
        summary="研究🧪",
        notes="",
        tags=["yes", "no", "on", "off", "null", "~", "0123", "😀"],
        metadata={
            "example.nested": {"items": [None, "", [], {}]},
            "example.truthy-looking": "true",
        },
    )

    rendered = canonical_record_bytes("task", record, _registry())

    assert yaml.safe_load(rendered.decode("utf-8")) == {
        key: record[key] for key in ("id", "type", "summary", "status", "notes", "tags", "metadata")
    }
    assert "研究🧪" in rendered.decode("utf-8")


@pytest.mark.parametrize(
    "scalar",
    [
        "a\u0085b",
        "a\u2028b",
        "a\u2029b",
        "a\nb",
        "a\n",
        "a\r",
        "a\r\n",
    ],
    ids=["nel", "line_separator", "paragraph_separator", "lf", "trailing_lf", "cr", "crlf"],
)
def test_canonical_record_round_trips_yaml_line_break_scalars(scalar: str) -> None:
    from asgs.records.canonical import canonical_record_bytes

    rendered = canonical_record_bytes("task", _record(summary=scalar), _registry())

    assert yaml.safe_load(rendered.decode("utf-8"))["summary"] == scalar


def test_canonical_record_does_not_emit_anchors_for_shared_json_values() -> None:
    from asgs.records.canonical import canonical_record_bytes

    shared = {"items": ["one"]}
    record = _record(tags=["one", "two"], metadata={"example.shared": [shared, shared]})

    rendered = canonical_record_bytes("task", record, _registry())

    assert b"&id" not in rendered
    assert b"*id" not in rendered
    assert yaml.safe_load(rendered.decode("utf-8")) == {
        "id": "task.example",
        "type": "task",
        "summary": "Example task",
        "status": "active",
        "tags": ["one", "two"],
        "metadata": {"example.shared": [shared, shared]},
    }


@pytest.mark.parametrize(
    ("record_type", "record"),
    [
        ("task", {"id": "task.example", "type": "task", "status": "active"}),
        ("task", _record(extra="unsupported")),
        ("task", _record(type="plan")),
        ("unknown", _record(type="unknown")),
    ],
    ids=["missing_required", "unknown_field", "type_mismatch", "unknown_record_type"],
)
def test_canonical_record_rejects_invalid_record_shape(
    record_type: str, record: dict[str, object]
) -> None:
    from asgs.records.canonical import canonical_record_bytes

    with pytest.raises(AsgsError) as caught:
        canonical_record_bytes(record_type, record, _registry())

    assert caught.value.code is ErrorCode.INVALID_RECORD


@pytest.mark.parametrize(
    "invalid_value",
    [
        math.nan,
        math.inf,
        -math.inf,
        b"bytes",
        {1: "non-string key"},
        object(),
    ],
    ids=["nan", "inf", "negative_inf", "bytes", "non_string_key", "custom_object"],
)
def test_canonical_record_maps_non_json_values_to_invalid_record(invalid_value: object) -> None:
    from asgs.records.canonical import canonical_record_bytes

    with pytest.raises(AsgsError) as caught:
        canonical_record_bytes(
            "task", _record(metadata={"example.value": invalid_value}), _registry()
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_canonical_record_maps_cycles_to_invalid_record() -> None:
    from asgs.records.canonical import canonical_record_bytes

    cycle: list[Any] = []
    cycle.append(cycle)

    with pytest.raises(AsgsError) as caught:
        canonical_record_bytes("task", _record(metadata={"example.cycle": cycle}), _registry())

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_canonical_legacy_two_key_metadata_bytes_remain_stable() -> None:
    from asgs.records.canonical import canonical_record_bytes

    transaction = "mcp-" + "a" * 64
    rendered = canonical_record_bytes(
        "task",
        _record(_meta={"revision": 1, "last_transaction": transaction}),
        _registry(),
    )

    assert rendered == (
        "id: task.example\n"
        "type: task\n"
        "summary: Example task\n"
        "status: active\n"
        "_meta:\n"
        "  revision: 1\n"
        f"  last_transaction: {transaction}\n"
    ).encode("utf-8")


def test_canonical_v2_uses_legacy_profile_order_and_keeps_legacy_only_fields() -> None:
    from asgs.records.canonical import canonical_record_bytes

    rendered = canonical_record_bytes(
        "demo",
        {
            "type": "demo",
            "old_field": "retained",
            "id": "legacy#historical",
        },
        _v2_registry(),
    )

    assert rendered == (b"id: legacy#historical\ntype: demo\nold_field: retained\n")


def test_canonical_v2_preserves_strict_metadata_without_absent_null_keys() -> None:
    from asgs.records.canonical import canonical_record_bytes

    transaction = "mcp-" + "b" * 64
    rendered = canonical_record_bytes(
        "demo",
        {
            "id": "demo.one",
            "type": "demo",
            "new_required": "ready",
            "optional_value": "last stored field",
            "_meta": {
                "revision": 2,
                "last_transaction": transaction,
                "schema_version": "asgs-record/demo/v1",
            },
        },
        _v2_registry(),
    )
    loaded = yaml.safe_load(rendered.decode("utf-8"))

    assert list(loaded) == [
        "id",
        "type",
        "new_required",
        "optional_value",
        "_meta",
    ]
    assert loaded["_meta"] == {
        "revision": 2,
        "last_transaction": transaction,
        "schema_version": "asgs-record/demo/v1",
    }
    assert None not in loaded["_meta"].values()


def test_canonical_v2_preserves_incomplete_and_complete_migration_arrays() -> None:
    from asgs.records.canonical import canonical_record_bytes

    transaction = "mcp-" + "c" * 64
    incomplete = {
        "id": "demo.one",
        "type": "demo",
        "optional_value": "present",
        "_meta": {
            "revision": 3,
            "last_transaction": transaction,
            "schema_version": "asgs-record/demo/legacy-incomplete/v0",
            "migration_state": "legacy_incomplete",
            "missing_fields": ["new_required"],
            "migration_notes": [],
        },
    }
    complete = {
        "id": "demo.one",
        "type": "demo",
        "new_required": "ready",
        "_meta": {
            "revision": 4,
            "last_transaction": transaction,
            "schema_version": "asgs-record/demo/v1",
            "migration_state": "complete",
            "missing_fields": [],
        },
    }

    incomplete_meta = yaml.safe_load(
        canonical_record_bytes("demo", incomplete, _v2_registry()).decode("utf-8")
    )["_meta"]
    complete_meta = yaml.safe_load(
        canonical_record_bytes("demo", complete, _v2_registry()).decode("utf-8")
    )["_meta"]

    assert incomplete_meta["missing_fields"] == ["new_required"]
    assert incomplete_meta["migration_notes"] == []
    assert complete_meta["missing_fields"] == []
    assert "migration_notes" not in complete_meta


def test_canonical_v2_accepts_frozen_loaded_data_without_losing_metadata() -> None:
    from asgs.records.canonical import canonical_record_bytes

    transaction = "mcp-" + "d" * 64
    data = MappingProxyType(
        {
            "id": "demo.one",
            "type": "demo",
            "new_required": "ready",
            "_meta": MappingProxyType(
                {
                    "revision": 1,
                    "last_transaction": transaction,
                    "schema_version": "asgs-record/demo/v1",
                }
            ),
        }
    )

    loaded = yaml.safe_load(canonical_record_bytes("demo", data, _v2_registry()).decode("utf-8"))

    assert loaded["_meta"]["schema_version"] == "asgs-record/demo/v1"


def test_canonical_v2_rejects_computed_fields_on_disk() -> None:
    from asgs.records.canonical import canonical_record_bytes

    with pytest.raises(AsgsError) as caught:
        canonical_record_bytes(
            "demo",
            {
                "id": "demo.one",
                "type": "demo",
                "new_required": "ready",
                "computed_display": "must never be stored",
                "_meta": {
                    "revision": 1,
                    "last_transaction": "mcp-" + "e" * 64,
                    "schema_version": "asgs-record/demo/v1",
                },
            },
            _v2_registry(),
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD
