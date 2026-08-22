"""Legacy Git Todo migration into the local TodoDeque (Phase 2 Task 2).

The migration is a closed, idempotent action that previews and imports the v1
``todo`` records into ``{state_root}/local/`` (a Git-ignored LocalStore deque),
then flips the ``project_todos`` read source to the local deque.
"""

from __future__ import annotations

from asgs.todo.commands import (
    TODO_IMPORT_COMMAND_NAME,
    TODO_PREVIEW_COMMAND_NAME,
    TodoImportCommand,
    TodoPreviewCommand,
)
from asgs.todo.service import (
    TodoImportResult,
    TodoMigrationItem,
    TodoPreviewResult,
    TodoValidationFailure,
    import_todo_migration,
    preview_todo_migration,
)

__all__ = [
    "TODO_IMPORT_COMMAND_NAME",
    "TODO_PREVIEW_COMMAND_NAME",
    "TodoImportCommand",
    "TodoImportResult",
    "TodoMigrationItem",
    "TodoPreviewCommand",
    "TodoPreviewResult",
    "TodoValidationFailure",
    "import_todo_migration",
    "preview_todo_migration",
]
