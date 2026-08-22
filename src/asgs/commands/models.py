"""Strict immutable DTOs for MCP record commands."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Annotated, Literal, TypeAlias, cast
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_serializer,
    field_validator,
    model_validator,
)
from typing_extensions import Self, TypeAliasType


JsonValue = TypeAliasType(
    "JsonValue",
    "bool | int | float | str | None | list[JsonValue] | dict[str, JsonValue]",
)
_PROTECTED_FIELDS = frozenset({"id", "type", "_meta"})


def _copy_frozen(value: object, active_ids: set[int] | None = None) -> object:
    """Return a caller-independent immutable copy of one finite JSON value."""
    if type(value) in (type(None), bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise TypeError("command payload floats must be finite")
        return value
    if not isinstance(value, Mapping) and type(value) not in (list, tuple):
        raise TypeError("command payloads must be JSON-like")
    if active_ids is None:
        active_ids = set()
    value_id = id(value)
    if value_id in active_ids:
        raise TypeError("command payloads must not be cyclic")
    active_ids.add(value_id)
    try:
        if isinstance(value, Mapping):
            copied: dict[str, object] = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("command payload mappings must have string keys")
                copied[key] = _copy_frozen(item, active_ids)
            return MappingProxyType(copied)
        sequence = cast(list[object] | tuple[object, ...], value)
        return tuple(_copy_frozen(item, active_ids) for item in sequence)
    finally:
        active_ids.remove(value_id)


def _validation_freeze(value: object) -> object:
    try:
        return _copy_frozen(value)
    except (RecursionError, TypeError) as error:
        raise ValueError(
            "value must be acyclic finite JSON data with string mapping keys"
        ) from error


def _validate_exact_json_input(value: object, active_ids: set[int] | None = None) -> None:
    """Validate caller input before Pydantic can normalize runtime subclasses."""
    if type(value) in (type(None), bool, int, str):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise TypeError("command payload floats must be finite")
        return
    if type(value) not in (dict, list):
        raise TypeError("command payloads must use exact built-in JSON types")
    if active_ids is None:
        active_ids = set()
    value_id = id(value)
    if value_id in active_ids:
        raise TypeError("command payloads must not be cyclic")
    active_ids.add(value_id)
    try:
        if type(value) is dict:
            mapping = cast(dict[object, object], value)
            for key, item in mapping.items():
                if type(key) is not str:
                    raise TypeError("command payload mappings must have string keys")
                _validate_exact_json_input(item, active_ids)
            return
        sequence = cast(list[object], value)
        for item in sequence:
            _validate_exact_json_input(item, active_ids)
    finally:
        active_ids.remove(value_id)


def _validate_json_input(value: object) -> object:
    """Reject non-JSON runtime types before Pydantic can coerce them."""
    try:
        _validate_exact_json_input(value)
    except (RecursionError, TypeError) as error:
        raise ValueError("value must use exact acyclic finite JSON types") from error
    return value


def _validate_client_field_name(value: str) -> str:
    if value in _PROTECTED_FIELDS:
        raise ValueError("client commands cannot target protected fields")
    return value


def _serializable_copy(value: object) -> object:
    if type(value) in (type(None), bool, int, float, str):
        return value
    if isinstance(value, Mapping):
        return {key: _serializable_copy(item) for key, item in value.items()}
    if type(value) is tuple:
        return [_serializable_copy(item) for item in value]
    raise TypeError("command payloads must be JSON-like")


class _CommandModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, arbitrary_types_allowed=True
    )

    @field_validator("field", check_fields=False)
    @classmethod
    def _reject_protected_field(cls, value: str) -> str:
        return _validate_client_field_name(value)


class SetOperation(_CommandModel):
    """Set a declared field whether or not it already exists."""

    op: Literal["set"] = "set"
    field: StrictStr = Field(min_length=1)
    value: JsonValue

    @field_validator("value", mode="before")
    @classmethod
    def _validate_value_input(cls, value: object) -> object:
        return _validate_json_input(value)

    @field_validator("value")
    @classmethod
    def _freeze_value(cls, value: object) -> object:
        return _validation_freeze(value)

    @field_serializer("value")
    def _serialize_value(self, value: object) -> object:
        return _serializable_copy(value)


class ReplaceOperation(_CommandModel):
    """Replace an existing declared field."""

    op: Literal["replace"] = "replace"
    field: StrictStr = Field(min_length=1)
    value: JsonValue

    @field_validator("value", mode="before")
    @classmethod
    def _validate_value_input(cls, value: object) -> object:
        return _validate_json_input(value)

    @field_validator("value")
    @classmethod
    def _freeze_value(cls, value: object) -> object:
        return _validation_freeze(value)

    @field_serializer("value")
    def _serialize_value(self, value: object) -> object:
        return _serializable_copy(value)


class UnsetOperation(_CommandModel):
    """Remove one existing optional field."""

    op: Literal["unset"] = "unset"
    field: StrictStr = Field(min_length=1)


class AppendOperation(_CommandModel):
    """Append one item to an existing declared list field."""

    op: Literal["append"] = "append"
    field: StrictStr = Field(min_length=1)
    value: JsonValue

    @field_validator("value", mode="before")
    @classmethod
    def _validate_value_input(cls, value: object) -> object:
        return _validate_json_input(value)

    @field_validator("value")
    @classmethod
    def _freeze_value(cls, value: object) -> object:
        return _validation_freeze(value)

    @field_serializer("value")
    def _serialize_value(self, value: object) -> object:
        return _serializable_copy(value)


class RemoveOperation(_CommandModel):
    """Remove the first strictly matching item from an existing list field."""

    op: Literal["remove"] = "remove"
    field: StrictStr = Field(min_length=1)
    value: JsonValue

    @field_validator("value", mode="before")
    @classmethod
    def _validate_value_input(cls, value: object) -> object:
        return _validate_json_input(value)

    @field_validator("value")
    @classmethod
    def _freeze_value(cls, value: object) -> object:
        return _validation_freeze(value)

    @field_serializer("value")
    def _serialize_value(self, value: object) -> object:
        return _serializable_copy(value)


class RemoveEmbeddedById(_CommandModel):
    """Remove one anchored embedded item through an explicit, auditable operation."""

    op: Literal["remove_embedded_by_id"] = "remove_embedded_by_id"
    field: StrictStr = Field(min_length=1)
    embedded_id: StrictStr = Field(min_length=1)


RecordOperation: TypeAlias = Annotated[
    SetOperation
    | ReplaceOperation
    | UnsetOperation
    | AppendOperation
    | RemoveOperation
    | RemoveEmbeddedById,
    Field(discriminator="op"),
]


class _RecordCommand(_CommandModel):
    workspace_id: UUID
    request_id: StrictStr = Field(min_length=1, max_length=128)
    record_type: StrictStr = Field(min_length=1)
    record_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=0)


class CreateRecordCommand(_RecordCommand):
    """Create one record at its initial revision."""

    operation: Literal["create"] = "create"
    expected_revision: Literal[0]
    fields: dict[StrictStr, JsonValue]

    @field_validator("expected_revision", mode="before")
    @classmethod
    def _require_exact_integer_zero(cls, value: int) -> int:
        if type(value) is not int:
            raise ValueError("expected_revision must be the integer zero")
        return value

    @field_validator("fields", mode="before")
    @classmethod
    def _validate_fields_input(cls, value: object) -> object:
        _validate_json_input(value)
        if isinstance(value, Mapping):
            for field in value:
                _validate_client_field_name(field)
        return value

    @field_validator("fields")
    @classmethod
    def _freeze_fields(cls, value: dict[str, object]) -> object:
        return _validation_freeze(value)

    @field_serializer("fields")
    def _serialize_fields(self, value: Mapping[str, object]) -> object:
        return _serializable_copy(value)


class UpdateRecordCommand(_RecordCommand):
    """Apply ordered revision-guarded field operations to one record."""

    operation: Literal["update"] = "update"
    operations: Sequence[RecordOperation] = Field(min_length=1)

    @field_validator("operations")
    @classmethod
    def _freeze_operations(cls, value: Sequence[RecordOperation]) -> tuple[RecordOperation, ...]:
        return tuple(
            type(operation).model_validate(operation.model_dump(mode="python"))
            for operation in value
        )


class DeleteRecordCommand(_RecordCommand):
    """Delete one record at an expected revision."""

    operation: Literal["delete"] = "delete"


RecordCommand: TypeAlias = Annotated[
    CreateRecordCommand | UpdateRecordCommand | DeleteRecordCommand,
    Field(discriminator="operation"),
]
RecordCommandValue: TypeAlias = CreateRecordCommand | UpdateRecordCommand | DeleteRecordCommand


class RecordBundleCommand(_CommandModel):
    """Plan one bounded ordered collection of record commands atomically."""

    workspace_id: UUID
    request_id: StrictStr = Field(min_length=1, max_length=128)
    command_name: StrictStr = Field(min_length=1)
    commands: tuple[RecordCommand, ...] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _require_matching_command_identities(self) -> Self:
        if any(
            command.workspace_id != self.workspace_id or command.request_id != self.request_id
            for command in self.commands
        ):
            raise ValueError("bundle command identities must exactly match")
        return self


# Direct aliases retain established imports while preserving the stricter command contracts.
RecordCreateCommand = CreateRecordCommand
RecordUpdateCommand = UpdateRecordCommand


__all__ = [
    "AppendOperation",
    "CreateRecordCommand",
    "DeleteRecordCommand",
    "JsonValue",
    "RecordCommand",
    "RecordCommandValue",
    "RecordBundleCommand",
    "RecordCreateCommand",
    "RecordOperation",
    "RecordUpdateCommand",
    "RemoveOperation",
    "RemoveEmbeddedById",
    "ReplaceOperation",
    "SetOperation",
    "UnsetOperation",
    "UpdateRecordCommand",
]
