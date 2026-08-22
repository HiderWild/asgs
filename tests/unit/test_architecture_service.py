"""Isolated guide and link CRUD with expected asset revisions."""

from __future__ import annotations

from pathlib import Path
import subprocess
import threading

import pytest

from asgs.architecture.models import (
    ArchitectureCodeLocation,
    ArchitectureGuide,
    ArchitectureLinkSet,
    ArchitectureMaterial,
    ArchitectureSection,
    ArchitectureSubject,
)
from asgs.architecture.service import (
    archive_guide,
    create_guide,
    get_guide,
    get_links,
    link_material,
    list_guides,
    replace_guide,
    replace_links,
    unlink_material,
    update_section,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.project import load_project_context

_GUIDE_SCHEMA = "asgs-architecture-guide/v1"
_LINKS_SCHEMA = "asgs-architecture-links/v1"


def _head(root: Path) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return completed.stdout.strip()


def _section(section_id: str = "module.planning") -> ArchitectureSection:
    return ArchitectureSection(
        id=section_id,
        kind="module",
        title="Planning core",
        summary="manages planning state",
        code_locations=(ArchitectureCodeLocation(kind="directory", path="src/asgs/plans/"),),
    )


def _guide(
    root: Path,
    guide_id: str = "architecture.main",
    revision: int = 1,
    commit: str | None = None,
    sections: tuple[ArchitectureSection, ...] | None = None,
) -> ArchitectureGuide:
    return ArchitectureGuide.model_validate(
        {
            "schema": _GUIDE_SCHEMA,
            "id": guide_id,
            "asset_revision": revision,
            "source_commit": commit or _head(root),
            "title": "ASGS architecture guide",
            "summary": "quick reference",
            "sections": sections or (_section(),),
        }
    )


def _material(
    guide_id: str = "architecture.main", section_ids: tuple[str, ...] = ("module.planning",)
) -> ArchitectureMaterial:
    return ArchitectureMaterial(
        kind="architecture_guide", guide_id=guide_id, section_ids=section_ids
    )


def _subject(kind: str = "Plan", subject_id: str = "plan.example") -> ArchitectureSubject:
    return ArchitectureSubject(kind=kind, id=subject_id)


def _links(
    subject: ArchitectureSubject | None = None,
    revision: int = 1,
    materials: tuple[ArchitectureMaterial, ...] | None = None,
) -> ArchitectureLinkSet:
    return ArchitectureLinkSet.model_validate(
        {
            "schema": _LINKS_SCHEMA,
            "asset_revision": revision,
            "subject": {
                "kind": subject.kind if subject is not None else "Plan",
                "id": subject.id if subject is not None else "plan.example",
            },
            "materials": materials or (_material(),),
        }
    )


def test_list_guides_returns_empty_without_creating_the_assets_directory(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)

    assert list_guides(context) == ()

    assert not (context.state_root / "assets").exists()


def test_get_guide_raises_record_not_found_for_missing_guide(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)

    with pytest.raises(AsgsError) as caught:
        get_guide(context, "architecture.missing")

    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND
    assert not (context.state_root / "assets").exists()


def test_create_guide_writes_the_fixed_repo_path_and_round_trips(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    guide = _guide(fixture_project)

    created = create_guide(context, guide)

    assert created is guide
    target = context.state_root / "assets" / "architecture" / "architecture.main.yaml"
    assert target.read_text(encoding="utf-8").startswith("schema: asgs-architecture-guide/v1\n")
    assert get_guide(context, "architecture.main") == guide
    summaries = list_guides(context)
    assert len(summaries) == 1
    assert summaries[0].guide_id == "architecture.main"
    assert summaries[0].asset_revision == 1
    assert summaries[0].source_commit == guide.source_commit


def test_create_guide_requires_asset_revision_one(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    guide = _guide(fixture_project, revision=2)

    with pytest.raises(AsgsError) as caught:
        create_guide(context, guide)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert caught.value.details == {"expected": 1, "actual": 2}


def test_create_guide_conflicts_with_an_active_equivalent_id(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project, guide_id="architecture.main"))

    with pytest.raises(AsgsError) as caught:
        create_guide(context, _guide(fixture_project, guide_id="Architecture.Main"))

    assert caught.value.code is ErrorCode.REVISION_CONFLICT


def test_create_guide_conflicts_with_an_archived_equivalent_id(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))
    archive_guide(context, "architecture.main", 1)

    with pytest.raises(AsgsError) as caught:
        create_guide(context, _guide(fixture_project))

    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert not (context.state_root / "assets" / "architecture" / "architecture.main.yaml").exists()


def test_create_guide_rejects_an_unresolvable_source_commit(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    guide = _guide(fixture_project, commit="f" * 40)

    with pytest.raises(AsgsError) as caught:
        create_guide(context, guide)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {
        "root": str(fixture_project.resolve()),
        "source_commit": "f" * 40,
    }


def test_create_guide_rejects_a_source_commit_that_is_not_a_commit(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    blob = fixture_project / "not-a-commit.txt"
    blob.write_text("blob content", encoding="utf-8")
    blob_sha = subprocess.run(
        ["git", "hash-object", "-w", str(blob)],
        cwd=fixture_project,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    assert len(blob_sha) == 40

    with pytest.raises(AsgsError) as caught:
        create_guide(context, _guide(fixture_project, commit=blob_sha))

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_replace_guide_increments_the_revision_exactly_once(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))

    replaced = replace_guide(context, _guide(fixture_project, revision=2), 1)

    assert replaced.asset_revision == 2
    stored = get_guide(context, "architecture.main")
    assert stored.asset_revision == 2
    assert stored.title == "ASGS architecture guide"
    assert len(list_guides(context)) == 1
    assert list_guides(context)[0].asset_revision == 2


def test_replace_guide_rejects_a_mismatched_expected_revision(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))

    with pytest.raises(AsgsError) as caught:
        replace_guide(context, _guide(fixture_project, revision=3), 2)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert caught.value.details == {"expected": 2, "actual": 1}


def test_replace_guide_rejects_a_document_that_bumps_more_than_one_revision(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))

    with pytest.raises(AsgsError) as caught:
        replace_guide(context, _guide(fixture_project, revision=3), 1)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT


def test_replace_guide_requires_an_existing_guide(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)

    with pytest.raises(AsgsError) as caught:
        replace_guide(context, _guide(fixture_project, revision=2), 1)

    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND


def test_replace_guide_rejects_an_unresolvable_new_source_commit(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))

    with pytest.raises(AsgsError) as caught:
        replace_guide(context, _guide(fixture_project, revision=2, commit="e" * 40), 1)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    stored = get_guide(context, "architecture.main")
    assert stored.asset_revision == 1


def test_update_section_replaces_only_the_target_section(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    planning = _section("module.planning")
    transactions = _section("module.transactions")
    create_guide(context, _guide(fixture_project, sections=(planning, transactions)))

    replacement = _section("module.planning").model_copy(update={"title": "Renamed planning core"})
    updated = update_section(context, "architecture.main", replacement, 1)

    assert updated.asset_revision == 2
    assert updated.sections[0].title == "Renamed planning core"
    assert updated.sections[1] == transactions
    stored = get_guide(context, "architecture.main")
    assert stored.asset_revision == 2
    assert stored.sections[0].title == "Renamed planning core"
    assert stored.sections[1] == transactions


def test_update_section_rejects_an_unknown_section_id(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))

    with pytest.raises(AsgsError) as caught:
        update_section(context, "architecture.main", _section("module.unknown"), 1)

    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND


def test_update_section_rejects_a_mismatched_expected_revision(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))

    with pytest.raises(AsgsError) as caught:
        update_section(context, "architecture.main", _section(), 5)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT


def test_archive_guide_moves_the_active_file_to_the_unique_archive_path(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))

    archive_guide(context, "architecture.main", 1)

    active = context.state_root / "assets" / "architecture" / "architecture.main.yaml"
    archived = context.state_root / "assets" / "architecture-archive" / "architecture.main.yaml"
    assert not active.exists()
    assert archived.exists()
    with pytest.raises(AsgsError) as caught:
        get_guide(context, "architecture.main")
    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND
    assert list_guides(context) == ()


def test_archive_guide_rejects_a_mismatched_expected_revision(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))

    with pytest.raises(AsgsError) as caught:
        archive_guide(context, "architecture.main", 2)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert (context.state_root / "assets" / "architecture" / "architecture.main.yaml").exists()


def test_archive_guide_requires_an_existing_guide(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)

    with pytest.raises(AsgsError) as caught:
        archive_guide(context, "architecture.main", 1)

    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND


def test_archive_guide_rejects_an_existing_archive_with_the_same_id(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))
    archive_guide(context, "architecture.main", 1)
    # Simulate an active file reappearing for an id that is already archived.
    archived = context.state_root / "assets" / "architecture-archive" / "architecture.main.yaml"
    active = context.state_root / "assets" / "architecture" / "architecture.main.yaml"
    active.write_bytes(archived.read_bytes())

    with pytest.raises(AsgsError) as caught:
        archive_guide(context, "architecture.main", 1)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_get_links_returns_none_without_creating_the_links_directory(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)

    assert get_links(context, "Plan", "plan.example") is None
    assert not (context.state_root / "assets").exists()


def test_get_links_rejects_todo_subjects_as_local_only(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)

    with pytest.raises(ValueError):
        get_links(context, "Todo", "todo.example")


def test_replace_links_creates_a_link_set_when_expected_revision_is_none(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    links = _links()

    written = replace_links(context, links, None)

    assert written is links
    assert get_links(context, "Plan", "plan.example") == links


def test_replace_links_enforces_the_expected_revision(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    replace_links(context, _links(revision=1), None)

    with pytest.raises(AsgsError) as caught:
        replace_links(context, _links(revision=3), 1)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT

    with pytest.raises(AsgsError) as caught:
        replace_links(context, _links(revision=2), 5)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT


def test_link_material_appends_and_bumps_the_link_revision_independently(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))
    replace_links(context, _links(revision=1), None)

    linked = link_material(context, _subject(), _material("architecture.second"), None)

    assert linked.asset_revision == 2
    assert tuple(m.guide_id for m in linked.materials) == (
        "architecture.main",
        "architecture.second",
    )
    stored = get_links(context, "Plan", "plan.example")
    assert stored is not None
    assert stored.asset_revision == 2
    assert len(stored.materials) == 2
    assert get_guide(context, "architecture.main").asset_revision == 1


def test_link_material_creates_a_revision_one_set_from_scratch(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)

    linked = link_material(context, _subject(), _material(), None)

    assert linked.asset_revision == 1
    assert get_links(context, "Plan", "plan.example") == linked


def test_link_material_enforces_an_expected_revision(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    replace_links(context, _links(revision=1), None)

    with pytest.raises(AsgsError) as caught:
        link_material(context, _subject(), _material("architecture.second"), 3)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT


def test_link_material_rejects_a_duplicate_material(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)

    link_material(context, _subject(), _material(), None)

    with pytest.raises(AsgsError) as caught:
        link_material(context, _subject(), _material(), None)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_link_material_to_a_missing_guide_is_saved_not_rejected(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)

    linked = link_material(context, _subject(), _material("guide.not.created"), None)

    assert linked.asset_revision == 1
    stored = get_links(context, "Plan", "plan.example")
    assert stored is not None
    assert stored.materials[0].guide_id == "guide.not.created"


def test_unlink_material_removes_one_material_and_bumps_the_revision(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    link_material(context, _subject(), _material(), None)
    link_material(context, _subject(), _material("architecture.second"), None)

    unlinked = unlink_material(context, _subject(), "architecture.main", ("module.planning",), 2)

    assert unlinked.asset_revision == 3
    assert tuple(m.guide_id for m in unlinked.materials) == ("architecture.second",)
    stored = get_links(context, "Plan", "plan.example")
    assert stored is not None
    assert stored.asset_revision == 3
    assert len(stored.materials) == 1


def test_unlink_material_deletes_the_link_file_with_the_last_material(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    original = link_material(context, _subject(), _material(), None)

    unlinked = unlink_material(context, _subject(), "architecture.main", ("module.planning",), 1)

    assert unlinked == original
    assert get_links(context, "Plan", "plan.example") is None
    target = context.state_root / "assets" / "architecture-links" / "Plan" / "plan.example.yaml"
    assert not target.exists()


def test_unlink_material_rejects_a_missing_material(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    link_material(context, _subject(), _material(), None)

    with pytest.raises(AsgsError) as caught:
        unlink_material(context, _subject(), "guide.not.linked", ("module.planning",), 1)

    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND


def test_unlink_material_rejects_a_mismatched_expected_revision(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    link_material(context, _subject(), _material(), None)

    with pytest.raises(AsgsError) as caught:
        unlink_material(context, _subject(), "architecture.main", ("module.planning",), 3)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT


def test_list_guides_ignores_stray_temp_files(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))
    guide_dir = context.state_root / "assets" / "architecture"
    (guide_dir / ".architecture.main.yaml.zzz.tmp").write_text("partial", encoding="utf-8")

    summaries = list_guides(context)

    assert [summary.guide_id for summary in summaries] == ["architecture.main"]


def test_concurrent_replace_with_the_same_expected_revision_allows_only_one_success(
    fixture_project: Path,
) -> None:
    context = load_project_context(fixture_project)
    create_guide(context, _guide(fixture_project))
    replacement = _guide(fixture_project, revision=2)

    outcomes: list[str] = []
    errors: list[AsgsError] = []
    barrier = threading.Barrier(2)

    def contend() -> None:
        try:
            barrier.wait(timeout=5)
            replace_guide(context, replacement, 1)
            outcomes.append("ok")
        except AsgsError as error:
            errors.append(error)

    threads = [threading.Thread(target=contend) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads)
    assert outcomes == ["ok"]
    assert len(errors) == 1
    assert errors[0].code is ErrorCode.REVISION_CONFLICT
    assert get_guide(context, "architecture.main").asset_revision == 2
