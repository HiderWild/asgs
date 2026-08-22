"""Byte-stable YAML codec for the isolated ArchitectureGuide static assets.

The codec is deliberately self-contained: it imports only the frozen DTOs and
never Registry, RecordSet, ``records.loader`` or any core command service.
Serialization is fixed as UTF-8, LF, stable field order and exactly one
trailing newline, so ``dump(load(payload)) == payload`` holds for every
document that was emitted canonically.
"""

from __future__ import annotations

import yaml  # type: ignore[import-untyped]

from asgs.architecture.models import (
    GUIDE_SCHEMA,
    LINKS_SCHEMA,
    ArchitectureCodeLocation,
    ArchitectureCoverage,
    ArchitectureGuide,
    ArchitectureLinkSet,
    ArchitectureMaterial,
    ArchitectureRelation,
    ArchitectureSection,
    _unfreeze_json,
)

_MAX_DOCUMENT_BYTES = 256 * 1024


class ArchitectureAssetError(ValueError):
    """A structural or policy failure in one architecture asset document."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.args = (reason, message)

    def __str__(self) -> str:
        return self.message


def _asset_error(reason: str, repo_path: str, message: str) -> ArchitectureAssetError:
    return ArchitectureAssetError(reason, f"invalid architecture asset {repo_path}: {message}")


class _UniqueKeySafeLoader(yaml.SafeLoader):  # type: ignore[misc]
    """Safe YAML loader that treats duplicate mapping keys as invalid input."""


def _construct_unique_mapping(
    loader: _UniqueKeySafeLoader, node: yaml.MappingNode, deep: bool = False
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


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def _load_document(payload: bytes, repo_path: str, expected_schema: str) -> dict[str, object]:
    if len(payload) > _MAX_DOCUMENT_BYTES:
        raise _asset_error("document_too_large", repo_path, "document exceeds 256 KiB")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise _asset_error("invalid_utf8", repo_path, "document must be UTF-8") from error
    try:
        document = yaml.load(text, Loader=_UniqueKeySafeLoader)
    except yaml.YAMLError as error:
        raise _asset_error(
            "invalid_yaml", repo_path, f"document is not parseable YAML: {error}"
        ) from error
    if type(document) is not dict:
        raise _asset_error("invalid_document", repo_path, "document must be a mapping")
    if any(type(key) is not str for key in document):
        raise _asset_error("invalid_document", repo_path, "top-level keys must be strings")
    if document.get("schema") != expected_schema:
        raise _asset_error("unsupported_schema", repo_path, f"schema must be {expected_schema}")
    return document


def load_architecture_guide_bytes(payload: bytes, repo_path: str) -> ArchitectureGuide:
    """Parse one guide document, wrapping every failure in ArchitectureAssetError."""
    document = _load_document(payload, repo_path, GUIDE_SCHEMA)
    try:
        return ArchitectureGuide.model_validate(document)
    except (TypeError, ValueError) as error:
        raise _asset_error("invalid_document", repo_path, f"guide is invalid: {error}") from error


def load_architecture_links_bytes(payload: bytes, repo_path: str) -> ArchitectureLinkSet:
    """Parse one Git link-set document, rejecting local-only Todo subjects."""
    document = _load_document(payload, repo_path, LINKS_SCHEMA)
    try:
        links = ArchitectureLinkSet.model_validate(document)
    except (TypeError, ValueError) as error:
        raise _asset_error(
            "invalid_document", repo_path, f"link set is invalid: {error}"
        ) from error
    if links.subject.kind == "Todo":
        raise _asset_error(
            "todo_subject_not_git",
            repo_path,
            "Todo attachments must use the local adapter, not a Git link file",
        )
    return links


_YAML_LINE_BREAKS = ("\u0085", "\u2028", "\u2029")


class _CanonicalDumper(yaml.SafeDumper):  # type: ignore[misc]
    """Safe dumper preserving JSON strings that YAML treats as line breaks."""


def _represent_string(dumper: _CanonicalDumper, value: str) -> object:
    style = '"' if any(line_break in value for line_break in _YAML_LINE_BREAKS) else None
    node: object = dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)
    return node


_CanonicalDumper.add_representer(str, _represent_string)


def _dump_yaml(document: dict[str, object]) -> bytes:
    text: str = yaml.dump(
        document,
        Dumper=_CanonicalDumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    return text.encode("utf-8")


def _dump_coverage(coverage: ArchitectureCoverage) -> dict[str, object]:
    emitted: dict[str, object] = {"include_paths": list(coverage.include_paths)}
    if "exclude_paths" in coverage.model_fields_set:
        emitted["exclude_paths"] = list(coverage.exclude_paths)
    return emitted


def _dump_code_location(location: ArchitectureCodeLocation) -> dict[str, object]:
    emitted: dict[str, object] = {"kind": location.kind, "path": location.path}
    if "symbol" in location.model_fields_set:
        assert location.symbol is not None
        emitted["symbol"] = location.symbol
    return emitted


def _dump_relation(relation: ArchitectureRelation) -> dict[str, object]:
    emitted: dict[str, object] = {
        "target_section_id": relation.target_section_id,
        "kind": relation.kind,
    }
    if "summary" in relation.model_fields_set:
        assert relation.summary is not None
        emitted["summary"] = relation.summary
    return emitted


def _dump_section(section: ArchitectureSection) -> dict[str, object]:
    emitted: dict[str, object] = {
        "id": section.id,
        "kind": section.kind,
        "title": section.title,
        "summary": section.summary,
    }
    if "responsibilities" in section.model_fields_set:
        emitted["responsibilities"] = list(section.responsibilities)
    if "code_locations" in section.model_fields_set:
        emitted["code_locations"] = [
            _dump_code_location(location) for location in section.code_locations
        ]
    if "relations" in section.model_fields_set:
        emitted["relations"] = [_dump_relation(relation) for relation in section.relations]
    if "attributes" in section.model_fields_set:
        emitted["attributes"] = _unfreeze_json(section.attributes)
    return emitted


def dump_architecture_guide(guide: ArchitectureGuide) -> bytes:
    """Serialize one guide in the fixed canonical order with one trailing LF."""
    emitted: dict[str, object] = {
        "schema": guide.guide_schema,
        "id": guide.id,
        "asset_revision": guide.asset_revision,
        "source_commit": guide.source_commit,
        "title": guide.title,
    }
    if "summary" in guide.model_fields_set:
        assert guide.summary is not None
        emitted["summary"] = guide.summary
    if "coverage" in guide.model_fields_set:
        coverage = guide.coverage
        assert coverage is not None
        emitted["coverage"] = _dump_coverage(coverage)
    emitted["sections"] = [_dump_section(section) for section in guide.sections]
    if "attributes" in guide.model_fields_set:
        emitted["attributes"] = _unfreeze_json(guide.attributes)
    return _dump_yaml(emitted)


def _dump_material(material: ArchitectureMaterial) -> dict[str, object]:
    emitted: dict[str, object] = {
        "kind": material.kind,
        "guide_id": material.guide_id,
        "section_ids": list(material.section_ids),
    }
    if "note" in material.model_fields_set:
        assert material.note is not None
        emitted["note"] = material.note
    return emitted


def dump_architecture_links(links: ArchitectureLinkSet) -> bytes:
    """Serialize one Git link set in the fixed canonical order with one trailing LF."""
    emitted: dict[str, object] = {
        "schema": links.link_schema,
        "asset_revision": links.asset_revision,
        "subject": {"kind": links.subject.kind, "id": links.subject.id},
        "materials": [_dump_material(material) for material in links.materials],
    }
    return _dump_yaml(emitted)


__all__ = [
    "ArchitectureAssetError",
    "dump_architecture_guide",
    "dump_architecture_links",
    "load_architecture_guide_bytes",
    "load_architecture_links_bytes",
]
