"""Legacy-record migration mapping and projection (Phase 1D)."""

from asgs.migration.mapping import (
    DEFERRED_LEGACY_TYPES,
    LEGACY_TO_CORE,
    canonical_migration_path,
    core_type_for_legacy,
    is_migratable_legacy_type,
    project_legacy_record_to_core,
)

__all__ = [
    "DEFERRED_LEGACY_TYPES",
    "LEGACY_TO_CORE",
    "canonical_migration_path",
    "core_type_for_legacy",
    "is_migratable_legacy_type",
    "project_legacy_record_to_core",
]
