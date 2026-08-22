"""Canonical dual-channel MCP result envelope tests."""

from __future__ import annotations

import json

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.mcp.errors import (
    canonical_compact_json,
    domain_error_result,
    internal_error_result,
    result_from_payload,
)


def test_success_result_has_identical_compact_text_and_structured_channels() -> None:
    payload = {"z": "汉字", "a": [1, {"b": True}]}
    result = result_from_payload(payload, is_error=False)

    assert result.isError is False
    assert result.content[0].text == '{"a":[1,{"b":true}],"z":"汉字"}'
    assert json.loads(result.content[0].text) == result.structuredContent == payload


def test_result_from_payload_detaches_nested_sources_and_keeps_channels_stable() -> None:
    source_items = ["before"]
    source_details = {"items": source_items}
    payload = {"details": source_details}

    result = result_from_payload(payload, is_error=False)
    structured = result.structuredContent

    assert structured == {"details": {"items": ["before"]}}
    assert structured is not payload
    assert structured["details"] is not source_details
    assert structured["details"]["items"] is not source_items

    source_items.append("after")
    source_details["extra"] = True

    assert json.loads(result.content[0].text) == structured == {"details": {"items": ["before"]}}


def test_domain_error_uses_exact_error_code_value_and_identical_channels() -> None:
    result = domain_error_result(
        AsgsError(
            ErrorCode.RECORD_NOT_FOUND,
            "ASGS record not found.",
            details={"record_id": "missing"},
        )
    )

    assert result.isError is True
    assert json.loads(result.content[0].text) == result.structuredContent
    assert result.structuredContent == {
        "code": "record_not_found",
        "message": "ASGS record not found.",
        "details": {"record_id": "missing"},
    }


def test_domain_error_result_detaches_mutable_error_details() -> None:
    source_items = ["before"]
    source_details = {"items": source_items}
    error = AsgsError(
        ErrorCode.INVALID_RECORD,
        "Invalid ASGS record.",
        details=source_details,
    )

    result = domain_error_result(error)
    structured = result.structuredContent

    assert structured["details"] is not source_details
    assert structured["details"]["items"] is not source_items

    source_items.append("after")
    source_details["extra"] = True

    assert (
        json.loads(result.content[0].text)
        == structured
        == {
            "code": "invalid_record",
            "message": "Invalid ASGS record.",
            "details": {"items": ["before"]},
        }
    )


def test_domain_error_normalizes_recovery_transaction_ids_tuple_to_json_array() -> None:
    error = AsgsError(
        ErrorCode.RECOVERY_REQUIRED,
        "Prepared transactions overlap on a repository path.",
        details={
            "repo_path": "records/shared.bin",
            "transaction_ids": ("txn.a", "txn.b"),
        },
    )

    result = domain_error_result(error)

    assert (
        json.loads(result.content[0].text)
        == result.structuredContent
        == {
            "code": "RECOVERY_REQUIRED",
            "message": "Prepared transactions overlap on a repository path.",
            "details": {
                "repo_path": "records/shared.bin",
                "transaction_ids": ["txn.a", "txn.b"],
            },
        }
    )


def test_internal_error_is_redacted_to_fixed_contract() -> None:
    result = internal_error_result("correlation-123")

    assert result.isError is True
    assert json.loads(result.content[0].text) == result.structuredContent
    assert result.structuredContent == {
        "code": "internal_error",
        "message": "Internal ASGS MCP error.",
        "correlation_id": "correlation-123",
    }
    assert "details" not in result.structuredContent


def test_canonical_compact_json_is_sorted_and_rejects_nonfinite_numbers() -> None:
    assert canonical_compact_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'
    with pytest.raises(ValueError):
        canonical_compact_json({"bad": float("nan")})


@pytest.mark.parametrize("invalid_number", [float("nan"), float("inf"), float("-inf")])
def test_result_from_payload_rejects_nested_nonfinite_numbers(
    invalid_number: float,
) -> None:
    with pytest.raises(ValueError):
        result_from_payload({"nested": [invalid_number]}, is_error=False)


def test_result_from_payload_rejects_cyclic_values() -> None:
    cycle: list[object] = []
    cycle.append(cycle)

    with pytest.raises(ValueError):
        result_from_payload({"cycle": cycle}, is_error=False)


def test_result_from_payload_rejects_non_string_mapping_keys() -> None:
    nested: dict[object, object] = {1: "must not become a string"}

    with pytest.raises(TypeError):
        result_from_payload({"nested": nested}, is_error=False)
