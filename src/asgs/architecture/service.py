"""Isolated CRUD service for the optional ArchitectureGuide static assets.

Every mutation runs under the same workspace write lock that the core record
writer uses (``{state_root}/tmp/locks/write.lock``), so an expected asset
revision is checked and the document written atomically as one critical
section.  Assets are regenerable data: they never enter the core transaction
journal, and guide/link files are never core records, so no inbound-reference
check applies to them.  ``create`` starts every guide at revision 1 and
rejects any active or archived guide with an equivalent (NFC + casefold /
Windows-equivalent) id; ``replace``/``update_section``/``archive`` require an
expected revision and bump it exactly once.  Link sets carry their own
independent revision.  A link may reference a guide or section that does not
exist: saving is allowed and the caller observes the material as-is.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path

from asgs.architecture.codec import (
    dump_architecture_guide,
    dump_architecture_links,
    load_architecture_guide_bytes,
    load_architecture_links_bytes,
)
from asgs.architecture.models import (
    ArchitectureGuide,
    ArchitectureLinkSet,
    ArchitectureMaterial,
    ArchitectureSection,
    ArchitectureSubject,
    GIT_SUBJECT_KINDS,
)
from asgs.architecture.storage import (
    archive_dir_path,
    archive_file_path,
    architecture_guide_repo_path,
    architecture_link_repo_path,
    atomic_write_asset,
    guide_dir_path,
    guide_file_path,
    id_collision_key,
    links_file_path,
    verify_source_commit,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.transactions.locking import WorkspaceWriteLock


@dataclass(frozen=True)
class ArchitectureGuideSummary:
    """One compact list entry for a stored guide document."""

    guide_id: str
    title: str
    summary: str | None
    asset_revision: int
    source_commit: str


def _require_context(context: object) -> None:
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")


def _require_int(value: object, field: str) -> None:
    if type(value) is not int:
        raise TypeError(f"{field} must be an integer")
    if value < 1:
        raise ValueError(f"{field} must be at least 1")


def _require_optional_int(value: object, field: str) -> None:
    if value is not None and type(value) is not int:
        raise TypeError(f"{field} must be an integer or None")
    if value is not None and value < 1:
        raise ValueError(f"{field} must be at least 1 when present")


def _state_root_repo_path(context: ProjectContext) -> str:
    return context.state_root.relative_to(context.root).as_posix()


def _guide_repo_path(context: ProjectContext, guide_id: str) -> str:
    return architecture_guide_repo_path(_state_root_repo_path(context), guide_id)


def _links_repo_path(context: ProjectContext, subject_kind: str, subject_id: str) -> str:
    return architecture_link_repo_path(_state_root_repo_path(context), subject_kind, subject_id)


def _require_git_subject_kind(subject_kind: object) -> None:
    if type(subject_kind) is not str or subject_kind not in GIT_SUBJECT_KINDS:
        raise ValueError(
            f"Git link subject kind must be one of {sorted(GIT_SUBJECT_KINDS)}; "
            "Todo attachments must use the local adapter"
        )


def _guide_not_found(guide_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.RECORD_NOT_FOUND,
        "Architecture guide was not found.",
        details={"guide_id": guide_id},
    )


def _links_not_found(subject_kind: str, subject_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.RECORD_NOT_FOUND,
        "Architecture link set was not found.",
        details={"subject_kind": subject_kind, "subject_id": subject_id},
    )


def _revision_conflict(expected: int, actual: int) -> AsgsError:
    return AsgsError(
        ErrorCode.REVISION_CONFLICT,
        "Architecture asset revision does not match the expected revision.",
        details={"expected": expected, "actual": actual},
    )


def _require_asset_revision(actual: int, expected: int) -> None:
    if actual != expected:
        raise _revision_conflict(expected, actual)


@contextmanager
def _workspace_write_lock(context: ProjectContext) -> Iterator[None]:
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"
    with WorkspaceWriteLock(lock_path):
        yield


def _read_guide(context: ProjectContext, guide_id: str) -> ArchitectureGuide:
    target = guide_file_path(context, guide_id)
    try:
        payload = target.read_bytes()
    except FileNotFoundError:
        raise _guide_not_found(guide_id) from None
    return load_architecture_guide_bytes(payload, _guide_repo_path(context, guide_id))


def _read_links(
    context: ProjectContext, subject_kind: str, subject_id: str
) -> ArchitectureLinkSet | None:
    target = links_file_path(context, subject_kind, subject_id)
    try:
        payload = target.read_bytes()
    except FileNotFoundError:
        return None
    return load_architecture_links_bytes(
        payload, _links_repo_path(context, subject_kind, subject_id)
    )


def _asset_files(directory: Path) -> tuple[Path, ...]:
    """Return the non-hidden ``*.yaml`` files of one asset directory, if any."""
    if not directory.is_dir():
        return ()
    return tuple(
        sorted(
            (
                entry
                for entry in directory.iterdir()
                if entry.is_file()
                and not entry.name.startswith(".")
                and entry.name.endswith(".yaml")
            ),
            key=lambda entry: entry.name,
        )
    )


def list_guides(context: ProjectContext) -> tuple[ArchitectureGuideSummary, ...]:
    """Return every active guide summary in stable guide-id order."""
    _require_context(context)
    summaries: list[ArchitectureGuideSummary] = []
    for entry in _asset_files(guide_dir_path(context)):
        guide = load_architecture_guide_bytes(
            entry.read_bytes(), _guide_repo_path(context, entry.stem)
        )
        summaries.append(
            ArchitectureGuideSummary(
                guide_id=guide.id,
                title=guide.title,
                summary=guide.summary,
                asset_revision=guide.asset_revision,
                source_commit=guide.source_commit,
            )
        )
    return tuple(summaries)


def get_guide(context: ProjectContext, guide_id: str) -> ArchitectureGuide:
    """Return one active guide, raising RECORD_NOT_FOUND when absent."""
    _require_context(context)
    if type(guide_id) is not str or not guide_id:
        raise TypeError("guide_id must be a non-empty string")
    return _read_guide(context, guide_id)


def create_guide(context: ProjectContext, guide: ArchitectureGuide) -> ArchitectureGuide:
    """Create one guide at asset revision 1, rejecting any equivalent id.

    The source commit must already resolve in the current repository, and the
    new id must collide with no active or archived guide under the NFC +
    casefold / Windows-equivalent identity rule.
    """
    _require_context(context)
    if type(guide) is not ArchitectureGuide:
        raise TypeError("guide must be an exact ArchitectureGuide")
    verify_source_commit(context.root, guide.source_commit)
    if guide.asset_revision != 1:
        raise _revision_conflict(1, guide.asset_revision)
    key = id_collision_key(guide.id)
    with _workspace_write_lock(context):
        for directory in (guide_dir_path(context), archive_dir_path(context)):
            for entry in _asset_files(directory):
                if id_collision_key(entry.stem) == key:
                    raise _revision_conflict(1, 0) from None
        atomic_write_asset(guide_file_path(context, guide.id), dump_architecture_guide(guide))
    return guide


def replace_guide(
    context: ProjectContext, guide: ArchitectureGuide, expected_revision: int
) -> ArchitectureGuide:
    """Replace one active guide, requiring the expected revision and one bump.

    The replacement document must carry ``asset_revision == expected + 1`` and
    its source commit must resolve in the current repository.
    """
    _require_context(context)
    if type(guide) is not ArchitectureGuide:
        raise TypeError("guide must be an exact ArchitectureGuide")
    _require_int(expected_revision, "expected_revision")
    verify_source_commit(context.root, guide.source_commit)
    with _workspace_write_lock(context):
        current = _read_guide(context, guide.id)
        _require_asset_revision(current.asset_revision, expected_revision)
        if guide.asset_revision != expected_revision + 1:
            raise _revision_conflict(expected_revision + 1, guide.asset_revision)
        atomic_write_asset(guide_file_path(context, guide.id), dump_architecture_guide(guide))
    return guide


def update_section(
    context: ProjectContext,
    guide_id: str,
    section: ArchitectureSection,
    expected_revision: int,
) -> ArchitectureGuide:
    """Replace one section of one guide and bump the guide revision once."""
    _require_context(context)
    if type(guide_id) is not str or not guide_id:
        raise TypeError("guide_id must be a non-empty string")
    if type(section) is not ArchitectureSection:
        raise TypeError("section must be an exact ArchitectureSection")
    _require_int(expected_revision, "expected_revision")
    with _workspace_write_lock(context):
        current = _read_guide(context, guide_id)
        _require_asset_revision(current.asset_revision, expected_revision)
        if not any(existing.id == section.id for existing in current.sections):
            raise AsgsError(
                ErrorCode.RECORD_NOT_FOUND,
                "Section was not found in the architecture guide.",
                details={"guide_id": guide_id, "section_id": section.id},
            )
        sections = tuple(
            section if existing.id == section.id else existing for existing in current.sections
        )
        updated = current.model_copy(
            update={"asset_revision": current.asset_revision + 1, "sections": sections}
        )
        atomic_write_asset(guide_file_path(context, guide_id), dump_architecture_guide(updated))
    return updated


def archive_guide(context: ProjectContext, guide_id: str, expected_revision: int) -> None:
    """Atomically move one active guide to its unique archive path.

    The move requires the expected revision, and an archive that already
    exists for the same id (for example from manual tampering) is rejected.
    """
    _require_context(context)
    if type(guide_id) is not str or not guide_id:
        raise TypeError("guide_id must be a non-empty string")
    _require_int(expected_revision, "expected_revision")
    with _workspace_write_lock(context):
        current = _read_guide(context, guide_id)
        _require_asset_revision(current.asset_revision, expected_revision)
        archive_target = archive_file_path(context, guide_id)
        if archive_target.exists():
            raise AsgsError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "An archived guide with the same id already exists.",
                details={"guide_id": guide_id},
            )
        archive_target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(guide_file_path(context, guide_id), archive_target)


def get_links(
    context: ProjectContext, subject_kind: str, subject_id: str
) -> ArchitectureLinkSet | None:
    """Return one Git link set, or None when absent (never creating it)."""
    _require_context(context)
    _require_git_subject_kind(subject_kind)
    if type(subject_id) is not str or not subject_id:
        raise TypeError("subject_id must be a non-empty string")
    return _read_links(context, subject_kind, subject_id)


def replace_links(
    context: ProjectContext, links: ArchitectureLinkSet, expected_revision: int | None
) -> ArchitectureLinkSet:
    """Write one Git link set, optionally gated on the current link revision.

    With ``expected_revision=None`` the write is unconditional and the link
    set's declared revision is stored as-is.  With an integer the stored set
    must match it and the new set must carry ``expected + 1``.
    """
    _require_context(context)
    if type(links) is not ArchitectureLinkSet:
        raise TypeError("links must be an exact ArchitectureLinkSet")
    _require_optional_int(expected_revision, "expected_revision")
    _require_git_subject_kind(links.subject.kind)
    with _workspace_write_lock(context):
        current = _read_links(context, links.subject.kind, links.subject.id)
        if expected_revision is not None:
            if current is None:
                raise _links_not_found(links.subject.kind, links.subject.id)
            _require_asset_revision(current.asset_revision, expected_revision)
            if links.asset_revision != expected_revision + 1:
                raise _revision_conflict(expected_revision + 1, links.asset_revision)
        atomic_write_asset(
            links_file_path(context, links.subject.kind, links.subject.id),
            dump_architecture_links(links),
        )
    return links


def link_material(
    context: ProjectContext,
    subject: ArchitectureSubject,
    material: ArchitectureMaterial,
    expected_revision: int | None,
) -> ArchitectureLinkSet:
    """Append one material to a subject's link set, bumping the link revision.

    With ``expected_revision=None`` the next revision is computed from the
    stored set (or starts at 1 for a fresh set); with an integer the stored
    revision must match it first.  Duplicate materials are rejected, and a
    material may target a guide that does not exist yet.
    """
    _require_context(context)
    if type(subject) is not ArchitectureSubject:
        raise TypeError("subject must be an exact ArchitectureSubject")
    if type(material) is not ArchitectureMaterial:
        raise TypeError("material must be an exact ArchitectureMaterial")
    _require_optional_int(expected_revision, "expected_revision")
    _require_git_subject_kind(subject.kind)
    with _workspace_write_lock(context):
        current = _read_links(context, subject.kind, subject.id)
        if expected_revision is not None:
            if current is None:
                raise _links_not_found(subject.kind, subject.id)
            _require_asset_revision(current.asset_revision, expected_revision)
            next_revision = expected_revision + 1
        elif current is not None:
            next_revision = current.asset_revision + 1
        else:
            next_revision = 1
        materials = current.materials if current is not None else ()
        if any(
            existing.guide_id == material.guide_id and existing.section_ids == material.section_ids
            for existing in materials
        ):
            raise AsgsError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "This material is already attached to the subject.",
                details={"subject_kind": subject.kind, "subject_id": subject.id},
            )
        updated = ArchitectureLinkSet(
            schema="asgs-architecture-links/v1",
            asset_revision=next_revision,
            subject=subject,
            materials=(*materials, material),
        )
        atomic_write_asset(
            links_file_path(context, subject.kind, subject.id), dump_architecture_links(updated)
        )
    return updated


def unlink_material(
    context: ProjectContext,
    subject: ArchitectureSubject,
    guide_id: str,
    section_ids: tuple[str, ...],
    expected_revision: int,
) -> ArchitectureLinkSet:
    """Remove one material and bump the link revision exactly once.

    Every material matching ``guide_id`` and the exact ``section_ids`` is
    removed; removing the last material atomically deletes the whole link
    file instead of persisting an empty shell, and that deletion returns the
    pre-removal set (callers must re-get to observe the absent file).
    """
    _require_context(context)
    if type(subject) is not ArchitectureSubject:
        raise TypeError("subject must be an exact ArchitectureSubject")
    if type(guide_id) is not str or not guide_id:
        raise TypeError("guide_id must be a non-empty string")
    if type(section_ids) is not tuple or any(
        type(item) is not str or not item for item in section_ids
    ):
        raise TypeError("section_ids must be a tuple of non-empty strings")
    _require_int(expected_revision, "expected_revision")
    _require_git_subject_kind(subject.kind)
    with _workspace_write_lock(context):
        current = _read_links(context, subject.kind, subject.id)
        if current is None:
            raise _links_not_found(subject.kind, subject.id)
        _require_asset_revision(current.asset_revision, expected_revision)
        remaining = tuple(
            material
            for material in current.materials
            if not (material.guide_id == guide_id and material.section_ids == section_ids)
        )
        if len(remaining) == len(current.materials):
            raise AsgsError(
                ErrorCode.RECORD_NOT_FOUND,
                "Link material was not found.",
                details={"guide_id": guide_id, "section_ids": list(section_ids)},
            )
        if not remaining:
            links_file_path(context, subject.kind, subject.id).unlink()
            return current
        updated = ArchitectureLinkSet(
            schema="asgs-architecture-links/v1",
            asset_revision=expected_revision + 1,
            subject=subject,
            materials=remaining,
        )
        atomic_write_asset(
            links_file_path(context, subject.kind, subject.id), dump_architecture_links(updated)
        )
    return updated


__all__ = [
    "ArchitectureGuideSummary",
    "archive_guide",
    "create_guide",
    "get_guide",
    "get_links",
    "link_material",
    "list_guides",
    "replace_guide",
    "replace_links",
    "unlink_material",
    "update_section",
]
