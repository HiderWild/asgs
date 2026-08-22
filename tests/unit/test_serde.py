"""Shared duplicate-key-safe YAML deserialization contracts."""

from __future__ import annotations

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.serde import safe_load_unique


def test_safe_load_unique_parses_normal_documents() -> None:
    """A plain document parses identically to the safe loader."""
    assert safe_load_unique("a: 1\nb:\n  - 2\n", "doc.yaml") == {"a": 1, "b": [2]}


def test_safe_load_unique_parses_non_mapping_documents() -> None:
    """Scalar documents stay scalar; the loader only guards mappings."""
    assert safe_load_unique("just a string\n", "doc.yaml") == "just a string"
    assert safe_load_unique("42\n", "doc.yaml") == 42


def test_safe_load_unique_rejects_duplicate_mapping_keys() -> None:
    """A repeated top-level key raises a YAML error naming the source path."""
    with pytest.raises(yaml.YAMLError) as raised:
        safe_load_unique("a: 1\na: 2\n", "doc.yaml")
    assert "duplicate key" in str(raised.value)
    assert "doc.yaml" in str(raised.value)


def test_safe_load_unique_rejects_duplicate_nested_keys() -> None:
    """Duplicate keys inside a nested mapping are rejected too."""
    with pytest.raises(yaml.YAMLError):
        safe_load_unique("top:\n  x: 1\n  x: 2\n", "nested.yaml")


def test_safe_load_unique_accepts_merge_keys() -> None:
    """Standard YAML merge keys flatten without being treated as duplicates."""
    document = safe_load_unique(
        "base: &base\n  a: 1\nb:\n  <<: *base\n  c: 2\n", "doc.yaml"
    )
    assert document["b"] == {"a": 1, "c": 2}
