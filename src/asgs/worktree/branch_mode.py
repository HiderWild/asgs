"""Weak branch-mode write protection (plan T4).

``branch_mode`` (``explore`` | ``plan`` | ``execute``) is the worktree-local
runtime policy carried by the workspace runtime manifest
(``{state_root}/runtime.yaml``, canonical ``.asgs/runtime.yaml``).  ``enforce_plane``
is the shared low-level enforcement entry: it rejects a write when the *target*
worktree's mode forbids the write's resource plane.  The MCP
``enforce_write_plane`` wrapper and the visualization ``/core-actions`` write
surface both route through it, so both faces reject the same actions under the
same branch mode (write-addressing plan T1):

    explore -> reject every write
    plan    -> allow planning + general, reject architecture + execution
    execute -> allow everything

``_PLANE_RULES`` is the single source of truth: it maps each write operation
(by its stable handler function name) to a resource plane and to the
addressing mode it is routed through.  The addressing column cross-checks
``WRITE_ADDRESSING``; a contract test asserts the two key sets agree so a
newly registered write tool cannot silently bypass the filter.

The mode is read from the target worktree's *workspace* runtime manifest
``{state_root}/runtime.yaml`` (zero git calls at enforcement time): a missing
file defaults to ``explore``
(fail-closed) and a malformed file rejects with ``reason="mode_unreadable"``.
``asgs_agent_declare`` is the sole exemption (it only appends local audit
metadata); it is absent from both tables, so the mount never reaches the
filter.  ``asgs_workspace_attach`` is exempt as an infrastructure operation
(plan ruling 8): it stays in the tables for key-set parity but its
``fixed_root`` addressing never runs the filter.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from asgs.errors import AsgsError, ErrorCode
from asgs.runtime import read_runtime_manifest
from asgs.worktree.write_target import WriteAddressing

if TYPE_CHECKING:
    from asgs.mcp.tools import ToolDependencies, _BusinessOperation
    from asgs.project import ProjectContext
    from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase
    from pydantic import BaseModel

BranchMode = Literal["explore", "plan", "execute"]
WritePlane = Literal["planning", "architecture", "execution", "general"]

# Record-type plane dispatch (plan section 3.4 table; TestCase is planning per
# revision 9, and the codebase spells test cases ModuleTestCase /
# UserJourneyTestCase).
_PLANNING_RECORD_TYPES = frozenset(
    {
        "Requirement",
        "Plan",
        "PlanStage",
        "Task",
        "TestCase",
        "ModuleTestCase",
        "UserJourneyTestCase",
    }
)
_EXECUTION_RECORD_TYPES = frozenset({"TestEvidence", "TaskResult", "StageResult"})

# branch_mode -> allowed planes (the weak-protection matrix itself).
_MODE_ALLOWS: Mapping[BranchMode, frozenset[WritePlane]] = {
    "explore": frozenset(),
    "plan": frozenset({"planning", "general"}),
    "execute": frozenset({"planning", "architecture", "execution", "general"}),
}


def record_plane(request: BaseModel) -> WritePlane:
    """Dispatch the generic record tools by their ``record_type`` payload."""
    record_type = getattr(request, "record_type", "")
    if record_type in _PLANNING_RECORD_TYPES:
        return "planning"
    if record_type in _EXECUTION_RECORD_TYPES:
        return "execution"
    return "general"


def lifecycle_plane(request: BaseModel) -> WritePlane:
    """Dispatch ``_definition_lifecycle`` by its closed ``action`` tag."""
    action = getattr(request, "action", "")
    if action == "retire_requirement":
        return "planning"
    if action == "retire_test_case":
        return "planning"  # TestCase is a planning record (revision 9)
    return "general"


_PLANE_RULES: Mapping[
    str, tuple[WritePlane | Callable[[BaseModel], WritePlane], WriteAddressing]
] = {
    "_record_create": (record_plane, "write_context"),
    "_create_requirement": ("planning", "write_context"),
    "_record_update": (record_plane, "write_context"),
    "_record_delete": (record_plane, "write_context"),
    "_plan_bundle": ("planning", "write_context"),
    "_definition_lifecycle": (lifecycle_plane, "write_context"),
    "_execution_status": ("execution", "write_context"),
    "_completion": ("execution", "write_context"),
    "_cancel_plan": ("execution", "write_context"),
    "_record_test_evidence": ("execution", "write_context"),
    "_migrate_plan": ("planning", "write_context"),
    "_execute_test_binding": ("execution", "write_context"),
    "_test_fix_apply": ("execution", "write_context"),
    "_migrate_test_case": ("planning", "write_context"),
    "_recover_transactions": ("general", "write_context"),
    "_approval": ("planning", "write_context"),
    "_todo": ("planning", "write_context"),
    "_todo_import": ("planning", "write_context"),
    "_steer_apply": ("execution", "write_context"),
    "_start_frontier": ("execution", "write_context"),
    "_extreme": ("execution", "write_context"),
    "_architecture_mutate": ("architecture", "write_context"),
    "_workspace_attach": ("general", "fixed_root"),
    "_file_open": ("general", "self"),
    "_file_write": ("general", "self"),
}


def plane_for(operation_name: str, request: BaseModel) -> WritePlane:
    """Resolve one write operation to its resource plane."""
    rule = _PLANE_RULES[operation_name]
    plane = rule[0]
    if callable(plane):
        return plane(request)
    return plane


def _mode_with_reason(root: Path, *, state_root: str | None = None) -> tuple[BranchMode, str | None]:
    """Read the target branch mode; a malformed manifest fails closed.

    Returns ``(branch_mode, reason)`` where reason is ``"mode_unreadable"``
    only when a present runtime manifest could not be parsed.  A missing file
    is a normal "no runtime policy declared" default of ``explore``.
    """
    try:
        manifest = read_runtime_manifest(root, state_root=state_root)
    except AsgsError as error:
        if error.code is not ErrorCode.INVALID_PROJECT:
            raise
        return "explore", "mode_unreadable"
    if manifest is None:
        return "explore", None
    return manifest.branch_mode, None


def enforce_plane(
    context: ProjectContext,
    plane: WritePlane,
    *,
    operation_name: str,
    details: Mapping[str, object] | None = None,
) -> None:
    """Reject a write when the target worktree's branch mode forbids its plane.

    Shared low-level enforcement entry: both the MCP ``enforce_write_plane``
    wrapper and the visualization ``/core-actions`` write surface resolve the
    target ``ProjectContext`` and one resource ``plane``, then reject through
    the same ``WRITE_FORBIDDEN`` envelope.  ``details`` merges caller-supplied
    envelope fields (for example ``surface="visualization"``) without ever
    hiding the canonical ``tool`` / ``branch_mode`` / ``plane`` / ``path_abs``
    reason.
    """
    mode, reason = _mode_with_reason(context.root, state_root=context.manifest.state_root)
    if plane in _MODE_ALLOWS[mode]:
        return
    envelope: dict[str, object] = {
        "tool": operation_name,
        "branch_mode": mode,
        "plane": plane,
        "path_abs": str(context.root),
    }
    if reason is not None:
        envelope["reason"] = reason
    if details:
        envelope.update(details)
    raise AsgsError(
        ErrorCode.WRITE_FORBIDDEN,
        f"Branch mode '{mode}' does not allow {plane} writes.",
        details=envelope,
    )


def enforce_write_plane(
    dependencies: ToolDependencies,
    context: ProjectContext,
    operation: _BusinessOperation,
    request: ArgModelBase,
) -> None:
    """Reject a write when the target worktree's branch mode forbids its plane."""
    enforce_plane(
        context,
        plane_for(operation.__name__, request),
        operation_name=operation.__name__,
    )


def render_branch_mode(plane: WritePlane | None) -> str:
    """Render the standard Branch mode sentence for one resource plane.

    Derived from ``_MODE_ALLOWS`` (the weak-protection matrix itself) so the
    L1 tool descriptions cannot drift from the enforced matrix.  ``None``
    marks a read-only or non-governed operation that no branch mode filters.
    """
    if plane is None:
        return "read-only; every branch mode admits this tool."
    if plane in _MODE_ALLOWS["plan"]:
        return f"`explore` refuses; `plan` and `execute` admit {plane}-plane writes."
    return f"`explore` and `plan` refuse; `execute` admits {plane}-plane writes."


def render_record_branch_mode() -> str:
    """Render the Branch mode sentence for the generic record-plane dispatcher.

    The record tools dispatch by ``record_type`` (planning vs execution vs
    general), so the sentence applies the matrix to each branch exactly.
    """
    return (
        "`explore` refuses every write; `plan` admits planning- and "
        "general-plane record types but refuses execution-plane types; "
        "`execute` admits all record types."
    )


def render_lifecycle_branch_mode() -> str:
    """Render the Branch mode sentence for the definition-lifecycle dispatcher.

    Every lifecycle action maps to the planning or general plane, and both
    are admitted by ``plan`` and ``execute``.
    """
    return (
        "`explore` refuses; `plan` and `execute` admit planning- and "
        "general-plane lifecycle actions."
    )


def render_exempt_branch_mode(reason: str) -> str:
    """Render the Branch mode sentence for a filter-exempt operation."""
    return f"exempt from branch-mode filtering ({reason})."


def render_ungated_branch_mode() -> str:
    """Render the Branch mode sentence for a non-governed state transition."""
    return "not a governed write; every branch mode admits this tool."


__all__ = [
    "BranchMode",
    "WritePlane",
    "plane_for",
    "enforce_plane",
    "enforce_write_plane",
    "record_plane",
    "lifecycle_plane",
    "render_branch_mode",
    "render_record_branch_mode",
    "render_lifecycle_branch_mode",
    "render_exempt_branch_mode",
    "render_ungated_branch_mode",
]
