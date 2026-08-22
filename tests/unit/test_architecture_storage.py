"""Fixed repository paths and atomic file IO for architecture assets."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import asgs.architecture.storage as storage_module
from asgs.architecture.storage import (
    archive_file_path,
    architecture_archive_repo_path,
    architecture_guide_repo_path,
    architecture_link_repo_path,
    atomic_write_asset,
    guide_file_path,
    links_file_path,
)
from asgs.errors import AsgsError
from asgs.project import load_project_context


def test_guide_repo_path_is_fixed_assets_location() -> None:
    assert (
        architecture_guide_repo_path(".agent-state", "architecture.main")
        == ".agent-state/assets/architecture/architecture.main.yaml"
    )


def test_archive_repo_path_is_fixed_assets_location() -> None:
    assert (
        architecture_archive_repo_path(".agent-state", "architecture.main")
        == ".agent-state/assets/architecture-archive/architecture.main.yaml"
    )


def test_link_repo_path_is_fixed_assets_location() -> None:
    assert (
        architecture_link_repo_path(".agent-state", "Plan", "plan.example")
        == ".agent-state/assets/architecture-links/Plan/plan.example.yaml"
    )


@pytest.mark.parametrize(
    "state_root",
    ["", "/absolute", "C:\\absolute", "state/../escape", "state//double"],
    ids=["empty", "absolute", "windows-drive", "parent-escape", "double-separator"],
)
def test_repo_path_functions_reject_invalid_state_roots(state_root: str) -> None:
    with pytest.raises((ValueError, AsgsError)):
        architecture_guide_repo_path(state_root, "architecture.main")
    with pytest.raises((ValueError, AsgsError)):
        architecture_archive_repo_path(state_root, "architecture.main")
    with pytest.raises((ValueError, AsgsError)):
        architecture_link_repo_path(state_root, "Plan", "plan.example")


@pytest.mark.parametrize(
    "guide_id",
    ["", "with/slash", "with\\backslash", "with\x00nul"],
    ids=["empty", "slash", "backslash", "nul"],
)
def test_repo_path_functions_reject_invalid_ids(guide_id: str) -> None:
    with pytest.raises(ValueError):
        architecture_guide_repo_path(".agent-state", guide_id)
    with pytest.raises(ValueError):
        architecture_archive_repo_path(".agent-state", guide_id)
    with pytest.raises(ValueError):
        architecture_link_repo_path(".agent-state", "Plan", guide_id)


@pytest.mark.parametrize(
    "subject_kind",
    ["Todo", "Unknown"],
    ids=["todo-local-only", "unknown"],
)
def test_link_repo_path_rejects_local_only_and_unknown_subject_kinds(
    subject_kind: str,
) -> None:
    with pytest.raises(ValueError):
        architecture_link_repo_path(".agent-state", subject_kind, "subject.example")


def test_file_path_helpers_resolve_under_the_project_root(fixture_project: Path) -> None:
    context = load_project_context(fixture_project)
    root = fixture_project.resolve()

    assert guide_file_path(context, "architecture.main") == (
        root / ".agent-state" / "assets" / "architecture" / "architecture.main.yaml"
    )
    assert archive_file_path(context, "architecture.main") == (
        root / ".agent-state" / "assets" / "architecture-archive" / "architecture.main.yaml"
    )
    assert links_file_path(context, "Plan", "plan.example") == (
        root / ".agent-state" / "assets" / "architecture-links" / "Plan" / "plan.example.yaml"
    )


def test_atomic_write_stages_a_same_directory_temp_file_before_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "nested" / "out.yaml"
    real_replace = os.replace
    staged: list[tuple[Path, Path]] = []

    def recording_replace(
        source: str | bytes | os.PathLike[str], dest: str | bytes | os.PathLike[str]
    ) -> None:
        staged.append((Path(source), Path(dest)))
        return real_replace(source, dest)

    monkeypatch.setattr(storage_module.os, "replace", recording_replace)

    atomic_write_asset(target, b"payload")

    assert len(staged) == 1
    source, destination = staged[0]
    assert destination == target
    assert source.parent == destination.parent
    assert source.name.startswith(f".{target.name}.")
    assert target.read_bytes() == b"payload"
    assert not any(path.name.startswith(".") for path in tmp_path.rglob("*") if path.is_file())


def test_atomic_write_fsyncs_before_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "out.yaml"
    real_fsync = os.fsync
    real_replace = os.replace
    events: list[str] = []
    monkeypatch.setattr(
        storage_module.os,
        "fsync",
        lambda descriptor: (events.append("fsync"), real_fsync(descriptor))[1],
    )
    monkeypatch.setattr(
        storage_module.os,
        "replace",
        lambda source, destination: (events.append("replace"), real_replace(source, destination))[
            1
        ],
    )

    atomic_write_asset(target, b"payload")

    assert events == ["fsync", "replace"]


def test_failed_atomic_write_leaves_the_target_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "out.yaml"
    target.write_bytes(b"original")

    def failing_replace(
        source: str | bytes | os.PathLike[str], dest: str | bytes | os.PathLike[str]
    ) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(storage_module.os, "replace", failing_replace)

    with pytest.raises(OSError):
        atomic_write_asset(target, b"replacement")

    assert target.read_bytes() == b"original"
    assert [path.name for path in tmp_path.iterdir()] == ["out.yaml"]
