"""Frozen, segment-based path-rule grammar for core Plan and Task scopes."""

from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

from asgs.errors import AsgsError, ErrorCode


_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
_WINDOWS_DEVICE_STEMS = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"{prefix}{suffix}" for prefix in ("com", "lpt") for suffix in "123456789¹²³"}
)
_WINDOWS_FORBIDDEN_CHARS = frozenset('<>:"|?*')
_GLOB_METACHARACTERS = frozenset("*?[]")


def _invalid_path_rule(value: object) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REPO_PATH,
        "Invalid repository-relative path.",
        details={"path": value if type(value) is str else repr(value), "operation": "path_rule"},
    )


@dataclass(frozen=True)
class PathRule:
    """One literal, directory prefix, or the whole-repository ``**`` rule."""

    kind: str
    value: str

    def __post_init__(self) -> None:
        if self.kind not in {"literal", "prefix", "all"}:
            raise ValueError("path rule kind is unsupported")
        if type(self.value) is not str or not self.value:
            raise TypeError("path rule value must be a non-empty string")
        if self.kind == "all":
            if self.value != "**":
                raise ValueError("all path rules must use exactly **")
            return
        try:
            normalized = _normal_literal(self.value)
        except AsgsError as error:
            raise ValueError("path rule value must use canonical literal form") from error
        if normalized != self.value:
            raise ValueError("path rule value must use canonical literal form")


def _is_windows_device(segment: str) -> bool:
    stem = segment.partition(".")[0].rstrip(" .")
    return stem.casefold() in _WINDOWS_DEVICE_STEMS


def _normal_literal(value: object) -> str:
    if type(value) is not str or not value or "\\" in value or value.startswith("/"):
        raise _invalid_path_rule(value)
    if _WINDOWS_DRIVE.match(value) or "\x00" in value:
        raise _invalid_path_rule(value)
    segments = value.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise _invalid_path_rule(value)
    if any(
        segment.endswith((" ", "."))
        or _is_windows_device(segment)
        or any(
            character in _WINDOWS_FORBIDDEN_CHARS
            or character in _GLOB_METACHARACTERS
            or ord(character) < 32
            for character in segment
        )
        for segment in segments
    ):
        raise _invalid_path_rule(value)
    return "/".join(unicodedata.normalize("NFC", segment) for segment in segments)


def normalize_path_rule(value: object) -> PathRule:
    """Accept exactly literal, ``<literal-prefix>/**``, or ``**`` scope rules.

    The grammar is intentionally smaller than general globs.  It lets the
    validator prove segment boundaries (`src/**` never intersects `src2/**`)
    instead of making planning scope depend on shell-pattern behavior.
    """
    if value == "**":
        return PathRule("all", "**")
    if type(value) is not str:
        raise _invalid_path_rule(value)
    if value.endswith("/**"):
        prefix = _normal_literal(value[:-3])
        return PathRule("prefix", prefix)
    if "*" in value or "?" in value or "[" in value or "]" in value:
        raise _invalid_path_rule(value)
    return PathRule("literal", _normal_literal(value))


def _as_rule(value: PathRule | object) -> PathRule:
    return value if type(value) is PathRule else normalize_path_rule(value)


def _under(prefix: str, candidate: str) -> bool:
    return candidate == prefix or candidate.startswith(f"{prefix}/")


def path_rule_contains(container: PathRule | object, candidate: PathRule | object) -> bool:
    """Return true only if the container proves it includes every candidate path."""
    outer = _as_rule(container)
    inner = _as_rule(candidate)
    if outer.kind == "all":
        return True
    if inner.kind == "all":
        return False
    if outer.kind == "literal":
        return inner.kind == "literal" and outer.value == inner.value
    if inner.kind == "literal":
        return _under(outer.value, inner.value)
    return _under(outer.value, inner.value)


def path_rules_intersect(left: PathRule | object, right: PathRule | object) -> bool:
    """Return exact segment-based intersection for the frozen path-rule grammar."""
    first = _as_rule(left)
    second = _as_rule(right)
    if first.kind == "all" or second.kind == "all":
        return True
    if first.kind == "literal" and second.kind == "literal":
        return first.value == second.value
    if first.kind == "prefix" and second.kind == "prefix":
        return _under(first.value, second.value) or _under(second.value, first.value)
    if first.kind == "prefix":
        return _under(first.value, second.value)
    return _under(second.value, first.value)


__all__ = ["PathRule", "normalize_path_rule", "path_rule_contains", "path_rules_intersect"]
