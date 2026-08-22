"""Shared duplicate-key-safe YAML deserialization.

ASGS committed and local documents are read through one safe loader that
treats a duplicate mapping key as invalid input instead of silently keeping
the last value.  Hand-edited or concurrently torn YAML that repeats a key
must fail the read loudly, never merge (``last-wins``), so the caller can
convert the failure into its stable domain error.

The loader here mirrors the protected loaders in ``asgs.schema.registry``,
``asgs.records.loader``, ``asgs.transactions.journal`` and
``asgs.architecture.codec``; new read sites use ``safe_load_unique`` so the
duplicate-key guarantee is applied once and stays shared.
"""

from __future__ import annotations

import yaml  # type: ignore[import-untyped]

__all__ = ["safe_load_unique"]


class _DuplicateKeySafeLoader(yaml.SafeLoader):  # type: ignore[misc]
    """Safe YAML loader that treats duplicate mapping keys as invalid input."""


def _construct_unique_mapping(
    loader: _DuplicateKeySafeLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[object, object]:
    loader.flatten_mapping(node)
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found duplicate key",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_DuplicateKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def safe_load_unique(text: str, path: str) -> object:
    """Parse one YAML document, rejecting duplicate mapping keys.

    ``path`` names the source document and is folded into the duplicate-key
    diagnostic so a reader can find the offending file.  The raised
    ``yaml.YAMLError`` is converted by the caller into its stable domain
    error (``INVALID_PROJECT``, ``INVALID_RECORD``, ...) — it is never
    swallowed into a silent last-wins parse.
    """
    try:
        return yaml.load(text, Loader=_DuplicateKeySafeLoader)
    except yaml.constructor.ConstructorError as error:
        problem = error.problem or "invalid YAML document"
        raise yaml.constructor.ConstructorError(
            error.context,
            error.context_mark,
            f"{problem} in {path}",
            error.problem_mark,
            error.note,
        ) from None
