"""Unit contracts for the declared agent type and its local audit trail.

The declaration is connection metadata, never authority: the audit file
records who declared which agent type when and never gates permissions.
``record_declaration`` appends one entry per call under
``{state_root}/local/audit/agent-declarations.yaml`` using the LocalStore
atomic read-modify-write discipline (an existing document is read in and
replaced, a missing one starts fresh, so the append is never torn).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.local_store.store import CorruptLocalDataError
from asgs.project import load_project_context
from asgs.worktree.agent_identity import (
    AGENT_TYPES,
    AgentDeclarationState,
    AgentType,
    record_declaration,
)
from tests.conftest import create_git_project


def _audit_path(root: Path) -> Path:
    return root.resolve() / ".agent-state" / "local" / "audit" / "agent-declarations.yaml"


def test_agent_declaration_state_defaults_to_explorer() -> None:
    state = AgentDeclarationState()

    assert state.agent_type == "explorer"
    assert AGENT_TYPES == ("explorer", "planner", "executor")
    assert state.agent_type in AGENT_TYPES


def test_agent_declaration_state_is_mutable_and_process_local() -> None:
    state = AgentDeclarationState(agent_type="planner")

    state.agent_type = "executor"

    assert state.agent_type == "executor"


def test_record_declaration_creates_audit_file_with_full_entry(tmp_path: Path) -> None:
    root = create_git_project(tmp_path, "project")
    context = load_project_context(root)

    path = record_declaration(
        context,
        actor="agent:test",
        agent_type="planner",
        worktree_id=None,
        source="startup",
    )

    assert path == _audit_path(root)
    document = yaml.safe_load(path.read_bytes())
    entries = document["entries"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["actor"] == "agent:test"
    assert entry["agent_type"] == "planner"
    assert entry["worktree_id"] is None
    assert entry["root"] == str(root.resolve())
    assert entry["source"] == "startup"
    declared_at = entry["declared_at"]
    assert declared_at.endswith("Z")
    assert "T" in declared_at


def test_record_declaration_records_the_bound_worktree_id(tmp_path: Path) -> None:
    root = create_git_project(tmp_path, "project")
    context = load_project_context(root)

    record_declaration(
        context,
        actor="agent:test",
        agent_type="executor",
        worktree_id="wt-0123456789abcdef",
        source="tool",
    )

    document = yaml.safe_load(_audit_path(root).read_bytes())
    assert document["entries"][0]["worktree_id"] == "wt-0123456789abcdef"
    assert document["entries"][0]["source"] == "tool"


def test_record_declaration_appends_and_is_never_torn(tmp_path: Path) -> None:
    root = create_git_project(tmp_path, "project")
    context = load_project_context(root)

    record_declaration(
        context, actor="agent:a", agent_type="planner", worktree_id=None, source="startup"
    )
    record_declaration(
        context,
        actor="agent:b",
        agent_type="executor",
        worktree_id="wt-fedcba9876543210",
        source="tool",
    )

    path = _audit_path(root)
    document = yaml.safe_load(path.read_bytes())
    entries = document["entries"]
    assert len(entries) == 2
    assert entries[0]["source"] == "startup"
    assert entries[0]["agent_type"] == "planner"
    assert entries[0]["actor"] == "agent:a"
    assert entries[1]["source"] == "tool"
    assert entries[1]["agent_type"] == "executor"
    assert entries[1]["worktree_id"] == "wt-fedcba9876543210"
    assert entries[1]["root"] == str(root.resolve())
    # Both timestamps are ISO8601 UTC (the append preserved the first entry).
    assert all(entry["declared_at"].endswith("Z") for entry in entries)


def test_record_declaration_rejects_an_unparseable_existing_document(tmp_path: Path) -> None:
    root = create_git_project(tmp_path, "project")
    context = load_project_context(root)
    path = _audit_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{unclosed: [1, 2\n")

    with pytest.raises(CorruptLocalDataError):
        record_declaration(
            context, actor="agent:a", agent_type="planner", worktree_id=None, source="startup"
        )


def test_record_declaration_rejects_a_non_mapping_existing_document(tmp_path: Path) -> None:
    from asgs.errors import AsgsError, ErrorCode

    root = create_git_project(tmp_path, "project")
    context = load_project_context(root)
    path = _audit_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"just a scalar\n")

    with pytest.raises(AsgsError) as caught:
        record_declaration(
            context, actor="agent:a", agent_type="planner", worktree_id=None, source="startup"
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_agent_type_literal_names_the_three_declared_types() -> None:
    # The literal is the wire contract: exactly explorer, planner, executor.
    assert AgentType.__args__ == ("explorer", "planner", "executor")
