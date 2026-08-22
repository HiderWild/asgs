"""Frozen DTOs for the isolated, optional ArchitectureGuide static assets.

Every model here is a wire-schema-fixed DTO.  The models deliberately import
no Registry, RecordSet, record loader or command service: the asset format is
an optional side channel that core governance must never depend on.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import math
import re
import unicodedata
from types import MappingProxyType
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

GUIDE_SCHEMA: Final = "asgs-architecture-guide/v1"
LINKS_SCHEMA: Final = "asgs-architecture-links/v1"

_BUILTIN_SECTION_KINDS = frozenset({"system", "layer", "module", "business_flow", "note"})
_BUILTIN_CODE_LOCATION_KINDS = frozenset({"directory", "file", "symbol_hint"})
GIT_SUBJECT_KINDS: Final = frozenset(
    {"Requirement", "Plan", "PlanStage", "Task", "ModuleTestCase", "UserJourneyTestCase"}
)
_LOCAL_SUBJECT_KINDS = frozenset({"Todo"})
_SUBJECT_KINDS = GIT_SUBJECT_KINDS | _LOCAL_SUBJECT_KINDS

_MAX_SECTIONS = 256
_MAX_SECTION_ITEMS = 256
_MAX_ATTRIBUTES_DEPTH = 6
_MAX_ATTRIBUTES_BYTES = 64 * 1024

_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
_WINDOWS_DEVICE_STEMS = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"{prefix}{suffix}" for prefix in ("com", "lpt") for suffix in "123456789¹²³"}
)
_WINDOWS_FORBIDDEN_CHARS = frozenset('<>:"|?*')
_SOURCE_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)


def _invalid(value: object, field: str) -> ValueError:
    return ValueError(f"{field} is invalid: {value!r}")


def _guide_id(value: object) -> str:
    """Validate one guide or link-subject ID that becomes a path segment."""
    if type(value) is not str or not value:
        raise _invalid(value, "id")
    if "/" in value or "\\" in value:
        raise _invalid(value, "id")
    if _WINDOWS_DRIVE.match(value) or "\x00" in value:
        raise _invalid(value, "id")
    if any(character in _WINDOWS_FORBIDDEN_CHARS or ord(character) < 32 for character in value):
        raise _invalid(value, "id")
    if value.endswith((" ", ".")):
        raise _invalid(value, "id")
    stem = value.partition(".")[0].rstrip(" .")
    if stem.casefold() in _WINDOWS_DEVICE_STEMS:
        raise _invalid(value, "id")
    if not unicodedata.is_normalized("NFC", value):
        raise _invalid(value, "id")
    return value


def _section_id(value: object) -> str:
    """Validate one section ID, which never becomes a path segment."""
    if type(value) is not str or not value:
        raise _invalid(value, "section id")
    if "/" in value or "\\" in value:
        raise _invalid(value, "section id")
    return value


def _repo_relative_path(value: object) -> str:
    """Validate one canonical repository-relative path for coverage or locations.

    Directory paths may carry one trailing slash (``src/``); every other
    empty, ``.`` or ``..`` segment is rejected so the stored string is always
    already canonical.
    """
    if type(value) is not str or not value:
        raise _invalid(value, "path")
    if "\\" in value or "\x00" in value:
        raise _invalid(value, "path")
    if _WINDOWS_DRIVE.match(value) or value.startswith("/"):
        raise _invalid(value, "path")
    segments = value[:-1].split("/") if value.endswith("/") else value.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise _invalid(value, "path")
    for segment in segments:
        if segment.endswith((" ", ".")):
            raise _invalid(value, "path")
        stem = segment.partition(".")[0].rstrip(" .")
        if stem.casefold() in _WINDOWS_DEVICE_STEMS:
            raise _invalid(value, "path")
        if any(
            character in _WINDOWS_FORBIDDEN_CHARS or ord(character) < 32 for character in segment
        ):
            raise _invalid(value, "path")
    return value


def _source_commit(value: object) -> str:
    if type(value) is not str or _SOURCE_COMMIT.fullmatch(value) is None:
        raise _invalid(value, "source_commit")
    return value


def _non_empty_text(value: object, field: str) -> str:
    if type(value) is not str or not value.strip():
        raise _invalid(value, field)
    return value


def _freeze_json(value: object, depth: int, active: set[int]) -> object:
    """Validate JSON-compatibility and bounds, then deep-freeze one attributes value.

    Depth counts container levels: the attributes mapping itself is depth one,
    and a scalar leaf never counts.  Cycles are rejected by an active-set walk
    so recursion can never loop.
    """
    if type(value) in (type(None), bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("attributes numbers must be finite")
        return value
    if isinstance(value, Mapping):
        if depth > _MAX_ATTRIBUTES_DEPTH:
            raise ValueError(f"attributes must nest at most {_MAX_ATTRIBUTES_DEPTH} levels")
        if id(value) in active:
            raise ValueError("attributes must be acyclic")
        active.add(id(value))
        try:
            frozen: dict[str, object] = {}
            for key, item in value.items():
                if type(key) is not str or not key:
                    raise ValueError("attributes mapping keys must be non-empty strings")
                frozen[key] = _freeze_json(item, depth + 1, active)
            return MappingProxyType(frozen)
        finally:
            active.remove(id(value))
    if isinstance(value, (list, tuple)):
        if depth > _MAX_ATTRIBUTES_DEPTH:
            raise ValueError(f"attributes must nest at most {_MAX_ATTRIBUTES_DEPTH} levels")
        if id(value) in active:
            raise ValueError("attributes must be acyclic")
        active.add(id(value))
        try:
            return tuple(_freeze_json(item, depth + 1, active) for item in value)
        finally:
            active.remove(id(value))
    raise ValueError("attributes values must be JSON-compatible scalars, arrays or objects")


def _validate_attributes(value: Mapping[str, object]) -> Mapping[str, object]:
    frozen = _freeze_json(value, 1, set())
    if not isinstance(frozen, Mapping):  # pragma: no cover - guarded by the field type.
        raise ValueError("attributes must be a mapping")
    return frozen


def _unfreeze_json(value: object) -> object:
    """Copy a frozen attributes value back into plain dicts and lists."""
    if isinstance(value, Mapping):
        return {key: _unfreeze_json(item) for key, item in value.items()}
    if type(value) is tuple:
        return [_unfreeze_json(item) for item in value]
    return value


def _canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        _unfreeze_json(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


class ArchitectureCodeLocation(BaseModel):
    """One repository-relative code anchor used by a section."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, validate_default=True)

    kind: str
    path: str
    symbol: str | None = None

    @field_validator("kind")
    @classmethod
    def _kind_is_builtin(cls, value: str) -> str:
        if value not in _BUILTIN_CODE_LOCATION_KINDS:
            raise ValueError(f"code location kind is unsupported: {value!r}")
        return value

    @field_validator("path")
    @classmethod
    def _path_is_repo_relative(cls, value: str) -> str:
        return _repo_relative_path(value)

    @model_validator(mode="after")
    def _symbol_only_for_symbol_hint(self) -> ArchitectureCodeLocation:
        if self.kind == "symbol_hint":
            if not self.symbol:
                raise ValueError("symbol_hint requires a symbol")
            return self
        if self.symbol is not None:
            raise ValueError("only symbol_hint code locations may carry a symbol")
        return self

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_nulls(cls, value: object) -> object:
        if isinstance(value, Mapping) and "symbol" in value and value["symbol"] is None:
            raise ValueError("symbol must be omitted instead of null")
        return value


class ArchitectureRelation(BaseModel):
    """One interpretive relation between two sections of the same guide."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, validate_default=True)

    target_section_id: str
    kind: str
    summary: str | None = None

    @field_validator("target_section_id")
    @classmethod
    def _target_is_a_legal_section_id(cls, value: str) -> str:
        return _section_id(value)

    @field_validator("kind")
    @classmethod
    def _kind_is_non_empty(cls, value: str) -> str:
        return _non_empty_text(value, "relation kind")

    @field_validator("summary")
    @classmethod
    def _summary_is_non_empty_when_present(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise _invalid(value, "summary")
        return value

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_nulls(cls, value: object) -> object:
        if isinstance(value, Mapping) and "summary" in value and value["summary"] is None:
            raise ValueError("summary must be omitted instead of null")
        return value


class ArchitectureSection(BaseModel):
    """One architecture section with its responsibilities and code locations."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, validate_default=True)

    id: str
    kind: str
    title: str
    summary: str
    responsibilities: tuple[str, ...] = Field(default_factory=tuple, max_length=_MAX_SECTION_ITEMS)
    code_locations: tuple[ArchitectureCodeLocation, ...] = Field(
        default_factory=tuple, max_length=_MAX_SECTION_ITEMS
    )
    relations: tuple[ArchitectureRelation, ...] = Field(
        default_factory=tuple, max_length=_MAX_SECTION_ITEMS
    )
    attributes: Mapping[str, object] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _id_is_a_legal_section_id(cls, value: str) -> str:
        return _section_id(value)

    @field_validator("kind")
    @classmethod
    def _kind_is_builtin_or_extension(cls, value: str) -> str:
        if value not in _BUILTIN_SECTION_KINDS and not value.startswith("x-"):
            raise ValueError(f"section kind is unsupported: {value!r}")
        return value

    @field_validator("title", "summary")
    @classmethod
    def _title_and_summary_are_non_empty(cls, value: str) -> str:
        return _non_empty_text(value, "title or summary")

    @field_validator("responsibilities")
    @classmethod
    def _responsibilities_entries_are_non_empty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("responsibilities entries must be non-empty strings")
        return value

    @field_validator("attributes")
    @classmethod
    def _attributes_are_bounded_json(cls, value: Mapping[str, object]) -> Mapping[str, object]:
        return _validate_attributes(value)

    @model_validator(mode="after")
    def _non_note_sections_require_code_locations(self) -> ArchitectureSection:
        if self.kind != "note" and not self.code_locations:
            raise ValueError("sections other than note require at least one code location")
        return self

    @model_validator(mode="before")
    @classmethod
    def _normalize_input(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        for name in ("responsibilities", "code_locations", "relations", "attributes"):
            if name in value and value[name] is None:
                raise ValueError(f"{name} must be omitted instead of null")
        normalized: dict[str, object] = dict(value)
        for name in ("responsibilities", "code_locations", "relations"):
            item = normalized.get(name)
            if isinstance(item, (list, tuple)):
                normalized[name] = tuple(item)
        return normalized


class ArchitectureCoverage(BaseModel):
    """Optional repository-relative include/exclude scope for one guide."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, validate_default=True)

    include_paths: tuple[str, ...] = Field(min_length=1)
    exclude_paths: tuple[str, ...] = Field(default_factory=tuple)

    @field_validator("include_paths", "exclude_paths")
    @classmethod
    def _paths_are_repo_relative(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for path in value:
            _repo_relative_path(path)
        return value

    @model_validator(mode="before")
    @classmethod
    def _normalize_input(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        if "exclude_paths" in value and value["exclude_paths"] is None:
            raise ValueError("exclude_paths must be omitted instead of null")
        normalized: dict[str, object] = dict(value)
        for name in ("include_paths", "exclude_paths"):
            item = normalized.get(name)
            if isinstance(item, (list, tuple)):
                normalized[name] = tuple(item)
        return normalized


class ArchitectureGuide(BaseModel):
    """One complete architecture guide document in the fixed wire format."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        populate_by_name=True,
    )

    guide_schema: str = Field(alias="schema")
    id: str
    asset_revision: int = Field(ge=1)
    source_commit: str
    title: str
    summary: str | None = None
    coverage: ArchitectureCoverage | None = None
    sections: tuple[ArchitectureSection, ...] = Field(min_length=1, max_length=_MAX_SECTIONS)
    attributes: Mapping[str, object] = Field(default_factory=dict)

    @field_validator("guide_schema")
    @classmethod
    def _guide_schema_is_current(cls, value: str) -> str:
        if value != GUIDE_SCHEMA:
            raise ValueError(f"schema must be {GUIDE_SCHEMA}")
        return value

    @field_validator("id")
    @classmethod
    def _id_is_a_legal_guide_id(cls, value: str) -> str:
        return _guide_id(value)

    @field_validator("title")
    @classmethod
    def _title_is_non_empty(cls, value: str) -> str:
        return _non_empty_text(value, "title")

    @field_validator("summary")
    @classmethod
    def _summary_is_non_empty_when_present(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise _invalid(value, "summary")
        return value

    @field_validator("source_commit")
    @classmethod
    def _source_commit_is_a_full_hash(cls, value: str) -> str:
        return _source_commit(value)

    @field_validator("attributes")
    @classmethod
    def _attributes_are_bounded_json(cls, value: Mapping[str, object]) -> Mapping[str, object]:
        return _validate_attributes(value)

    @model_validator(mode="after")
    def _section_ids_unique_and_attributes_within_budget(self) -> ArchitectureGuide:
        ids = [section.id for section in self.sections]
        if len(set(ids)) != len(ids):
            raise ValueError("section ids must be unique within one guide")
        total = len(_canonical_json_bytes(self.attributes))
        for section in self.sections:
            total += len(_canonical_json_bytes(section.attributes))
        if total > _MAX_ATTRIBUTES_BYTES:
            raise ValueError(
                f"guide attributes must fit within {_MAX_ATTRIBUTES_BYTES} bytes of canonical JSON"
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def _normalize_input(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        for name in ("summary", "coverage", "attributes"):
            if name in value and value[name] is None:
                raise ValueError(f"{name} must be omitted instead of null")
        normalized: dict[str, object] = dict(value)
        sections = normalized.get("sections")
        if isinstance(sections, (list, tuple)):
            normalized["sections"] = tuple(sections)
        return normalized


class ArchitectureSubject(BaseModel):
    """One core subject that a soft attachment may reference."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, validate_default=True)

    kind: str
    id: str

    @field_validator("kind")
    @classmethod
    def _kind_is_supported(cls, value: str) -> str:
        if value not in _SUBJECT_KINDS:
            raise ValueError(f"link subject kind is unsupported: {value!r}")
        return value

    @field_validator("id")
    @classmethod
    def _id_is_a_legal_subject_id(cls, value: str) -> str:
        return _guide_id(value)


class ArchitectureMaterial(BaseModel):
    """One reference to a guide (and optionally sections of it) from a subject."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, validate_default=True)

    kind: Literal["architecture_guide"]
    guide_id: str
    section_ids: tuple[str, ...]
    note: str | None = None

    @field_validator("guide_id")
    @classmethod
    def _guide_id_is_legal(cls, value: str) -> str:
        return _guide_id(value)

    @field_validator("section_ids")
    @classmethod
    def _section_ids_are_legal(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for section_id in value:
            _section_id(section_id)
        return value

    @field_validator("note")
    @classmethod
    def _note_is_non_empty_when_present(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise _invalid(value, "note")
        return value

    @model_validator(mode="before")
    @classmethod
    def _normalize_input(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        if "note" in value and value["note"] is None:
            raise ValueError("note must be omitted instead of null")
        normalized: dict[str, object] = dict(value)
        section_ids = normalized.get("section_ids")
        if isinstance(section_ids, (list, tuple)):
            normalized["section_ids"] = tuple(section_ids)
        return normalized


class ArchitectureLinkSet(BaseModel):
    """One Git or local soft-attachment index for a single subject."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        populate_by_name=True,
    )

    link_schema: str = Field(alias="schema")
    asset_revision: int = Field(ge=1)
    subject: ArchitectureSubject
    materials: tuple[ArchitectureMaterial, ...] = Field(min_length=1)

    @field_validator("link_schema")
    @classmethod
    def _link_schema_is_current(cls, value: str) -> str:
        if value != LINKS_SCHEMA:
            raise ValueError(f"schema must be {LINKS_SCHEMA}")
        return value

    @model_validator(mode="before")
    @classmethod
    def _normalize_input(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        normalized: dict[str, object] = dict(value)
        materials = normalized.get("materials")
        if isinstance(materials, (list, tuple)):
            normalized["materials"] = tuple(materials)
        return normalized


@dataclass(frozen=True)
class ArchitectureAttachment:
    """One soft attachment binding a validated material to a core subject."""

    subject: ArchitectureSubject
    material: ArchitectureMaterial

    def __post_init__(self) -> None:
        if type(self.subject) is not ArchitectureSubject:
            raise TypeError("subject must be an ArchitectureSubject")
        if type(self.material) is not ArchitectureMaterial:
            raise TypeError("material must be an ArchitectureMaterial")


__all__ = [
    "GUIDE_SCHEMA",
    "GIT_SUBJECT_KINDS",
    "LINKS_SCHEMA",
    "ArchitectureAttachment",
    "ArchitectureCodeLocation",
    "ArchitectureCoverage",
    "ArchitectureGuide",
    "ArchitectureLinkSet",
    "ArchitectureMaterial",
    "ArchitectureRelation",
    "ArchitectureSection",
    "ArchitectureSubject",
]
