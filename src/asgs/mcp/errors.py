"""Canonical explicit MCP result/error envelopes without handler dependencies."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import cast

from mcp.types import CallToolResult, TextContent

from asgs.errors import AsgsError


def _copy_finite_json(value: object, active_ids: set[int]) -> object:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("MCP result numbers must be finite")
        return value
    if not isinstance(value, (Mapping, list, tuple)):
        raise TypeError("MCP results must contain only JSON-compatible values")

    value_id = id(value)
    if value_id in active_ids:
        raise ValueError("MCP result values must be acyclic")
    active_ids.add(value_id)
    try:
        if isinstance(value, Mapping):
            copied: dict[str, object] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise TypeError("MCP result mapping keys must be strings")
                copied[key] = _copy_finite_json(item, active_ids)
            return copied
        return [_copy_finite_json(item, active_ids) for item in value]
    finally:
        active_ids.remove(value_id)


def canonical_compact_json(value: Mapping[str, object]) -> str:
    """Serialize finite JSON with the repository's stable compact encoding."""
    copied = cast(dict[str, object], _copy_finite_json(value, set()))
    return json.dumps(
        copied,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def result_from_payload(payload: Mapping[str, object], *, is_error: bool) -> CallToolResult:
    """Build text and structured protocol channels from one copied envelope."""
    text = canonical_compact_json(payload)
    structured = cast(dict[str, object], json.loads(text))
    return CallToolResult(
        isError=is_error,
        content=[TextContent(type="text", text=text)],
        structuredContent=structured,
    )


def domain_error_result(error: AsgsError) -> CallToolResult:
    """Preserve the public ASGS error code, message, and details exactly."""
    return result_from_payload(
        {"code": error.code.value, "message": str(error), "details": error.details},
        is_error=True,
    )


def internal_error_result(correlation_id: str) -> CallToolResult:
    """Return the fixed redacted unexpected-error envelope."""
    return result_from_payload(
        {
            "code": "internal_error",
            "message": "Internal ASGS MCP error.",
            "correlation_id": correlation_id,
        },
        is_error=True,
    )


__all__ = [
    "canonical_compact_json",
    "domain_error_result",
    "internal_error_result",
    "result_from_payload",
]
