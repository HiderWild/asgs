"""Worktree MCP wire DTO contracts (plan C task 5).

The worktree tools are whitelist-shaped: ``asgs_worktree_list`` takes no
arguments and ``asgs_worktree_query`` accepts only an enumerated worktree id
(canonical UUID text or the ``wt-`` derived form) plus one whitelisted
resource literal — there is no client path surface.  Replies are frozen,
closed, and pin the reviewed wire shapes.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from asgs.mcp.models import (
    WorktreeAsgsReply,
    WorktreeListReply,
    WorktreeListRequest,
    WorktreeQueryReply,
    WorktreeQueryRequestDto,
)

_WORKTREE_ID = "wt-0123456789abcdef"
_RESOURCES = (
    "architecture",
    "plans",
    "stages",
    "tasks",
    "test_cases",
    "todo",
    "agents_md",
)


def test_list_request_is_closed_empty() -> None:
    schema = WorktreeListRequest.model_json_schema()
    assert schema["additionalProperties"] is False
    assert schema["properties"] == {}


def test_feedback_family_is_exempt_from_write_addressing() -> None:
    """PRD D8: feedback is observation, not change, so ``explore`` also admits
    feedback writes; the whole family sits in the write exemption set."""
    from asgs.worktree.write_target import (
        FEEDBACK_TOOL_NAMES,
        WRITE_ADDRESSING,
        WRITE_EXEMPT_TOOLS,
    )

    assert set(FEEDBACK_TOOL_NAMES) <= WRITE_EXEMPT_TOOLS
    assert "asgs_agent_declare" in WRITE_EXEMPT_TOOLS
    assert WRITE_EXEMPT_TOOLS.isdisjoint(set(WRITE_ADDRESSING))


def test_query_dto_accepts_derived_uuid_and_none_ids() -> None:
    for worktree_id in (_WORKTREE_ID, str(uuid4()), None):
        dto = WorktreeQueryRequestDto(worktree_id=worktree_id, resource="plans")
        assert dto.worktree_id == worktree_id
        assert dto.resource == "plans"


@pytest.mark.parametrize("resource", _RESOURCES)
def test_query_dto_accepts_every_whitelisted_resource(resource: str) -> None:
    dto = WorktreeQueryRequestDto(worktree_id=_WORKTREE_ID, resource=resource)
    assert dto.resource == resource


def test_query_dto_rejects_non_whitelisted_resources() -> None:
    for resource in ("requirements", "overview", "project-structure", "path"):
        with pytest.raises(ValidationError):
            WorktreeQueryRequestDto(worktree_id=_WORKTREE_ID, resource=resource)


def test_query_dto_rejects_invalid_worktree_id_shapes() -> None:
    for bad_id in (
        "/absolute/path/to/a/worktree",
        "../relative/worktree",
        "C:/Users/anyone/project",
        "wt-short",
        "wt-" + "z" * 16,
        "wt-" + "0" * 15,
        "not-a-worktree-id",
        str(uuid4()).upper(),
    ):
        with pytest.raises(ValidationError):
            WorktreeQueryRequestDto(worktree_id=bad_id, resource="plans")


def test_query_dto_rejects_every_client_path_field() -> None:
    for path_field in ("path", "path_abs", "root", "repo_path"):
        with pytest.raises(ValidationError):
            WorktreeQueryRequestDto(
                worktree_id=_WORKTREE_ID, resource="plans", **{path_field: "/tmp/repo"}
            )


def test_query_dto_rejects_non_string_ids_in_strict_mode() -> None:
    with pytest.raises(ValidationError):
        WorktreeQueryRequestDto(worktree_id=42, resource="plans")


def test_list_reply_validates_entries_and_serializes_json() -> None:
    reply = WorktreeListReply(
        main_worktree_id=_WORKTREE_ID,
        worktrees=[
            {
                "id": _WORKTREE_ID,
                "path_abs": "D:/repo",
                "path_rel": ".",
                "branch": "dev",
                "head_commit_id": "a" * 40,
                "detached": False,
                "unborn": False,
                "locked": False,
                "locked_reason": None,
                "prunable": False,
                "prunable_reason": None,
                "catalog": None,
                "asgs": None,
                "error": None,
            }
        ],
    )
    dumped = reply.model_dump(mode="json")
    assert dumped["main_worktree_id"] == _WORKTREE_ID
    assert len(dumped["worktrees"]) == 1
    assert dumped["worktrees"][0]["branch"] == "dev"
    assert dumped["worktrees"][0]["detached"] is False


def test_replies_are_frozen_and_reject_extra_fields() -> None:
    reply = WorktreeListReply(main_worktree_id=_WORKTREE_ID, worktrees=())
    with pytest.raises(ValidationError):
        WorktreeListReply(main_worktree_id=_WORKTREE_ID, worktrees=(), extra="x")
    with pytest.raises(ValidationError):
        reply.main_worktree_id = "other"


def test_query_reply_validates_payload_and_error_items() -> None:
    reply = WorktreeQueryReply(
        worktree_id=_WORKTREE_ID,
        path_abs="D:/repo",
        commit_id="a" * 40,
        branch="dev",
        resource="plans",
        payload={"plans": [], "requirements": [], "stages": [], "tasks": []},
        errors=[{"reason": "not_controlled", "message": "no manifest", "details": {}}],
    )
    dumped = reply.model_dump(mode="json")
    assert dumped["resource"] == "plans"
    assert dumped["payload"]["tasks"] == []
    assert dumped["errors"][0]["reason"] == "not_controlled"
    with pytest.raises(TypeError):
        WorktreeQueryReply(
            worktree_id=_WORKTREE_ID,
            path_abs="D:/repo",
            resource="plans",
            payload={},
            errors="not-an-array",
        )


def test_asgs_reply_accepts_branch_mode_and_defaults_none() -> None:
    """``branch_mode`` is a nullable strict string: a readable worktree-local
    ``.runtime.yaml`` supplies it, otherwise it stays None (revision 6)."""
    reply = WorktreeAsgsReply(
        controlled=True,
        manifest_present=True,
        branch_mode="execute",
        project_id=uuid4(),
        project_name="fixture",
        state_root=".agent-state",
        engine_version="0.1.0",
    )
    dumped = reply.model_dump(mode="json")
    assert reply.branch_mode == "execute"
    assert dumped["branch_mode"] == "execute"

    defaulted = WorktreeAsgsReply(controlled=True, manifest_present=True)
    assert defaulted.branch_mode is None


def test_asgs_reply_rejects_non_string_branch_mode() -> None:
    with pytest.raises(ValidationError):
        WorktreeAsgsReply(controlled=True, manifest_present=True, branch_mode=42)
    with pytest.raises(ValidationError):
        WorktreeAsgsReply(controlled=True, manifest_present=True, branch_mode=["plan"])


def test_entry_reply_serializes_asgs_branch_mode() -> None:
    reply = WorktreeListReply(
        main_worktree_id=_WORKTREE_ID,
        worktrees=[
            {
                "id": _WORKTREE_ID,
                "path_abs": "D:/repo",
                "path_rel": ".",
                "branch": "dev",
                "head_commit_id": "a" * 40,
                "detached": False,
                "unborn": False,
                "locked": False,
                "locked_reason": None,
                "prunable": False,
                "prunable_reason": None,
                "catalog": None,
                "asgs": {
                    "controlled": True,
                    "manifest_present": True,
                    "branch_mode": "plan",
                    "project_id": uuid4(),
                    "project_name": "fixture",
                    "state_root": ".agent-state",
                    "engine_version": "0.1.0",
                },
                "error": None,
            }
        ],
    )
    dumped = reply.model_dump(mode="json")
    assert dumped["worktrees"][0]["asgs"]["branch_mode"] == "plan"
