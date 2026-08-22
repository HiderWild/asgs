"""Runtime and project engine-version compatibility boundaries."""

from __future__ import annotations

import re
from importlib import metadata

from asgs.errors import AsgsError, ErrorCode

__all__ = ["assert_v2_engine_compatible", "runtime_version"]

_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def _parse_semver(value: str) -> tuple[int, int, int] | None:
    """Return a canonical three-component semantic version when valid."""
    match = _SEMVER.fullmatch(value)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def runtime_version() -> str:
    """Return the installed ASGS distribution version when it is canonical SemVer."""
    try:
        version = metadata.version("asgs")
    except metadata.PackageNotFoundError:
        raise AsgsError(
            ErrorCode.VERSION_UNAVAILABLE,
            "Installed ASGS distribution version is unavailable.",
            details={"distribution": "asgs"},
        ) from None
    if _parse_semver(version) is None:
        raise AsgsError(
            ErrorCode.VERSION_UNAVAILABLE,
            "Installed ASGS distribution version is not canonical SemVer.",
            details={"distribution": "asgs", "version": version},
        )
    return version


def assert_v2_engine_compatible(project: str, runtime: str) -> None:
    """Raise when a project engine cannot be read by the supplied V2 runtime."""
    project_semver = _parse_semver(project)
    runtime_semver = _parse_semver(runtime)
    compatible = (
        project_semver is not None
        and runtime_semver is not None
        and project_semver[:2] == runtime_semver[:2]
        and project_semver[2] <= runtime_semver[2]
    )
    if not compatible:
        raise AsgsError(
            ErrorCode.ENGINE_VERSION_UNSUPPORTED,
            "Project engine version is not supported by this ASGS runtime.",
            details={
                "project_engine_version": project,
                "runtime_asgs_version": runtime,
            },
        )
