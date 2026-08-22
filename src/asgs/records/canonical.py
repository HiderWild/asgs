"""Canonical YAML encoding for registry-shaped ASGS records."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import cast

import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.records.meta import parse_record_metadata, validate_live_record_metadata
from asgs.records.validation import stored_record_shape, validate_record_shape
from asgs.schema.models import Registry


_YAML_LINE_BREAKS = ("\u0085", "\u2028", "\u2029")


class _CanonicalDumper(yaml.SafeDumper):  # type: ignore[misc]
    """Safe dumper preserving JSON strings that YAML treats as line breaks."""


def _represent_string(dumper: _CanonicalDumper, value: str) -> object:
    style = '"' if any(line_break in value for line_break in _YAML_LINE_BREAKS) else None
    node: object = dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)
    return node


_CanonicalDumper.add_representer(str, _represent_string)


def _invalid_record(record_type: object) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Invalid ASGS record.",
        details={"record_type": record_type},
    )


def _copy_json_value(value: object, active_ids: set[int]) -> object:
    if type(value) in (type(None), bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("record numbers must be finite")
        return value
    if not isinstance(value, Mapping) and type(value) not in (list, tuple):
        raise TypeError("record values must be JSON-compatible")

    value_id = id(value)
    if value_id in active_ids:
        raise ValueError("record values must be acyclic")
    active_ids.add(value_id)
    try:
        if isinstance(value, Mapping):
            copied: dict[str, object] = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("record mapping keys must be strings")
                copied[key] = _copy_json_value(item, active_ids)
            return copied
        return [_copy_json_value(item, active_ids) for item in cast(Sequence[object], value)]
    finally:
        active_ids.remove(value_id)


def _canonical_record_bytes(
    record_type: str, data: Mapping[str, object], registry: Registry
) -> bytes:
    if type(record_type) is not str or not isinstance(data, Mapping):
        raise TypeError("record type and data are required")
    if any(type(key) is not str for key in data):
        raise TypeError("record keys must be strings")

    declaration = registry.record_types.get(record_type)
    if declaration is None:
        raise ValueError("unknown record type")
    metadata = parse_record_metadata(data)
    validate_live_record_metadata(metadata, registry=registry, record_type=declaration)
    try:
        validate_record_shape(
            data,
            declaration,
            registry,
            record_type,
            metadata=metadata,
        )
    except AsgsError as error:
        if error.code is ErrorCode.INVALID_RECORD:
            raise ValueError("record shape is invalid") from error
        raise
    shape = stored_record_shape(declaration, registry, metadata)
    declared_fields = shape.required + shape.optional
    ordered = {field: data[field] for field in declared_fields if field in data}
    if metadata.meta is not None:
        ordered["_meta"] = metadata.meta.model_dump()
    normalized = _copy_json_value(ordered, set())
    if type(normalized) is not dict:  # pragma: no cover - ordered is always a dict.
        raise TypeError("normalized record must remain a mapping")
    rendered: str = yaml.dump(
        normalized,
        Dumper=_CanonicalDumper,
        sort_keys=False,
        allow_unicode=True,
    )
    normalized_lines = rendered.replace("\r\n", "\n").replace("\r", "\n")
    return (normalized_lines.rstrip("\n") + "\n").encode("utf-8")


def canonical_record_bytes(
    record_type: str, data: Mapping[str, object], registry: Registry
) -> bytes:
    """Encode one registry-shaped record as safe, deterministic UTF-8 YAML."""
    try:
        return _canonical_record_bytes(record_type, data, registry)
    except AsgsError:
        raise
    except (
        AttributeError,
        KeyError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
        yaml.YAMLError,
    ):
        raise _invalid_record(record_type) from None


__all__ = ["canonical_record_bytes"]
