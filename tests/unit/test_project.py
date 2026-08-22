"""Project manifest discovery contracts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import load_project_context


_MANIFEST: dict[str, Any] = {
    "schema": "asgs-project/v1",
    "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
    "project_name": "fixture",
    "state_root": ".agent-state",
    "engine_version": "0.1.0",
    "registry_revision": 1,
}
_PROJECT_MANIFEST = yaml.safe_dump(_MANIFEST).encode("utf-8")


def _write_manifest(root: Path) -> None:
    _write_manifest_data(root, _MANIFEST)


def _write_manifest_data(root: Path, data: object) -> Path:
    manifest_path = root / ".asgs.yaml"
    manifest_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return manifest_path


def test_parse_project_manifest_bytes_does_not_read_a_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snapshot parsing stays independent from filesystem paths."""
    from asgs.project import parse_project_manifest_bytes

    monkeypatch.setattr(Path, "read_bytes", lambda _self: pytest.fail("filesystem read"))

    manifest = parse_project_manifest_bytes(_PROJECT_MANIFEST, repo_path=".asgs.yaml")

    assert manifest.project_name == "fixture"


def test_parse_project_manifest_bytes_maps_malformed_yaml() -> None:
    """Invalid snapshot bytes keep the stable project error boundary."""
    from asgs.project import parse_project_manifest_bytes

    with pytest.raises(AsgsError) as raised:
        parse_project_manifest_bytes(b"project_id: [", repo_path=".asgs.yaml")

    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_load_project_context_wraps_manifest_read_bytes_permission_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The filesystem loader maps byte read failures without leaking OSErrors."""
    manifest_path = tmp_path / ".asgs.yaml"
    _write_manifest(tmp_path)

    def fail_read_bytes(self: Path) -> bytes:
        raise PermissionError("access denied")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Unable to load ASGS project manifest."
    assert caught.value.details == {
        "start": str(tmp_path),
        "manifest_path": str(manifest_path),
        "operation": "read_manifest",
    }


def test_load_project_context_discovers_a_parent_manifest_from_a_nested_directory(
    tmp_path: Path,
) -> None:
    """A nested caller resolves the committed project manifest and its state root."""
    _write_manifest(tmp_path)
    nested = tmp_path / "deep" / "inside"
    nested.mkdir(parents=True)

    context = load_project_context(nested)

    assert context.root == tmp_path.resolve()
    assert context.state_root == (tmp_path / ".agent-state").resolve()
    assert context.manifest.project_name == "fixture"


def test_load_project_context_discovers_from_a_file_start(tmp_path: Path) -> None:
    """A file start searches upward from its containing directory."""
    _write_manifest(tmp_path)
    nested_file = tmp_path / "deep" / "inside" / "record.yaml"
    nested_file.parent.mkdir(parents=True)
    nested_file.touch()

    context = load_project_context(nested_file)

    assert context.root == tmp_path.resolve()


def test_load_project_context_reports_a_missing_manifest_with_the_start(tmp_path: Path) -> None:
    """Missing project discovery exposes a stable, diagnosable domain error."""
    start = tmp_path / "without-project"
    start.mkdir()

    with pytest.raises(AsgsError) as caught:
        load_project_context(start)

    assert caught.value.code is ErrorCode.PROJECT_NOT_FOUND
    assert caught.value.details == {"start": str(start)}


def test_load_project_context_wraps_manifest_discovery_os_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Filesystem errors during discovery do not become raw implementation exceptions."""

    def fail_is_file(self: Path) -> bool:
        raise OSError("filesystem unavailable")

    monkeypatch.setattr(Path, "is_file", fail_is_file)

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Unable to load ASGS project manifest."
    assert caught.value.details == {"start": str(tmp_path), "operation": "discover_manifest"}


def test_load_project_context_wraps_start_resolution_runtime_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlink loop at the caller's start path stays inside the project boundary."""
    original_resolve = Path.resolve

    def fail_start_resolve(self: Path, strict: bool = False) -> Path:
        if self == tmp_path:
            raise RuntimeError("Symlink loop detected")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fail_start_resolve)

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Unable to load ASGS project manifest."
    assert caught.value.details == {"start": str(tmp_path), "operation": "discover_manifest"}


def test_load_project_context_wraps_state_root_resolution_runtime_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlink loop at the configured state root is a stable project load error."""
    manifest_path = tmp_path / ".asgs.yaml"
    _write_manifest(tmp_path)
    state_root = tmp_path / ".agent-state"
    original_resolve = Path.resolve

    def fail_state_root_resolve(self: Path, strict: bool = False) -> Path:
        if self == state_root:
            raise RuntimeError("Symlink loop detected")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fail_state_root_resolve)

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Unable to load ASGS project manifest."
    assert caught.value.details == {
        "start": str(tmp_path),
        "manifest_path": str(manifest_path),
        "operation": "resolve_state_root",
    }


def test_load_project_context_wraps_final_manifest_resolution_runtime_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The returned manifest path cannot leak a symlink-loop RuntimeError."""
    manifest_path = tmp_path / ".asgs.yaml"
    _write_manifest(tmp_path)
    original_resolve = Path.resolve

    def fail_manifest_resolve(self: Path, strict: bool = False) -> Path:
        if self == manifest_path:
            raise RuntimeError("Symlink loop detected")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fail_manifest_resolve)

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Unable to load ASGS project manifest."
    assert caught.value.details == {
        "start": str(tmp_path),
        "manifest_path": str(manifest_path),
        "operation": "resolve_manifest_path",
    }


@pytest.mark.parametrize(
    "state_root",
    [
        "",
        "../outside",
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
def test_load_project_context_rejects_nonportable_state_roots(
    tmp_path: Path, state_root: str
) -> None:
    """State roots must remain portable, relative paths inside the project."""
    manifest_path = _write_manifest_data(tmp_path, {**_MANIFEST, "state_root": state_root})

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
        {**_MANIFEST, "project_name": "x" * 101},
        {**_MANIFEST, "engine_version": "0.1"},
        {**_MANIFEST, "registry_revision": "1"},
        {**_MANIFEST, "registry_revision": True},
        {**_MANIFEST, "registry_revision": 0},
        {**_MANIFEST, "unexpected": "field"},
    ],
)
def test_load_project_context_rejects_invalid_manifest_data(tmp_path: Path, data: object) -> None:
    """Schema, field types, and unknown fields are all rejected as invalid projects."""
    manifest_path = _write_manifest_data(tmp_path, data)

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Invalid ASGS project manifest."
    assert caught.value.details == {"manifest": str(manifest_path)}


@pytest.mark.parametrize(
    ("field", "value"),
    [("state_root", b".agent-state"), ("project_name", b"fixture")],
)
def test_load_project_context_rejects_binary_values_for_string_fields(
    tmp_path: Path, field: str, value: bytes
) -> None:
    """YAML binary tags are not silently coerced into manifest strings."""
    manifest_path = _write_manifest_data(tmp_path, {**_MANIFEST, field: value})

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Invalid ASGS project manifest."
    assert caught.value.details == {"manifest": str(manifest_path)}


@pytest.mark.parametrize("content", [b"state_root: [unclosed", b"\xff"])
def test_load_project_context_wraps_yaml_and_unicode_failures(
    tmp_path: Path, content: bytes
) -> None:
    """Parser and Unicode errors do not escape the ASGS project error boundary."""
    manifest_path = tmp_path / ".asgs.yaml"
    manifest_path.write_bytes(content)

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Invalid ASGS project manifest."
    assert caught.value.details == {"manifest": str(manifest_path)}


def test_load_project_context_rejects_duplicate_manifest_keys(tmp_path: Path) -> None:
    """A manifest with a repeated mapping key fails loudly instead of last-wins."""
    manifest_path = tmp_path / ".asgs.yaml"
    manifest_path.write_text(
        "schema: asgs-project/v1\n"
        "schema: asgs-project/v1\n"
        "project_id: 3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517\n"
        "project_name: fixture\n"
        "state_root: .agent-state\n"
        "engine_version: 0.1.0\n"
        "registry_revision: 1\n",
        encoding="utf-8",
    )

    with pytest.raises(AsgsError) as caught:
        load_project_context(tmp_path)

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert str(caught.value) == "Invalid ASGS project manifest."
    assert caught.value.details == {"manifest": str(manifest_path)}
