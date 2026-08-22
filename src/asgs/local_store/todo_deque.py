"""Ordered Todo deque persisted in the local persistence area.

Phase 2 Task 2: ``TodoDeque(store)`` is an ordered queue of local Todo items
backed by ``LocalStore``.  ``todos/deque.yaml`` holds the ordered id sequence
plus a head index; ``todos/{id}.yaml`` holds one item per Todo.  The deque
order is the core invariant (head/tail semantics) and is self-checked after
every write, so a torn local area surfaces a stable error instead of silent
reordering.

Todo boundary Step A: ``deque.yaml`` moves to schema v2, adding the branch
owner (``owner_branch``), the deque-level seal metadata (``seal_state`` /
``sealed_at`` / ``sealed_by_agent_profile_id`` / ``dump_state`` /
``dumped_task_id``), and a document ``revision``.  v1 files (no owner) keep
reading as the workspace/migration form; every write upgrades to v2.

Todo entity revision: ``deque.yaml`` moves to schema v3.  The seal entity is
retired (degraded to the ``dump_finished`` / ``undo_finished`` operations):
the seal trio is removed, and the document gains the pure-append
``finished_ids`` list (the frozen execution trajectory) plus the two
document-level gate flags ``add_forbidden`` (append to finished blocked) and
``op_forbidden`` (active deque operations blocked).  ``dump_state`` /
``dumped_task_id`` stay: the merge gate and dump idempotency depend on them.
v1 and v2 files keep reading (a v2 sealed deque reads as an open deque with
whatever items remain); every write upgrades to v3.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Literal, cast

from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore

TodoStatus = Literal["pending", "active", "in_progress", "blocked", "done", "cancelled"]
TodoPriority = Literal["low", "medium", "high", "critical"]

TODO_STATUSES: frozenset[str] = frozenset(
    {"pending", "active", "in_progress", "blocked", "done", "cancelled"}
)
TODO_PRIORITIES: frozenset[str] = frozenset({"low", "medium", "high", "critical"})

_DEQUE_SCHEMA = "asgs-local-todo-deque/v3"
_DEQUE_SCHEMA_V2 = "asgs-local-todo-deque/v2"
_DEQUE_SCHEMA_V1 = "asgs-local-todo-deque/v1"
_DEQUE_REL = "todos/deque.yaml"

DumpState = Literal["none", "dumped"]


class TodoDequeError(AsgsError):
    """A TodoDeque operation failed."""


class CorruptTodoDequeError(TodoDequeError):
    """Stored deque or Todo YAML violates the deque invariants."""


def _corrupt_deque(message: str) -> CorruptTodoDequeError:
    return CorruptTodoDequeError(
        ErrorCode.INVALID_RECORD,
        message,
        details={"rel": _DEQUE_REL},
    )


def _todo_rel(todo_id: str) -> str:
    return f"todos/{todo_id}.yaml"


def _finished_rel(todo_id: str) -> str:
    return f"todos/finished/{todo_id}.yaml"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def todo_migration_imported(store: LocalStore) -> bool:
    """Return whether the local Todo migration flag is set in local state.yaml."""
    migration = store.read_state_document().get("migration")
    if not isinstance(migration, Mapping):
        return False
    return migration.get("todo_imported") is True


@dataclass(frozen=True)
class LocalTodo:
    """One local Todo item, sharing the v1 ``todo`` fields plus local extras."""

    id: str
    type: Literal["Todo"]
    summary: str
    status: TodoStatus
    priority: TodoPriority
    module_id: str | None
    order_index: int
    created_at: str
    updated_at: str

    def __post_init__(self) -> None:
        if type(self.id) is not str or not self.id:
            raise TypeError("todo id must be a non-empty string")
        if self.type != "Todo":
            raise TypeError("todo type must be 'Todo'")
        if type(self.summary) is not str:
            raise TypeError("todo summary must be a string")
        if type(self.status) is not str or self.status not in TODO_STATUSES:
            raise ValueError(f"invalid Todo status: {self.status!r}")
        if type(self.priority) is not str or self.priority not in TODO_PRIORITIES:
            raise ValueError(f"invalid Todo priority: {self.priority!r}")
        if self.module_id is not None and type(self.module_id) is not str:
            raise TypeError("todo module_id must be a string or null")
        if type(self.order_index) is not int:
            raise TypeError("todo order_index must be an integer")
        if type(self.created_at) is not str or not self.created_at:
            raise TypeError("todo created_at must be a non-empty string")
        if type(self.updated_at) is not str or not self.updated_at:
            raise TypeError("todo updated_at must be a non-empty string")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping persisted for this Todo."""
        return {
            "id": self.id,
            "type": self.type,
            "summary": self.summary,
            "status": self.status,
            "priority": self.priority,
            "module_id": self.module_id,
            "order_index": self.order_index,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> LocalTodo:
        """Rebuild one LocalTodo from its stored mapping, validating the shape."""
        if not isinstance(data, Mapping):
            raise TypeError("todo data must be a mapping")
        try:
            return cls(
                id=cast(str, data.get("id")),
                type=cast(Literal["Todo"], data.get("type")),
                summary=cast(str, data.get("summary")),
                status=cast(TodoStatus, data.get("status")),
                priority=cast(TodoPriority, data.get("priority")),
                module_id=cast(str | None, data.get("module_id")),
                order_index=cast(int, data.get("order_index")),
                created_at=cast(str, data.get("created_at")),
                updated_at=cast(str, data.get("updated_at")),
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local Todo data") from None


@dataclass(frozen=True)
class DequeState:
    """The validated deque document (schema v3, v1/v2 defaults filled in)."""

    ordered_ids: tuple[str, ...]
    head_index: int
    revision: int
    owner_branch: str | None
    finished_ids: tuple[str, ...]
    add_forbidden: bool
    op_forbidden: bool
    dump_state: DumpState
    dumped_task_id: str | None

    def __post_init__(self) -> None:
        if any(type(item) is not str or not item for item in self.ordered_ids):
            raise ValueError("deque ordered_ids must be non-empty strings")
        if type(self.head_index) is not int or not (0 <= self.head_index <= len(self.ordered_ids)):
            raise ValueError("deque head_index is out of range")
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("deque revision must be a positive integer")
        if self.owner_branch is not None and (
            type(self.owner_branch) is not str or not self.owner_branch
        ):
            raise ValueError("deque owner_branch must be a non-empty string or null")
        if any(type(item) is not str or not item for item in self.finished_ids):
            raise ValueError("deque finished_ids must be non-empty strings")
        if len(set(self.finished_ids)) != len(self.finished_ids):
            raise ValueError("deque finished_ids contains duplicates")
        if type(self.add_forbidden) is not bool or type(self.op_forbidden) is not bool:
            raise ValueError("deque add_forbidden/op_forbidden must be booleans")
        if self.dump_state not in {"none", "dumped"}:
            raise ValueError("deque dump_state must be none or dumped")
        if self.dump_state == "dumped" and (
            type(self.dumped_task_id) is not str or not self.dumped_task_id
        ):
            raise ValueError("a dumped deque requires dumped_task_id")
        if self.dump_state == "none" and self.dumped_task_id is not None:
            raise ValueError("an undumped deque cannot carry dumped_task_id")


class TodoDeque:
    """An ordered, LocalStore-persisted Todo queue with a self-checked invariant.

    ``ordered_ids`` in ``deque.yaml`` is the source of the deque order; ``all()``
    returns items in exactly that order, ``head()`` is the front item, and every
    mutation verifies the invariant before returning.

    The deque stays a generic two-ended queue: the per-branch capacity rule
    was removed by the todo entity revision — the "modify = dequeue then
    enqueue" semantics require multiple active items to coexist, and the rule
    lived only in the branch deque service, never here.  ``finished_ids`` is
    the pure-append trajectory: ``finish`` moves one active item into
    ``todos/finished/{id}.yaml`` exactly once and no write path ever touches
    a finished item again.  When ``op_forbidden`` is true the active deque is
    frozen (enqueue/dequeue/finish all reject) and when ``add_forbidden`` is
    true even finished appends are blocked — both are set only by the dump
    and cleared only by the undo.
    """

    def __init__(self, store: LocalStore) -> None:
        if type(store) is not LocalStore:
            raise TypeError("store must be an exact LocalStore")
        self._store = store

    def all(self) -> tuple[LocalTodo, ...]:
        """Return every active queued Todo in deque order."""
        state = self._load_deque()
        return tuple(self._read_todo(item_id) for item_id in state.ordered_ids)

    def finished(self) -> tuple[LocalTodo, ...]:
        """Return every finished Todo in append order (the trajectory)."""
        state = self._load_deque()
        return tuple(self._read_finished_todo(item_id) for item_id in state.finished_ids)

    def state(self) -> DequeState:
        """Return the validated deque document state."""
        return self._load_deque()

    def enqueue(self, todo: LocalTodo) -> None:
        """Append one Todo to the tail of the active deque."""
        if type(todo) is not LocalTodo:
            raise TypeError("todo must be an exact LocalTodo")
        state = self._load_deque()
        self._require_operable(state)
        if todo.id in state.ordered_ids:
            raise TodoDequeError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "Todo is already in the deque.",
                details={"todo_id": todo.id},
            )
        self._store.write_yaml(_todo_rel(todo.id), todo.to_data())
        self._write_deque(replace(state, ordered_ids=(*state.ordered_ids, todo.id)))
        self._check_invariant()

    def dequeue(self, todo_id: str) -> LocalTodo | None:
        """Remove one active Todo from the deque by id, or return None when absent.

        Deletion is the "modify = dequeue then enqueue" removal half and
        touches active items only; finished items have no deletion path.
        """
        if type(todo_id) is not str or not todo_id:
            raise TypeError("todo_id must be a non-empty string")
        state = self._load_deque()
        self._require_operable(state)
        if todo_id not in state.ordered_ids:
            return None
        removed = self._read_todo(todo_id)
        self._store.delete(_todo_rel(todo_id))
        self._write_deque(
            replace(
                state,
                ordered_ids=tuple(item for item in state.ordered_ids if item != todo_id),
            )
        )
        self._check_invariant()
        return removed

    def finish(self, todo_id: str) -> LocalTodo:
        """Move one active Todo into the pure-append finished list.

        The finished item file ``todos/finished/{id}.yaml`` is written exactly
        once (``updated_at`` refreshed to the finish moment), the active file
        is removed, and ``finished_ids`` is appended in one document write.
        A finished item is frozen forever: no write path reaches it again.
        """
        if type(todo_id) is not str or not todo_id:
            raise TypeError("todo_id must be a non-empty string")
        state = self._load_deque()
        self._require_operable(state)
        if todo_id not in state.ordered_ids:
            raise TodoDequeError(
                ErrorCode.RECORD_NOT_FOUND,
                "Local Todo is not in the active deque.",
                details={"todo_id": todo_id},
            )
        target = _finished_rel(todo_id)
        if self._store.read_yaml(target) is not None:
            raise TodoDequeError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "finished todo file already exists; append-only invariant violated.",
                details={"todo_id": todo_id},
            )
        todo = self._read_todo(todo_id)
        finished = replace(todo, updated_at=_utc_now())
        self._store.write_yaml(target, finished.to_data())
        self._store.delete(_todo_rel(todo_id))
        self._write_deque(
            replace(
                state,
                ordered_ids=tuple(item for item in state.ordered_ids if item != todo_id),
                finished_ids=(*state.finished_ids, todo_id),
            )
        )
        self._check_invariant()
        return finished

    def head(self) -> LocalTodo | None:
        """Return the front Todo, or None for an empty deque."""
        state = self._load_deque()
        if not state.ordered_ids:
            return None
        return self._read_todo(state.ordered_ids[state.head_index])

    def set_owner_branch(self, branch: str) -> None:
        """Mark the deque as owned by one branch (idempotent for the same branch)."""
        if type(branch) is not str or not branch:
            raise TypeError("branch must be a non-empty string")
        state = self._load_deque()
        if state.owner_branch == branch:
            return
        if state.owner_branch is not None:
            raise TodoDequeError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "branch todo deque is owned by another branch.",
                details={"owner_branch": state.owner_branch, "branch": branch},
            )
        self._write_deque(replace(state, owner_branch=branch))
        self._check_invariant()

    def mark_dumped(self, task_id: str) -> None:
        """Record the dump and freeze the deque (idempotent for the same task).

        Dump is the only freeze action: after it the finished list can no
        longer be appended to (``add_forbidden``) and the active deque can no
        longer be operated on (``op_forbidden``), until ``mark_undumped``
        restores the append right — never the modify right.
        """
        if type(task_id) is not str or not task_id:
            raise TypeError("task_id must be a non-empty string")
        state = self._load_deque()
        if state.dump_state == "dumped":
            if state.dumped_task_id == task_id:
                return  # idempotent: a repeated dump replays its receipt.
            raise TodoDequeError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "branch todo deque was already dumped.",
                details={
                    "branch": state.owner_branch,
                    "dumped_task_id": state.dumped_task_id,
                    "task_id": task_id,
                },
            )
        self._write_deque(
            replace(
                state,
                dump_state="dumped",
                dumped_task_id=task_id,
                add_forbidden=True,
                op_forbidden=True,
            )
        )
        self._check_invariant()

    def mark_undumped(self) -> None:
        """Clear the dump mark and restore the append/operate rights.

        The undo restores only the right to append to the finished list;
        finished items themselves stay frozen (the append-only invariant
        never weakens).
        """
        state = self._load_deque()
        if state.dump_state != "dumped":
            raise TodoDequeError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "branch todo deque is not dumped.",
                details={"branch": state.owner_branch},
            )
        self._write_deque(
            replace(
                state,
                dump_state="none",
                dumped_task_id=None,
                add_forbidden=False,
                op_forbidden=False,
            )
        )
        self._check_invariant()

    # -- internals -------------------------------------------------------

    def _require_operable(self, state: DequeState) -> None:
        if state.op_forbidden:
            raise TodoDequeError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "branch todo deque is frozen; undo_finished first.",
                details={"branch": state.owner_branch},
            )

    def _load_deque(self) -> DequeState:
        """Return the validated deque document, accepting v1, v2, and v3 schemas.

        v1 files carry no owner and no lifecycle metadata: they are the
        workspace/migration form.  v2 files carry the seal metadata of the
        retired seal entity; the seal fields are ignored — a v2 sealed deque
        reads as an open deque with whatever items remain, because the new
        dump hard condition (todo empty) makes the old sealed state
        unrepresentable, and the trajectory data already lives in the dump
        receipt and the Task record.  Every write upgrades to v3.
        """
        document = self._store.read_yaml(_DEQUE_REL)
        if document is None:
            return DequeState(
                ordered_ids=(),
                head_index=0,
                revision=1,
                owner_branch=None,
                finished_ids=(),
                add_forbidden=False,
                op_forbidden=False,
                dump_state="none",
                dumped_task_id=None,
            )
        if not isinstance(document, Mapping):
            raise _corrupt_deque("deque.yaml must be a mapping")
        schema = document.get("schema")
        if schema not in {_DEQUE_SCHEMA, _DEQUE_SCHEMA_V2, _DEQUE_SCHEMA_V1}:
            raise _corrupt_deque("deque.yaml has an unexpected schema")
        ordered = document.get("ordered_ids")
        if type(ordered) is not list or any(type(item) is not str or not item for item in ordered):
            raise _corrupt_deque("deque ordered_ids must be a list of non-empty strings")
        if len(set(ordered)) != len(ordered):
            raise _corrupt_deque("deque ordered_ids contains duplicates")
        head_index = document.get("head_index")
        if type(head_index) is not int or not (0 <= head_index <= len(ordered)):
            raise _corrupt_deque("deque head_index is out of range")
        finished = document.get("finished_ids")
        if finished is None:
            finished = []
        if type(finished) is not list or any(
            type(item) is not str or not item for item in finished
        ):
            raise _corrupt_deque("deque finished_ids must be a list of non-empty strings")
        if len(set(finished)) != len(finished):
            raise _corrupt_deque("deque finished_ids contains duplicates")
        add_forbidden = document.get("add_forbidden", False)
        op_forbidden = document.get("op_forbidden", False)
        if type(add_forbidden) is not bool or type(op_forbidden) is not bool:
            raise _corrupt_deque("deque add_forbidden/op_forbidden must be booleans")
        try:
            state = DequeState(
                ordered_ids=tuple(ordered),
                head_index=head_index,
                revision=(cast(int, document["revision"]) if schema != _DEQUE_SCHEMA_V1 else 1),
                owner_branch=cast(str | None, document.get("owner_branch")),
                finished_ids=tuple(cast(list[str], finished)),
                add_forbidden=add_forbidden,
                op_forbidden=op_forbidden,
                dump_state=cast(DumpState, document.get("dump_state", "none")),
                dumped_task_id=cast(str | None, document.get("dumped_task_id")),
            )
        except (KeyError, TypeError, ValueError):
            raise _corrupt_deque("deque.yaml violates the v3 deque invariants") from None
        return state

    def _write_deque(self, state: DequeState) -> None:
        self._store.write_yaml(
            _DEQUE_REL,
            {
                "schema": _DEQUE_SCHEMA,
                "ordered_ids": list(state.ordered_ids),
                "head_index": state.head_index,
                "revision": state.revision + 1,
                "owner_branch": state.owner_branch,
                "finished_ids": list(state.finished_ids),
                "add_forbidden": state.add_forbidden,
                "op_forbidden": state.op_forbidden,
                "dump_state": state.dump_state,
                "dumped_task_id": state.dumped_task_id,
            },
        )

    def _read_todo(self, todo_id: str) -> LocalTodo:
        return self._read_todo_at(todo_id, _todo_rel(todo_id))

    def _read_finished_todo(self, todo_id: str) -> LocalTodo:
        return self._read_todo_at(todo_id, _finished_rel(todo_id))

    def _read_todo_at(self, todo_id: str, rel: str) -> LocalTodo:
        data = self._store.read_yaml(rel)
        if not isinstance(data, Mapping):
            raise CorruptTodoDequeError(
                ErrorCode.INVALID_RECORD,
                "Local Todo data is missing or malformed.",
                details={"todo_id": todo_id},
            )
        try:
            return LocalTodo.from_data(data)
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise CorruptTodoDequeError(
                ErrorCode.INVALID_RECORD,
                "Local Todo data is malformed.",
                details={"todo_id": todo_id},
            ) from None

    def _check_invariant(self) -> None:
        """Self-check the deque invariant after every write."""
        state = self._load_deque()
        if state.head_index != 0:
            raise _corrupt_deque("deque head must be the first id.")
        for item_id in state.ordered_ids:
            if not isinstance(self._store.read_yaml(_todo_rel(item_id)), Mapping):
                raise CorruptTodoDequeError(
                    ErrorCode.INVALID_RECORD,
                    "deque references a Todo with no stored data.",
                    details={"todo_id": item_id},
                )
        for item_id in state.finished_ids:
            if not isinstance(self._store.read_yaml(_finished_rel(item_id)), Mapping):
                raise CorruptTodoDequeError(
                    ErrorCode.INVALID_RECORD,
                    "deque references a finished Todo with no stored data.",
                    details={"todo_id": item_id},
                )


__all__ = [
    "CorruptTodoDequeError",
    "DequeState",
    "DumpState",
    "LocalTodo",
    "TODO_PRIORITIES",
    "TODO_STATUSES",
    "TodoDeque",
    "TodoDequeError",
    "TodoPriority",
    "TodoStatus",
    "todo_migration_imported",
]
