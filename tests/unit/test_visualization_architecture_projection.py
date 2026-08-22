"""Unit contracts for the /architecture read model projection.

The projection maps one ``CommittedArchitectureSnapshot`` plus the Phase 2
local Todo attachments into the fixed browser wire shape: ``present``,
``snapshot_commit``, ``guides``, ``git_links``, ``local_todo_links`` and
``errors``.  Git provenance and local provenance must never be conflated.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from asgs.architecture.codec import (
    ArchitectureAssetError,
    load_architecture_guide_bytes,
)
from asgs.architecture.git_snapshot import (
    CommittedArchitectureSnapshot,
    CommittedGuide,
    CommittedLinkSet,
)
from asgs.architecture.models import (
    GUIDE_SCHEMA,
    LINKS_SCHEMA,
    ArchitectureCodeLocation,
    ArchitectureCoverage,
    ArchitectureGuide,
    ArchitectureLinkSet,
    ArchitectureMaterial,
    ArchitectureRelation,
    ArchitectureSection,
    ArchitectureSubject,
)
from asgs.visualization.architecture_models import (
    ArchitectureErrorV2,
    ArchitectureResponseV2,
    project_architecture,
)

_ASSETS_ROOT = ".agent-state/assets"
_COMMIT_ID = "a" * 40
_SOURCE_COMMIT = "f" * 40


def _guide(*, attributes: dict[str, object] | None = None) -> ArchitectureGuide:
    return ArchitectureGuide(
        guide_schema=GUIDE_SCHEMA,
        id="architecture.main",
        asset_revision=1,
        source_commit=_SOURCE_COMMIT,
        title="ASGS 架构说明",
        summary="业务含义与代码位置的快速参考",
        coverage=ArchitectureCoverage(
            include_paths=("src/",),
            exclude_paths=("src/generated/",),
        ),
        sections=(
            ArchitectureSection(
                id="module.planning",
                kind="module",
                title="规划核心",
                summary="管理 Requirement、Plan、Stage 与 Task",
                responsibilities=("检查计划结构",),
                code_locations=(
                    ArchitectureCodeLocation(kind="directory", path="src/asgs/plans/"),
                    ArchitectureCodeLocation(
                        kind="symbol_hint",
                        path="src/asgs/plans/dependency_graph.py",
                        symbol="build_plan_stage_dependency_graph",
                    ),
                ),
                relations=(
                    ArchitectureRelation(
                        target_section_id="module.transactions",
                        kind="uses",
                        summary="通过多记录事务写入",
                    ),
                ),
                attributes=attributes or {},
            ),
        ),
        attributes=attributes or {},
    )


def _links(*, kind: str = "Plan", subject_id: str = "plan.example") -> ArchitectureLinkSet:
    return ArchitectureLinkSet(
        link_schema=LINKS_SCHEMA,
        asset_revision=1,
        subject=ArchitectureSubject(kind=kind, id=subject_id),
        materials=(
            ArchitectureMaterial(
                kind="architecture_guide",
                guide_id="architecture.main",
                section_ids=("module.planning",),
                note="实施前快速了解规划模块",
            ),
        ),
    )


def _codec_error(repo_path: str) -> ArchitectureAssetError:
    try:
        load_architecture_guide_bytes(b"schema: asgs-architecture-guide/v1\nid: []\n", repo_path)
    except ArchitectureAssetError as error:
        return error
    raise AssertionError("a broken guide payload must fail codec validation")


def _snapshot(
    *,
    guides: tuple[CommittedGuide, ...] = (),
    git_links: tuple[CommittedLinkSet, ...] = (),
    errors: tuple[ArchitectureAssetError, ...] = (),
) -> CommittedArchitectureSnapshot:
    return CommittedArchitectureSnapshot(
        present=bool(guides or git_links or errors),
        snapshot_commit=_COMMIT_ID,
        guides=guides,
        git_links=git_links,
        errors=errors,
    )


def test_project_architecture_maps_guides_git_links_and_errors() -> None:
    snapshot = _snapshot(
        guides=(
            CommittedGuide(
                guide=_guide(),
                repo_path=f"{_ASSETS_ROOT}/architecture/architecture.main.yaml",
            ),
        ),
        git_links=(
            CommittedLinkSet(
                links=_links(),
                repo_path=f"{_ASSETS_ROOT}/architecture-links/Plan/plan.example.yaml",
            ),
        ),
        errors=(_codec_error(f"{_ASSETS_ROOT}/architecture/architecture.broken.yaml"),),
    )

    response = project_architecture(snapshot, ())

    payload = response.model_dump(mode="json")
    errors = payload.pop("errors")
    assert payload == {
        "present": True,
        "snapshot_commit": _COMMIT_ID,
        "guides": [
            {
                "id": "architecture.main",
                "asset_revision": 1,
                "source_commit": _SOURCE_COMMIT,
                "title": "ASGS 架构说明",
                "summary": "业务含义与代码位置的快速参考",
                "coverage": {
                    "include_paths": ["src/"],
                    "exclude_paths": ["src/generated/"],
                },
                "sections": [
                    {
                        "id": "module.planning",
                        "kind": "module",
                        "title": "规划核心",
                        "summary": "管理 Requirement、Plan、Stage 与 Task",
                        "responsibilities": ["检查计划结构"],
                        "code_locations": [
                            {"kind": "directory", "path": "src/asgs/plans/", "symbol": None},
                            {
                                "kind": "symbol_hint",
                                "path": "src/asgs/plans/dependency_graph.py",
                                "symbol": "build_plan_stage_dependency_graph",
                            },
                        ],
                        "relations": [
                            {
                                "target_section_id": "module.transactions",
                                "kind": "uses",
                                "summary": "通过多记录事务写入",
                            }
                        ],
                        "attributes": {},
                    }
                ],
                "attributes": {},
            }
        ],
        "git_links": [
            {
                "source": "git",
                "asset_revision": 1,
                "subject": {"kind": "Plan", "id": "plan.example"},
                "materials": [
                    {
                        "kind": "architecture_guide",
                        "guide_id": "architecture.main",
                        "section_ids": ["module.planning"],
                        "note": "实施前快速了解规划模块",
                    }
                ],
            }
        ],
        "local_todo_links": [],
    }
    assert len(errors) == 1
    assert errors[0]["reason"] == "invalid_document"
    assert errors[0]["repo_path"] == f"{_ASSETS_ROOT}/architecture/architecture.broken.yaml"
    assert errors[0]["message"].startswith(
        f"invalid architecture asset {_ASSETS_ROOT}/architecture/"
        "architecture.broken.yaml: guide is invalid: "
    )


def test_project_architecture_reports_absent_assets_as_present_false() -> None:
    response = project_architecture(_snapshot(), ())

    assert response.model_dump(mode="json") == {
        "present": False,
        "snapshot_commit": _COMMIT_ID,
        "guides": [],
        "git_links": [],
        "local_todo_links": [],
        "errors": [],
    }


def test_project_architecture_marks_local_todo_links_with_source_local() -> None:
    response = project_architecture(_snapshot(), (_links(kind="Todo", subject_id="todo.alpha"),))

    assert response.present is False
    assert response.local_todo_links[0].model_dump(mode="json") == {
        "source": "local",
        "asset_revision": 1,
        "subject": {"kind": "Todo", "id": "todo.alpha"},
        "materials": [
            {
                "kind": "architecture_guide",
                "guide_id": "architecture.main",
                "section_ids": ["module.planning"],
                "note": "实施前快速了解规划模块",
            }
        ],
    }
    assert response.git_links == ()


def test_project_architecture_appends_local_errors_after_snapshot_errors() -> None:
    snapshot = _snapshot(errors=(_codec_error(f"{_ASSETS_ROOT}/architecture/broken.yaml"),))
    local_error = ArchitectureErrorV2(
        reason="invalid_document",
        repo_path=f"{_ASSETS_ROOT}/local/todo-links/todo.broken.yaml",
        message="Local Todo link set is malformed.",
    )

    response = project_architecture(snapshot, (), (local_error,))

    assert [error.reason for error in response.errors] == ["invalid_document", "invalid_document"]
    assert response.errors[1].repo_path == f"{_ASSETS_ROOT}/local/todo-links/todo.broken.yaml"


def test_project_architecture_converts_frozen_attributes_to_plain_json() -> None:
    attributes = {"tier": "core", "owners": ["a", "b"], "meta": {"nest": [1, 2]}}
    snapshot = _snapshot(
        guides=(
            CommittedGuide(
                guide=_guide(attributes=attributes),
                repo_path=f"{_ASSETS_ROOT}/architecture/architecture.main.yaml",
            ),
        ),
    )

    response = project_architecture(snapshot, ())

    assert response.guides[0].attributes == attributes
    assert response.guides[0].sections[0].attributes == attributes
    assert response.model_dump(mode="json")["guides"][0]["attributes"] == attributes


def test_projection_models_are_frozen_and_forbid_extra_wire_fields() -> None:
    with pytest.raises(ValidationError):
        ArchitectureResponseV2.model_validate(
            {
                "present": True,
                "snapshot_commit": _COMMIT_ID,
                "guides": [],
                "git_links": [],
                "local_todo_links": [],
                "errors": [],
                "meta": {"api_version": "v2"},
            }
        )

    response = project_architecture(_snapshot(), ())
    with pytest.raises((TypeError, ValidationError)):
        response.present = False  # type: ignore[misc]
