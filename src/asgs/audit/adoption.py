"""Read-only legacy adoption reporting."""

from __future__ import annotations

import asgs
from asgs.audit.inventory import InventorySnapshot, git_head, snapshot_tracked_state
from asgs.audit.models import AdoptionReport
from asgs.audit.records import collect_invalid_registry_audit, collect_record_audit
from asgs.errors import AsgsError, ErrorCode
from asgs.paths import normalize_repo_path
from asgs.project import ProjectContext
from asgs.schema.models import Registry
from asgs.schema.registry import load_registry_bytes


def _load_snapshot_registry(snapshot: InventorySnapshot, state_root: str) -> Registry:
    registry_path = f"{state_root}/registry"
    try:
        return load_registry_bytes(
            snapshot.contents[f"{registry_path}/field-types.yaml"],
            snapshot.contents[f"{registry_path}/fields.yaml"],
            repo_registry_root=registry_path,
        )
    except AsgsError as error:
        if error.code is not ErrorCode.INVALID_REGISTRY:
            raise
    except (
        AttributeError,
        KeyError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
    ):
        pass
    raise AsgsError(
        ErrorCode.INVALID_REGISTRY,
        "Invalid ASGS field registry snapshot.",
        details={"registry": registry_path},
    ) from None


def audit_adoption(context: ProjectContext) -> AdoptionReport:
    """Build a deterministic adoption report in memory without writing project state."""
    snapshot = snapshot_tracked_state(context)
    head = git_head(context)
    inventory_by_path = {file.path: file for file in snapshot.files}
    state_root = normalize_repo_path(context.manifest.state_root)
    try:
        registry = _load_snapshot_registry(snapshot, state_root)
    except AsgsError as error:
        if error.code is not ErrorCode.INVALID_REGISTRY:
            raise
        records = collect_invalid_registry_audit(snapshot, state_root)
    else:
        records = collect_record_audit(snapshot, state_root, registry)
    readme = inventory_by_path.get(f"{state_root}/docs/task-packs/README.md")
    return AdoptionReport(
        project_id=str(context.manifest.project_id),
        git_head=head,
        engine_version=context.manifest.engine_version,
        registry_revision=context.manifest.registry_revision,
        asgs_version=asgs.__version__,
        files=snapshot.files,
        record_counts=records.record_counts,
        trust_counts=records.trust_counts,
        items=records.items,
        issues=records.issues,
        references=records.references,
        task_pack_readme_sha256=readme.sha256 if readme is not None else None,
    )
