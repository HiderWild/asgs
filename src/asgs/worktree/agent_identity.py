"""Declared agent type and its local audit trail (plan §3.3).

The declaration is connection metadata, never authority: ``AgentDeclarationState``
is process-level mutable state (audit metadata) and each declaration appends
one entry to ``{state_root}/local/audit/agent-declarations.yaml``. Declarations
never gate permissions — branch-mode protection is the branch side,
declarations are the agent side (the plan's §3.3 decoupling).
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.project import ProjectContext
from asgs.worktree.resolver import WorktreeId

AgentType = Literal["explorer", "planner", "executor"]
AGENT_TYPES: tuple[str, ...] = ("explorer", "planner", "executor")

_AUDIT_REL = "audit/agent-declarations.yaml"
_AUDIT_ENTRIES = "entries"


def _malformed_audit_document() -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Malformed agent declarations audit document.",
        details={"rel": _AUDIT_REL},
    )


@dataclass
class AgentDeclarationState:
    """Process-level mutable declaration state (audit metadata, never authority)."""

    agent_type: AgentType = "explorer"
    lock: threading.Lock = field(default_factory=threading.Lock)


def declared_at_now() -> str:
    """Return one ISO8601 UTC timestamp for a declaration entry."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def record_declaration(
    context: ProjectContext,
    *,
    actor: str,
    agent_type: str,
    worktree_id: WorktreeId | None,
    source: Literal["startup", "tool"],
) -> Path:
    """Append one declaration entry to ``{state_root}/local/audit/agent-declarations.yaml``.

    The entry carries ``{actor, agent_type, worktree_id, root, source,
    declared_at}`` with ``declared_at`` in ISO8601 UTC.  The LocalStore atomic
    read-modify-write discipline keeps the append untorn across processes: an
    existing document is read in and replaced, a missing one starts fresh.
    A corrupt existing document fails closed through the LocalStore error
    family.
    """
    store = LocalStore(context.state_root)
    document = store.read_yaml(_AUDIT_REL)
    entries: object = None
    if isinstance(document, Mapping):
        entries = document.get(_AUDIT_ENTRIES)
    elif document is not None:
        # A present non-mapping document is not our schema: fail closed rather
        # than silently replacing it.
        raise _malformed_audit_document()
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise _malformed_audit_document()
    append = list(entries)
    append.append(
        {
            "actor": actor,
            "agent_type": agent_type,
            "worktree_id": worktree_id,
            "root": str(context.root),
            "source": source,
            "declared_at": declared_at_now(),
        }
    )
    store.write_yaml(_AUDIT_REL, {_AUDIT_ENTRIES: append})
    return context.state_root / "local" / "audit" / "agent-declarations.yaml"


__all__ = [
    "AGENT_TYPES",
    "AgentDeclarationState",
    "AgentType",
    "declared_at_now",
    "record_declaration",
]
