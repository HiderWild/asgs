"""T1 write-enforcement unification: visualization core-action plane coverage.

The UI ``/core-actions`` write surface must gate exactly the same resource
planes as the MCP write tools (write-addressing plan T1).  ``_CORE_ACTION_PLANES``
mirrors ``branch_mode._PLANE_RULES`` for the 41 ``CoreMutationActionName``
actions: generic record create/update/delete and the static-definition
lifecycle reuse the shared dispatchers (so they cannot drift), and every
closed single-plane action must agree with its MCP counterpart.  A new
``CoreMutationActionName`` member without a plane table entry fails the
coverage test before it can silently bypass the filter.
"""

from __future__ import annotations

from typing import get_args

from asgs.visualization.api import _CORE_ACTION_PLANES, plane_for_core_action
from asgs.visualization.core_mutation_models import CoreMutationActionName
from asgs.worktree.branch_mode import (
    _PLANE_RULES,
    lifecycle_plane,
    record_plane,
)

# Core action -> the MCP write operation whose plane it must match.  The
# record/lifecycle entries reuse the shared callables; every other action maps
# to exactly one closed MCP operation.
_CORE_TO_MCP: dict[str, str] = {
    "create_record": "_record_create",
    "update_record": "_record_update",
    "delete_record": "_record_delete",
    "create_plan_with_stages": "_plan_bundle",
    "add_plan_stage": "_plan_bundle",
    "update_plan_structure": "_plan_bundle",
    "delete_plan_stage": "_plan_bundle",
    "delete_plan_with_stages": "_plan_bundle",
    "retire_requirement": "_definition_lifecycle",
    "retire_agent_profile": "_definition_lifecycle",
    "retire_test_case": "_definition_lifecycle",
    "activate_contract": "_definition_lifecycle",
    "retire_contract": "_definition_lifecycle",
    "start_plan": "_execution_status",
    "pause_plan": "_execution_status",
    "resume_plan": "_execution_status",
    "block_plan": "_execution_status",
    "start_stage": "_execution_status",
    "pause_stage": "_execution_status",
    "resume_stage": "_execution_status",
    "block_stage": "_execution_status",
    "rework_stage": "_execution_status",
    "cancel_stage": "_execution_status",
    "cancel_plan": "_cancel_plan",
    "start_task": "_execution_status",
    "pause_task": "_execution_status",
    "resume_task": "_execution_status",
    "block_task": "_execution_status",
    "rework_task": "_execution_status",
    "cancel_task": "_execution_status",
    "complete_task": "_completion",
    "complete_stage": "_completion",
    "complete_plan": "_completion",
    "record_test_evidence": "_record_test_evidence",
    "execute_test_binding": "_execute_test_binding",
    "test_fix_apply": "_test_fix_apply",
    "migrate_test_case": "_migrate_test_case",
    "set_approval_pending": "_approval",
    "set_approval_state": "_approval",
    "resubmit_stale_approval": "_approval",
    "steer_apply": "_steer_apply",
}


def test_core_action_plane_table_covers_every_mutation_action_name() -> None:
    """A newly added CoreMutationActionName must get a plane entry, not a bypass."""
    assert set(_CORE_ACTION_PLANES) == set(get_args(CoreMutationActionName))
    assert len(_CORE_ACTION_PLANES) == len(_CORE_TO_MCP)


def test_core_action_plane_dispatchers_are_the_shared_branch_mode_dispatchers() -> None:
    """Record/lifecycle dispatch reuse the exact MCP callables (zero drift)."""
    for action in ("create_record", "update_record", "delete_record"):
        assert _CORE_ACTION_PLANES[action] is record_plane
    for action in (
        "retire_requirement",
        "retire_agent_profile",
        "retire_test_case",
        "activate_contract",
        "retire_contract",
    ):
        assert _CORE_ACTION_PLANES[action] is lifecycle_plane


def test_core_action_planes_match_the_mcp_planes_for_every_action() -> None:
    """The UI write surface gates exactly the same planes as the MCP tools."""
    for action, mcp_operation in _CORE_TO_MCP.items():
        ui_rule = _CORE_ACTION_PLANES[action]
        mcp_rule = _PLANE_RULES[mcp_operation][0]
        if callable(ui_rule) or callable(mcp_rule):
            assert ui_rule is mcp_rule, (action, mcp_operation)
        else:
            assert ui_rule == mcp_rule, (action, mcp_operation, ui_rule, mcp_rule)


def test_plane_for_core_action_resolves_every_action_name_to_a_plane() -> None:
    """Every action resolves to a closed plane through the shared entry."""
    for action in get_args(CoreMutationActionName):
        dto = _MinimalCoreAction(action=action, record_type="Requirement")
        plane = plane_for_core_action(dto)
        assert plane in {"planning", "architecture", "execution", "general"}


class _MinimalCoreAction:
    """A runtime stand-in that carries only the fields the dispatchers read."""

    def __init__(self, *, action: str, record_type: str) -> None:
        self.action = action
        self.record_type = record_type
