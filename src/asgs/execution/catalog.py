"""Project test catalog resolution: TestBinding -> real repository test files.

``resolve_binding`` maps one TestBinding record to the real repository test
files: every declared path is run through the frozen ``normalize_path_rule``
grammar and checked against the project root, existing paths become
``paths`` and everything else becomes ``missing_paths``.  The resulting
``ResolvedBinding`` carries an executability judgment per ``test_method``
(manual/hybrid and missing paths are never auto-executable) and feeds
``catalog_digest``, the stable "execution path fingerprint" that later
becomes ``TestEvidence.tested_paths_digest``.

This slice resolves literal paths only.  Glob/prefix rules (``tests/**``,
``**``) are recorded as missing (the thin project-side catalog adapter
contract is a follow-up), and invalid rules (parent traversal, absolute
paths, Windows device names) are rejected with the existing
``normalize_path_rule`` semantics.  Resolution is strictly read-only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from asgs.core_records.path_rules import normalize_path_rule
from asgs.project import ProjectContext
from asgs.records import LoadedRecord
from asgs.transactions.hashing import semantic_hash

_MANUAL_METHODS = frozenset({"manual", "hybrid"})
_AUTO_EXECUTABLE_METHODS = frozenset({"script", "framework_test", "binary"})


@dataclass(frozen=True)
class ResolvedBinding:
    """One TestBinding resolved against the real repository tree."""

    binding_id: str
    test_case_id: str
    test_method: str  # one of the five test_method enum values
    runner_id: str | None  # pytest / playwright / None (script/binary/manual)
    paths: tuple[str, ...]  # normalized, existing repository paths (root-relative)
    missing_paths: tuple[str, ...]
    selector: str | None
    native_test_id: str | None
    build_command_id: str | None
    evidence_kinds: tuple[str, ...]
    executable: bool  # manual/hybrid or missing paths -> False
    reason: str | None  # why not executable (manual_only / paths_missing / ...)


def _optional_text(data: Mapping[str, object], field: str) -> str | None:
    value = data.get(field)
    if value is None:
        return None
    if type(value) is not str:
        raise ValueError(f"TestBinding.{field} must be text")
    return value


def _text_list(data: Mapping[str, object], field: str) -> tuple[str, ...]:
    values = data.get(field, ())
    # LoadedRecord data is deep-frozen, so a declared YAML list arrives as a tuple.
    if not isinstance(values, (list, tuple)) or any(type(value) is not str for value in values):
        raise ValueError(f"TestBinding.{field} must be a list of text")
    return tuple(values)


def _resolve_paths(
    data: Mapping[str, object], root: Path
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    resolved: list[str] = []
    missing: list[str] = []
    for value in _text_list(data, "paths"):
        rule = normalize_path_rule(value)  # raises AsgsError for invalid rules
        if rule.kind != "literal":
            # Glob/prefix rules cannot map to one concrete file this slice;
            # keep the declared canonical text as the missing entry.
            missing.append(value)
            continue
        if (root / rule.value).exists():
            resolved.append(rule.value)
        else:
            missing.append(rule.value)
    return tuple(resolved), tuple(missing)


def _executability(
    test_method: str, paths: tuple[str, ...], missing_paths: tuple[str, ...]
) -> tuple[bool, str | None]:
    if test_method in _MANUAL_METHODS:
        return False, "manual_only"
    if test_method not in _AUTO_EXECUTABLE_METHODS:
        return False, "unknown_test_method"
    if not paths or missing_paths:
        return False, "paths_missing"
    return True, None


def resolve_binding(binding: LoadedRecord, context: ProjectContext) -> ResolvedBinding:
    """Resolve one TestBinding record against the real project tree."""
    if binding.type != "TestBinding":
        raise TypeError(f"resolve_binding requires a TestBinding record, got {binding.type!r}")
    data = binding.data
    test_case_id = _optional_text(data, "test_case_id")
    if not test_case_id:
        raise ValueError("TestBinding.test_case_id must be a non-empty string")
    test_method = _optional_text(data, "test_method")
    if not test_method:
        raise ValueError("TestBinding.test_method must be a non-empty string")
    paths, missing_paths = _resolve_paths(data, context.root)
    executable, reason = _executability(test_method, paths, missing_paths)
    return ResolvedBinding(
        binding_id=binding.record_id,
        test_case_id=test_case_id,
        test_method=test_method,
        runner_id=_optional_text(data, "runner_id"),
        paths=paths,
        missing_paths=missing_paths,
        selector=_optional_text(data, "selector"),
        native_test_id=_optional_text(data, "native_test_id"),
        build_command_id=_optional_text(data, "build_command_id"),
        evidence_kinds=_text_list(data, "produces_evidence_kinds"),
        executable=executable,
        reason=reason,
    )


def catalog_digest(resolved: ResolvedBinding) -> str:
    """Return the stable execution-path fingerprint for a resolved binding.

    Covers the binding identity, test method, sorted resolved paths, and the
    execution-shaping optional fields.  Missing paths are intentionally not
    part of the fingerprint: only the inputs that would actually be executed
    are pinned.
    """
    return semantic_hash(
        {
            "binding_id": resolved.binding_id,
            "test_method": resolved.test_method,
            "paths": sorted(resolved.paths),
            "selector": resolved.selector,
            "native_test_id": resolved.native_test_id,
            "build_command_id": resolved.build_command_id,
        }
    )


__all__ = ["ResolvedBinding", "catalog_digest", "resolve_binding"]
