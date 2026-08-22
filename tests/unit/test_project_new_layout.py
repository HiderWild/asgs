"""New ``.asgs/config.yaml`` manifest layout contracts (layout PRD §7 C1/C2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import load_project_context

_MANIFEST: dict[str, Any] = {
    "schema": "asgs-project/v1",
    "project_id": "7e9c2f0a-1b3d-4c5e-9f8a-0b1c2d3e4f5a",
    "project_name": "new-layout",
    "state_root": ".asgs",
    "engine_version": "0.1.0",
    "registry_revision": 1,
}


def _write_new_layout(root: Path) -> Path:
    """Write ``<root>/.asgs/config.yaml`` and return its path."""
    manifest_path = root / ".asgs" / "config.yaml"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(yaml.safe_dump(_MANIFEST), encoding="utf-8")
    return manifest_path


def _write_legacy_layout(root: Path) -> Path:
    """Write ``<root>/.asgs.yaml`` and return its path."""
    manifest_path = root / ".asgs.yaml"
    legacy = {**_MANIFEST, "state_root": ".agent-state"}
    manifest_path.write_text(yaml.safe_dump(legacy), encoding="utf-8")
    return manifest_path


def test_new_layout_config_wins_over_legacy_manifest(tmp_path: Path) -> None:
    """When both layouts exist at a directory, the new one is authoritative."""
    new_path = _write_new_layout(tmp_path)
    _write_legacy_layout(tmp_path)

    context = load_project_context(tmp_path)

    assert context.manifest_path == new_path.resolve()
    assert context.root == tmp_path.resolve()
    assert context.state_root == (tmp_path / ".asgs").resolve()


def test_new_layout_root_is_the_repository_root(tmp_path: Path) -> None:
    """A manifest inside ``.asgs/`` resolves root to the ``.asgs`` parent."""
    _write_new_layout(tmp_path)

    context = load_project_context(tmp_path)

    assert context.manifest_path == (tmp_path / ".asgs" / "config.yaml").resolve()
    assert context.root == tmp_path.resolve()
    assert context.root != (tmp_path / ".asgs").resolve()


def test_new_layout_falls_back_to_legacy_manifest(tmp_path: Path) -> None:
    """Without ``.asgs/config.yaml`` the legacy root manifest still governs."""
    legacy_path = _write_legacy_layout(tmp_path)

    context = load_project_context(tmp_path)

    assert context.manifest_path == legacy_path.resolve()
    assert context.root == tmp_path.resolve()
    assert context.state_root == (tmp_path / ".agent-state").resolve()


def test_new_layout_discovered_from_nested_directory(tmp_path: Path) -> None:
    """A nested caller resolves the new-layout project and its state root."""
    _write_new_layout(tmp_path)
    nested = tmp_path / "deep" / "inside"
    nested.mkdir(parents=True)

    context = load_project_context(nested)

    assert context.root == tmp_path.resolve()
    assert context.state_root == (tmp_path / ".asgs").resolve()
    assert context.manifest.project_name == "new-layout"


def test_new_layout_discovered_from_a_file_start(tmp_path: Path) -> None:
    """A file start searches upward from its containing directory."""
    _write_new_layout(tmp_path)
    nested_file = tmp_path / "deep" / "inside" / "record.yaml"
    nested_file.parent.mkdir(parents=True)
    nested_file.touch()

    context = load_project_context(nested_file)

    assert context.root == tmp_path.resolve()
    assert context.manifest_path == (tmp_path / ".asgs" / "config.yaml").resolve()


def test_new_layout_fallback_walks_past_an_empty_asgs_directory(
    tmp_path: Path,
) -> None:
    """An ``.asgs/`` without a config does not stop upward legacy discovery."""
    parent = tmp_path
    legacy_path = _write_legacy_layout(parent)
    nested = parent / "child"
    empty_asgs = nested / ".asgs"
    empty_asgs.mkdir(parents=True)

    context = load_project_context(empty_asgs)

    assert context.manifest_path == legacy_path.resolve()
    assert context.root == parent.resolve()


@pytest.mark.parametrize(
    "state_root",
    [
        "../outside",
        "..",
        "../../up",
        "/state",
        "C:/state",
        r"C:\\state",
        "C:state",
        r"state\records",
        r"state/records\legacy",
        "//server/share",
        r"\\server\share",
    ],
)
def test_new_layout_rejects_escaping_state_roots(tmp_path: Path, state_root: str) -> None:
    """New-layout manifests keep the portable, non-escaping state_root contract."""
    manifest_path = _write_new_layout(tmp_path)
    manifest_path.write_text(
        yaml.safe_dump({**_MANIFEST, "state_root": state_root}), encoding="utf-8"
    )

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Invalid ASGS project manifest."
    assert caught.value.details == {"manifest": str(manifest_path)}


@pytest.mark.parametrize(
    "data",
    [
        ["not", "a", "mapping"],
        {**_MANIFEST, "schema": "asgs-project/v2"},
        {**_MANIFEST, "project_id": "not-a-uuid"},
        {**_MANIFEST, "project_name": ""},
        {**_MANIFEST, "engine_version": "0.1"},
        {**_MANIFEST, "registry_revision": "1"},
        {**_MANIFEST, "registry_revision": 0},
        {**_MANIFEST, "unexpected": "field"},
    ],
)
def test_new_layout_rejects_invalid_manifest_data(tmp_path: Path, data: object) -> None:
    """Invalid new-layout manifests surface the stable invalid-project error."""
    manifest_path = _write_new_layout(tmp_path)
    manifest_path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Invalid ASGS project manifest."
    assert caught.value.details == {"manifest": str(manifest_path)}


def test_new_layout_missing_manifest_reports_the_start(tmp_path: Path) -> None:
    """Missing discovery in either layout keeps the stable domain error."""
    start = tmp_path / "without-project"
    start.mkdir()

    with pytest.raises(AsgsError) as caught:
        load_project_context(start)

    assert caught.value.code is ErrorCode.PROJECT_NOT_FOUND
    assert caught.value.details == {"start": str(start)}
