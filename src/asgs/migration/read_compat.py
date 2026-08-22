"""Gated retirement of legacy lowercase read compatibility (Phase 1D Task 5).

A migrated project keeps reading legacy lowercase records (``plan``,
``planstage``, ``task``) only while it still needs them.  Read-compat for a
core-family legacy type is pruned once *every* migrated record of that type is
``complete`` (no ``LEGACY_INCOMPLETE`` holes) and the migration has actually
touched the type (core records of that type are present).  Until then a
pre-migration v1 project keeps reading its lowercase records, and any
re-appearing unmigrated lowercase record of a pruned type is a stable
diagnostic instead of silent loss.

Todo and old completed records keep read-compat in every phase (deferred to
Phase 2) and are never pruned here.  Legacy TestCases keep read-compat only
until the ``test_case`` family has fully retired (Phase 3A Task 7): once any
core record of the family exists, none is ``legacy_incomplete``, and no
lowercase ``test_case`` record remains, a re-appearing lowercase record is a
stable diagnostic instead of silent loss.
"""

from __future__ import annotations

from collections.abc import Mapping

import asgs.migration.mapping as _mapping
from asgs.errors import AsgsError, ErrorCode
from asgs.records import LoadedRecord, MetadataState, RecordSet, parse_record_metadata

# Legacy lowercase types whose v1 read-compat is never retired this phase.
# Phase 2 migrates Todo and old completed records; the Phase 3A test_case
# family retires through its own family gate below instead.
ALWAYS_RETAINED_LEGACY_READ_COMPAT: frozenset[str] = _mapping.DEFERRED_LEGACY_TYPES

# Old completed lowercase records are deferred to Phase 2 and always readable.
_LEGACY_COMPLETED_STATUSES = frozenset({"completed", "done"})


def remaining_legacy_incomplete_by_type(records: RecordSet) -> Mapping[str, int]:
    """Count, per record type, the records still marked ``legacy_incomplete``.

    Only migrated records carry versioned metadata, so only those can be
    incomplete; unversioned legacy records never count toward the gate.
    """
    if type(records) is not RecordSet:
        raise TypeError("records must be an exact RecordSet")
    counts: dict[str, int] = {}
    for record in records.by_id.values():
        try:
            state = parse_record_metadata(record.data).state
        except ValueError:
            # Records in a loader-validated RecordSet already parse; a malformed
            # ad-hoc record is not treated as an incomplete-migration hole.
            continue
        if state is MetadataState.LEGACY_INCOMPLETE:
            counts[record.type] = counts.get(record.type, 0) + 1
    return counts


def type_has_remaining_legacy_incomplete(records: RecordSet, record_type: str) -> bool:
    """Return whether any record of ``record_type`` is still ``legacy_incomplete``."""
    if type(record_type) is not str or not record_type:
        raise TypeError("record_type must be a non-empty string")
    return remaining_legacy_incomplete_by_type(records).get(record_type, 0) > 0


def _legacy_is_completed(record: LoadedRecord) -> bool:
    status = record.data.get("status")
    return type(status) is str and status in _LEGACY_COMPLETED_STATUSES


def _family_retired(records: RecordSet, record: LoadedRecord) -> bool:
    """Return whether the record's legacy type family has fully retired.

    A family (one legacy lowercase type fanning out onto several core types)
    retires once any core record of the family exists, none of them is still
    ``legacy_incomplete``, and no other lowercase record of the legacy type
    remains — the record under evaluation is then a re-appearance that the
    caller must reject rather than read.
    """
    family = _mapping.legacy_family_core_types(record.type)
    if family is None:
        return False
    if not any(item.type in family for item in records.by_id.values()):
        return False
    if any(type_has_remaining_legacy_incomplete(records, core_type) for core_type in family):
        return False
    return not any(
        item.type == record.type and item.record_id != record.record_id
        for item in records.by_id.values()
    )


def legacy_lowercase_read_retained(records: RecordSet, record: LoadedRecord) -> bool:
    """Return whether one legacy lowercase record remains readable.

    ``record`` must be a legacy lowercase record (or a deferred type).  The
    gate removes read-compat for a migratable single-target lowercase type only
    when that core type has been migrated (core records exist) and none of them
    is still ``legacy_incomplete``.  Family types (``test_case``) retire as a
    whole once any core record of the family exists, none of them is still
    ``legacy_incomplete``, and no other lowercase record of the type remains.
    """
    if type(records) is not RecordSet or type(record) is not LoadedRecord:
        raise TypeError("records and record are required")
    if record.type in ALWAYS_RETAINED_LEGACY_READ_COMPAT:
        return True
    if _mapping.legacy_family_core_types(record.type) is not None:
        if _legacy_is_completed(record):
            return True
        return not _family_retired(records, record)
    core_type = _mapping.LEGACY_TO_CORE.get(record.type)
    if core_type is None:
        return True
    if _legacy_is_completed(record):
        return True
    migrated_core_present = any(item.type == core_type for item in records.by_id.values())
    if not migrated_core_present:
        return True
    return type_has_remaining_legacy_incomplete(records, core_type)


def _legacy_read_compat_removed_error(record: LoadedRecord) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Unmigrated legacy record is no longer readable.",
        details={
            "record_id": record.record_id,
            "record_type": record.type,
            "repo_path": record.repo_path,
            "reason": "legacy_read_compat_removed",
        },
    )


def reject_pruned_legacy_lowercase(records: RecordSet) -> None:
    """Raise a stable diagnostic for any pruned-type legacy lowercase record.

    Called after the gate has fully retired a core-family type; a legacy
    lowercase record that re-appears under that type is never silently dropped.
    """
    if type(records) is not RecordSet:
        raise TypeError("records must be an exact RecordSet")
    for record in records.by_id.values():
        if (
            record.type not in _mapping.LEGACY_TO_CORE
            and _mapping.legacy_family_core_types(record.type) is None
        ):
            continue
        if not legacy_lowercase_read_retained(records, record):
            raise _legacy_read_compat_removed_error(record)


__all__ = [
    "ALWAYS_RETAINED_LEGACY_READ_COMPAT",
    "legacy_lowercase_read_retained",
    "reject_pruned_legacy_lowercase",
    "remaining_legacy_incomplete_by_type",
    "type_has_remaining_legacy_incomplete",
]
