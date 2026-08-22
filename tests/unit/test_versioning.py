"""Runtime and project engine-version compatibility contracts."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.versioning import assert_v2_engine_compatible, runtime_version
import asgs.versioning as versioning


def test_runtime_version_reads_the_asgs_distribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime version comes from installed ASGS distribution metadata."""
    requested_distributions: list[str] = []

    def distribution_version(distribution: str) -> str:
        requested_distributions.append(distribution)
        return "0.2.0"

    monkeypatch.setattr(versioning.metadata, "version", distribution_version)

    assert runtime_version() == "0.2.0"
    assert requested_distributions == ["asgs"]


def test_runtime_version_rejects_a_missing_distribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing distribution metadata is a stable domain failure, never a placeholder."""

    def distribution_version(_distribution: str) -> str:
        raise PackageNotFoundError

    monkeypatch.setattr(versioning.metadata, "version", distribution_version)

    with pytest.raises(AsgsError) as captured:
        runtime_version()

    assert captured.value.code is ErrorCode.VERSION_UNAVAILABLE
    assert captured.value.details == {"distribution": "asgs"}


@pytest.mark.parametrize(
    "installed_version",
    ["0.2", "0.2.0-dev", "v0.2.0", "00.2.0", "0.02.0", "0.2.00"],
)
def test_runtime_version_rejects_noncanonical_semver(
    monkeypatch: pytest.MonkeyPatch, installed_version: str
) -> None:
    """Only canonical three-component SemVer is a valid runtime version."""
    monkeypatch.setattr(versioning.metadata, "version", lambda _distribution: installed_version)

    with pytest.raises(AsgsError) as captured:
        runtime_version()

    assert captured.value.code is ErrorCode.VERSION_UNAVAILABLE
    assert captured.value.details == {
        "distribution": "asgs",
        "version": installed_version,
    }


def test_v2_engine_compatibility_accepts_an_equal_project_and_runtime() -> None:
    """A project and runtime at the same V2 release are compatible."""
    assert assert_v2_engine_compatible("0.2.0", "0.2.0") is None


def test_v2_engine_compatibility_accepts_an_older_project_patch() -> None:
    """A project may trail a runtime within an otherwise identical V2 series."""
    assert assert_v2_engine_compatible("0.2.0", "0.2.1") is None


@pytest.mark.parametrize(
    ("project_version", "runtime_asgs_version"),
    [
        ("0.2", "0.2.0"),
        ("0.2.0", "0.2"),
        ("0.2.0-dev", "0.2.0"),
        ("0.2.0", "0.2.0-dev"),
        ("v0.2.0", "0.2.0"),
        ("0.2.0", "v0.2.0"),
        ("00.2.0", "0.2.0"),
        ("0.2.0", "00.2.0"),
        ("0.02.0", "0.2.0"),
        ("0.2.0", "0.02.0"),
        ("0.2.00", "0.2.0"),
        ("0.2.0", "0.2.00"),
    ],
)
def test_v2_engine_compatibility_rejects_noncanonical_semver(
    project_version: str, runtime_asgs_version: str
) -> None:
    """Both inputs must use canonical three-component SemVer."""
    with pytest.raises(AsgsError) as captured:
        assert_v2_engine_compatible(project_version, runtime_asgs_version)

    assert captured.value.code is ErrorCode.ENGINE_VERSION_UNSUPPORTED
    assert captured.value.details == {
        "project_engine_version": project_version,
        "runtime_asgs_version": runtime_asgs_version,
    }


@pytest.mark.parametrize("project_version", ["0.2.1", "0.1.9", "0.3.0", "1.0.0"])
def test_v2_engine_compatibility_rejects_the_release_matrix(project_version: str) -> None:
    """Only the compatible 0.2.0 project engine is accepted by the 0.2.0 runtime."""
    with pytest.raises(AsgsError) as captured:
        assert_v2_engine_compatible(project_version, "0.2.0")

    assert captured.value.code is ErrorCode.ENGINE_VERSION_UNSUPPORTED
    assert captured.value.details == {
        "project_engine_version": project_version,
        "runtime_asgs_version": "0.2.0",
    }
