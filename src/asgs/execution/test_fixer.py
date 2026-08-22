"""Eight-step analysis of missing test bindings (Task 2 of the TestFixer loop).

``analyze_test_binding`` runs the fixed eight checks of spec §10.5 in order —
path normalization, unique case matching, catalog lookup, staged/worktree
rename detection, bounded history archaeology, generated-file build rules,
related-test candidates and the native-creation suggestion — over every
missing path of one committed TestBinding, and reduces the findings to one of
the five classifications (likely_unimplemented / history_incomplete /
repository_incomplete / generated_artifact_unavailable / ambiguous) or
``None`` when the binding is executable or mechanically fixable.

Fixed readings (plan §11): the repository gate (sparse checkout /
uninitialized submodules / missing LFS objects) beats the history gate
(shallow clone / bounded history query), which beats the build-rule
classification, which beats the complete negation, which beats ambiguity.
``remote_refs_present`` is recorded as a bound value but does not gate: a
plain local repository's own history is complete, so only ``shallow`` and a
bounded query block the "never implemented" claim.  A mechanical hit (steps
1/2/4/5) always wins — the five classifications describe only "not found"
terminal states — and per plan §2.4 the proposal modification is that single
first mechanical hit: candidates are listed only when no mechanical hit
exists, because ``test_fix_apply`` rejects any proposal carrying a
non-applicable modification.  Every step nevertheless keeps its own finding
in ``step_findings``.  Without the §10.7 catalog adapter, step 3 is the
built-in catalog query and ``catalog_relocation`` is always a candidate
(U2); restoring history content or creating a native test (U3) are
candidates too, never auto-applied.

Analysis is strictly read-only: every probe is a git subprocess read and no
byte is written.  A binding that does not exist is refused with the same
``INVALID_RECORD``/``binding_missing`` shape as the execution service; a
binding whose path rules fail to parse (backslash separators, parent
traversal) is analyzed from its declared paths so step 1 can repair them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head
from asgs.errors import AsgsError, ErrorCode
from asgs.execution.catalog import ResolvedBinding, catalog_digest, resolve_binding
from asgs.execution.classification import BINDING_MISSING_FAILURE_CLASS
from asgs.execution.git_probe import (
    HistoryScope,
    blob_exists_in_history,
    case_unique_match,
    history_archaeology,
    history_scope,
    index_digest,
    index_entries,
    normalize_to_tree,
    staged_rename,
    worktree_fingerprint,
)
from asgs.project import ProjectContext
from asgs.records import LoadedRecord
from asgs.transactions.locking import record_revision

LIKELY_UNIMPLEMENTED = "likely_unimplemented"
HISTORY_INCOMPLETE = "history_incomplete"
REPOSITORY_INCOMPLETE = "repository_incomplete"
GENERATED_ARTIFACT_UNAVAILABLE = "generated_artifact_unavailable"
AMBIGUOUS = "ambiguous"

ModificationKind = Literal[
    "path_normalize",
    "case_match",
    "relocation",
    "catalog_relocation",
    "build_generated",
    "related_candidate",
    "creation",
]
FindingKind = Literal["mechanical", "candidate", "miss"]

_RELATED_LIMIT = 20


@dataclass(frozen=True)
class Modification:
    """One proposed change to the binding record (mechanical or descriptive)."""

    kind: ModificationKind
    auto_applicable: bool
    binding_delta: Mapping[str, object]  # mechanical: target field values; candidate: descriptive
    detail: str


@dataclass(frozen=True)
class StepFinding:
    """The outcome of one of the eight fixed checks."""

    step: int  # 1..8
    kind: FindingKind
    modification: Modification | None
    detail: str


@dataclass(frozen=True)
class TestFixAnalysis:
    """The full deterministic analysis of one binding (no persistence)."""

    binding_id: str
    binding_revision: int  # record revision at analysis time — apply's expected_revision (plan §5)
    resolved: bool  # executable -> True (no classification, no proposal)
    classification: str | None  # one of the five; None for resolved/fixable
    modifications: tuple[Modification, ...]  # first mechanical hit, or candidates in step order
    step_findings: tuple[StepFinding, ...]
    source_commit: str  # git_head
    index_tree_or_digest: str  # index_digest
    worktree_fingerprint: str  # worktree_fingerprint
    catalog_adapter_id: str | None  # always None (no §10.7 adapter)
    catalog_adapter_version: str | None  # always None
    catalog_digest: str  # execution-path fingerprint of the resolution
    history_scope: HistoryScope


@dataclass
class _Flags:
    """Internal step outcome flags collected while the eight steps run."""

    bounded: bool = False
    build_generated: bool = False


def _refuse(binding_id: str) -> AsgsError:
    """One stable preflight refusal: a missing binding is never analyzed."""
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "TestBinding cannot be analyzed.",
        details={
            "binding_id": binding_id,
            "reason": "binding_missing",
            "failure_class": BINDING_MISSING_FAILURE_CLASS,
        },
    )


def _basename(path: str) -> str:
    """Git-separator basename: the final segment of a tree-form path."""
    return path.replace("\\", "/").rstrip("/").split("/")[-1]


def _stem(path: str) -> str:
    """Basename without its final extension (``a.py`` -> ``a``)."""
    base = _basename(path)
    return base.rpartition(".")[0] if "." in base else base


def _dirname(path: str) -> str:
    """Git-separator dirname: everything before the final segment, or ""."""
    normalized = path.replace("\\", "/").rstrip("/")
    slash = normalized.rfind("/")
    return normalized[:slash] if slash >= 0 else ""


def _paths_delta(
    declared_paths: tuple[str, ...], replacements: Mapping[str, str]
) -> Mapping[str, object]:
    """Complete target paths list: every declared path, replacements applied."""
    return {"paths": [replacements.get(path, path) for path in declared_paths]}


def _optional_text(data: Mapping[str, object], field: str) -> str | None:
    """Read one optional text field from stored record data."""
    value = data.get(field)
    return value if type(value) is str else None


def _declared_resolution(binding: LoadedRecord) -> ResolvedBinding:
    """Declared-path view for bindings whose path rules fail to parse.

    ``resolve_binding`` raises on non-canonical rules (backslash separators,
    parent traversal); the eight steps are exactly the place that repairs
    such paths, so the declared form is re-read directly from the record.
    """
    data = binding.data
    paths_value = data.get("paths")
    if not isinstance(paths_value, (list, tuple)) or any(
        type(value) is not str for value in paths_value
    ):
        raise ValueError("TestBinding.paths must be a list of text")
    paths = tuple(paths_value)

    def optional(field: str) -> str | None:
        value = data.get(field)
        return value if type(value) is str else None

    return ResolvedBinding(
        binding_id=binding.record_id,
        test_case_id=optional("test_case_id") or "",
        test_method=optional("test_method") or "",
        runner_id=optional("runner_id"),
        paths=(),
        missing_paths=paths,
        selector=optional("selector"),
        native_test_id=optional("native_test_id"),
        build_command_id=optional("build_command_id"),
        evidence_kinds=(),
        executable=False,
        reason="paths_missing",
    )


def _step_normalize(
    context: ProjectContext, declared_paths: tuple[str, ...], missing: tuple[str, ...]
) -> StepFinding:
    """Step 1: path normalization to the tree form (mechanical)."""
    replacements: dict[str, str] = {}
    for path in missing:
        canonical = normalize_to_tree(context, path)
        if canonical is not None and canonical != path:
            replacements[path] = canonical
    if not replacements:
        return StepFinding(1, "miss", None, "no index path is the tree form of a declared path")
    detail = "; ".join(f"{source} -> {target}" for source, target in replacements.items())
    modification = Modification(
        "path_normalize", True, _paths_delta(declared_paths, replacements), detail
    )
    return StepFinding(1, "mechanical", modification, detail)


def _step_case(
    context: ProjectContext, declared_paths: tuple[str, ...], missing: tuple[str, ...]
) -> StepFinding:
    """Step 2: unique case matching (mechanical) vs. ambiguous variants."""
    replacements: dict[str, str] = {}
    ambiguous: dict[str, tuple[str, ...]] = {}
    for path in missing:
        variants = case_unique_match(context, path)
        if len(variants) == 1:
            replacements[path] = variants[0]
        elif variants:
            ambiguous[path] = variants
    if replacements:
        detail = "; ".join(f"{source} -> {target}" for source, target in replacements.items())
        if ambiguous:
            detail += "; ambiguous: " + "; ".join(
                f"{path} in {', '.join(variants)}" for path, variants in ambiguous.items()
            )
        modification = Modification(
            "case_match", True, _paths_delta(declared_paths, replacements), detail
        )
        return StepFinding(2, "mechanical", modification, detail)
    if ambiguous:
        detail = "; ".join(
            f"{path} has {len(variants)} case variants: {', '.join(variants)}"
            for path, variants in ambiguous.items()
        )
        return StepFinding(2, "candidate", None, detail)
    return StepFinding(2, "miss", None, "no index path differs from a declared path in case only")


def _catalog_search_paths(
    context: ProjectContext, opened: AsgsApplication, binding_id: str
) -> set[str]:
    """Other bindings' declared paths plus every index path (step 3 search space)."""
    search: set[str] = set()
    for record in opened.records.by_id.values():
        if record.type != "TestBinding" or record.record_id == binding_id:
            continue
        try:
            other = resolve_binding(record, context)
            search.update(other.paths)
            search.update(other.missing_paths)
        except AsgsError:
            declared = record.data.get("paths")
            if isinstance(declared, (list, tuple)):
                search.update(value for value in declared if type(value) is str)
    search.update(entry.path for entry in index_entries(context))
    return search


def _step_catalog(
    context: ProjectContext,
    opened: AsgsApplication,
    binding_id: str,
    missing: tuple[str, ...],
    native_test_id: str | None,
    selector: str | None,
) -> StepFinding:
    """Step 3: built-in catalog query (no §10.7 adapter, so always a candidate)."""
    search = _catalog_search_paths(context, opened, binding_id)
    keys: list[tuple[str, str]] = [(f"path {path}", _basename(path)) for path in missing]
    if native_test_id:
        keys.append(("native_test_id", native_test_id))
    if selector:
        keys.append(("selector", selector))
    matches: dict[str, list[str]] = {}
    for key_label, key in keys:
        for candidate in sorted(search):
            if key == candidate or key == _basename(candidate) or key == _stem(candidate):
                matches.setdefault(f"{key_label}={key}", []).append(candidate)
    if not matches:
        return StepFinding(
            3, "miss", None, "no catalog binding or index file matches the missing names"
        )
    detail = "; ".join(f"{label} -> {', '.join(paths)}" for label, paths in matches.items())
    modification = Modification(
        "catalog_relocation",
        False,
        {"matches": {label: paths for label, paths in matches.items()}},
        detail,
    )
    return StepFinding(3, "candidate", modification, detail)


def _step_rename(
    context: ProjectContext, declared_paths: tuple[str, ...], missing: tuple[str, ...]
) -> StepFinding:
    """Step 4: staged/worktree rename detection (exact blob -> mechanical)."""
    blobs = {entry.path: entry.blob_digest for entry in index_entries(context)}
    replacements: dict[str, str] = {}
    ambiguous: dict[str, tuple[str, ...]] = {}
    inexact: dict[str, tuple[str, ...]] = {}
    for path in missing:
        targets = staged_rename(context, path)
        if not targets:
            continue
        exact = [
            target
            for target in targets
            # Untracked-leg targets are exact by construction (hash equality
            # with the missing path's index blob); index targets are exact
            # only when their content existed under the missing path.
            if blobs.get(target) is None or blob_exists_in_history(context, path, blobs[target])
        ]
        similar = [target for target in targets if target not in exact]
        if len(exact) == 1:
            replacements[path] = exact[0]
        elif exact:
            ambiguous[path] = tuple(exact)
        elif similar:
            inexact[path] = tuple(similar)
    if replacements:
        detail = "; ".join(f"{source} -> {target}" for source, target in replacements.items())
        if ambiguous or inexact:
            detail += "; not unique or content changed: " + "; ".join(
                [f"{p} -> {t}" for p, t in ambiguous.items()]
                + [f"{p} -> {t}" for p, t in inexact.items()]
            )
        modification = Modification(
            "relocation", True, _paths_delta(declared_paths, replacements), detail
        )
        return StepFinding(4, "mechanical", modification, detail)
    if ambiguous or inexact:
        candidate_targets = {
            target for group in (*ambiguous.values(), *inexact.values()) for target in group
        }
        detail = "; ".join(
            [f"{p} -> {t}" for p, t in ambiguous.items()]
            + [f"{p} similar -> {t}" for p, t in inexact.items()]
        )
        modification = Modification(
            "relocation",
            False,
            {
                "targets": sorted(candidate_targets),
                "reason": "rename target not unique or content changed",
            },
            detail,
        )
        return StepFinding(4, "candidate", modification, detail)
    return StepFinding(4, "miss", None, "no staged or worktree rename names a missing path")


def _step_history(
    context: ProjectContext,
    declared_paths: tuple[str, ...],
    missing: tuple[str, ...],
    flags: _Flags,
) -> StepFinding:
    """Step 5: bounded history archaeology (exact unique rename -> mechanical)."""
    blobs = {entry.path: entry.blob_digest for entry in index_entries(context)}
    replacements: dict[str, str] = {}
    ambiguous: dict[str, tuple[str, ...]] = {}
    inexact: dict[str, tuple[str, ...]] = {}
    restorable: list[str] = []
    deletions: list[str] = []
    for path in missing:
        finding = history_archaeology(context, path)
        flags.bounded = flags.bounded or finding.bounded
        if finding.renamed_to:
            exact = [
                target
                for target in finding.renamed_to
                if blob_exists_in_history(context, path, blobs.get(target, ""))
            ]
            if len(finding.renamed_to) == 1 and exact == [finding.renamed_to[0]]:
                replacements[path] = finding.renamed_to[0]
            elif exact:
                ambiguous[path] = tuple(exact)
            else:
                inexact[path] = finding.renamed_to
        elif finding.deleted_at is not None:
            deletions.append(f"{path} deleted at {finding.deleted_at}")
        elif finding.exact_blob_at:
            # Content still referenced (index or history) but missing from the
            # worktree: restoring needs a worktree write, so it stays a candidate.
            restorable.append(path)
    if replacements:
        detail = "; ".join(f"{source} -> {target}" for source, target in replacements.items())
        modification = Modification(
            "relocation", True, _paths_delta(declared_paths, replacements), detail
        )
        return StepFinding(5, "mechanical", modification, detail)
    if ambiguous or inexact:
        candidate_targets = {
            target for group in (*ambiguous.values(), *inexact.values()) for target in group
        }
        detail = "; ".join(
            [f"{p} -> {t}" for p, t in ambiguous.items()]
            + [f"{p} similar -> {t}" for p, t in inexact.items()]
        )
        modification = Modification(
            "relocation",
            False,
            {
                "targets": sorted(candidate_targets),
                "reason": "history rename target not unique or content changed",
            },
            detail,
        )
        return StepFinding(5, "candidate", modification, detail)
    if restorable:
        detail = "; ".join(f"{path} exists only in index/history" for path in restorable)
        modification = Modification(
            "relocation",
            False,
            {"paths": restorable, "reason": "restoring the file needs a worktree write"},
            detail,
        )
        return StepFinding(5, "candidate", modification, detail)
    if deletions:
        return StepFinding(5, "miss", None, "; ".join(deletions))
    return StepFinding(5, "miss", None, "no history names a missing path")


def _build_dirs(context: ProjectContext, opened: AsgsApplication) -> set[str]:
    """Directories declared by any catalog binding with a build command."""
    dirs: set[str] = set()
    for record in opened.records.by_id.values():
        if record.type != "TestBinding":
            continue
        try:
            other = resolve_binding(record, context)
            command = other.build_command_id
            paths = other.paths + other.missing_paths
        except AsgsError:
            command = _optional_text(record.data, "build_command_id")
            paths_value = record.data.get("paths")
            paths = (
                tuple(value for value in paths_value if type(value) is str)
                if isinstance(paths_value, (list, tuple))
                else ()
            )
        if not command:
            continue
        for path in paths:
            dirs.add(_dirname(path))
    return dirs


def _step_build(
    context: ProjectContext,
    opened: AsgsApplication,
    resolved: ResolvedBinding,
    missing: tuple[str, ...],
    flags: _Flags,
) -> StepFinding:
    """Step 6: generated-file build rules (candidate: build first, then re-check)."""
    build_dirs = _build_dirs(context, opened)
    hits = [path for path in missing if _dirname(path) in build_dirs]
    if not hits:
        return StepFinding(
            6, "miss", None, "no build-command output directory matches a missing path"
        )
    flags.build_generated = True
    detail = "; ".join(hits)
    modification = Modification(
        "build_generated",
        False,
        {"paths": hits, "build_command_id": resolved.build_command_id},
        detail,
    )
    return StepFinding(6, "candidate", modification, detail)


def _step_related(
    context: ProjectContext,
    opened: AsgsApplication,
    binding_id: str,
    test_case_id: str,
    missing: tuple[str, ...],
) -> StepFinding:
    """Step 7: same-directory, same-name and test-case-same-name candidates."""
    index_paths = {entry.path for entry in index_entries(context)}
    other_paths: set[str] = set()
    for record in opened.records.by_id.values():
        if record.type != "TestBinding" or record.record_id == binding_id:
            continue
        try:
            other = resolve_binding(record, context)
            other_paths.update(other.paths)
            other_paths.update(other.missing_paths)
        except AsgsError:
            declared = record.data.get("paths")
            if isinstance(declared, (list, tuple)):
                other_paths.update(value for value in declared if type(value) is str)
    related: set[str] = set()
    case_stem = test_case_id.rpartition(".")[2] if "." in test_case_id else ""
    for path in missing:
        base = _basename(path)
        directory = _dirname(path)
        for candidate in index_paths | other_paths:
            if candidate in missing or candidate == path:
                continue
            if _basename(candidate) == base or _dirname(candidate) == directory:
                related.add(candidate)
        if case_stem:
            for candidate in index_paths:
                if _stem(candidate) == case_stem:
                    related.add(candidate)
    if not related:
        return StepFinding(7, "miss", None, "no related test files or sibling directories")
    limited = tuple(sorted(related))[:_RELATED_LIMIT]
    detail = "; ".join(limited) + (" ... (truncated)" if len(related) > _RELATED_LIMIT else "")
    modification = Modification(
        "related_candidate", False, {"related_paths": list(limited)}, detail
    )
    return StepFinding(7, "candidate", modification, detail)


def _step_creation(missing: tuple[str, ...]) -> StepFinding:
    """Step 8: suggest a native test where none exists (candidate, never auto-applied)."""
    detail = "suggest creating a native test at " + "; ".join(missing)
    modification = Modification("creation", False, {"paths": list(missing)}, detail)
    return StepFinding(8, "candidate", modification, detail)


def _select_modifications(
    findings: tuple[StepFinding, ...], has_mechanical: bool
) -> tuple[Modification, ...]:
    """Proposal modifications: the first mechanical hit, or all candidates.

    ``test_fix_apply`` rejects any proposal carrying a non-applicable
    modification, so when a mechanical hit exists the proposal carries only
    that single modification; candidates are listed (in step order) only for
    the no-mechanical case (plan §2.4).
    """
    if has_mechanical:
        for finding in findings:
            if finding.kind == "mechanical" and finding.modification is not None:
                return (finding.modification,)
        return ()
    return tuple(finding.modification for finding in findings if finding.modification is not None)


def analyze_test_binding(
    context: ProjectContext, opened: AsgsApplication, binding_id: str
) -> TestFixAnalysis:
    """Analyze one committed TestBinding with the fixed eight-step checks.

    Strictly read-only: no record, file, or git write happens here.  A
    missing binding raises ``INVALID_RECORD`` (reason ``binding_missing``);
    an executable binding short-circuits to ``resolved``; otherwise the
    eight steps run and the five classifications apply by fixed priority.
    """
    binding = opened.records.by_id.get(binding_id)
    if binding is None or binding.type != "TestBinding":
        raise _refuse(binding_id)
    try:
        resolved = resolve_binding(binding, context)
    except AsgsError:
        resolved = _declared_resolution(binding)

    source_commit = git_head(context)
    tree_or_digest = index_digest(context)
    fingerprint = worktree_fingerprint(context)
    scope = history_scope(context)
    paths_digest = catalog_digest(resolved)

    def analysis(
        *,
        resolved_flag: bool,
        classification: str | None,
        modifications: tuple[Modification, ...],
        step_findings: tuple[StepFinding, ...],
    ) -> TestFixAnalysis:
        return TestFixAnalysis(
            binding_id=binding_id,
            binding_revision=record_revision(binding.data),
            resolved=resolved_flag,
            classification=classification,
            modifications=modifications,
            step_findings=step_findings,
            source_commit=source_commit,
            index_tree_or_digest=tree_or_digest,
            worktree_fingerprint=fingerprint,
            catalog_adapter_id=None,
            catalog_adapter_version=None,
            catalog_digest=paths_digest,
            history_scope=scope,
        )

    if resolved.executable:
        return analysis(resolved_flag=True, classification=None, modifications=(), step_findings=())

    missing = resolved.missing_paths
    declared_paths = resolved.paths + resolved.missing_paths
    if not missing:
        # manual/hybrid/unknown methods with no missing path: nothing the
        # eight steps can search, so no terminal classification applies.
        return analysis(
            resolved_flag=False, classification=AMBIGUOUS, modifications=(), step_findings=()
        )

    flags = _Flags()
    findings = (
        _step_normalize(context, declared_paths, missing),
        _step_case(context, declared_paths, missing),
        _step_catalog(
            context, opened, binding_id, missing, resolved.native_test_id, resolved.selector
        ),
        _step_rename(context, declared_paths, missing),
        _step_history(context, declared_paths, missing, flags),
        _step_build(context, opened, resolved, missing, flags),
        _step_related(context, opened, binding_id, resolved.test_case_id, missing),
    )
    has_mechanical = any(finding.kind == "mechanical" for finding in findings)
    has_candidate = any(finding.kind == "candidate" for finding in findings)
    repository_gate = scope.sparse or scope.submodules_uninitialized or scope.lfs_objects_missing
    history_gate = scope.shallow or flags.bounded
    scope_complete = not repository_gate and not history_gate

    if has_mechanical:
        classification: str | None = None
    elif repository_gate:
        classification = REPOSITORY_INCOMPLETE
    elif history_gate:
        classification = HISTORY_INCOMPLETE
    elif flags.build_generated:
        classification = GENERATED_ARTIFACT_UNAVAILABLE
    elif not has_candidate:
        classification = LIKELY_UNIMPLEMENTED
    else:
        classification = AMBIGUOUS

    steps = list(findings)
    if scope_complete and not has_mechanical and not has_candidate:
        steps.append(_step_creation(missing))
    return analysis(
        resolved_flag=False,
        classification=classification,
        modifications=_select_modifications(tuple(steps), has_mechanical),
        step_findings=tuple(steps),
    )


__all__ = [
    "AMBIGUOUS",
    "GENERATED_ARTIFACT_UNAVAILABLE",
    "HISTORY_INCOMPLETE",
    "LIKELY_UNIMPLEMENTED",
    "REPOSITORY_INCOMPLETE",
    "Modification",
    "StepFinding",
    "TestFixAnalysis",
    "analyze_test_binding",
]
