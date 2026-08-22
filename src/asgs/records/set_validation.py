"""Pure validation for an explicitly selected final record collection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from asgs.errors import AsgsError, ErrorCode
from asgs.paths import normalize_repo_path, portable_repo_path_collision_key
from asgs.records.loader import LoadedRecord, RecordSet
from asgs.records.meta import parse_record_metadata
from asgs.records.validation import (
    iter_reference_occurrences,
    validate_reference_occurrence,
)
from asgs.schema.models import Registry


@dataclass(frozen=True)
class RecordSetDiagnostic:
    """One stable failure found while inspecting an explicit final RecordSet."""

    code: ErrorCode
    message: str
    details: Mapping[str, object]
    repo_path: str
    field_path: str = ""
    target: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.code, ErrorCode):
            raise TypeError("diagnostic code must be an ErrorCode")
        if type(self.message) is not str or not self.message:
            raise TypeError("diagnostic message must be a non-empty string")
        if not isinstance(self.details, Mapping):
            raise TypeError("diagnostic details must be a mapping")
        if any(type(value) is not str for value in (self.repo_path, self.field_path, self.target)):
            raise TypeError("diagnostic sort fields must be strings")
        object.__setattr__(self, "details", MappingProxyType(dict(self.details)))


def _path_diagnostic(
    record: LoadedRecord,
    reason: str,
    *,
    conflicting_record_id: str | None = None,
    collision_key: str | None = None,
) -> RecordSetDiagnostic:
    details: dict[str, object] = {
        "record_id": record.record_id,
        "repo_path": record.repo_path,
        "reason": reason,
    }
    if conflicting_record_id is not None:
        details["conflicting_record_id"] = conflicting_record_id
    if collision_key is not None:
        details["collision_key"] = collision_key
    return RecordSetDiagnostic(
        ErrorCode.RECORD_PATH_MISMATCH,
        "ASGS record path does not match the final record set.",
        details,
        record.repo_path,
    )


def _record_order(item: tuple[str, LoadedRecord]) -> tuple[str, str, str]:
    mapping_key, record = item
    return record.record_id, record.repo_path, mapping_key


def _identity_and_path_diagnostics(records: RecordSet) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    seen_ids: dict[str, LoadedRecord] = {}
    seen_paths: dict[str, LoadedRecord] = {}

    for mapping_key, record in sorted(records.by_id.items(), key=_record_order):
        if mapping_key != record.record_id:
            diagnostics.append(_path_diagnostic(record, "mapping_key_mismatch"))

        if record.record_id in seen_ids:
            diagnostics.append(_path_diagnostic(record, "duplicate_record_id"))
        else:
            seen_ids[record.record_id] = record

        try:
            normalized = normalize_repo_path(record.repo_path)
        except AsgsError:
            diagnostics.append(_path_diagnostic(record, "noncanonical_path"))
            continue
        if normalized != record.repo_path:
            diagnostics.append(_path_diagnostic(record, "noncanonical_path"))
            continue

        collision_key = portable_repo_path_collision_key(record.repo_path)
        conflicting = seen_paths.get(collision_key)
        if conflicting is not None:
            diagnostics.append(
                _path_diagnostic(
                    record,
                    "path_collision",
                    conflicting_record_id=conflicting.record_id,
                    collision_key=collision_key,
                )
            )
        else:
            seen_paths[collision_key] = record

    return diagnostics


def _reference_diagnostic(
    error: AsgsError,
    *,
    repo_path: str,
    field_path: str,
    target: str,
) -> RecordSetDiagnostic:
    details = error.details if isinstance(error.details, Mapping) else {}
    return RecordSetDiagnostic(
        error.code,
        str(error),
        details,
        repo_path,
        field_path,
        target,
    )


def _reference_diagnostics(
    records: RecordSet,
    registry: Registry,
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    anchor_cache: dict[str, frozenset[str]] = {}
    for record in sorted(records.by_id.values(), key=lambda item: (item.repo_path, item.record_id)):
        record_type = registry.record_types.get(record.type)
        if record_type is None:
            continue
        metadata = parse_record_metadata(record.data)
        for occurrence in iter_reference_occurrences(
            record.data,
            record_type,
            registry,
            metadata=metadata,
        ):
            try:
                validate_reference_occurrence(
                    occurrence,
                    records,
                    registry,
                    record.repo_path,
                    anchor_cache=anchor_cache,
                )
            except AsgsError as error:
                diagnostics.append(
                    _reference_diagnostic(
                        error,
                        repo_path=record.repo_path,
                        field_path=occurrence.field_path,
                        target=occurrence.target_id,
                    )
                )
    return diagnostics


def _diagnostic_sort_key(
    diagnostic: RecordSetDiagnostic,
) -> tuple[str, str, str, str, str]:
    return (
        diagnostic.repo_path,
        diagnostic.field_path,
        diagnostic.target,
        diagnostic.code.value,
        str(diagnostic.details.get("reason", "")),
    )


def diagnose_final_record_set(
    records: RecordSet,
    registry: Registry,
) -> tuple[RecordSetDiagnostic, ...]:
    """Return every identity, path, and reference problem in a final RecordSet."""
    diagnostics = _identity_and_path_diagnostics(records)
    diagnostics.extend(_reference_diagnostics(records, registry))
    return tuple(sorted(diagnostics, key=_diagnostic_sort_key))


def _validation_priority(diagnostic: RecordSetDiagnostic) -> int:
    if diagnostic.code is ErrorCode.RECORD_PATH_MISMATCH:
        return 0
    reason = diagnostic.details.get("reason")
    if diagnostic.code is ErrorCode.INVALID_REFERENCE and reason == "malformed":
        return 1
    if diagnostic.code is ErrorCode.REFERENCE_VIOLATION or reason == "target_missing":
        return 2
    if diagnostic.code is ErrorCode.REFERENCE_TYPE_MISMATCH:
        return 3
    return 4


def validate_final_record_set(records: RecordSet, registry: Registry) -> None:
    """Reject one invalid explicit final RecordSet using the fixed error precedence."""
    diagnostics = diagnose_final_record_set(records, registry)
    if not diagnostics:
        return
    selected = min(
        diagnostics,
        key=lambda diagnostic: (_validation_priority(diagnostic), _diagnostic_sort_key(diagnostic)),
    )
    raise AsgsError(selected.code, selected.message, details=dict(selected.details))


__all__ = [
    "RecordSetDiagnostic",
    "diagnose_final_record_set",
    "validate_final_record_set",
]
