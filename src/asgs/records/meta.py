"""Validation and construction of system-owned record metadata."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re
from typing import TYPE_CHECKING, Literal, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from asgs.errors import StrEnum

if TYPE_CHECKING:
    from asgs.schema import RecordType, Registry


_MCP_TRANSACTION_ID = re.compile(r"^mcp-[0-9a-f]{64}$")
_RECORD_SCHEMA = re.compile(
    r"^asgs-record/(?P<record_type>[A-Za-z][A-Za-z0-9._-]*)/"
    r"(?P<version>v1|legacy-incomplete/v0)$",
    re.ASCII,
)
_MISSING = object()
_BASE_META_FIELDS = frozenset({"revision", "last_transaction"})
_OPTIONAL_META_FIELDS = frozenset(
    {"schema_version", "migration_state", "missing_fields", "migration_notes"}
)
_RESERVED_MISSING_FIELDS = frozenset({"id", "type", "_meta"})


class MetadataState(StrEnum):
    """One of the four durable metadata shapes understood by ASGS."""

    LEGACY_UNVERSIONED = "legacy_unversioned"
    LEGACY_REGISTRY = "legacy_registry"
    STRICT = "strict"
    LEGACY_INCOMPLETE = "legacy_incomplete"


class MetadataFailureReason(StrEnum):
    """Stable internal reason used by callers to select a public error code."""

    INVALID_SHAPE = "invalid_shape"
    SCHEMA_TYPE_MISMATCH = "schema_type_mismatch"


class RecordMetadataError(ValueError):
    """A structural or live-policy metadata failure with a stable reason."""

    def __init__(self, reason: MetadataFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.args = (reason, message)

    def __str__(self) -> str:
        return self.message


class RecordMeta(BaseModel):
    """Validated metadata appended by ASGS transactions."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    revision: StrictInt = Field(ge=1)
    last_transaction: StrictStr
    schema_version: StrictStr | None = None
    migration_state: Literal["complete", "legacy_incomplete"] | None = None
    missing_fields: tuple[StrictStr, ...] | None = None
    migration_notes: tuple[StrictStr, ...] | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_nulls_and_normalize_sequences(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        normalized = dict(value)
        for name in _BASE_META_FIELDS | _OPTIONAL_META_FIELDS:
            if name in normalized and normalized[name] is None:
                raise ValueError(f"{name} must be omitted instead of null")
        for name in ("missing_fields", "migration_notes"):
            sequence = normalized.get(name, _MISSING)
            if type(sequence) in (list, tuple):
                normalized[name] = tuple(cast(list[object] | tuple[object, ...], sequence))
        return normalized

    @field_validator("last_transaction")
    @classmethod
    def _last_transaction_is_mcp_transaction(cls, value: str) -> str:
        if _MCP_TRANSACTION_ID.fullmatch(value) is None:
            raise ValueError("last_transaction must be an MCP transaction ID")
        return value

    @field_validator("schema_version")
    @classmethod
    def _schema_version_has_supported_grammar(cls, value: str | None) -> str | None:
        if value is not None and _RECORD_SCHEMA.fullmatch(value) is None:
            raise ValueError("schema_version has an unsupported record schema grammar")
        return value

    @field_validator("missing_fields")
    @classmethod
    def _missing_fields_are_unique_business_names(
        cls, value: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        if value is None:
            return None
        if any(not name for name in value):
            raise ValueError("missing_fields entries must be non-empty strings")
        if len(set(value)) != len(value):
            raise ValueError("missing_fields must not contain duplicates")
        if any(name in _RESERVED_MISSING_FIELDS for name in value):
            raise ValueError("missing_fields must contain only business fields")
        return value

    @model_validator(mode="after")
    def _metadata_fields_form_one_supported_shape(self) -> RecordMeta:
        supplied = frozenset(self.model_fields_set)
        optional_supplied = supplied - _BASE_META_FIELDS
        if not optional_supplied:
            return self
        if "schema_version" not in optional_supplied:
            raise ValueError("migration fields require schema_version")

        schema_version = self.schema_version
        # Explicit null is rejected before this point.
        if schema_version is None:  # pragma: no cover
            raise ValueError("schema_version must be present")
        match = _RECORD_SCHEMA.fullmatch(schema_version)
        if match is None:  # pragma: no cover - field validator checks the grammar first.
            raise ValueError("schema_version has an unsupported record schema grammar")

        version = match.group("version")
        if optional_supplied == {"schema_version"}:
            if version != "v1":
                raise ValueError("transitional metadata requires all migration fields")
            return self

        if version == "v1":
            allowed = {
                frozenset({"schema_version", "migration_state", "missing_fields"}),
                frozenset(
                    {
                        "schema_version",
                        "migration_state",
                        "missing_fields",
                        "migration_notes",
                    }
                ),
            }
            if optional_supplied not in allowed:
                raise ValueError("complete migration metadata has an invalid field combination")
            if self.migration_state != "complete" or self.missing_fields != ():
                raise ValueError("complete migration metadata requires an empty missing_fields")
            return self

        required = frozenset(
            {"schema_version", "migration_state", "missing_fields", "migration_notes"}
        )
        if optional_supplied != required:
            raise ValueError("legacy-incomplete metadata requires all migration fields")
        if self.migration_state != "legacy_incomplete" or not self.missing_fields:
            raise ValueError("legacy-incomplete metadata requires a non-empty missing_fields")
        return self

    @model_serializer(mode="wrap")
    def _serialize_known_present_fields(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        serialized: dict[str, object] = handler(self)
        for name in _OPTIONAL_META_FIELDS - self.model_fields_set:
            serialized.pop(name, None)
        for name in ("missing_fields", "migration_notes"):
            value = serialized.get(name, _MISSING)
            if type(value) is tuple:
                serialized[name] = list(cast(tuple[object, ...], value))
        return serialized


@dataclass(frozen=True)
class ParsedRecordMetadata:
    """Structurally parsed metadata plus its storage-state interpretation."""

    state: MetadataState
    effective_schema: str
    meta: RecordMeta | None


def _metadata_error(error: Exception) -> RecordMetadataError:
    return RecordMetadataError(MetadataFailureReason.INVALID_SHAPE, str(error))


def parse_record_metadata(data: Mapping[str, object]) -> ParsedRecordMetadata:
    """Classify and validate metadata using only the supplied record."""
    metadata = data.get("_meta", _MISSING)
    if metadata is _MISSING:
        return ParsedRecordMetadata(
            MetadataState.LEGACY_UNVERSIONED,
            "legacy/unversioned",
            None,
        )

    try:
        payload = dict(metadata) if isinstance(metadata, Mapping) else metadata
        meta = RecordMeta.model_validate(payload)
    except (TypeError, ValueError, ValidationError) as error:
        raise _metadata_error(error) from error

    if meta.schema_version is None:
        return ParsedRecordMetadata(
            MetadataState.LEGACY_REGISTRY,
            "asgs-record/legacy-registry/v0",
            meta,
        )

    match = _RECORD_SCHEMA.fullmatch(meta.schema_version)
    if match is None:  # pragma: no cover - RecordMeta validates this first.
        raise RecordMetadataError(
            MetadataFailureReason.INVALID_SHAPE,
            "schema_version has an unsupported record schema grammar",
        )
    record_type = data.get("type", _MISSING)
    if type(record_type) is not str:
        raise RecordMetadataError(
            MetadataFailureReason.INVALID_SHAPE,
            "versioned metadata requires a string record type",
        )
    if match.group("record_type") != record_type:
        raise RecordMetadataError(
            MetadataFailureReason.SCHEMA_TYPE_MISMATCH,
            "schema_version record type does not match the record type",
        )

    if meta.missing_fields is not None:
        present_missing = tuple(name for name in meta.missing_fields if name in data)
        if present_missing:
            raise RecordMetadataError(
                MetadataFailureReason.INVALID_SHAPE,
                "missing_fields lists fields that are present in the record",
            )

    state = (
        MetadataState.LEGACY_INCOMPLETE
        if match.group("version") == "legacy-incomplete/v0"
        else MetadataState.STRICT
    )
    return ParsedRecordMetadata(state, meta.schema_version, meta)


def parse_record_meta(data: Mapping[str, object]) -> RecordMeta | None:
    """Return validated metadata, or ``None`` for an untouched legacy record."""
    return parse_record_metadata(data).meta


def validate_live_record_metadata(
    metadata: ParsedRecordMetadata,
    *,
    registry: Registry,
    record_type: RecordType,
) -> None:
    """Reject structurally valid metadata that the active Registry cannot read."""
    if registry.format_version == 1:
        if metadata.state not in {
            MetadataState.LEGACY_UNVERSIONED,
            MetadataState.LEGACY_REGISTRY,
        }:
            raise RecordMetadataError(
                MetadataFailureReason.SCHEMA_TYPE_MISMATCH,
                "Registry v1 cannot read versioned record metadata",
            )
        return

    if registry.format_version != 2:
        raise RecordMetadataError(
            MetadataFailureReason.INVALID_SHAPE,
            "unsupported Registry format version",
        )

    if metadata.state in {
        MetadataState.LEGACY_UNVERSIONED,
        MetadataState.LEGACY_REGISTRY,
    }:
        if metadata.effective_schema not in record_type.legacy_read:
            raise RecordMetadataError(
                MetadataFailureReason.SCHEMA_TYPE_MISMATCH,
                "record type does not declare this legacy read profile",
            )
        return

    expected_schema = (
        record_type.current_schema
        if metadata.state is MetadataState.STRICT
        else record_type.transitional_schema
    )
    if expected_schema is None or metadata.effective_schema != expected_schema:
        raise RecordMetadataError(
            MetadataFailureReason.SCHEMA_TYPE_MISMATCH,
            "record metadata schema is not declared by the active record type",
        )


def effective_revision(data: Mapping[str, object]) -> int:
    """Return the stored revision, defaulting only absent metadata to zero."""
    metadata = parse_record_meta(data)
    return 0 if metadata is None else metadata.revision


def thaw_json(value: object, active_ids: set[int] | None = None) -> object:
    """Copy immutable JSON-shaped values into caller-owned dicts and lists."""
    if type(value) in (type(None), bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("record numbers must be finite")
        return value
    if not isinstance(value, Mapping) and type(value) not in (list, tuple):
        raise TypeError("record values must be JSON-compatible")

    if active_ids is None:
        active_ids = set()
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
                copied[key] = thaw_json(item, active_ids)
            return copied
        sequence = cast(list[object] | tuple[object, ...], value)
        return [thaw_json(item, active_ids) for item in sequence]
    finally:
        active_ids.remove(value_id)


def with_record_meta(
    data: Mapping[str, object],
    revision: int,
    transaction_id: str,
    *,
    operation: Literal["create", "update"] = "update",
    new_schema_version: str | None = None,
) -> dict[str, object]:
    """Copy a record while changing only transaction-owned metadata fields."""
    parsed = parse_record_metadata(data)
    if operation not in {"create", "update"}:
        raise ValueError("operation must be create or update")

    if parsed.meta is not None:
        if new_schema_version is not None:
            raise ValueError("new_schema_version is allowed only when creating new metadata")
        metadata_payload = parsed.meta.model_dump()
        metadata_payload["revision"] = revision
        metadata_payload["last_transaction"] = transaction_id
    else:
        if new_schema_version is not None and operation != "create":
            raise ValueError("new_schema_version is allowed only for create")
        metadata_payload = {
            "revision": revision,
            "last_transaction": transaction_id,
        }
        if new_schema_version is not None:
            metadata_payload["schema_version"] = new_schema_version
    metadata = RecordMeta.model_validate(metadata_payload)

    copied: dict[str, object] = {}
    for key, value in data.items():
        if type(key) is not str:
            raise TypeError("record mapping keys must be strings")
        if key != "_meta":
            copied[key] = thaw_json(value)
    copied["_meta"] = metadata.model_dump()
    parse_record_metadata(copied)
    return copied


def with_migrated_meta(
    data: Mapping[str, object],
    revision: int,
    transaction_id: str,
    *,
    schema_version: str,
    migration_state: Literal["complete", "legacy_incomplete"],
    missing_fields: Sequence[str] = (),
    migration_notes: Sequence[str] = (),
) -> dict[str, object]:
    """Write migration metadata onto an already-existing legacy record.

    Only for records that already exist and parse as legacy input; bumps the
    revision and updates ``last_transaction`` while setting the migration
    fields. ``complete`` writes an empty ``missing_fields``; ``legacy_incomplete``
    requires a non-empty ``missing_fields`` plus ``migration_notes``. The output
    is re-parsed so it always satisfies ``parse_record_metadata``.
    """
    parse_record_metadata(data)  # reject unparseable input before rewriting it

    match = _RECORD_SCHEMA.fullmatch(schema_version)
    if match is None:
        raise ValueError("migrated schema_version has an unsupported record schema grammar")
    version = match.group("version")

    if migration_state == "complete":
        if version != "v1":
            raise ValueError("complete migration requires a v1 schema")
        if missing_fields:
            raise ValueError("complete migration requires an empty missing_fields")
        metadata_payload: dict[str, object] = {
            "revision": revision,
            "last_transaction": transaction_id,
            "schema_version": schema_version,
            "migration_state": "complete",
            "missing_fields": (),
        }
    else:
        if version != "legacy-incomplete/v0":
            raise ValueError("legacy-incomplete migration requires a legacy-incomplete schema")
        if not missing_fields:
            raise ValueError("legacy-incomplete migration requires a non-empty missing_fields")
        if not migration_notes:
            raise ValueError("legacy-incomplete migration requires migration_notes")
        metadata_payload = {
            "revision": revision,
            "last_transaction": transaction_id,
            "schema_version": schema_version,
            "migration_state": "legacy_incomplete",
            "missing_fields": tuple(missing_fields),
            "migration_notes": tuple(migration_notes),
        }

    metadata = RecordMeta.model_validate(metadata_payload)

    copied: dict[str, object] = {}
    for key, value in data.items():
        if type(key) is not str:
            raise TypeError("record mapping keys must be strings")
        if key != "_meta":
            copied[key] = thaw_json(value)
    copied["_meta"] = metadata.model_dump()
    parse_record_metadata(copied)
    return copied


def migration_missing_fields(
    core_data: Mapping[str, object],
    record_type: RecordType,
    registry: Registry,
) -> tuple[str, ...]:
    """Return required core business fields absent from migrated data, sorted.

    ``id``/``type``/``_meta`` are system-owned and never reported as missing.
    """
    del registry  # reserved for live-policy queries; shape comes from the type
    required = set(record_type.required)
    present = set(core_data)
    missing = tuple(
        sorted(name for name in (required - present) if name not in _RESERVED_MISSING_FIELDS)
    )
    return missing


__all__ = [
    "MetadataFailureReason",
    "MetadataState",
    "ParsedRecordMetadata",
    "RecordMeta",
    "RecordMetadataError",
    "effective_revision",
    "migration_missing_fields",
    "parse_record_meta",
    "parse_record_metadata",
    "thaw_json",
    "validate_live_record_metadata",
    "with_migrated_meta",
    "with_record_meta",
]
