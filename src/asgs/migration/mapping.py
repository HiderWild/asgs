"""Legacy lowercase type -> core type mapping and data projection.

Phase 1D migrates only the explicitly-listed legacy lowercase record types
into the core static planning schema.  Unknown or deferred legacy types are
left untouched on their legacy paths.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from asgs.records.path_policy import canonical_record_repo_path

if TYPE_CHECKING:
    from asgs.records.loader import LoadedRecord
    from asgs.schema.models import Registry


# Explicit legacy varchar lowercase type -> core type.  Only these types are
# migratable; unknown types are never auto-renamed or migrated.
LEGACY_TO_CORE: Mapping[str, str] = {
    "plan": "Plan",
    "planstage": "PlanStage",
    "task": "Task",
}

# Legacy types deferred to a later phase (Phase 2: Todo) so they are never
# treated as migratable core-family records this phase.  ``test_case`` left
# this set with Phase 3A Task 7 once its read-compat family gate closed.
DEFERRED_LEGACY_TYPES: frozenset[str] = frozenset({"todo"})

# Legacy lowercase types that fan out onto more than one core type.  Only the
# explicit per-item conversions may use these families; the generic per-plan
# migration path never auto-migrates a family type.
LEGACY_FAMILIES: Mapping[str, tuple[str, ...]] = {
    "test_case": ("ModuleTestCase", "UserJourneyTestCase"),
}


def legacy_family_core_types(type_name: str) -> tuple[str, ...] | None:
    """Return the core type family for a legacy type, else ``None``.

    Family types are one-to-many (one legacy ``test_case`` converts onto either
    ``ModuleTestCase`` or ``UserJourneyTestCase`` per its ``level``).  They are
    converted only by the explicit per-item migration and never by the generic
    per-plan path.
    """
    if type(type_name) is not str:
        raise TypeError("legacy type name must be a string")
    return LEGACY_FAMILIES.get(type_name)


def core_type_for_legacy(type_name: str) -> str | None:
    """Return the core type for a migratable legacy type, else ``None``."""
    if type_name in DEFERRED_LEGACY_TYPES:
        return None
    return LEGACY_TO_CORE.get(type_name)


def is_migratable_legacy_type(type_name: str) -> bool:
    """Return whether ``type_name`` is an explicitly migratable legacy type."""
    return core_type_for_legacy(type_name) is not None


def project_legacy_record_to_core(
    legacy: LoadedRecord,
    registry: Registry,
) -> tuple[str, Mapping[str, object]]:
    """Project one legacy lowercase record onto its core type's field set.

    Same-name fields already declared by the core record type are kept, unknown
    legacy fields are dropped, and ``type`` is renamed to the core type.  The
    ``id`` is preserved unchanged so references and Git history stay intact.
    """
    core_type = core_type_for_legacy(legacy.type)
    if core_type is None:
        raise ValueError(f"legacy record type is not migratable: {legacy.type!r}")
    core_record = registry.record_types.get(core_type)
    if core_record is None:
        raise ValueError(f"core record type is not declared: {core_type!r}")
    core_fields = set(core_record.required) | set(core_record.optional)

    projected: dict[str, object] = {}
    for key, value in legacy.data.items():
        if key == "_meta":
            continue
        if key in core_fields:
            projected[key] = value
    projected["type"] = core_type
    return core_type, projected


def canonical_migration_path(
    state_root: str | Path,
    core_type: str,
    record_id: str,
    data: Mapping[str, object],
) -> str:
    """Return the canonical core repository path for a migrated record."""
    return canonical_record_repo_path(state_root, core_type, record_id, data)


__all__ = [
    "DEFERRED_LEGACY_TYPES",
    "LEGACY_FAMILIES",
    "LEGACY_TO_CORE",
    "canonical_migration_path",
    "core_type_for_legacy",
    "is_migratable_legacy_type",
    "legacy_family_core_types",
    "project_legacy_record_to_core",
]
