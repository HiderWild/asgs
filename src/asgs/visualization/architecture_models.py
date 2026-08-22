"""Independent wire models and projection for the /architecture resource.

The browser architecture page reads its own read model: it never reuses the
project-structure modules or flows, never loads the core committed snapshot,
and keeps Git provenance and Phase 2 local provenance strictly separate.
``guides`` and ``git_links`` are projected from one captured commit while
``local_todo_links`` are marked ``source=local`` and can never masquerade as
part of ``snapshot_commit``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from asgs.architecture.codec import ArchitectureAssetError
from asgs.architecture.git_snapshot import CommittedArchitectureSnapshot
from asgs.architecture.models import (
    ArchitectureCodeLocation,
    ArchitectureCoverage,
    ArchitectureGuide,
    ArchitectureLinkSet,
    ArchitectureRelation,
    ArchitectureSection,
)
from asgs.visualization.models_v2 import CommitId, NonEmptyString

_ERROR_MESSAGE_PREFIX = "invalid architecture asset "


class _ArchitectureV2Model(BaseModel):
    """Common wire constraints for every /architecture response component."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ArchitectureCodeLocationV2(_ArchitectureV2Model):
    """One repository-relative code anchor for an architecture section."""

    kind: NonEmptyString
    path: NonEmptyString
    symbol: NonEmptyString | None = None


class ArchitectureRelationV2(_ArchitectureV2Model):
    """One interpretive relation between two sections of the same guide."""

    target_section_id: NonEmptyString
    kind: NonEmptyString
    summary: NonEmptyString | None = None


class ArchitectureCoverageV2(_ArchitectureV2Model):
    """The optional repository-relative include/exclude scope of one guide."""

    include_paths: tuple[NonEmptyString, ...]
    exclude_paths: tuple[NonEmptyString, ...] = ()


class ArchitectureSectionV2(_ArchitectureV2Model):
    """One architecture section with responsibilities and code locations."""

    id: NonEmptyString
    kind: NonEmptyString
    title: NonEmptyString
    summary: NonEmptyString
    responsibilities: tuple[NonEmptyString, ...] = ()
    code_locations: tuple[ArchitectureCodeLocationV2, ...] = ()
    relations: tuple[ArchitectureRelationV2, ...] = ()
    attributes: dict[str, object] = Field(default_factory=dict)


class ArchitectureGuideV2(_ArchitectureV2Model):
    """One projected guide and the commit its analysis was based on."""

    id: NonEmptyString
    asset_revision: StrictInt = Field(ge=1)
    source_commit: CommitId
    title: NonEmptyString
    summary: NonEmptyString | None = None
    coverage: ArchitectureCoverageV2 | None = None
    sections: tuple[ArchitectureSectionV2, ...]
    attributes: dict[str, object] = Field(default_factory=dict)


class ArchitectureSubjectV2(_ArchitectureV2Model):
    """One core subject that a soft attachment may reference."""

    kind: NonEmptyString
    id: NonEmptyString


class ArchitectureMaterialV2(_ArchitectureV2Model):
    """One reference to a guide (and optionally sections of it) from a subject."""

    kind: Literal["architecture_guide"]
    guide_id: NonEmptyString
    section_ids: tuple[NonEmptyString, ...]
    note: NonEmptyString | None = None


class ArchitectureLinkSetV2(_ArchitectureV2Model):
    """One attachment index with its explicit provenance marker."""

    source: Literal["git", "local"]
    asset_revision: StrictInt = Field(ge=1)
    subject: ArchitectureSubjectV2
    materials: tuple[ArchitectureMaterialV2, ...]


class ArchitectureErrorV2(_ArchitectureV2Model):
    """One per-document asset error, never a whole-resource failure."""

    reason: NonEmptyString
    repo_path: NonEmptyString
    message: NonEmptyString


class ArchitectureResponseV2(_ArchitectureV2Model):
    """The optional architecture resource read from one committed snapshot."""

    present: StrictBool
    snapshot_commit: CommitId
    guides: tuple[ArchitectureGuideV2, ...]
    git_links: tuple[ArchitectureLinkSetV2, ...]
    local_todo_links: tuple[ArchitectureLinkSetV2, ...]
    errors: tuple[ArchitectureErrorV2, ...]


def _plain_json(value: object) -> object:
    """Copy one frozen attributes value into plain dicts and lists."""
    if isinstance(value, Mapping):
        return {key: _plain_json(item) for key, item in value.items()}
    if type(value) is tuple:
        return [_plain_json(item) for item in value]
    return value


def _plain_attributes(value: Mapping[str, object]) -> dict[str, object]:
    return {key: _plain_json(item) for key, item in value.items()}


def _project_code_location(
    location: ArchitectureCodeLocation,
) -> ArchitectureCodeLocationV2:
    return ArchitectureCodeLocationV2(
        kind=location.kind,
        path=location.path,
        symbol=location.symbol,
    )


def _project_relation(relation: ArchitectureRelation) -> ArchitectureRelationV2:
    return ArchitectureRelationV2(
        target_section_id=relation.target_section_id,
        kind=relation.kind,
        summary=relation.summary,
    )


def _project_section(section: ArchitectureSection) -> ArchitectureSectionV2:
    return ArchitectureSectionV2(
        id=section.id,
        kind=section.kind,
        title=section.title,
        summary=section.summary,
        responsibilities=section.responsibilities,
        code_locations=tuple(_project_code_location(item) for item in section.code_locations),
        relations=tuple(_project_relation(item) for item in section.relations),
        attributes=_plain_attributes(section.attributes),
    )


def _project_coverage(coverage: ArchitectureCoverage) -> ArchitectureCoverageV2:
    return ArchitectureCoverageV2(
        include_paths=coverage.include_paths,
        exclude_paths=coverage.exclude_paths,
    )


def _project_guide(guide: ArchitectureGuide) -> ArchitectureGuideV2:
    return ArchitectureGuideV2(
        id=guide.id,
        asset_revision=guide.asset_revision,
        source_commit=guide.source_commit,
        title=guide.title,
        summary=guide.summary,
        coverage=_project_coverage(guide.coverage) if guide.coverage is not None else None,
        sections=tuple(_project_section(section) for section in guide.sections),
        attributes=_plain_attributes(guide.attributes),
    )


def _project_links(
    links: ArchitectureLinkSet, source: Literal["git", "local"]
) -> ArchitectureLinkSetV2:
    return ArchitectureLinkSetV2(
        source=source,
        asset_revision=links.asset_revision,
        subject=ArchitectureSubjectV2(kind=links.subject.kind, id=links.subject.id),
        materials=tuple(
            ArchitectureMaterialV2(
                kind=material.kind,
                guide_id=material.guide_id,
                section_ids=material.section_ids,
                note=material.note,
            )
            for material in links.materials
        ),
    )


def _error_repo_path(error: ArchitectureAssetError) -> str:
    """Extract the committed repo path from the codec's fixed error message.

    The codec always prefixes every per-document failure with
    ``invalid architecture asset {repo_path}: ``; the fallback keeps the full
    message so a foreign message can still never fail the whole response.
    """
    message = str(error)
    if message.startswith(_ERROR_MESSAGE_PREFIX):
        remainder = message[len(_ERROR_MESSAGE_PREFIX) :]
        repo_path, separator, _detail = remainder.partition(": ")
        if separator and repo_path:
            return repo_path
    return message


def _project_error(error: ArchitectureAssetError) -> ArchitectureErrorV2:
    return ArchitectureErrorV2(
        reason=error.reason,
        repo_path=_error_repo_path(error),
        message=str(error),
    )


def project_architecture(
    snapshot: CommittedArchitectureSnapshot,
    local_links: tuple[ArchitectureLinkSet, ...],
    local_errors: tuple[ArchitectureErrorV2, ...] = (),
) -> ArchitectureResponseV2:
    """Project one /architecture response from committed assets and local links.

    ``local_links`` come from the Phase 2 local Todo store and are always
    marked ``source=local``; they never claim to belong to
    ``snapshot_commit``.
    """
    return ArchitectureResponseV2(
        present=snapshot.present,
        snapshot_commit=snapshot.snapshot_commit,
        guides=tuple(_project_guide(item.guide) for item in snapshot.guides),
        git_links=tuple(_project_links(item.links, "git") for item in snapshot.git_links),
        local_todo_links=tuple(_project_links(links, "local") for links in local_links),
        errors=tuple(_project_error(error) for error in snapshot.errors) + local_errors,
    )


__all__ = [
    "ArchitectureCodeLocationV2",
    "ArchitectureCoverageV2",
    "ArchitectureErrorV2",
    "ArchitectureGuideV2",
    "ArchitectureLinkSetV2",
    "ArchitectureMaterialV2",
    "ArchitectureRelationV2",
    "ArchitectureResponseV2",
    "ArchitectureSectionV2",
    "ArchitectureSubjectV2",
    "project_architecture",
]
