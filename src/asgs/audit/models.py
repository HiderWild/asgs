"""Immutable public DTOs for adoption audit reports."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    SerializerFunctionWrapHandler,
    field_serializer,
    field_validator,
    model_serializer,
)


LineEnding = Literal["lf", "crlf", "mixed", "binary"]
TrustState = Literal["legacy_adoptable", "untrusted"]


class _FrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        arbitrary_types_allowed=True,
        populate_by_name=True,
    )


def _freeze_string_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    copied: dict[str, object] = {}
    for key, item in value.items():
        if type(key) is not str or type(item) is not str:
            raise ValueError("reference mappings must contain strings")
        copied[key] = item
    return MappingProxyType(copied)


def _serialize_mapping(value: Mapping[str, object]) -> dict[str, object]:
    return dict(value)


class AdoptionFile(_FrozenModel):
    """One tracked state file and its exact read-time metadata."""

    path: StrictStr = Field(min_length=1)
    sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    bytes: StrictInt = Field(ge=0)
    mtime_ns: StrictInt = Field(ge=0)
    line_ending: LineEnding


class AdoptionIssue(_FrozenModel):
    """A stable validation or trust issue discovered by the audit."""

    code: StrictStr = Field(min_length=1)
    message: StrictStr = Field(min_length=1)
    path: StrictStr | None = None
    record_id: StrictStr | None = None
    reference: StrictStr | None = None


class AdoptionItem(_FrozenModel):
    """The audit result for one record file."""

    path: StrictStr = Field(min_length=1)
    record_id: StrictStr | None = None
    record_type: StrictStr | None = None
    trust: TrustState
    attestation_paths: tuple[StrictStr, ...] = ()
    issues: tuple[AdoptionIssue, ...] = ()

    @field_validator("issues")
    @classmethod
    def _copy_issues(cls, value: tuple[AdoptionIssue, ...]) -> tuple[AdoptionIssue, ...]:
        return tuple(AdoptionIssue(**issue.model_dump()) for issue in value)


class AdoptionReport(_FrozenModel):
    """A deterministic, in-memory description of legacy adoption readiness."""

    report_schema: Literal["asgs-adoption-report/v1"] = Field(
        default="asgs-adoption-report/v1", alias="schema"
    )
    project_id: StrictStr = Field(min_length=1)
    git_head: StrictStr = Field(pattern=r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
    engine_version: StrictStr = Field(min_length=1)
    registry_revision: StrictInt = Field(ge=1)
    asgs_version: StrictStr = Field(min_length=1)
    files: tuple[AdoptionFile, ...]
    record_counts: Mapping[StrictStr, StrictInt]
    trust_counts: Mapping[StrictStr, StrictInt]
    items: tuple[AdoptionItem, ...]
    issues: tuple[AdoptionIssue, ...] = ()
    references: tuple[Mapping[str, object], ...] = ()
    task_pack_readme_sha256: StrictStr | None = None

    @property
    def schema(self) -> Literal["asgs-adoption-report/v1"]:  # type: ignore[override]
        """Expose the serialized schema name without shadowing ``BaseModel.schema``."""
        return self.report_schema

    @model_serializer(mode="wrap")
    def _serialize_schema_alias(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        serialized: dict[str, object] = handler(self)
        if "schema" in serialized:
            schema = serialized.pop("schema")
        elif "report_schema" in serialized:
            schema = serialized.pop("report_schema")
        else:
            return serialized
        return {"schema": schema, **serialized}

    @field_validator("files")
    @classmethod
    def _copy_files(cls, value: tuple[AdoptionFile, ...]) -> tuple[AdoptionFile, ...]:
        return tuple(AdoptionFile(**file.model_dump()) for file in value)

    @field_validator("record_counts", "trust_counts")
    @classmethod
    def _freeze_counts(cls, value: Mapping[str, int]) -> Mapping[str, int]:
        copied: dict[str, int] = {}
        for key, count in value.items():
            if type(key) is not str or type(count) is not int or count < 0:
                raise ValueError("report counts must map strings to non-negative integers")
            copied[key] = count
        return MappingProxyType(copied)

    @field_validator("items")
    @classmethod
    def _copy_items(cls, value: tuple[AdoptionItem, ...]) -> tuple[AdoptionItem, ...]:
        return tuple(AdoptionItem(**item.model_dump()) for item in value)

    @field_validator("issues")
    @classmethod
    def _copy_issues(cls, value: tuple[AdoptionIssue, ...]) -> tuple[AdoptionIssue, ...]:
        return tuple(AdoptionIssue(**issue.model_dump()) for issue in value)

    @field_validator("references")
    @classmethod
    def _freeze_references(
        cls, value: tuple[Mapping[str, object], ...]
    ) -> tuple[Mapping[str, object], ...]:
        return tuple(_freeze_string_mapping(reference) for reference in value)

    @field_serializer("record_counts", "trust_counts")
    def _serialize_counts(self, value: Mapping[str, object]) -> dict[str, object]:
        return _serialize_mapping(value)

    @field_serializer("references")
    def _serialize_references(self, value: tuple[Mapping[str, object], ...]) -> object:
        return tuple(_serialize_mapping(reference) for reference in value)
