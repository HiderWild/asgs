"""Load project-owned YAML records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.paths import normalize_repo_path
from asgs.records.meta import (
    MetadataFailureReason,
    RecordMetadataError,
    parse_record_metadata,
    validate_live_record_metadata,
)
from asgs.records.path_policy import validate_record_repo_path
from asgs.records.validation import validate_record_shape
from asgs.schema.models import Registry, _deep_freeze
from asgs.schema.registry import _DuplicateKeySafeLoader


_RECORDS_REPO_PATH = ".agent-state/records"


@dataclass(frozen=True)
class LoadedRecord:
    """One immutable record and its exact on-disk representation."""

    record_id: str
    type: str
    repo_path: str
    data: Mapping[str, object]
    raw_bytes: bytes

    def __post_init__(self) -> None:
        if any(
            type(value) is not str or not value
            for value in (self.record_id, self.type, self.repo_path)
        ):
            raise TypeError("record identifiers and paths must be non-empty strings")
        if not isinstance(self.data, Mapping) or any(type(key) is not str for key in self.data):
            raise TypeError("record data must be a string-keyed mapping")
        if type(self.raw_bytes) is not bytes:
            raise TypeError("raw_bytes must be bytes")
        frozen_data = _deep_freeze(self.data)
        if not isinstance(frozen_data, Mapping):  # pragma: no cover - guarded above.
            raise TypeError("frozen record data must remain a mapping")
        object.__setattr__(self, "data", frozen_data)


@dataclass(frozen=True)
class RecordSet:
    """A deterministic immutable collection indexed by record ID."""

    by_id: Mapping[str, LoadedRecord]

    def __post_init__(self) -> None:
        frozen: dict[str, LoadedRecord] = {}
        for record_id, record in self.by_id.items():
            if type(record_id) is not str or type(record) is not LoadedRecord:
                raise TypeError("by_id must map strings to LoadedRecord values")
            frozen[record_id] = record
        object.__setattr__(self, "by_id", MappingProxyType(frozen))


def _invalid_record(repo_path: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Invalid ASGS record.",
        details={"record": repo_path},
    )


def _schema_version_mismatch(repo_path: str) -> AsgsError:
    return AsgsError(
        ErrorCode.SCHEMA_VERSION_MISMATCH,
        "Record schema version does not match the active Registry.",
        details={"record": repo_path},
    )


def _normalize_repo_records_root(repo_records_root: str) -> str:
    try:
        normalized = normalize_repo_path(repo_records_root)
    except AsgsError:
        raise ValueError("record repository root must be portable") from None
    if normalized != repo_records_root:
        raise ValueError("record repository root must already be normalized")
    return normalized


def _repo_path(relative_path: Path, repo_records_root: str) -> str:
    return f"{repo_records_root}/{relative_path.as_posix()}"


def _load_bytes(
    raw_bytes: bytes,
    repo_path: str,
    registry: Registry,
    *,
    enforce_disk_path: bool = False,
) -> LoadedRecord:
    document = yaml.load(raw_bytes.decode("utf-8"), Loader=_DuplicateKeySafeLoader)
    if type(document) is not dict:
        raise ValueError("record document must be a mapping")
    if any(type(key) is not str for key in document):
        raise ValueError("record keys must be strings")
    record_id = document.get("id")
    record_type_name = document.get("type")
    if type(record_id) is not str or not record_id:
        raise ValueError("record id must be a non-empty string")
    if type(record_type_name) is not str or not record_type_name:
        raise ValueError("record type must be a non-empty string")
    record_type = registry.record_types.get(record_type_name)
    if record_type is None:
        raise ValueError("unknown record type")
    try:
        metadata = parse_record_metadata(document)
        validate_live_record_metadata(metadata, registry=registry, record_type=record_type)
    except RecordMetadataError as error:
        if error.reason is MetadataFailureReason.SCHEMA_TYPE_MISMATCH:
            raise _schema_version_mismatch(repo_path) from None
        raise
    validate_record_shape(
        document,
        record_type,
        registry,
        repo_path,
        metadata=metadata,
    )
    frozen_data = _deep_freeze(document)
    if not isinstance(frozen_data, Mapping):  # pragma: no cover - guaranteed by document check.
        raise TypeError("frozen record must remain a mapping")
    loaded = LoadedRecord(record_id, record_type_name, repo_path, frozen_data, raw_bytes)
    validate_record_repo_path(loaded, registry, enforce_disk_path=enforce_disk_path)
    return loaded


def load_record_bytes(
    raw_bytes: bytes,
    repo_path: str,
    registry: Registry,
    *,
    enforce_disk_path: bool = False,
) -> LoadedRecord:
    """Validate one record byte snapshot while preserving stable error details."""
    try:
        if (
            type(raw_bytes) is not bytes
            or type(repo_path) is not str
            or not repo_path
            or type(enforce_disk_path) is not bool
        ):
            raise TypeError("record bytes and repository path are required")
        return _load_bytes(
            raw_bytes,
            repo_path,
            registry,
            enforce_disk_path=enforce_disk_path,
        )
    except AsgsError:
        raise
    except (
        AttributeError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
        yaml.YAMLError,
    ):
        raise _invalid_record(repo_path) from None


def load_record(
    path: Path,
    repo_path: str,
    registry: Registry,
) -> LoadedRecord:
    """Read one on-disk record and always enforce its canonical path."""
    try:
        raw_bytes = path.read_bytes()
    except (OSError, RuntimeError, TypeError):
        raise _invalid_record(repo_path) from None
    return load_record_bytes(
        raw_bytes,
        repo_path,
        registry,
        enforce_disk_path=True,
    )


def load_records(
    records_dir: Path, registry: Registry, *, repo_records_root: str = _RECORDS_REPO_PATH
) -> RecordSet:
    """Load all active YAML records rooted at ``records_dir`` without writing."""
    current_repo_path = repo_records_root
    try:
        normalized_repo_records_root = _normalize_repo_records_root(repo_records_root)
        resolved_root = records_dir.resolve()
        candidates: list[tuple[Path, Path]] = []
        for candidate in records_dir.rglob("*.yaml"):
            relative_path = candidate.relative_to(records_dir)
            if "archive" in relative_path.parts:
                continue
            candidates.append((relative_path, candidate))
        records: dict[str, LoadedRecord] = {}
        for relative_path, candidate in sorted(candidates, key=lambda item: item[0].as_posix()):
            current_repo_path = _repo_path(relative_path, normalized_repo_records_root)
            resolved_candidate = candidate.resolve()
            try:
                resolved_candidate.relative_to(resolved_root)
            except ValueError:
                raise _invalid_record(current_repo_path) from None
            record = load_record(
                resolved_candidate,
                current_repo_path,
                registry,
            )
            if record.record_id in records:
                raise ValueError("duplicate record id")
            records[record.record_id] = record
        return RecordSet(records)
    except AsgsError:
        raise
    except (
        AttributeError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
        yaml.YAMLError,
    ):
        raise _invalid_record(current_repo_path) from None
