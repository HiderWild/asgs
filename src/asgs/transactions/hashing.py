"""Deterministic hashes for exact bytes and JSON-compatible values."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any


def blob_hash(data: bytes) -> str:
    """Return the lowercase SHA-256 identity of exact bytes."""
    if type(data) is not bytes:
        raise TypeError("blob hash input must be bytes")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _validate_json_value(value: object, active_ids: set[int]) -> None:
    if type(value) in (type(None), bool, int, str):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("semantic hash values must contain only finite numbers")
        return
    if type(value) not in (dict, list):
        raise TypeError("semantic hash values must be JSON-compatible")

    value_id = id(value)
    if value_id in active_ids:
        raise ValueError("semantic hash values must be acyclic")
    active_ids.add(value_id)
    try:
        if type(value) is dict:
            if any(type(key) is not str for key in value):
                raise TypeError("semantic hash mapping keys must be strings")
            for item in value.values():
                _validate_json_value(item, active_ids)
        else:
            assert type(value) is list
            for item in value:
                _validate_json_value(item, active_ids)
    finally:
        active_ids.remove(value_id)


def semantic_hash(value: Any) -> str:
    """Hash one JSON-compatible value using its canonical JSON representation."""
    _validate_json_value(value, set())
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return blob_hash(serialized)


__all__ = ["blob_hash", "semantic_hash"]
