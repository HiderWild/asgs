"""Resolve the target worktree for MCP write operations (plan T1).

Every MCP business operation flows through ``invoke_business`` with a
``ProjectContext`` opened from the configured root.  With a process-level
worktree binding (L1, ``ASGS_PWD`` / ``--pwd``) the read face is already
bound, but write tools would otherwise still land on the fixed root.
``WRITE_ADDRESSING`` routes each write handler (keyed by its stable operation
function name, so the table is directly testable) to one addressing mode, and
``open_write_context`` resolves the target context for the ``write_context``
mode:

    explicit worktree_id > bound worktree id > fixed-root fallback

The explicit-id override is a mechanism-layer capability only this round: no
MCP tool passes a ``worktree_id`` yet (L2b wires the first tool consumer).
The target must be an ASGS project (no manifest, no state root, nothing to
write to -> ``PROJECT_NOT_FOUND`` fail closed) and must belong to the same
repository as the fixed root (``project_id`` double check ->
``INVALID_WORKSPACE``).  Unknown ids fail closed with ``WORKTREE_NOT_FOUND``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal, TypeAlias

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext, load_project_context
from asgs.worktree.enumeration import WorktreeEnumerator
from asgs.worktree.resolver import WorktreeId, project_entries, resolve_id

if TYPE_CHECKING:
    from asgs.mcp.tools import ToolDependencies

WriteAddressing: TypeAlias = Literal["write_context", "fixed_root", "self"]

# Write-tool routing table: key = the write handler's operation function name
# (``__name__``, stable and unit-testable).
#   write_context -> bound-first addressing (record/local writes, architecture
#                    assets, transaction recovery)
#   fixed_root    -> semantically anchored to the fixed root (workspace_attach)
#   self          -> self-addressed (asgs_file_open/write; the gateway routes
#                    internally and ignores the opened context)
WRITE_ADDRESSING: Mapping[str, WriteAddressing] = {
    "_record_create": "write_context",
    "_create_requirement": "write_context",
    "_record_update": "write_context",
    "_record_delete": "write_context",
    "_plan_bundle": "write_context",
    "_definition_lifecycle": "write_context",
    "_execution_status": "write_context",
    "_completion": "write_context",
    "_cancel_plan": "write_context",
    "_record_test_evidence": "write_context",
    "_migrate_plan": "write_context",
    "_execute_test_binding": "write_context",
    "_test_fix_apply": "write_context",
    "_migrate_test_case": "write_context",
    "_recover_transactions": "write_context",
    "_approval": "write_context",
    "_todo": "write_context",
    "_todo_import": "write_context",
    "_steer_apply": "write_context",
    "_start_frontier": "write_context",
    "_extreme": "write_context",
    "_architecture_mutate": "write_context",
    "_workspace_attach": "fixed_root",
    "_file_open": "self",
    "_file_write": "self",
}

# The feedback family exposed on the main MCP face (PRD D7).  Kept in the
# ``feedback_tools()`` registration order so ``build_server`` can append it.
# The names live here (rather than in the optional feedback package) so the
# main package can reference them without importing ``asgs_feedback`` (whose
# dependency direction is asgs_feedback -> asgs).
FEEDBACK_TOOL_NAMES: tuple[str, ...] = (
    "asgs_feedback_health",
    "asgs_feedback_create",
    "asgs_feedback_list",
    "asgs_feedback_get",
    "asgs_feedback_triage",
    "asgs_feedback_resolve",
    "asgs_feedback_reject",
    "asgs_feedback_import_markdown",
)

# MCP tools exempt from the write-addressing route table and the branch-mode
# filter (PRD D8).  ``asgs_agent_declare`` only appends local audit metadata
# (its handler does its own bound-first addressing, plan §3.1/§3.3).  The
# feedback family is observation, not change, so ``explore`` branch mode also
# admits feedback writes.  Exempt tools never appear in ``WRITE_ADDRESSING``
# or the plane rules, so the filter cannot route them.
WRITE_EXEMPT_TOOLS: frozenset[str] = frozenset({"asgs_agent_declare", *FEEDBACK_TOOL_NAMES})


def open_write_context(
    dependencies: ToolDependencies,
    *,
    worktree_id: WorktreeId | None = None,
) -> ProjectContext:
    """Resolve the target context for a ``write_context`` operation.

    Explicit id wins over the bound id; with neither, the fixed root is the
    fallback (existing behavior, zero change).  With a target id the fixed
    root is opened once for enumeration and the repository identity check.
    """
    target_id = worktree_id if worktree_id is not None else dependencies.bound_worktree_id
    if target_id is None:
        return dependencies.exact_root.open()

    fixed = dependencies.exact_root.open()
    probes = WorktreeEnumerator().enumerate(fixed.root)
    catalog_by_root = {workspace.root: workspace for workspace in dependencies.catalog().list_all()}
    entries = project_entries(probes, catalog_by_root, main_root=fixed.root)
    entry = resolve_id(target_id, entries, bound_id=None)
    target_root = entry.probe.path
    if target_root is None:
        raise _worktree_not_found(target_id)
    target = load_project_context(target_root)
    if target.manifest.project_id != fixed.manifest.project_id:
        raise _cross_repository_error(
            target.manifest.project_id, fixed.manifest.project_id, target_id
        )
    return target


def _worktree_not_found(worktree_id: WorktreeId) -> AsgsError:
    return AsgsError(
        ErrorCode.WORKTREE_NOT_FOUND,
        "ASGS worktree not found.",
        details={"worktree_id": worktree_id},
    )


def _cross_repository_error(
    target_project_id: object, fixed_project_id: object, worktree_id: WorktreeId
) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_WORKSPACE,
        "Cross-repository worktree cannot be a write target.",
        details={
            "worktree_id": worktree_id,
            "project_id": str(target_project_id),
            "fixed_project_id": str(fixed_project_id),
        },
    )


__all__ = [
    "FEEDBACK_TOOL_NAMES",
    "WRITE_ADDRESSING",
    "WRITE_EXEMPT_TOOLS",
    "WriteAddressing",
    "open_write_context",
]
