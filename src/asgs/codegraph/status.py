"""Read the CodeGraph L0 diagnostic surface, or fail closed.

The provider payload is consumed by explicit field extraction rather than by a
permissive model load. Declared fields must be present and exactly typed;
undeclared provider keys are ignored so a provider patch release cannot break
the reader. A partial or ambiguous reading is never returned.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from pydantic import ValidationError

from asgs.codegraph.invocation import ProviderRunner
from asgs.codegraph.models import (
    IndexFreshness,
    IndexPendingChanges,
    ProviderIdentity,
    ProviderIndexState,
    ProviderStatusReport,
)
from asgs.errors import AsgsError, ErrorCode

__all__ = ["STATUS_ARGUMENTS", "read_provider_status"]

STATUS_ARGUMENTS: tuple[str, ...] = ("status", "--json")

_PROVIDER_NAME = "codegraph"
_COMPLETE_STATE = "complete"


class _Unreadable(Exception):
    """A declared status field is missing or is not exactly the declared type."""

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason
        self.message = f"{field}: {reason}"
        self.args = (field, reason)

    def __str__(self) -> str:
        return self.message


def _unreadable(field: str, reason: str) -> AsgsError:
    """Return the stable unreadable error carrying only field-level context."""
    return AsgsError(
        ErrorCode.CODEGRAPH_STATUS_UNREADABLE,
        "CodeGraph status output is unreadable.",
        details={"field": field, "reason": reason},
    )


def _object(value: object, field: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise _Unreadable(field, "not_an_object")
    return value


def _member(document: Mapping[str, object], key: str, field: str) -> object:
    if key not in document:
        raise _Unreadable(field, "missing")
    return document[key]


def _text(document: Mapping[str, object], key: str, field: str) -> str:
    value = _member(document, key, field)
    if not isinstance(value, str) or not value:
        raise _Unreadable(field, "not_a_string")
    return value


def _optional_text(document: Mapping[str, object], key: str, field: str) -> str | None:
    value = _member(document, key, field)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise _Unreadable(field, "not_a_string")
    return value


def _count(document: Mapping[str, object], key: str, field: str) -> int:
    value = _member(document, key, field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Unreadable(field, "not_an_integer")
    if value < 0:
        raise _Unreadable(field, "negative")
    return value


def _flag(document: Mapping[str, object], key: str, field: str) -> bool:
    value = _member(document, key, field)
    if not isinstance(value, bool):
        raise _Unreadable(field, "not_a_boolean")
    return value


def _languages(document: Mapping[str, object], key: str, field: str) -> tuple[str, ...]:
    value = _member(document, key, field)
    if not isinstance(value, list):
        raise _Unreadable(field, "not_a_list")
    languages: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise _Unreadable(field, "not_a_string")
        languages.append(item)
    return tuple(sorted(set(languages)))


def _worktree_mismatch(document: Mapping[str, object], field: str) -> bool:
    value = _member(document, "worktreeMismatch", field)
    if value is None:
        return False
    mismatch = _object(value, field)
    _text(mismatch, "worktreeRoot", f"{field}.worktreeRoot")
    _text(mismatch, "indexRoot", f"{field}.indexRoot")
    return True


def _pending_changes(document: Mapping[str, object]) -> IndexPendingChanges:
    pending = _object(_member(document, "pendingChanges", "pendingChanges"), "pendingChanges")
    return IndexPendingChanges(
        added=_count(pending, "added", "pendingChanges.added"),
        modified=_count(pending, "modified", "pendingChanges.modified"),
        removed=_count(pending, "removed", "pendingChanges.removed"),
    )


def _identity(document: Mapping[str, object], index: Mapping[str, object]) -> ProviderIdentity:
    return ProviderIdentity(
        name=_PROVIDER_NAME,
        version=_text(document, "version", "version"),
        built_with_extraction_version=_count(
            index, "builtWithExtractionVersion", "index.builtWithExtractionVersion"
        ),
        current_extraction_version=_count(
            index, "currentExtractionVersion", "index.currentExtractionVersion"
        ),
    )


def _index_state(document: Mapping[str, object], index: Mapping[str, object]) -> ProviderIndexState:
    return ProviderIndexState(
        state=_text(index, "state", "index.state"),
        reindex_recommended=_flag(index, "reindexRecommended", "index.reindexRecommended"),
        last_indexed=_optional_text(document, "lastIndexed", "lastIndexed"),
        file_count=_count(document, "fileCount", "fileCount"),
        node_count=_count(document, "nodeCount", "nodeCount"),
        edge_count=_count(document, "edgeCount", "edgeCount"),
        languages=_languages(document, "languages", "languages"),
        pending_changes=_pending_changes(document),
        worktree_mismatch=_worktree_mismatch(document, "worktreeMismatch"),
    )


def classify_freshness(identity: ProviderIdentity, index: ProviderIndexState) -> IndexFreshness:
    """Classify index trustworthiness, most severe condition first."""
    if index.worktree_mismatch:
        return "worktree_mismatch"
    extraction_changed = (
        identity.built_with_extraction_version != identity.current_extraction_version
    )
    if index.reindex_recommended or extraction_changed:
        return "extraction_mismatch"
    if index.state != _COMPLETE_STATE:
        return "building"
    if index.pending_changes.total > 0:
        return "stale"
    return "current"


def _report(payload: object) -> ProviderStatusReport:
    document = _object(payload, "$")
    if not _flag(document, "initialized", "initialized"):
        raise AsgsError(
            ErrorCode.CODEGRAPH_NOT_INITIALIZED,
            "CodeGraph is not initialized for this project.",
            details={"operation": "status"},
        )
    index = _object(_member(document, "index", "index"), "index")
    identity = _identity(document, index)
    index_state = _index_state(document, index)
    freshness = classify_freshness(identity, index_state)
    return ProviderStatusReport(
        identity=identity,
        index=index_state,
        freshness=freshness,
        usable_for_retrieval=freshness == "current",
    )


def read_provider_status(*, runner: ProviderRunner) -> ProviderStatusReport:
    """Return one L0 diagnostic reading, or raise a stable fail-closed error."""
    arguments: Sequence[str] = STATUS_ARGUMENTS
    raw = runner(arguments)
    try:
        payload = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _unreadable("$", "not_json") from None
    try:
        return _report(payload)
    except _Unreadable as error:
        raise _unreadable(error.field, error.reason) from None
    except ValidationError:
        raise _unreadable("$", "invalid_shape") from None
