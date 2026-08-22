"""Local test-fix proposal records under ``{state_root}/local/test_fix/proposals/``.

Task 3 of the TestFixer full-loop plan: an analysis result
(``TestFixAnalysis``, §4 of the plan) is persisted as one proposal document
per proposal_id — the fixed ``asgs-test-fix-proposal/v1`` schema binding the
eight ``test_fix_apply`` bound values (``source_commit`` /
``index_tree_or_digest`` / ``worktree_fingerprint`` / ``catalog_adapter_id`` /
``catalog_adapter_version`` / ``catalog_digest`` / ``history_scope`` /
``proposal_digest``) plus ``binding_revision``, the classification, the
mechanical modifications, and the step findings.

Proposals are single-request, single-writer local artifacts in the Git
ignored area (the ``{state_root}/local/`` family of Approval /
CancellationAction / Steer objects).  They never enter the core Registry or
the evidence chain (§10 of the plan).  Documents are written directly and
atomically (temp file plus ``os.replace``) — the LocalStore revision
machinery is deliberately not used: a proposal has no cross-reader
coordination need.

``record_proposal`` is idempotent per proposal_id: a stored document whose
digest matches the incoming one is returned untouched (no rewrite), while a
different document for the same id is a stable ``REQUEST_ID_REUSED`` error —
a repeated request_id must never overwrite an earlier analysis.  Every
``read_proposal`` recomputes ``proposal_digest`` over the document, so a
tampered or truncated file fails with the stable corrupt-local-data
diagnostic.

The analysis parameter is typed structurally (``_TestFixAnalysisLike``)
rather than imported from ``test_fixer.py``: Task 3 runs in parallel with
Task 2 (plan §9) and depends only on the fixed §4/§5 schema contract, not on
Task 2's implementation.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.local_store import CorruptLocalDataError
from asgs.serde import safe_load_unique
from asgs.transactions.hashing import semantic_hash

_PROPOSAL_SCHEMA = "asgs-test-fix-proposal/v1"
# proposal ids are derived from workspace/request identities
# (``derive_mcp_transaction_id``); the pattern mirrors ``run_dir_for``.
_PROPOSAL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")

CLASSIFICATIONS = frozenset(
    {
        "likely_unimplemented",
        "history_incomplete",
        "repository_incomplete",
        "generated_artifact_unavailable",
        "ambiguous",
    }
)
MODIFICATION_KINDS = frozenset(
    {
        "path_normalize",
        "case_match",
        "relocation",
        "catalog_relocation",
        "build_generated",
        "related_candidate",
        "creation",
    }
)
STEP_FINDING_KINDS = frozenset({"mechanical", "candidate", "miss"})


class ProposalError(AsgsError):
    """A proposal record operation failed."""


# -- analysis contract (structural; see the module docstring) ----------------


class _HistoryScopeLike(Protocol):
    """The five history-scope booleans the document serializes (§5)."""

    shallow: bool
    sparse: bool
    submodules_uninitialized: bool
    lfs_objects_missing: bool
    remote_refs_present: bool


class _ModificationLike(Protocol):
    """One Modification from ``TestFixAnalysis`` (§4)."""

    kind: str
    auto_applicable: bool
    binding_delta: Mapping[str, object]
    detail: str


class _StepFindingLike(Protocol):
    """One StepFinding from ``TestFixAnalysis`` (§4)."""

    step: int
    kind: str
    modification: _ModificationLike | None
    detail: str


class _TestFixAnalysisLike(Protocol):
    """The ``TestFixAnalysis`` shape the document serializes (§4/§5)."""

    binding_id: str
    binding_revision: int
    resolved: bool
    classification: str | None
    modifications: tuple[_ModificationLike, ...]
    step_findings: tuple[_StepFindingLike, ...]
    source_commit: str
    index_tree_or_digest: str
    worktree_fingerprint: str
    catalog_adapter_id: str | None
    catalog_adapter_version: str | None
    catalog_digest: str
    history_scope: _HistoryScopeLike


# -- document model ----------------------------------------------------------


@dataclass(frozen=True)
class ProposalModification:
    """One modification entry of a stored proposal document (§5)."""

    kind: str
    auto_applicable: bool
    binding_delta: Mapping[str, object]
    detail: str

    def __post_init__(self) -> None:
        if type(self.kind) is not str or self.kind not in MODIFICATION_KINDS:
            raise ValueError(f"invalid proposal modification kind: {self.kind!r}")
        if type(self.auto_applicable) is not bool:
            raise TypeError("auto_applicable must be a boolean")
        if not isinstance(self.binding_delta, Mapping):
            raise TypeError("binding_delta must be a mapping")
        if type(self.detail) is not str:
            raise TypeError("modification detail must be a string")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping for one modification."""
        return {
            "kind": self.kind,
            "auto_applicable": self.auto_applicable,
            "binding_delta": dict(self.binding_delta),
            "detail": self.detail,
        }

    @classmethod
    def from_data(cls, data: object) -> ProposalModification:
        if not isinstance(data, Mapping):
            raise TypeError("modification data must be a mapping")
        try:
            kind = _text(data, "kind")
            auto_applicable = _boolean(data, "auto_applicable")
            binding_delta = _mapping(data, "binding_delta")
            detail = _text(data, "detail")
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed proposal modification data") from None
        return cls(
            kind=kind,
            auto_applicable=auto_applicable,
            binding_delta=binding_delta,
            detail=detail,
        )


@dataclass(frozen=True)
class ProposalStepFinding:
    """One step finding of a stored proposal document (§4/§5)."""

    step: int
    kind: str
    modification: ProposalModification | None
    detail: str

    def __post_init__(self) -> None:
        if type(self.step) is not int or not 1 <= self.step <= 8:
            raise ValueError("proposal step finding step must be an integer in 1..8")
        if type(self.kind) is not str or self.kind not in STEP_FINDING_KINDS:
            raise ValueError(f"invalid proposal step finding kind: {self.kind!r}")
        if self.modification is not None and type(self.modification) is not ProposalModification:
            raise TypeError("step finding modification must be a ProposalModification or None")
        if type(self.detail) is not str:
            raise TypeError("step finding detail must be a string")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping for one step finding."""
        return {
            "step": self.step,
            "kind": self.kind,
            "modification": self.modification.to_data() if self.modification is not None else None,
            "detail": self.detail,
        }

    @classmethod
    def from_data(cls, data: object) -> ProposalStepFinding:
        if not isinstance(data, Mapping):
            raise TypeError("step finding data must be a mapping")
        try:
            step = _integer(data, "step", minimum=1, maximum=8)
            kind = _text(data, "kind")
            modification_data = data.get("modification")
            modification = (
                ProposalModification.from_data(modification_data)
                if modification_data is not None
                else None
            )
            detail = _text(data, "detail")
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed proposal step finding data") from None
        return cls(step=step, kind=kind, modification=modification, detail=detail)


@dataclass(frozen=True)
class ProposalHistoryScope:
    """The five history-scope booleans of a stored proposal document (§5)."""

    shallow: bool
    sparse: bool
    submodules_uninitialized: bool
    lfs_objects_missing: bool
    remote_refs_present: bool

    def __post_init__(self) -> None:
        for name in (
            "shallow",
            "sparse",
            "submodules_uninitialized",
            "lfs_objects_missing",
            "remote_refs_present",
        ):
            if type(getattr(self, name)) is not bool:
                raise TypeError(f"history scope {name} must be a boolean")

    def to_data(self) -> dict[str, bool]:
        """Return the YAML-serializable mapping for the scope booleans."""
        return {
            "shallow": self.shallow,
            "sparse": self.sparse,
            "submodules_uninitialized": self.submodules_uninitialized,
            "lfs_objects_missing": self.lfs_objects_missing,
            "remote_refs_present": self.remote_refs_present,
        }

    @classmethod
    def from_data(cls, data: object) -> ProposalHistoryScope:
        if not isinstance(data, Mapping):
            raise TypeError("history scope data must be a mapping")
        try:
            return cls(
                shallow=_boolean(data, "shallow"),
                sparse=_boolean(data, "sparse"),
                submodules_uninitialized=_boolean(data, "submodules_uninitialized"),
                lfs_objects_missing=_boolean(data, "lfs_objects_missing"),
                remote_refs_present=_boolean(data, "remote_refs_present"),
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed proposal history scope data") from None


@dataclass(frozen=True)
class ProposalDocument:
    """One stored test-fix proposal document (``asgs-test-fix-proposal/v1``)."""

    schema: str
    proposal_id: str
    binding_id: str
    binding_revision: int
    classification: str | None
    resolved: bool
    modifications: tuple[ProposalModification, ...]
    source_commit: str
    index_tree_or_digest: str
    worktree_fingerprint: str
    catalog_adapter_id: str | None
    catalog_adapter_version: str | None
    catalog_digest: str
    history_scope: ProposalHistoryScope
    step_findings: tuple[ProposalStepFinding, ...]
    proposal_digest: str

    def __post_init__(self) -> None:
        if self.schema != _PROPOSAL_SCHEMA:
            raise ValueError(f"unknown proposal schema: {self.schema!r}")
        if type(self.proposal_id) is not str or not _PROPOSAL_ID_PATTERN.match(self.proposal_id):
            raise ValueError(f"invalid proposal id: {self.proposal_id!r}")
        if type(self.binding_id) is not str or not self.binding_id:
            raise TypeError("proposal binding_id must be a non-empty string")
        if type(self.binding_revision) is not int or self.binding_revision < 1:
            raise ValueError("proposal binding_revision must be a positive integer")
        if self.classification is not None and (
            type(self.classification) is not str or self.classification not in CLASSIFICATIONS
        ):
            raise ValueError(f"invalid proposal classification: {self.classification!r}")
        if type(self.resolved) is not bool:
            raise TypeError("proposal resolved must be a boolean")
        if type(self.modifications) is not tuple or any(
            type(item) is not ProposalModification for item in self.modifications
        ):
            raise TypeError("proposal modifications must be a tuple of ProposalModification")
        for name in (
            "source_commit",
            "index_tree_or_digest",
            "worktree_fingerprint",
            "catalog_digest",
        ):
            if type(getattr(self, name)) is not str or not getattr(self, name):
                raise TypeError(f"proposal {name} must be a non-empty string")
        for name in ("catalog_adapter_id", "catalog_adapter_version"):
            value = getattr(self, name)
            if value is not None and type(value) is not str:
                raise TypeError(f"proposal {name} must be a string or None")
        if type(self.history_scope) is not ProposalHistoryScope:
            raise TypeError("proposal history_scope must be a ProposalHistoryScope")
        if type(self.step_findings) is not tuple or any(
            type(item) is not ProposalStepFinding for item in self.step_findings
        ):
            raise TypeError("proposal step_findings must be a tuple of ProposalStepFinding")
        if type(self.proposal_digest) is not str or not _DIGEST_PATTERN.match(self.proposal_digest):
            raise ValueError(f"invalid proposal digest: {self.proposal_digest!r}")

    def to_data(self) -> dict[str, object]:
        """Return the fixed-order YAML-serializable mapping for this document."""
        return {
            "schema": self.schema,
            "proposal_id": self.proposal_id,
            "binding_id": self.binding_id,
            "binding_revision": self.binding_revision,
            "classification": self.classification,
            "resolved": self.resolved,
            "modifications": [item.to_data() for item in self.modifications],
            "source_commit": self.source_commit,
            "index_tree_or_digest": self.index_tree_or_digest,
            "worktree_fingerprint": self.worktree_fingerprint,
            "catalog_adapter_id": self.catalog_adapter_id,
            "catalog_adapter_version": self.catalog_adapter_version,
            "catalog_digest": self.catalog_digest,
            "history_scope": self.history_scope.to_data(),
            "step_findings": [item.to_data() for item in self.step_findings],
            "proposal_digest": self.proposal_digest,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> ProposalDocument:
        """Rebuild one document from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("proposal document data must be a mapping")
        if data.get("schema") != _PROPOSAL_SCHEMA:
            raise ValueError("proposal document has an unknown schema")
        try:
            schema = _text(data, "schema")
            proposal_id = _text(data, "proposal_id")
            binding_id = _text(data, "binding_id")
            binding_revision = _integer(data, "binding_revision", minimum=1)
            classification = _optional_text(data, "classification")
            resolved = _boolean(data, "resolved")
            modifications = tuple(
                ProposalModification.from_data(item) for item in _list(data, "modifications")
            )
            source_commit = _text(data, "source_commit")
            index_tree_or_digest = _text(data, "index_tree_or_digest")
            worktree_fingerprint = _text(data, "worktree_fingerprint")
            catalog_adapter_id = _optional_text(data, "catalog_adapter_id")
            catalog_adapter_version = _optional_text(data, "catalog_adapter_version")
            catalog_digest = _text(data, "catalog_digest")
            history_scope = ProposalHistoryScope.from_data(_mapping(data, "history_scope"))
            step_findings = tuple(
                ProposalStepFinding.from_data(item) for item in _list(data, "step_findings")
            )
            proposal_digest = _text(data, "proposal_digest")
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed test-fix proposal document") from None
        return cls(
            schema=schema,
            proposal_id=proposal_id,
            binding_id=binding_id,
            binding_revision=binding_revision,
            classification=classification,
            resolved=resolved,
            modifications=modifications,
            source_commit=source_commit,
            index_tree_or_digest=index_tree_or_digest,
            worktree_fingerprint=worktree_fingerprint,
            catalog_adapter_id=catalog_adapter_id,
            catalog_adapter_version=catalog_adapter_version,
            catalog_digest=catalog_digest,
            history_scope=history_scope,
            step_findings=step_findings,
            proposal_digest=proposal_digest,
        )


# -- storage ----------------------------------------------------------------


def proposal_path(state_root: Path, proposal_id: str) -> Path:
    """Return ``{state_root}/local/test_fix/proposals/<proposal_id>.yaml``.

    ``proposal_id`` is validated so it can never escape the proposals
    directory (mirroring ``run_dir_for`` in ``runners.py``).
    """
    _validate_proposal_id(proposal_id)
    return state_root / "local" / "test_fix" / "proposals" / f"{proposal_id}.yaml"


def record_proposal(
    state_root: Path,
    analysis: _TestFixAnalysisLike,
    *,
    proposal_id: str,
) -> ProposalDocument:
    """Persist one analysis as a proposal document, idempotently.

    A stored document for the same ``proposal_id`` whose digest matches the
    incoming one is returned without rewriting (identical content, untouched
    file).  A different document for the same id raises ``REQUEST_ID_REUSED``
    — a repeated request_id never overwrites an earlier analysis.  The write
    is atomic (same-directory temp file plus ``os.replace``); a failed write
    raises a stable diagnostic and leaves no partial file behind.
    """
    target = proposal_path(state_root, proposal_id)
    document = _document_from_analysis(analysis, proposal_id)
    if target.exists():
        existing = read_proposal(state_root, proposal_id)
        if existing.proposal_digest == document.proposal_digest:
            return existing
        raise ProposalError(
            ErrorCode.REQUEST_ID_REUSED,
            "A different test-fix proposal already exists for this proposal_id.",
            details={"proposal_id": proposal_id},
        )
    payload = yaml.safe_dump(document.to_data(), allow_unicode=True, sort_keys=True).encode("utf-8")
    try:
        _atomic_write(target, payload)
    except OSError:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Unable to write test-fix proposal.",
            details={"proposal_id": proposal_id, "rel": _rel_for(target)},
        ) from None
    reread = read_proposal(state_root, proposal_id)
    if reread.proposal_digest != document.proposal_digest:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix proposal write failed its post-write self-check.",
            details={"proposal_id": proposal_id, "rel": _rel_for(target)},
        )
    return document


def read_proposal(state_root: Path, proposal_id: str) -> ProposalDocument:
    """Read one proposal document, recomputing and checking its digest.

    A missing document is a stable ``INVALID_RECORD`` diagnostic (the apply
    phase maps it to ``proposal_not_found``).  A document that cannot be
    parsed, has the wrong shape, or whose digest does not match its content
    (tampered or truncated) raises ``CorruptLocalDataError``.
    """
    target = proposal_path(state_root, proposal_id)
    rel = _rel_for(target)
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix proposal not found.",
            details={"proposal_id": proposal_id, "rel": rel},
        ) from None
    except OSError:
        raise CorruptLocalDataError(
            ErrorCode.INVALID_RECORD,
            "Test-fix proposal document is unreadable.",
            details={"rel": rel, "proposal_id": proposal_id},
        ) from None
    if not raw:
        raise CorruptLocalDataError(
            ErrorCode.INVALID_RECORD,
            "Corrupt test-fix proposal document.",
            details={"rel": rel},
        )
    try:
        data = safe_load_unique(raw.decode("utf-8"), rel)
    except (UnicodeError, yaml.YAMLError) as error:
        raise CorruptLocalDataError(
            ErrorCode.INVALID_RECORD,
            "Corrupt test-fix proposal document.",
            details={"rel": rel},
        ) from error
    if not isinstance(data, Mapping):
        raise CorruptLocalDataError(
            ErrorCode.INVALID_RECORD,
            "Test-fix proposal document is missing or malformed.",
            details={"rel": rel},
        )
    try:
        document = ProposalDocument.from_data(data)
    except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
        raise CorruptLocalDataError(
            ErrorCode.INVALID_RECORD,
            "Test-fix proposal document is malformed.",
            details={"rel": rel},
        ) from None
    expected = _recompute_digest(data)
    if document.proposal_digest != expected:
        raise CorruptLocalDataError(
            ErrorCode.INVALID_RECORD,
            "Test-fix proposal digest does not match its document.",
            details={"rel": rel, "proposal_id": proposal_id},
        )
    return document


# -- internals ---------------------------------------------------------------


def _validate_proposal_id(proposal_id: str) -> None:
    """Reject ids that could escape the proposals directory."""
    if type(proposal_id) is not str or not _PROPOSAL_ID_PATTERN.match(proposal_id):
        raise ValueError(
            f"invalid proposal id {proposal_id!r}: must match {_PROPOSAL_ID_PATTERN.pattern}"
        )


def _rel_for(target: Path) -> str:
    """The repository-relative label for a proposals target path."""
    return target.as_posix()


def _recompute_digest(data: Mapping[str, object]) -> str:
    """The document digest: the semantic hash excluding its own digest field."""
    payload = {key: value for key, value in data.items() if key != "proposal_digest"}
    try:
        return semantic_hash(payload)
    except (TypeError, ValueError):
        raise ValueError("proposal document is not JSON-compatible") from None


def _atomic_write(target: Path, payload: bytes) -> None:
    """Write ``payload`` to ``target`` via a same-directory temp file.

    Mirrors the local-store atomic write (temp in the target directory,
    fsync, ``os.replace``, temp cleanup on any failure) so a crashed or
    failed write never leaves a partial document.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            delete=False,
            prefix=f".{target.name}.",
            suffix=".tmp",
        ) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
        raise


def _document_from_analysis(analysis: _TestFixAnalysisLike, proposal_id: str) -> ProposalDocument:
    """Serialize one analysis into a digest-bearing document (fixed order).

    Every field is read with strict type validation; a malformed analysis
    (for example a shape drift against the §4 contract) raises a stable
    ``ProposalError`` naming the field instead of an ``AttributeError``.
    """
    binding_id = _analysis_text(analysis, "binding_id")
    binding_revision = _analysis_integer(analysis, "binding_revision", minimum=1)
    resolved = _analysis_boolean(analysis, "resolved")
    classification = _analysis_optional_text(analysis, "classification")
    modifications = tuple(
        _modification_from_analysis(item, index)
        for index, item in enumerate(_analysis_sequence(analysis, "modifications"))
    )
    step_findings = tuple(
        _step_finding_from_analysis(item, index)
        for index, item in enumerate(_analysis_sequence(analysis, "step_findings"))
    )
    source_commit = _analysis_text(analysis, "source_commit")
    index_tree_or_digest = _analysis_text(analysis, "index_tree_or_digest")
    worktree_fingerprint = _analysis_text(analysis, "worktree_fingerprint")
    catalog_adapter_id = _analysis_optional_text(analysis, "catalog_adapter_id")
    catalog_adapter_version = _analysis_optional_text(analysis, "catalog_adapter_version")
    catalog_digest = _analysis_text(analysis, "catalog_digest")
    history_scope = _history_scope_from_analysis(analysis)
    content: dict[str, object] = {
        "schema": _PROPOSAL_SCHEMA,
        "proposal_id": proposal_id,
        "binding_id": binding_id,
        "binding_revision": binding_revision,
        "classification": classification,
        "resolved": resolved,
        "modifications": [item.to_data() for item in modifications],
        "source_commit": source_commit,
        "index_tree_or_digest": index_tree_or_digest,
        "worktree_fingerprint": worktree_fingerprint,
        "catalog_adapter_id": catalog_adapter_id,
        "catalog_adapter_version": catalog_adapter_version,
        "catalog_digest": catalog_digest,
        "history_scope": history_scope.to_data(),
        "step_findings": [item.to_data() for item in step_findings],
    }
    try:
        digest = semantic_hash(content)
    except (TypeError, ValueError):
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis is not serializable into a proposal document.",
            details={"proposal_id": proposal_id},
        ) from None
    content["proposal_digest"] = digest
    try:
        return ProposalDocument.from_data(content)
    except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis could not be validated as a proposal document.",
            details={"proposal_id": proposal_id},
        ) from None


def _modification_from_analysis(item: object, index: int) -> ProposalModification:
    kind = _object_text(item, "kind", index)
    if kind not in MODIFICATION_KINDS:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis modification has an invalid kind.",
            details={"index": index, "kind": kind},
        )
    return ProposalModification(
        kind=kind,
        auto_applicable=_object_boolean(item, "auto_applicable", index),
        binding_delta=_object_mapping(item, "binding_delta", index),
        detail=_object_text(item, "detail", index),
    )


def _step_finding_from_analysis(item: object, index: int) -> ProposalStepFinding:
    step = _object_integer(item, "step", index, minimum=1, maximum=8)
    kind = _object_text(item, "kind", index)
    if kind not in STEP_FINDING_KINDS:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis step finding has an invalid kind.",
            details={"index": index, "kind": kind},
        )
    modification = _object_optional(item, "modification", index)
    return ProposalStepFinding(
        step=step,
        kind=kind,
        modification=(
            _modification_from_analysis(modification, index) if modification is not None else None
        ),
        detail=_object_text(item, "detail", index),
    )


def _history_scope_from_analysis(analysis: _TestFixAnalysisLike) -> ProposalHistoryScope:
    scope = _object(analysis, "history_scope")
    if not hasattr(scope, "shallow"):
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis is missing field 'history_scope.shallow'.",
            details={"field": "history_scope.shallow"},
        )
    try:
        return ProposalHistoryScope(
            shallow=_scope_boolean(scope, "shallow"),
            sparse=_scope_boolean(scope, "sparse"),
            submodules_uninitialized=_scope_boolean(scope, "submodules_uninitialized"),
            lfs_objects_missing=_scope_boolean(scope, "lfs_objects_missing"),
            remote_refs_present=_scope_boolean(scope, "remote_refs_present"),
        )
    except TypeError:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis history_scope must carry five booleans.",
            details={"field": "history_scope"},
        ) from None


# -- strict field readers (write side) ---------------------------------------


def _analysis_field(analysis: object, name: str) -> object:
    value = getattr(analysis, name, _MISSING)
    if value is _MISSING:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis is missing a required field.",
            details={"field": name},
        )
    return value


def _analysis_text(analysis: object, name: str) -> str:
    value = _analysis_field(analysis, name)
    if type(value) is not str or not value:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis field must be a non-empty string.",
            details={"field": name},
        )
    return value


def _analysis_integer(analysis: object, name: str, *, minimum: int) -> int:
    value = _analysis_field(analysis, name)
    if type(value) is not int or value < minimum:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            f"Test-fix analysis field must be an integer >= {minimum}.",
            details={"field": name},
        )
    return value


def _analysis_boolean(analysis: object, name: str) -> bool:
    value = _analysis_field(analysis, name)
    if type(value) is not bool:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis field must be a boolean.",
            details={"field": name},
        )
    return value


def _analysis_optional_text(analysis: object, name: str) -> str | None:
    value = _analysis_field(analysis, name)
    if value is not None and type(value) is not str:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis field must be a string or None.",
            details={"field": name},
        )
    return value


def _analysis_sequence(analysis: object, name: str) -> tuple[object, ...]:
    value = _analysis_field(analysis, name)
    if type(value) is not tuple or any(item is _MISSING for item in value):
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis field must be a tuple.",
            details={"field": name},
        )
    return value


def _object(owner: object, name: str) -> object:
    value = getattr(owner, name, _MISSING)
    if value is _MISSING:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis element is missing a required field.",
            details={"field": name},
        )
    return value


def _object_text(owner: object, name: str, index: int) -> str:
    value = _object(owner, name)
    if type(value) is not str or not value:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis element field must be a non-empty string.",
            details={"field": name, "index": index},
        )
    return value


def _object_boolean(owner: object, name: str, index: int) -> bool:
    value = _object(owner, name)
    if type(value) is not bool:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis element field must be a boolean.",
            details={"field": name, "index": index},
        )
    return value


def _object_integer(owner: object, name: str, index: int, *, minimum: int, maximum: int) -> int:
    value = _object(owner, name)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            f"Test-fix analysis element field must be an integer in {minimum}..{maximum}.",
            details={"field": name, "index": index},
        )
    return value


def _object_mapping(owner: object, name: str, index: int) -> Mapping[str, object]:
    value = _object(owner, name)
    if not isinstance(value, Mapping):
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis element field must be a mapping.",
            details={"field": name, "index": index},
        )
    return value


def _object_optional(owner: object, name: str, index: int) -> object | None:
    value = _object(owner, name)
    if value is None:
        return None
    if not hasattr(value, "kind"):
        raise ProposalError(
            ErrorCode.INVALID_RECORD,
            "Test-fix analysis element field must be a modification or None.",
            details={"field": name, "index": index},
        )
    return value


def _scope_boolean(scope: object, name: str) -> bool:
    value = getattr(scope, name, _MISSING)
    if type(value) is not bool:
        raise TypeError(f"history scope {name} must be a boolean")
    return value


# -- strict field readers (read side) ----------------------------------------


def _text(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if type(value) is not str or not value:
        raise ValueError(f"proposal field {key!r} must be a non-empty string")
    return value


def _boolean(data: Mapping[str, object], key: str) -> bool:
    value = data.get(key)
    if type(value) is not bool:
        raise ValueError(f"proposal field {key!r} must be a boolean")
    return value


def _integer(
    data: Mapping[str, object], key: str, *, minimum: int, maximum: int | None = None
) -> int:
    value = data.get(key)
    if type(value) is not int or value < minimum:
        raise ValueError(f"proposal field {key!r} must be an integer >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"proposal field {key!r} must be an integer <= {maximum}")
    return value


def _optional_text(data: Mapping[str, object], key: str) -> str | None:
    value = data.get(key)
    if value is not None and type(value) is not str:
        raise ValueError(f"proposal field {key!r} must be a string or None")
    return value


def _mapping(data: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = data.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"proposal field {key!r} must be a mapping")
    return value


def _list(data: Mapping[str, object], key: str) -> list[object]:
    value = data.get(key)
    if type(value) is not list:
        raise ValueError(f"proposal field {key!r} must be a list")
    return value


_MISSING = object()


__all__ = [
    "CLASSIFICATIONS",
    "MODIFICATION_KINDS",
    "ProposalDocument",
    "ProposalError",
    "ProposalHistoryScope",
    "ProposalModification",
    "ProposalStepFinding",
    "STEP_FINDING_KINDS",
    "proposal_path",
    "read_proposal",
    "record_proposal",
]
