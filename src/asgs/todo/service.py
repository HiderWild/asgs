"""Legacy Git Todo migration and branch deque lifecycle services.

The migration has exactly two closed entry points:

* ``preview_todo_migration`` lists the v1 ``todo`` records and validates each
  one (id uniqueness, summary/status/priority/module_id mapping, status in
  ``TodoStatus``) without writing anything.
* ``import_todo_migration`` validates, then enqueues every valid v1 ``todo``
  into the local ``TodoDeque`` in ``order_index`` order, marks local
  ``state.yaml`` with ``migration: {todo_imported: true}``, and persists an
  import receipt so a repeated request returns the original result without
  re-enqueueing.

The migration read source is fixed to historical-snapshot semantics: both
entry points read the committed v1 ``todo`` records exactly as they are
checked into Git (the self-hosted carve-out), never the working tree and
never any projection — they are the designated readers of that history after
the legacy reader retired from the committed-snapshot projections
(``projection_v2``).

The migration never touches the v3 journal: the local deque is a fully
decoupled, Git-ignored persistence area.

The todo entity revision adds the branch deque service: ``branch_deque`` /
``branch_enqueue_todo`` / ``branch_dequeue_todo`` / ``finish_todo`` /
``dump_todo_finished`` / ``undo_todo_finished``.  A branch deque is
short-lived (breakpoint recovery for one agent on one branch): finished
items move into the pure-append trajectory list, ``dump_todo_finished``
commits that trajectory as ``task.exec_traj`` through one ordinary v3 Task
update once the active deque is empty, and ``undo_todo_finished`` strips it
again.  The seal entity is retired with the per-branch capacity rule (at
most one active todo): "modify = dequeue then enqueue" needs multiple active
items to coexist.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import subprocess
from typing import Literal, cast
from uuid import UUID

import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.commands import (
    RecordBundleCommand,
    SetOperation,
    UnsetOperation,
    UpdateRecordCommand,
)
from asgs.commands.models import JsonValue
from asgs.core_records.service import (
    _changed_lifecycle_fields,
    _decode_lifecycle_historical_update,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.local_store.todo_deque import (
    TODO_PRIORITIES,
    TODO_STATUSES,
    DequeState,
    DumpState,
    LocalTodo,
    TodoDeque,
    TodoDequeError,
    TodoPriority,
    TodoStatus,
    todo_migration_imported,
)
from asgs.paths import normalize_repo_path
from asgs.project import ProjectContext
from asgs.records import LoadedRecord
from asgs.transactions.bundle_writer import (
    SemanticBundleAction,
    commit_mcp_semantic_bundle_action,
)
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.mcp_models import McpTransactionPlanV3
from asgs.transactions.mcp_writer import require_catalog_workspace
from asgs.workspaces import WorkspaceCatalog

_IMPORT_RECEIPT_REL = "imports/todo.yaml"
_IMPORT_RECEIPT_SCHEMA = "asgs-todo-import-receipt/v1"

_TRAJ_NAMESPACE = "asgs.exec_traj.v1"
_TRAJ_SCHEMA = "asgs-exec-traj/v1"
_SNAPSHOT_MAX_BYTES = 8 * 1024
_DUMP_RECEIPT_SCHEMA = "asgs-todo-dump-receipt/v1"
_DUMP_RECEIPT_PREFIX = "todos/dumps"

TodoValidationReason = Literal[
    "duplicate_id",
    "invalid_summary",
    "invalid_status",
    "invalid_priority",
    "invalid_module_id",
]


@dataclass(frozen=True)
class TodoValidationFailure:
    """One legacy todo record that could not be mapped to a local Todo."""

    id: str
    reason: TodoValidationReason
    detail: str


@dataclass(frozen=True)
class TodoMigrationItem:
    """One validated legacy todo record that maps onto a local Todo."""

    id: str
    summary: str
    status: TodoStatus
    priority: TodoPriority
    module_id: str | None
    order_index: int

    def to_data(self) -> dict[str, object]:
        return {
            "id": self.id,
            "summary": self.summary,
            "status": self.status,
            "priority": self.priority,
            "module_id": self.module_id,
            "order_index": self.order_index,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> TodoMigrationItem:
        if not isinstance(data, Mapping):
            raise ValueError("migration item must be a mapping")
        item_id = data.get("id")
        summary = data.get("summary")
        status = data.get("status")
        priority = data.get("priority")
        order_index = data.get("order_index")
        if (
            type(item_id) is not str
            or type(summary) is not str
            or type(status) is not str
            or type(priority) is not str
            or type(order_index) is not int
        ):
            raise ValueError("migration item fields are malformed")
        return cls(
            id=item_id,
            summary=summary,
            status=cast(TodoStatus, status),
            priority=cast(TodoPriority, priority),
            module_id=cast(str | None, data.get("module_id")),
            order_index=order_index,
        )


@dataclass(frozen=True)
class TodoPreviewResult:
    """The no-write result of previewing the legacy Git Todo migration."""

    total: int
    importable: tuple[TodoMigrationItem, ...]
    rejected: tuple[TodoValidationFailure, ...]


@dataclass(frozen=True)
class TodoImportResult:
    """The result of importing legacy Git todos into the local deque."""

    request_id: str
    workspace_id: str
    total: int
    imported: tuple[TodoMigrationItem, ...]
    rejected: tuple[TodoValidationFailure, ...]
    already_imported: bool

    def to_data(self) -> dict[str, object]:
        return {
            "schema": _IMPORT_RECEIPT_SCHEMA,
            "request_id": self.request_id,
            "workspace_id": self.workspace_id,
            "total": self.total,
            "imported": [item.to_data() for item in self.imported],
            "rejected": [
                {"id": failure.id, "reason": failure.reason, "detail": failure.detail}
                for failure in self.rejected
            ],
            "already_imported": self.already_imported,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> TodoImportResult:
        if not isinstance(data, Mapping):
            raise ValueError("import receipt must be a mapping")
        request_id = data.get("request_id")
        workspace_id = data.get("workspace_id")
        total = data.get("total")
        imported_raw = data.get("imported")
        rejected_raw = data.get("rejected")
        if (
            type(request_id) is not str
            or type(workspace_id) is not str
            or type(total) is not int
            or not isinstance(imported_raw, (list, tuple))
            or not isinstance(rejected_raw, (list, tuple))
        ):
            raise ValueError("import receipt fields are malformed")
        imported = tuple(
            item for entry in imported_raw for item in (TodoMigrationItem.from_data(entry),)
        )
        rejected = tuple(
            TodoValidationFailure(
                id=cast(str, entry.get("id")),
                reason=cast(TodoValidationReason, entry.get("reason")),
                detail=cast(str, entry.get("detail")),
            )
            for entry in rejected_raw
        )
        return cls(
            request_id=request_id,
            workspace_id=workspace_id,
            total=total,
            imported=imported,
            rejected=rejected,
            already_imported=cast(bool, data.get("already_imported", False)),
        )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _legacy_todos(opened: AsgsApplication) -> tuple[LoadedRecord, ...]:
    return tuple(
        sorted(
            (record for record in opened.records.by_id.values() if record.type == "todo"),
            key=lambda record: record.record_id,
        )
    )


def _validate_legacy_todo(
    record: LoadedRecord,
) -> TodoMigrationItem | TodoValidationFailure:
    """Map one v1 ``todo`` record to a local item, or return a stable failure."""
    data = record.data
    summary = data.get("summary")
    if type(summary) is not str or not summary:
        return TodoValidationFailure(
            record.record_id, "invalid_summary", "summary must be a non-empty string"
        )
    status = data.get("status")
    if type(status) is not str or status not in TODO_STATUSES:
        return TodoValidationFailure(
            record.record_id,
            "invalid_status",
            "status must be one of " + ", ".join(sorted(TODO_STATUSES)),
        )
    priority = data.get("priority")
    if type(priority) is not str or priority not in TODO_PRIORITIES:
        return TodoValidationFailure(
            record.record_id,
            "invalid_priority",
            "priority must be one of " + ", ".join(sorted(TODO_PRIORITIES)),
        )
    module_id = data.get("module_id")
    if module_id is not None:
        if type(module_id) is not str:
            return TodoValidationFailure(
                record.record_id, "invalid_module_id", "module_id must be a string or null"
            )
    order_index = data.get("order_index")
    if type(order_index) is not int:
        order_index = 0
    return TodoMigrationItem(
        id=record.record_id,
        summary=summary,
        status=cast(TodoStatus, status),
        priority=cast(TodoPriority, priority),
        module_id=module_id,
        order_index=order_index,
    )


def _validate_legacy_todos(
    records: tuple[LoadedRecord, ...],
) -> tuple[list[TodoMigrationItem], list[TodoValidationFailure]]:
    """Validate every legacy todo record, rejecting duplicates and bad fields."""
    items: list[TodoMigrationItem] = []
    failures: list[TodoValidationFailure] = []
    seen: set[str] = set()
    for record in records:
        if record.record_id in seen:
            failures.append(
                TodoValidationFailure(record.record_id, "duplicate_id", "duplicate legacy todo id")
            )
            continue
        seen.add(record.record_id)
        mapped = _validate_legacy_todo(record)
        if isinstance(mapped, TodoValidationFailure):
            failures.append(mapped)
        else:
            items.append(mapped)
    return items, failures


def _ordered_items(items: list[TodoMigrationItem]) -> tuple[TodoMigrationItem, ...]:
    return tuple(sorted(items, key=lambda item: (item.order_index, item.id)))


def preview_todo_migration(context: ProjectContext, catalog: WorkspaceCatalog) -> TodoPreviewResult:
    """List and validate the committed v1 ``todo`` records without writing anything.

    The read source is the committed historical snapshot (self-hosted
    carve-out): the v1 ``todo`` Git records exactly as checked in, never the
    working tree and never any projection.
    """
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(catalog) is not WorkspaceCatalog:
        raise TypeError("catalog must be an exact WorkspaceCatalog")
    opened = AsgsApplication.open(context.root)
    records = _legacy_todos(opened)
    items, failures = _validate_legacy_todos(records)
    return TodoPreviewResult(
        total=len(records),
        importable=_ordered_items(items),
        rejected=tuple(failures),
    )


def _replay_import(store: LocalStore) -> TodoImportResult | None:
    """Return the persisted original import result, or None when absent."""
    data = store.read_yaml(_IMPORT_RECEIPT_REL)
    if data is None or not isinstance(data, Mapping):
        return None
    try:
        result = TodoImportResult.from_data(data)
    except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
        raise AsgsError(
            ErrorCode.INVALID_RECORD,
            "Local Todo import receipt is malformed.",
            details={"rel": _IMPORT_RECEIPT_REL},
        ) from None
    return replace(result, already_imported=True)


def import_todo_migration(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    *,
    workspace_id: UUID,
    request_id: str,
) -> TodoImportResult:
    """Validate and import all legacy Git todos into the local deque, idempotently.

    The read source is the committed historical snapshot (self-hosted
    carve-out): the v1 ``todo`` Git records exactly as checked in, never the
    working tree and never any projection.  When the migration has already
    run (``migration.todo_imported`` is set), the persisted original result
    is returned and nothing is re-enqueued.
    """
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(catalog) is not WorkspaceCatalog:
        raise TypeError("catalog must be an exact WorkspaceCatalog")
    if type(workspace_id) is not UUID:
        raise TypeError("workspace_id must be an exact UUID")
    if type(request_id) is not str or not request_id:
        raise TypeError("request_id must be a non-empty string")
    require_catalog_workspace(context, catalog, workspace_id)

    store = LocalStore(context.state_root)
    if todo_migration_imported(store):
        receipt = _replay_import(store)
        if receipt is not None:
            return receipt
        deque = TodoDeque(store)
        replayed_items = tuple(
            TodoMigrationItem(
                id=todo.id,
                summary=todo.summary,
                status=todo.status,
                priority=todo.priority,
                module_id=todo.module_id,
                order_index=todo.order_index,
            )
            for todo in deque.all()
        )
        return TodoImportResult(
            request_id=request_id,
            workspace_id=str(workspace_id),
            total=len(replayed_items),
            imported=replayed_items,
            rejected=(),
            already_imported=True,
        )

    opened = AsgsApplication.open(context.root)
    records = _legacy_todos(opened)
    items, failures = _validate_legacy_todos(records)
    ordered = _ordered_items(items)

    deque = TodoDeque(store)
    now = _utc_now()
    imported: list[TodoMigrationItem] = []
    for index, item in enumerate(ordered):
        deque.enqueue(
            LocalTodo(
                id=item.id,
                type="Todo",
                summary=item.summary,
                status=item.status,
                priority=item.priority,
                module_id=item.module_id,
                order_index=index,
                created_at=now,
                updated_at=now,
            )
        )
        imported.append(
            TodoMigrationItem(
                id=item.id,
                summary=item.summary,
                status=item.status,
                priority=item.priority,
                module_id=item.module_id,
                order_index=index,
            )
        )
    # The imported deque belongs to the current branch (schema v2 owner
    # marking).  A detached HEAD leaves the workspace form untouched — the
    # branch service adopts an unowned deque on first use.
    branch = _current_branch(context)
    if branch is not None:
        deque.set_owner_branch(branch)
    result = TodoImportResult(
        request_id=request_id,
        workspace_id=str(workspace_id),
        total=len(records),
        imported=tuple(imported),
        rejected=tuple(failures),
        already_imported=False,
    )
    store.write_yaml(_IMPORT_RECEIPT_REL, result.to_data())
    store.write_state_field("migration", {"todo_imported": True})
    return result


# ---------------------------------------------------------------------------
# branch deque service
# ---------------------------------------------------------------------------


def _branch_state(store: LocalStore, branch: str) -> DequeState:
    """Return the deque document for one branch, rejecting foreign owners."""
    state = TodoDeque(store).state()
    if state.owner_branch is not None and state.owner_branch != branch:
        raise TodoDequeError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "branch todo deque is owned by another branch.",
            details={"branch": branch, "owner_branch": state.owner_branch},
        )
    return state


def _current_branch(context: ProjectContext) -> str | None:
    """Return the checked-out branch name, or None for a detached HEAD."""
    try:
        completed = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=context.root,
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="strict",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


@dataclass(frozen=True)
class BranchDequeView:
    """Read-only view of one branch deque (breakpoint recovery surface)."""

    branch: str
    owner_branch: str | None
    dump_state: DumpState
    dumped_task_id: str | None
    add_forbidden: bool
    op_forbidden: bool
    deque_revision: int
    todos: tuple[LocalTodo, ...]
    finished: tuple[LocalTodo, ...]

    def __post_init__(self) -> None:
        if type(self.branch) is not str or not self.branch:
            raise TypeError("branch must be a non-empty string")
        if self.owner_branch is not None and type(self.owner_branch) is not str:
            raise TypeError("owner_branch must be a string or null")
        if self.dump_state not in {"none", "dumped"}:
            raise ValueError("dump_state must be none or dumped")
        if self.dumped_task_id is not None and type(self.dumped_task_id) is not str:
            raise TypeError("dumped_task_id must be a string or null")
        if type(self.add_forbidden) is not bool or type(self.op_forbidden) is not bool:
            raise TypeError("add_forbidden/op_forbidden must be booleans")
        if type(self.deque_revision) is not int or self.deque_revision < 1:
            raise ValueError("deque_revision must be a positive integer")
        if any(type(item) is not LocalTodo for item in self.todos):
            raise TypeError("todos must contain LocalTodo values")
        if any(type(item) is not LocalTodo for item in self.finished):
            raise TypeError("finished must contain LocalTodo values")


def branch_deque(context: ProjectContext, *, branch: str) -> BranchDequeView:
    """Return the read-only view of one branch deque."""
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(branch) is not str or not branch:
        raise TypeError("branch must be a non-empty string")
    store = LocalStore(context.state_root)
    state = _branch_state(store, branch)
    deque = TodoDeque(store)
    return BranchDequeView(
        branch=branch,
        owner_branch=state.owner_branch,
        dump_state=state.dump_state,
        dumped_task_id=state.dumped_task_id,
        add_forbidden=state.add_forbidden,
        op_forbidden=state.op_forbidden,
        deque_revision=state.revision,
        todos=deque.all(),
        finished=deque.finished(),
    )


def branch_enqueue_todo(context: ProjectContext, *, branch: str, todo: LocalTodo) -> None:
    """Enqueue one todo into a branch deque.

    An unowned deque is adopted as the branch's deque on first use.  The
    active deque is not capacity-limited (the old one-active-todo rule was
    removed with the seal entity): "modify = dequeue then enqueue" needs
    multiple active items to coexist.  A frozen deque (``op_forbidden``)
    rejects every active operation.
    """
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(branch) is not str or not branch:
        raise TypeError("branch must be a non-empty string")
    if type(todo) is not LocalTodo:
        raise TypeError("todo must be an exact LocalTodo")
    store = LocalStore(context.state_root)
    deque = TodoDeque(store)
    state = _branch_state(store, branch)
    if state.op_forbidden:
        raise TodoDequeError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "branch todo deque is frozen; undo_finished first.",
            details={"branch": branch},
        )
    if state.owner_branch is None:
        deque.set_owner_branch(branch)
    deque.enqueue(todo)


def branch_dequeue_todo(context: ProjectContext, *, branch: str, todo_id: str) -> LocalTodo | None:
    """Remove one active todo from a branch deque (the delete half of modify).

    There is no direct edit: an item written wrongly is dequeued whole and
    re-enqueued, possibly split into several items.  A frozen deque rejects
    even deletion (``op_forbidden``).
    """
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(branch) is not str or not branch:
        raise TypeError("branch must be a non-empty string")
    if type(todo_id) is not str or not todo_id:
        raise TypeError("todo_id must be a non-empty string")
    store = LocalStore(context.state_root)
    deque = TodoDeque(store)
    state = _branch_state(store, branch)
    if state.op_forbidden:
        raise TodoDequeError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "branch todo deque is frozen; undo_finished first.",
            details={"branch": branch},
        )
    return deque.dequeue(todo_id)


def finish_todo(context: ProjectContext, *, branch: str, todo_id: str) -> LocalTodo:
    """Move one active todo into the pure-append finished list.

    The finished item is written exactly once (``updated_at`` refreshed to
    the finish moment) and frozen forever; duplicate finishes are impossible
    because the id leaves the active deque on the first finish.
    """
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(branch) is not str or not branch:
        raise TypeError("branch must be a non-empty string")
    if type(todo_id) is not str or not todo_id:
        raise TypeError("todo_id must be a non-empty string")
    store = LocalStore(context.state_root)
    deque = TodoDeque(store)
    state = _branch_state(store, branch)
    if state.op_forbidden:
        raise TodoDequeError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "branch todo deque is frozen; undo_finished first.",
            details={"branch": branch},
        )
    if todo_id not in state.ordered_ids:
        raise TodoDequeError(
            ErrorCode.RECORD_NOT_FOUND,
            "Local Todo is not in the active deque.",
            details={"todo_id": todo_id, "branch": branch},
        )
    return deque.finish(todo_id)


def _dump_receipt_rel(task_id: str) -> str:
    return f"{_DUMP_RECEIPT_PREFIX}/{normalize_repo_path(task_id)}.yaml"


@dataclass(frozen=True)
class TodoDumpResult:
    """The dump result; a repeated dump replays the original receipt."""

    branch: str
    task_id: str
    request_id: str
    deque_revision: int
    transaction_id: str | None
    transaction_hash: str | None
    idempotent: bool
    already_dumped: bool
    finished_count: int
    add_forbidden: bool
    op_forbidden: bool
    trajectory: Mapping[str, object] | None

    def __post_init__(self) -> None:
        if type(self.branch) is not str or not self.branch:
            raise TypeError("branch must be a non-empty string")
        if type(self.task_id) is not str or not self.task_id:
            raise TypeError("task_id must be a non-empty string")
        if type(self.request_id) is not str or not self.request_id:
            raise TypeError("request_id must be a non-empty string")
        if type(self.deque_revision) is not int or self.deque_revision < 1:
            raise ValueError("deque_revision must be a positive integer")
        if self.transaction_id is not None and type(self.transaction_id) is not str:
            raise TypeError("transaction_id must be a string or null")
        if self.transaction_hash is not None and type(self.transaction_hash) is not str:
            raise TypeError("transaction_hash must be a string or null")
        if type(self.idempotent) is not bool:
            raise TypeError("idempotent must be a boolean")
        if type(self.already_dumped) is not bool:
            raise TypeError("already_dumped must be a boolean")
        if type(self.finished_count) is not int or self.finished_count < 0:
            raise ValueError("finished_count must be a non-negative integer")
        if type(self.add_forbidden) is not bool or type(self.op_forbidden) is not bool:
            raise TypeError("add_forbidden/op_forbidden must be booleans")
        if self.trajectory is not None and not isinstance(self.trajectory, Mapping):
            raise TypeError("trajectory must be a mapping or null")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable dump receipt mapping."""
        return {
            "schema": _DUMP_RECEIPT_SCHEMA,
            "branch": self.branch,
            "task_id": self.task_id,
            "request_id": self.request_id,
            "deque_revision": self.deque_revision,
            "transaction_id": self.transaction_id,
            "transaction_hash": self.transaction_hash,
            "idempotent": self.idempotent,
            "already_dumped": self.already_dumped,
            "finished_count": self.finished_count,
            "add_forbidden": self.add_forbidden,
            "op_forbidden": self.op_forbidden,
            "trajectory": self.trajectory,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> TodoDumpResult:
        """Rebuild one dump receipt from its stored mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("dump receipt must be a mapping")
        branch = data.get("branch")
        task_id = data.get("task_id")
        request_id = data.get("request_id")
        deque_revision = data.get("deque_revision")
        transaction_id = data.get("transaction_id")
        transaction_hash = data.get("transaction_hash")
        idempotent = data.get("idempotent")
        already_dumped = data.get("already_dumped")
        finished_count = data.get("finished_count")
        add_forbidden = data.get("add_forbidden")
        op_forbidden = data.get("op_forbidden")
        trajectory = data.get("trajectory")
        if (
            type(branch) is not str
            or type(task_id) is not str
            or type(request_id) is not str
            or type(deque_revision) is not int
            or (transaction_id is not None and type(transaction_id) is not str)
            or (transaction_hash is not None and type(transaction_hash) is not str)
            or type(idempotent) is not bool
            or type(already_dumped) is not bool
            or type(finished_count) is not int
            or type(add_forbidden) is not bool
            or type(op_forbidden) is not bool
            or (trajectory is not None and not isinstance(trajectory, Mapping))
        ):
            raise ValueError("dump receipt fields are malformed")
        return cls(
            branch=branch,
            task_id=task_id,
            request_id=request_id,
            deque_revision=deque_revision,
            transaction_id=transaction_id,
            transaction_hash=transaction_hash,
            idempotent=idempotent,
            already_dumped=already_dumped,
            finished_count=finished_count,
            add_forbidden=add_forbidden,
            op_forbidden=op_forbidden,
            trajectory=cast(Mapping[str, object], trajectory) if trajectory is not None else None,
        )


@dataclass(frozen=True)
class TodoUndoResult:
    """The undo result: the Task loses its exec_traj and the deque unfreezes.

    Undo has no receipt: a repeated undo is the stable "nothing to undo"
    error, mirroring the retired unseal behavior.  The dump receipt is
    deleted with the dump mark.
    """

    branch: str
    task_id: str
    request_id: str
    deque_revision: int
    transaction_id: str | None
    transaction_hash: str | None
    add_forbidden: bool
    op_forbidden: bool

    def __post_init__(self) -> None:
        if type(self.branch) is not str or not self.branch:
            raise TypeError("branch must be a non-empty string")
        if type(self.task_id) is not str or not self.task_id:
            raise TypeError("task_id must be a non-empty string")
        if type(self.request_id) is not str or not self.request_id:
            raise TypeError("request_id must be a non-empty string")
        if type(self.deque_revision) is not int or self.deque_revision < 1:
            raise ValueError("deque_revision must be a positive integer")
        if self.transaction_id is not None and type(self.transaction_id) is not str:
            raise TypeError("transaction_id must be a string or null")
        if self.transaction_hash is not None and type(self.transaction_hash) is not str:
            raise TypeError("transaction_hash must be a string or null")
        if type(self.add_forbidden) is not bool or type(self.op_forbidden) is not bool:
            raise TypeError("add_forbidden/op_forbidden must be booleans")


def _replay_dump(store: LocalStore, task_id: str) -> TodoDumpResult | None:
    """Return the persisted original dump result, or None when absent."""
    data = store.read_yaml(_dump_receipt_rel(task_id))
    if data is None:
        return None
    if not isinstance(data, Mapping):
        raise TodoDequeError(
            ErrorCode.INVALID_RECORD,
            "Local Todo dump receipt is malformed.",
            details={"task_id": task_id},
        )
    try:
        result = TodoDumpResult.from_data(data)
    except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
        raise TodoDequeError(
            ErrorCode.INVALID_RECORD,
            "Local Todo dump receipt is malformed.",
            details={"task_id": task_id},
        ) from None
    return replace(result, already_dumped=True)


def _snapshot_bytes(payload: Mapping[str, object]) -> int:
    return len(yaml.safe_dump(payload, allow_unicode=True, sort_keys=True).encode("utf-8"))


def _truncated_trajectory(payload: Mapping[str, object]) -> Mapping[str, object]:
    """Shrink the finished summaries (in list order) to fit the 8 KiB cap.

    Every summary stays non-empty: the core Registry's ``empty_business_text``
    diagnostic rejects empty text inside annotations, so each item keeps at
    least one character plus the ellipsis and the remaining budget is
    consumed in list order.
    """
    inner = dict(cast(Mapping[str, object], payload[_TRAJ_NAMESPACE]))
    finished_raw = inner.get("finished")
    if not isinstance(finished_raw, (list, tuple)) or not finished_raw:
        raise TodoDequeError(
            ErrorCode.INVALID_RECORD,
            "exec_traj exceeds the 8 KiB cap and has no finished list to truncate.",
        )
    items = [dict(cast(Mapping[str, object], item)) for item in finished_raw]
    original_summaries = [item.get("summary") for item in items]
    emptied = [{**item, "summary": ""} for item in items]
    inner = {**inner, "truncated": True}
    fixed = _snapshot_bytes({_TRAJ_NAMESPACE: {**inner, "finished": emptied}})
    budget = _SNAPSHOT_MAX_BYTES - fixed
    min_per_item = 4  # one character plus the UTF-8 ellipsis
    if budget < min_per_item * len(items):
        raise TodoDequeError(
            ErrorCode.INVALID_RECORD,
            "exec_traj metadata alone exceeds the 8 KiB cap.",
        )
    # Refit summaries in list order, each clamped to the remaining budget
    # while reserving the minimal tail for every later item.
    remaining = budget
    fitted: list[dict[str, object]] = []
    for index, (item, summary) in enumerate(zip(items, original_summaries)):
        if type(summary) is not str:
            raise TodoDequeError(
                ErrorCode.INVALID_RECORD,
                "exec_traj finished summary is malformed.",
            )
        reserve = min_per_item * (len(items) - index - 1)
        usable = remaining - 3 - reserve  # room for the ellipsis + later items
        if usable < 0:  # pragma: no cover - guaranteed by the budget check
            usable = 0
        kept = summary.encode("utf-8")[:usable]
        fitted.append({**item, "summary": kept.decode("utf-8", errors="ignore") + "…"})
        remaining -= len(kept) + 3
    return {_TRAJ_NAMESPACE: {**inner, "finished": fitted}}


def _build_exec_traj(
    state: DequeState, branch: str, finished: tuple[LocalTodo, ...]
) -> Mapping[str, object]:
    """Construct the weak-credential trajectory of the finished list (8 KiB cap).

    The stored shape is wrapped under the ``asgs.exec_traj.v1`` namespace:
    the core Registry's ``annotations`` kind requires dotted-namespace keys,
    so the flat trajectory fields live under the versioned namespace key.
    ``dumped_at`` / ``dumped_by_agent_profile_id`` carry the dump metadata
    that used to live in the deque's retired seal fields; the dumper's
    profile identity is not plumbed into this service yet, so it stays None
    (spec §8.6 claim/epoch fields remain deferred).
    """
    finished_payload = [
        {
            key: data[key]
            for key in (
                "id",
                "summary",
                "status",
                "priority",
                "module_id",
                "order_index",
                "created_at",
                "updated_at",
            )
        }
        for data in (item.to_data() for item in finished)
    ]
    inner: dict[str, object] = {
        "schema": _TRAJ_SCHEMA,
        "branch": branch,
        "deque_revision": state.revision,
        "dumped_at": _utc_now(),
        "dumped_by_agent_profile_id": None,
        "finished": finished_payload,
        "truncated": False,
    }
    payload: Mapping[str, object] = {_TRAJ_NAMESPACE: inner}
    if _snapshot_bytes(payload) <= _SNAPSHOT_MAX_BYTES:
        return payload
    return _truncated_trajectory(payload)


def _invalid_todo_target(task_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Todo lifecycle target is invalid.",
        details={"task_id": task_id},
    )


def _task_already_dumped(task_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Task already has an exec_traj.",
        details={"task_id": task_id},
    )


def _task_has_no_trajectory(task_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Task has no exec_traj to undo.",
        details={"task_id": task_id},
    )


def _resolved_dump_finished_bundle(
    opened: AsgsApplication,
    *,
    workspace_id: UUID,
    request_id: str,
    task_id: str,
    expected_revision: int,
    trajectory: Mapping[str, object],
) -> RecordBundleCommand:
    """Resolve the one fresh dump bundle while the writer holds its lock."""
    task = opened.records.by_id.get(task_id)
    if task is None or task.type != "Task":
        raise _invalid_todo_target(task_id)
    if task.data.get("exec_traj") is not None:
        raise _task_already_dumped(task_id)
    # The trajectory is JSON-valid by construction: the core Registry's
    # ``annotations`` kind rejects non-JSON values at record validation time.
    trajectory_value = cast(JsonValue, trajectory)
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="todo_dump_finished",
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="Task",
                record_id=task_id,
                expected_revision=expected_revision,
                operations=(SetOperation(field="exec_traj", value=trajectory_value),),
            ),
        ),
    )


def _reconstruct_dump_finished_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    task_id: str,
    expected_revision: int,
) -> RecordBundleCommand:
    """Reconstruct the dump bundle proven by durable v3 history.

    This matcher never reads live records or a Registry.  It rejects any
    effect that could not have been issued by the one typed dump action, then
    hands the reconstructed raw command back to the standard evidence
    validator for exact paths, hashes, metadata, and before/after validation.
    """
    before, after = _decode_lifecycle_historical_update(plan)
    if (
        before.record_id != task_id
        or after.record_id != task_id
        or before.record_type != "Task"
        or after.record_type != "Task"
        or before.revision != expected_revision
        or after.revision != expected_revision + 1
    ):
        raise ValueError("todo dump history does not match the Task")
    if "exec_traj" not in before.data or "exec_traj" not in after.data:
        raise ValueError("todo dump history must add one exec_traj")
    if _changed_lifecycle_fields(before.data, after.data) != frozenset({"exec_traj"}):
        raise ValueError("todo dump history changed more than exec_traj")
    trajectory = after.data["exec_traj"]
    if not isinstance(trajectory, Mapping):
        raise ValueError("todo dump history trajectory is not a mapping")
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="todo_dump_finished",
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="Task",
                record_id=task_id,
                expected_revision=expected_revision,
                operations=(SetOperation(field="exec_traj", value=cast(JsonValue, trajectory)),),
            ),
        ),
    )


def _dump_finished_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    task_id: str,
    expected_revision: int,
    branch: str,
    trajectory: Mapping[str, object],
) -> str:
    """Bind a dump request to its exact trajectory, not just its raw writes.

    Including the trajectory makes the fingerprint era-precise: a reused
    request_id after undo/reseed (a different trajectory) is a request-id
    reuse, while the same dumped era replays idempotently.
    """
    return semantic_hash(
        {
            "schema": "asgs-mcp-todo-dump-finished-action/v1",
            "action": "todo_dump_finished",
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "task_id": task_id,
            "expected_revision": expected_revision,
            "branch": branch,
            "trajectory": trajectory,
        }
    )


def _resolved_todo_undo_bundle(
    opened: AsgsApplication,
    *,
    workspace_id: UUID,
    request_id: str,
    task_id: str,
    expected_revision: int,
) -> RecordBundleCommand:
    """Resolve the one fresh undo bundle while the writer holds its lock."""
    task = opened.records.by_id.get(task_id)
    if task is None or task.type != "Task":
        raise _invalid_todo_target(task_id)
    if task.data.get("exec_traj") is None:
        raise _task_has_no_trajectory(task_id)
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="todo_undo_finished",
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="Task",
                record_id=task_id,
                expected_revision=expected_revision,
                operations=(UnsetOperation(field="exec_traj"),),
            ),
        ),
    )


def _reconstruct_todo_undo_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    task_id: str,
    expected_revision: int,
) -> RecordBundleCommand:
    """Reconstruct the undo bundle proven by durable v3 history.

    This matcher never reads live records or a Registry.  It rejects any
    effect that could not have been issued by the one typed undo action, then
    hands the reconstructed raw command back to the standard evidence
    validator for exact paths, hashes, metadata, and before/after validation.
    """
    before, after = _decode_lifecycle_historical_update(plan)
    if (
        before.record_id != task_id
        or after.record_id != task_id
        or before.record_type != "Task"
        or after.record_type != "Task"
        or before.revision != expected_revision
        or after.revision != expected_revision + 1
    ):
        raise ValueError("todo undo history does not match the Task")
    if "exec_traj" not in before.data or "exec_traj" in after.data:
        raise ValueError("todo undo history must remove one exec_traj")
    if _changed_lifecycle_fields(before.data, after.data) != frozenset({"exec_traj"}):
        raise ValueError("todo undo history changed more than exec_traj")
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="todo_undo_finished",
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="Task",
                record_id=task_id,
                expected_revision=expected_revision,
                operations=(UnsetOperation(field="exec_traj"),),
            ),
        ),
    )


def _todo_undo_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    task_id: str,
    expected_revision: int,
    branch: str,
) -> str:
    """Bind an undo request to its exact Task update, not just its raw writes."""
    return semantic_hash(
        {
            "schema": "asgs-mcp-todo-undo-finished-action/v1",
            "action": "todo_undo_finished",
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "task_id": task_id,
            "expected_revision": expected_revision,
            "branch": branch,
        }
    )


def dump_todo_finished(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    *,
    workspace_id: UUID,
    request_id: str,
    task_id: str,
    expected_revision: int,
    branch: str,
) -> TodoDumpResult:
    """Dump one branch deque's finished trajectory into ``task.exec_traj``.

    Hard condition: the active deque must be empty (whatever the reason —
    finish or remove the remaining items first) and the finished list must be
    non-empty ("nothing finished to dump" is a stable error).  A repeated
    dump (``dump_state == dumped``) returns the original result from its
    receipt without constructing a bundle — idempotency lives here, before
    any validator could see a ``before`` that already carries a trajectory.
    The deque is marked dumped — and frozen: ``add_forbidden`` /
    ``op_forbidden`` — only after the bundle commits.
    """
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(catalog) is not WorkspaceCatalog:
        raise TypeError("catalog must be an exact WorkspaceCatalog")
    if type(workspace_id) is not UUID:
        raise TypeError("workspace_id must be an exact UUID")
    if type(request_id) is not str or not request_id:
        raise TypeError("request_id must be a non-empty string")
    if type(task_id) is not str or not task_id:
        raise TypeError("task_id must be a non-empty string")
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("expected_revision must be a positive integer")
    if type(branch) is not str or not branch:
        raise TypeError("branch must be a non-empty string")
    store = LocalStore(context.state_root)
    deque = TodoDeque(store)
    state = _branch_state(store, branch)
    if state.dump_state == "dumped":
        dumped_task_id = state.dumped_task_id
        assert dumped_task_id is not None  # DequeState requires it for a dumped deque.
        receipt = _replay_dump(store, dumped_task_id)
        if receipt is None:
            raise TodoDequeError(
                ErrorCode.INVALID_RECORD,
                "Local Todo dump receipt is missing.",
                details={"task_id": dumped_task_id},
            )
        return receipt
    if state.ordered_ids:
        raise TodoDequeError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "todo must be empty before dumping; finish or remove the remaining items.",
            details={"branch": branch, "remaining": list(state.ordered_ids)},
        )
    if not state.finished_ids:
        raise TodoDequeError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "nothing finished to dump.",
            details={"branch": branch},
        )
    trajectory = _build_exec_traj(state, branch, deque.finished())
    request_fingerprint = _dump_finished_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        task_id=task_id,
        expected_revision=expected_revision,
        branch=branch,
        trajectory=trajectory,
    )
    semantic_action = SemanticBundleAction(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="todo_dump_finished",
        request_fingerprint=request_fingerprint,
        resolve_bundle=lambda opened: _resolved_dump_finished_bundle(
            opened,
            workspace_id=workspace_id,
            request_id=request_id,
            task_id=task_id,
            expected_revision=expected_revision,
            trajectory=trajectory,
        ),
        historical_matcher=lambda plan: _reconstruct_dump_finished_historical_bundle(
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            task_id=task_id,
            expected_revision=expected_revision,
        ),
    )
    committed = commit_mcp_semantic_bundle_action(context, catalog, semantic_action)
    deque.mark_dumped(task_id)
    result = TodoDumpResult(
        branch=branch,
        task_id=task_id,
        request_id=request_id,
        deque_revision=state.revision,
        transaction_id=committed.transaction_id,
        transaction_hash=committed.transaction_hash,
        idempotent=committed.idempotent,
        already_dumped=False,
        finished_count=len(state.finished_ids),
        add_forbidden=True,
        op_forbidden=True,
        trajectory=trajectory,
    )
    store.write_yaml(_dump_receipt_rel(task_id), result.to_data())
    return result


def undo_todo_finished(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    *,
    workspace_id: UUID,
    request_id: str,
    task_id: str,
    expected_revision: int,
    branch: str,
) -> TodoUndoResult:
    """Undo a finished dump: strip ``task.exec_traj`` and unfreeze the deque.

    Preconditions: the deque is dumped (``dump_state == dumped``) and the
    given task is the one the trajectory was dumped into.  Only the append
    right is restored — finished items stay frozen forever.  Undo has no
    receipt: a repeated undo hits the stable "nothing to undo" error, and a
    mid-commit failure leaves the deque dumped so a retry replays the
    transaction before clearing the mark.
    """
    if type(context) is not ProjectContext:
        raise TypeError("context must be an exact ProjectContext")
    if type(catalog) is not WorkspaceCatalog:
        raise TypeError("catalog must be an exact WorkspaceCatalog")
    if type(workspace_id) is not UUID:
        raise TypeError("workspace_id must be an exact UUID")
    if type(request_id) is not str or not request_id:
        raise TypeError("request_id must be a non-empty string")
    if type(task_id) is not str or not task_id:
        raise TypeError("task_id must be a non-empty string")
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("expected_revision must be a positive integer")
    if type(branch) is not str or not branch:
        raise TypeError("branch must be a non-empty string")
    store = LocalStore(context.state_root)
    deque = TodoDeque(store)
    state = _branch_state(store, branch)
    if state.dump_state != "dumped":
        raise TodoDequeError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "nothing to undo; the branch deque was not dumped.",
            details={"branch": branch},
        )
    if state.dumped_task_id != task_id:
        raise TodoDequeError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "task_id does not match the dumped task.",
            details={"branch": branch, "dumped_task_id": state.dumped_task_id, "task_id": task_id},
        )
    request_fingerprint = _todo_undo_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        task_id=task_id,
        expected_revision=expected_revision,
        branch=branch,
    )
    semantic_action = SemanticBundleAction(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="todo_undo_finished",
        request_fingerprint=request_fingerprint,
        resolve_bundle=lambda opened: _resolved_todo_undo_bundle(
            opened,
            workspace_id=workspace_id,
            request_id=request_id,
            task_id=task_id,
            expected_revision=expected_revision,
        ),
        historical_matcher=lambda plan: _reconstruct_todo_undo_historical_bundle(
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            task_id=task_id,
            expected_revision=expected_revision,
        ),
    )
    committed = commit_mcp_semantic_bundle_action(context, catalog, semantic_action)
    deque.mark_undumped()
    store.delete(_dump_receipt_rel(task_id))
    final_state = deque.state()
    return TodoUndoResult(
        branch=branch,
        task_id=task_id,
        request_id=request_id,
        deque_revision=final_state.revision,
        transaction_id=committed.transaction_id,
        transaction_hash=committed.transaction_hash,
        add_forbidden=False,
        op_forbidden=False,
    )


__all__ = [
    "BranchDequeView",
    "TodoDumpResult",
    "TodoImportResult",
    "TodoMigrationItem",
    "TodoPreviewResult",
    "TodoUndoResult",
    "TodoValidationFailure",
    "TodoValidationReason",
    "branch_deque",
    "branch_dequeue_todo",
    "branch_enqueue_todo",
    "dump_todo_finished",
    "finish_todo",
    "import_todo_migration",
    "preview_todo_migration",
    "undo_todo_finished",
]
