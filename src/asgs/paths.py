"""Portable paths stored relative to an ASGS project repository."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
import unicodedata

from asgs.errors import AsgsError, ErrorCode


_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
_WINDOWS_DEVICE_STEMS = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"{prefix}{suffix}" for prefix in ("com", "lpt") for suffix in "123456789¹²³"}
)
_WINDOWS_FORBIDDEN_CHARS = frozenset('<>:"|?*')

__all__ = [
    "normalize_repo_path",
    "portable_repo_path_collision_key",
    "resolve_repo_path",
]


def _invalid_repo_path(raw: object, operation: str) -> AsgsError:
    """Create the stable error exposed for every invalid stored path."""
    return AsgsError(
        ErrorCode.INVALID_REPO_PATH,
        "Invalid repository-relative path.",
        details={"path": raw if isinstance(raw, str) else repr(raw), "operation": operation},
    )


def _is_windows_device(segment: str) -> bool:
    """Return whether a segment's Win32 stem names a reserved device."""
    stem = segment.partition(".")[0].rstrip(" .")
    return stem.casefold() in _WINDOWS_DEVICE_STEMS


def _normalize_repo_path(raw: str, operation: str) -> str:
    """Validate raw path segments before any path class can normalize them."""
    if not isinstance(raw, str):
        raise _invalid_repo_path(raw, operation)

    portable = raw.replace("\\", "/")
    if "\x00" in raw or _WINDOWS_DRIVE.match(raw) or portable.startswith("/"):
        raise _invalid_repo_path(raw, operation)
    segments = portable.split("/")
    if any(part in {"", ".", ".."} for part in segments):
        raise _invalid_repo_path(raw, operation)
    if any(
        segment.endswith((" ", "."))
        or _is_windows_device(segment)
        or any(
            character in _WINDOWS_FORBIDDEN_CHARS or ord(character) < 32 for character in segment
        )
        for segment in segments
    ):
        raise _invalid_repo_path(raw, operation)

    path = PurePosixPath(portable)
    if path.is_absolute() or any(part in {".", ".."} for part in path.parts):
        raise _invalid_repo_path(raw, operation)
    return str(path)


def _resolve_path(path: Path, raw: str, operation: str) -> Path:
    """Resolve a filesystem path without leaking resolver implementation errors."""
    try:
        return path.resolve()
    except AsgsError:
        raise
    except OSError:
        raise _invalid_repo_path(raw, operation) from None
    except RuntimeError:
        raise _invalid_repo_path(raw, operation) from None


def normalize_repo_path(raw: str) -> str:
    """Return ``raw`` using the portable separator used for repository storage."""
    return _normalize_repo_path(raw, "normalize_repo_path")


def portable_repo_path_collision_key(repo_path: str) -> str:
    """Return the cross-platform identity key for one valid repository path."""
    normalized = normalize_repo_path(repo_path)
    return "/".join(
        unicodedata.normalize("NFC", segment).casefold() for segment in normalized.split("/")
    )


def resolve_repo_path(root: Path, raw: str) -> Path:
    """Resolve a portable repository-relative path beneath ``root``."""
    normalized = _normalize_repo_path(raw, "resolve_repo_path")
    resolved_root = _resolve_path(root, raw, "resolve_root")
    resolved_target = _resolve_path(resolved_root / normalized, raw, "resolve_target")
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError:
        raise _invalid_repo_path(raw, "verify_within_root") from None
    return resolved_target
