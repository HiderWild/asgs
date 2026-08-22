"""Repository-relative path contracts."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.paths import (
    normalize_repo_path,
    portable_repo_path_collision_key,
    resolve_repo_path,
)


def _create_directory_link(link: Path, target: Path) -> None:
    """Create the available directory-link type, or report the OS restriction."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError) as symlink_error:
        if sys.platform != "win32":
            pytest.skip(f"directory symlinks are unavailable: {symlink_error}")

        junction = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=False,
            capture_output=True,
            text=True,
        )
        if junction.returncode != 0:
            pytest.skip(
                "directory links are unavailable: "
                f"symlink={symlink_error}; junction={junction.stderr.strip()}"
            )


def test_normalize_repo_path_converts_windows_separators_to_portable_posix() -> None:
    """Storage paths always use portable POSIX separators."""
    assert normalize_repo_path(r"docs\spec.md") == "docs/spec.md"
    assert normalize_repo_path("docs/spec.md") == "docs/spec.md"


def test_resolve_repo_path_returns_a_safe_nonexistent_target_inside_the_root(
    tmp_path: Path,
) -> None:
    """A target need not exist before callers can safely create it."""
    target = resolve_repo_path(tmp_path, "docs/spec.md")

    assert target == (tmp_path / "docs" / "spec.md").resolve()


@pytest.mark.parametrize(
    "raw",
    [
        "C:/repo/file.py",
        r"C:\repo\file.py",
        "C:file.py",
        "//server/share/file",
        r"\\server\share\file",
        "/etc/passwd",
        "../escape",
        "a/../escape",
        "",
        "contains\x00nul",
        ".",
        "./a",
        "a/./b",
    ],
)
def test_normalize_repo_path_rejects_noncanonical_or_escaping_input(raw: str) -> None:
    """Untrusted storage paths must already be portable and root-contained."""
    with pytest.raises(AsgsError) as caught:
        normalize_repo_path(raw)

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert str(caught.value) == "Invalid repository-relative path."
    assert caught.value.details == {"path": raw, "operation": "normalize_repo_path"}


@pytest.mark.parametrize(
    "raw",
    [
        "docs/file:stream",
        "docs/file<name",
        "docs/file>name",
        'docs/file"name',
        "docs/file|name",
        "docs/file?name",
        "docs/file*name",
        "docs/file ",
        "docs/file.",
        "docs/CON",
        "docs/con.txt",
        "NUL",
        "aux.md",
        "COM1/log",
        "LPT9.txt",
        "docs/control\x01char",
        "docs/control\x1fchar",
    ],
)
def test_normalize_repo_path_rejects_nonportable_windows_segments(raw: str) -> None:
    """Stored paths remain usable on Windows regardless of the current host OS."""
    with pytest.raises(AsgsError) as caught:
        normalize_repo_path(raw)

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert caught.value.details == {"path": raw, "operation": "normalize_repo_path"}


def test_normalize_repo_path_preserves_valid_unicode_segments() -> None:
    """Portability rules do not restrict ordinary Unicode names."""
    assert normalize_repo_path("文档/规范.md") == "文档/规范.md"


def test_portable_collision_key_normalizes_unicode_and_case_per_segment() -> None:
    """Portable path identity catches cross-platform aliases without changing display paths."""
    composed = ".agent-state/records/Café/PLAN.yaml"
    decomposed = ".agent-state/records/Cafe\u0301/plan.yaml"

    assert portable_repo_path_collision_key(composed) == portable_repo_path_collision_key(
        decomposed
    )
    assert normalize_repo_path(composed) == composed
    assert normalize_repo_path(decomposed) == decomposed


@pytest.mark.parametrize("raw", ["docs/file.", "docs/file ", "docs/CON", "docs/con.txt"])
def test_portable_collision_key_reuses_windows_path_safety(raw: str) -> None:
    """Unsafe Win32 aliases are invalid paths, not ordinary collision-key inputs."""
    with pytest.raises(AsgsError) as caught:
        portable_repo_path_collision_key(raw)

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH


@pytest.mark.parametrize(
    "raw",
    [
        "docs/CONIN$",
        "docs/CONOUT$",
        "docs/COM¹",
        "docs/COM².txt",
        "docs/LPT³",
        "docs/CON .txt",
        "docs/conin$.log",
    ],
)
def test_normalize_repo_path_rejects_extended_windows_device_stems(raw: str) -> None:
    """Win32 device aliases include console names and superscript-numbered ports."""
    with pytest.raises(AsgsError) as caught:
        normalize_repo_path(raw)

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert caught.value.details == {"path": raw, "operation": "normalize_repo_path"}


@pytest.mark.parametrize("raw", ["docs/cost$.md", "docs/revision¹.md"])
def test_normalize_repo_path_preserves_nondevice_dollar_and_superscript_names(raw: str) -> None:
    """Device guards do not reject ordinary dollar signs or superscript Unicode."""
    assert normalize_repo_path(raw) == raw


def test_normalize_repo_path_wraps_non_string_input_in_the_domain_error() -> None:
    """An accidental runtime value does not leak a confusing attribute error."""
    with pytest.raises(AsgsError) as caught:
        normalize_repo_path(None)  # type: ignore[arg-type]

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert caught.value.details == {"path": "None", "operation": "normalize_repo_path"}


def test_resolve_repo_path_reports_invalid_raw_paths_at_the_resolve_boundary(
    tmp_path: Path,
) -> None:
    """The resolving API reports its own operation for invalid caller input."""
    with pytest.raises(AsgsError) as caught:
        resolve_repo_path(tmp_path, "../escape")

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert str(caught.value) == "Invalid repository-relative path."
    assert caught.value.details == {"path": "../escape", "operation": "resolve_repo_path"}


def test_resolve_repo_path_rejects_a_directory_link_that_escapes_the_root(tmp_path: Path) -> None:
    """Lexically valid paths cannot escape through a symlink or Windows junction."""
    root = tmp_path / "root"
    external = tmp_path / "external"
    root.mkdir()
    external.mkdir()
    _create_directory_link(root / "link", external)

    with pytest.raises(AsgsError) as caught:
        resolve_repo_path(root, "link/file.md")

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert str(caught.value) == "Invalid repository-relative path."
    assert caught.value.details == {"path": "link/file.md", "operation": "verify_within_root"}


def test_resolve_repo_path_wraps_root_resolution_os_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Filesystem failures while resolving the repository root stay domain errors."""
    original_resolve = Path.resolve

    def fail_root_resolve(self: Path, strict: bool = False) -> Path:
        if self == tmp_path:
            raise OSError("filesystem unavailable")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fail_root_resolve)

    with pytest.raises(AsgsError) as caught:
        resolve_repo_path(tmp_path, "docs/spec.md")

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert caught.value.details == {"path": "docs/spec.md", "operation": "resolve_root"}


def test_resolve_repo_path_wraps_target_resolution_runtime_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolver runtime failures do not depend on a platform-specific message."""
    root = tmp_path / "root"
    root.mkdir()
    target = root / "docs" / "spec.md"
    original_resolve = Path.resolve

    def fail_target_resolve(self: Path, strict: bool = False) -> Path:
        if self == target:
            raise RuntimeError("resolver failed")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fail_target_resolve)

    with pytest.raises(AsgsError) as caught:
        resolve_repo_path(root, "docs/spec.md")

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert caught.value.details == {"path": "docs/spec.md", "operation": "resolve_target"}


def test_resolve_repo_path_does_not_rewrap_an_existing_asgs_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Domain errors keep their original code and details across this boundary."""
    expected = AsgsError(ErrorCode.INVALID_RECORD, "A prior domain failure.")

    def fail_root_resolve(self: Path, strict: bool = False) -> Path:
        if self == tmp_path:
            raise expected
        return self

    monkeypatch.setattr(Path, "resolve", fail_root_resolve)

    with pytest.raises(AsgsError) as caught:
        resolve_repo_path(tmp_path, "docs/spec.md")

    assert caught.value is expected
