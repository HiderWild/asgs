"""Todo soft attachments live in the Phase 2 local area, never in Git links."""

from __future__ import annotations

from pathlib import Path

import pytest

from asgs.architecture.models import ArchitectureLinkSet
from asgs.architecture.todo_links import get_todo_links, replace_todo_links
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.project import load_project_context

_LINKS_SCHEMA = "asgs-architecture-links/v1"


def _links(
    todo_id: str = "todo.example",
    revision: int = 1,
    subject_kind: str = "Todo",
) -> ArchitectureLinkSet:
    return ArchitectureLinkSet.model_validate(
        {
            "schema": _LINKS_SCHEMA,
            "asset_revision": revision,
            "subject": {"kind": subject_kind, "id": todo_id},
            "materials": [
                {
                    "kind": "architecture_guide",
                    "guide_id": "architecture.main",
                    "section_ids": ("module.planning",),
                    "note": "read the planning module first",
                }
            ],
        }
    )


def test_get_todo_links_returns_none_for_a_missing_todo(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)

    assert get_todo_links(context, "todo.missing") is None


def test_replace_todo_links_writes_into_the_local_area_not_git_links(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    links = _links()

    written = replace_todo_links(context, links, None)

    assert written is links
    assert get_todo_links(context, "todo.example") == links
    local_target = context.state_root / "local" / "todo-links" / "todo.example.yaml"
    assert local_target.is_file()
    assert not (context.state_root / "assets").exists()


def test_todo_links_round_trip_through_the_local_store(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    replace_todo_links(context, _links(), None)

    stored = get_todo_links(context, "todo.example")

    assert stored is not None
    assert stored.subject.kind == "Todo"
    assert stored.subject.id == "todo.example"
    assert stored.materials[0].guide_id == "architecture.main"
    assert stored.materials[0].section_ids == ("module.planning",)
    assert stored.materials[0].note == "read the planning module first"


def test_replace_todo_links_enforces_the_expected_revision(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    replace_todo_links(context, _links(revision=1), None)

    with pytest.raises(AsgsError) as caught:
        replace_todo_links(context, _links(revision=3), 1)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT

    with pytest.raises(AsgsError) as caught:
        replace_todo_links(context, _links(revision=2), 5)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT

    written = replace_todo_links(context, _links(revision=2), 1)
    assert written.asset_revision == 2
    stored = get_todo_links(context, "todo.example")
    assert stored is not None
    assert stored.asset_revision == 2


def test_replace_todo_links_requires_a_todo_subject(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)

    with pytest.raises(ValueError):
        replace_todo_links(context, _links(subject_kind="Plan"), None)


def test_get_todo_links_rejects_a_stored_subject_that_does_not_match_the_todo_id(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    store = LocalStore(context.state_root)
    store.write_yaml(
        "todo-links/todo.example.yaml",
        {
            "schema": _LINKS_SCHEMA,
            "asset_revision": 1,
            "subject": {"kind": "Todo", "id": "todo.other"},
            "materials": [
                {"kind": "architecture_guide", "guide_id": "architecture.main", "section_ids": []}
            ],
        },
    )

    with pytest.raises(AsgsError) as caught:
        get_todo_links(context, "todo.example")

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_get_todo_links_rejects_a_stored_git_subject_kind(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    store = LocalStore(context.state_root)
    store.write_yaml(
        "todo-links/todo.example.yaml",
        {
            "schema": _LINKS_SCHEMA,
            "asset_revision": 1,
            "subject": {"kind": "Plan", "id": "todo.example"},
            "materials": [
                {"kind": "architecture_guide", "guide_id": "architecture.main", "section_ids": []}
            ],
        },
    )

    with pytest.raises(AsgsError) as caught:
        get_todo_links(context, "todo.example")

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_get_todo_links_surfaces_corrupt_local_yaml_as_a_stable_error(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    store = LocalStore(context.state_root)
    store.write_yaml(
        "todo-links/todo.example.yaml",
        {
            "schema": _LINKS_SCHEMA,
            "asset_revision": 1,
            "subject": {"kind": "Todo", "id": "todo.example"},
            "materials": [
                {"kind": "architecture_guide", "guide_id": "architecture.main", "section_ids": []}
            ],
        },
    )
    local_target = context.state_root / "local" / "todo-links" / "todo.example.yaml"
    local_target.write_text("- broken\n[unclosed\n", encoding="utf-8")

    with pytest.raises(AsgsError):
        get_todo_links(context, "todo.example")


def test_todo_links_are_independent_from_git_link_revisions(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    replace_todo_links(context, _links(revision=1), None)
    replace_todo_links(context, _links(revision=2), 1)

    stored = get_todo_links(context, "todo.example")
    assert stored is not None
    assert stored.asset_revision == 2
    assert not (context.state_root / "assets").exists()
