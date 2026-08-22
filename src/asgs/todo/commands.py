"""Closed command DTOs for the legacy Git Todo migration.

Phase 2 Task 2: the migration is exposed only through the two closed actions
below (``asgs_todo_preview`` / ``asgs_todo_import``).  No raw mutation list,
repo path, or YAML ever reaches the migration service.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

TODO_PREVIEW_COMMAND_NAME = "asgs_todo_preview"
TODO_IMPORT_COMMAND_NAME = "asgs_todo_import"


@dataclass(frozen=True)
class TodoPreviewCommand:
    """A closed semantic action: preview the legacy Git Todo migration."""

    workspace_id: UUID

    def __post_init__(self) -> None:
        if type(self.workspace_id) is not UUID:
            raise TypeError("todo preview command workspace_id must be an exact UUID")


@dataclass(frozen=True)
class TodoImportCommand:
    """A closed semantic action: import legacy Git todos into the local deque."""

    workspace_id: UUID
    request_id: str

    def __post_init__(self) -> None:
        if type(self.workspace_id) is not UUID:
            raise TypeError("todo import command workspace_id must be an exact UUID")
        if type(self.request_id) is not str or not self.request_id:
            raise TypeError("todo import command request_id must be a non-empty string")


__all__ = [
    "TODO_IMPORT_COMMAND_NAME",
    "TODO_PREVIEW_COMMAND_NAME",
    "TodoImportCommand",
    "TodoPreviewCommand",
]
