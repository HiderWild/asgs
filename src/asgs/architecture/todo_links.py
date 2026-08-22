"""Local Todo soft attachments through the Phase 2 local storage adapter.

Todo attachments never become Git ``architecture-links`` files: they live in
``{state_root}/local/todo-links/{todo_id}.yaml`` behind ``LocalStore`` and its
own cross-process lock, so attaching materials to a Todo cannot dirty the
workspace tree or enter the Git asset layout.  The stored document keeps the
fixed links schema; only the persistence adapter differs from the Git link
service, and a stored Todo link set that does not name the requested Todo is
treated as malformed local data.
"""

from __future__ import annotations

from collections.abc import Mapping

from asgs.architecture.models import ArchitectureLinkSet
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.project import ProjectContext

_TODO_LINKS_DIR = "todo-links"


def _todo_links_rel(todo_id: str) -> str:
    return f"{_TODO_LINKS_DIR}/{todo_id}.yaml"


def _require_context(context: object) -> None:
    if type(context) is not ProjectContext:
        raise TypeError("local_context must be an exact ProjectContext")


def _require_optional_int(value: object, field: str) -> None:
    if value is not None and type(value) is not int:
        raise TypeError(f"{field} must be an integer or None")
    if value is not None and value < 1:
        raise ValueError(f"{field} must be at least 1 when present")


def _malformed(rel: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Local Todo link set is malformed.",
        details={"rel": rel},
    )


def _load_local_links(document: object, rel: str, todo_id: str) -> ArchitectureLinkSet:
    """Validate one stored local link document for exactly ``todo_id``."""
    if not isinstance(document, Mapping):
        raise _malformed(rel)
    try:
        links = ArchitectureLinkSet.model_validate(document)
    except (TypeError, ValueError) as error:
        raise _malformed(rel) from error
    if links.subject.kind != "Todo" or links.subject.id != todo_id:
        raise _malformed(rel)
    return links


def get_todo_links(local_context: ProjectContext, todo_id: str) -> ArchitectureLinkSet | None:
    """Return one Todo's local link set, or None when absent."""
    _require_context(local_context)
    if type(todo_id) is not str or not todo_id:
        raise TypeError("todo_id must be a non-empty string")
    rel = _todo_links_rel(todo_id)
    document = LocalStore(local_context.state_root).read_yaml(rel)
    if document is None:
        return None
    return _load_local_links(document, rel, todo_id)


def replace_todo_links(
    local_context: ProjectContext,
    links: ArchitectureLinkSet,
    expected_revision: int | None,
) -> ArchitectureLinkSet:
    """Write one Todo's local link set through the Phase 2 local adapter.

    With ``expected_revision=None`` the write is unconditional; with an
    integer the stored set must match it and the new set must carry
    ``expected + 1``, mirroring the Git link service's revision semantics.
    """
    _require_context(local_context)
    if type(links) is not ArchitectureLinkSet:
        raise TypeError("links must be an exact ArchitectureLinkSet")
    _require_optional_int(expected_revision, "expected_revision")
    if links.subject.kind != "Todo":
        raise ValueError("local Todo links must have subject.kind 'Todo'")
    rel = _todo_links_rel(links.subject.id)
    store = LocalStore(local_context.state_root)
    current = store.read_yaml(rel)
    if expected_revision is not None:
        if current is None:
            raise AsgsError(
                ErrorCode.RECORD_NOT_FOUND,
                "Local Todo link set was not found.",
                details={"rel": rel},
            )
        stored = _load_local_links(current, rel, links.subject.id)
        if stored.asset_revision != expected_revision:
            raise AsgsError(
                ErrorCode.REVISION_CONFLICT,
                "Architecture asset revision does not match the expected revision.",
                details={"expected": expected_revision, "actual": stored.asset_revision},
            )
        if links.asset_revision != expected_revision + 1:
            raise AsgsError(
                ErrorCode.REVISION_CONFLICT,
                "Architecture asset revision does not match the expected revision.",
                details={
                    "expected": expected_revision + 1,
                    "actual": links.asset_revision,
                },
            )
    store.write_yaml(
        rel,
        links.model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    return links


__all__ = ["get_todo_links", "replace_todo_links"]
