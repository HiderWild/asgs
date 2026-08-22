"""Branch-mode weak write protection (plan T4).

``enforce_write_plane`` rejects a write when the *target* worktree's branch
mode (workspace runtime manifest ``{state_root}/runtime.yaml``, canonical
``.asgs/runtime.yaml``, with the legacy root ``.runtime.yaml`` as fallback)
forbids the write's resource plane:

    explore -> reject every write
    plan    -> allow planning + general, reject architecture + execution
    execute -> allow everything

A missing runtime manifest defaults to ``explore`` (fail-closed); a malformed
one rejects with ``reason="mode_unreadable"``.  ``_PLANE_RULES`` is the single
source of truth and its key set must equal ``WRITE_ADDRESSING`` so a newly
registered write tool cannot bypass the filter.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.mcp.config import ExactRoot
from asgs.mcp.tools import ToolDependencies
from asgs.project import ProjectContext, ProjectManifest
from asgs.worktree.branch_mode import (
    _MODE_ALLOWS,
    _PLANE_RULES,
    enforce_write_plane,
    plane_for,
    render_branch_mode,
    render_lifecycle_branch_mode,
    render_record_branch_mode,
)
from asgs.worktree.write_target import WRITE_ADDRESSING, WRITE_EXEMPT_TOOLS

_PROJECT_ID = UUID("8d0f1a2b-3c4e-4f5a-9b6c-7d8e9f0a1b2c")


def _context(root: Path) -> ProjectContext:
    manifest = ProjectManifest(
        schema="asgs-project/v1",
        project_id=_PROJECT_ID,
        project_name="branch-mode-unit",
        state_root=".agent-state",
        engine_version="1.0.0",
        registry_revision=1,
    )
    return ProjectContext(
        root=root,
        state_root=root / ".agent-state",
        manifest_path=root / ".asgs.yaml",
        manifest=manifest,
    )


def _dependencies(root: Path, tmp_path: Path) -> ToolDependencies:
    return ToolDependencies(
        exact_root=ExactRoot(root),
        catalog_path=tmp_path / "catalog" / "workspaces.yaml",
        actor="agent:branch-mode-unit",
    )


def _set_mode(root: Path, mode: str) -> None:
    """Write the branch mode at the workspace runtime manifest location
    (``{state_root}/runtime.yaml``; the fixture's state root is ``.agent-state``)."""
    runtime_dir = root / ".agent-state"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    (runtime_dir / "runtime.yaml").write_text(
        f"runtime_schema: asgs-runtime/v2\nbranch_mode: {mode}\n",
        encoding="utf-8",
        newline="",
    )


def _operation_for(name: str) -> object:
    """A dispatch stand-in whose ``__name__`` keys the plane rules table."""

    def _stub(request: object, context: object, dependencies: object) -> object:
        raise AssertionError("plane enforcement never dispatches")

    _stub.__name__ = name
    return _stub


def _request_for(operation_name: str) -> object:
    if operation_name in {"_record_create", "_record_update", "_record_delete"}:
        return SimpleNamespace(record_type="Requirement")
    if operation_name == "_definition_lifecycle":
        return SimpleNamespace(action="retire_requirement")
    return SimpleNamespace()


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "wt"
    root.mkdir()
    return root


def test_explore_mode_rejects_every_plane(tmp_path: Path) -> None:
    root = _root(tmp_path)
    _set_mode(root, "explore")
    context = _context(root)
    dependencies = _dependencies(root, tmp_path)

    for operation_name in _PLANE_RULES:
        with pytest.raises(AsgsError) as caught:
            enforce_write_plane(
                dependencies, context, _operation_for(operation_name), _request_for(operation_name)
            )
        assert caught.value.code is ErrorCode.WRITE_FORBIDDEN
        assert caught.value.details["tool"] == operation_name
        assert caught.value.details["branch_mode"] == "explore"


def test_plan_mode_allows_planning_and_general_rejects_others(tmp_path: Path) -> None:
    root = _root(tmp_path)
    _set_mode(root, "plan")
    context = _context(root)
    dependencies = _dependencies(root, tmp_path)

    for operation_name in _PLANE_RULES:
        request = _request_for(operation_name)
        plane = plane_for(operation_name, request)
        if plane in {"planning", "general"}:
            enforce_write_plane(dependencies, context, _operation_for(operation_name), request)
        else:
            with pytest.raises(AsgsError) as caught:
                enforce_write_plane(dependencies, context, _operation_for(operation_name), request)
            assert caught.value.code is ErrorCode.WRITE_FORBIDDEN
            assert caught.value.details["branch_mode"] == "plan"
            assert caught.value.details["plane"] == plane


def test_execute_mode_allows_every_plane(tmp_path: Path) -> None:
    root = _root(tmp_path)
    _set_mode(root, "execute")
    context = _context(root)
    dependencies = _dependencies(root, tmp_path)

    for operation_name in _PLANE_RULES:
        enforce_write_plane(
            dependencies, context, _operation_for(operation_name), _request_for(operation_name)
        )


def test_missing_runtime_manifest_defaults_to_explore(tmp_path: Path) -> None:
    root = _root(tmp_path)  # no runtime manifest
    context = _context(root)
    dependencies = _dependencies(root, tmp_path)

    for operation_name in _PLANE_RULES:
        with pytest.raises(AsgsError) as caught:
            enforce_write_plane(
                dependencies, context, _operation_for(operation_name), _request_for(operation_name)
            )
        assert caught.value.code is ErrorCode.WRITE_FORBIDDEN
        assert caught.value.details["branch_mode"] == "explore"


def test_legacy_root_runtime_yaml_is_read_as_fallback(tmp_path: Path) -> None:
    """A worktree created before the relocation keeps its root ``.runtime.yaml``
    readable through the transition period (dual-read, layout PRD §8.3)."""
    root = _root(tmp_path)
    (root / ".runtime.yaml").write_text(
        "runtime_schema: asgs-runtime/v1\nbranch_mode: execute\n", encoding="utf-8", newline=""
    )
    context = _context(root)
    dependencies = _dependencies(root, tmp_path)

    for operation_name in _PLANE_RULES:
        enforce_write_plane(
            dependencies, context, _operation_for(operation_name), _request_for(operation_name)
        )


def test_malformed_runtime_manifest_fails_closed_with_reason(tmp_path: Path) -> None:
    root = _root(tmp_path)
    runtime_dir = root / ".agent-state"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    (runtime_dir / "runtime.yaml").write_text(
        "runtime_schema: asgs-runtime/v2\nbranch_mode: explore2\n", encoding="utf-8", newline=""
    )
    context = _context(root)
    dependencies = _dependencies(root, tmp_path)

    with pytest.raises(AsgsError) as caught:
        enforce_write_plane(
            dependencies, context, _operation_for("_record_create"), _request_for("_record_create")
        )

    assert caught.value.code is ErrorCode.WRITE_FORBIDDEN
    assert caught.value.details["reason"] == "mode_unreadable"
    assert caught.value.details["tool"] == "_record_create"


def test_plane_for_record_types() -> None:
    for record_type in ("Requirement", "Plan", "PlanStage", "Task", "TestCase"):
        assert plane_for("_record_create", SimpleNamespace(record_type=record_type)) == "planning"
    for record_type in ("TestEvidence", "TaskResult", "StageResult"):
        assert plane_for("_record_create", SimpleNamespace(record_type=record_type)) == "execution"
    assert plane_for("_record_create", SimpleNamespace(record_type="AgentProfile")) == "general"
    assert plane_for("_record_create", SimpleNamespace(record_type="unknown-type")) == "general"


def test_plane_for_definition_lifecycle_actions() -> None:
    assert (
        plane_for("_definition_lifecycle", SimpleNamespace(action="retire_requirement"))
        == "planning"
    )
    assert (
        plane_for("_definition_lifecycle", SimpleNamespace(action="retire_agent_profile"))
        == "general"
    )


def test_plane_rules_key_set_matches_write_addressing() -> None:
    assert set(_PLANE_RULES) == set(WRITE_ADDRESSING)


def test_exempt_tools_are_absent_from_routing_and_plane_tables() -> None:
    """PRD D8: the exemption set never enters the routing or plane tables.

    ``asgs_agent_declare`` and the feedback family are filter-exempt, so the
    mount never routes or gates them; the tables cover exactly the governed
    writes.
    """
    assert "asgs_agent_declare" in WRITE_EXEMPT_TOOLS
    assert "asgs_feedback_create" in WRITE_EXEMPT_TOOLS
    assert "asgs_feedback_import_markdown" in WRITE_EXEMPT_TOOLS
    assert WRITE_EXEMPT_TOOLS.isdisjoint(set(WRITE_ADDRESSING))
    assert WRITE_EXEMPT_TOOLS.isdisjoint(set(_PLANE_RULES))


def test_plane_rules_addressing_matches_write_addressing() -> None:
    for operation_name, (plane, addressing) in _PLANE_RULES.items():
        assert addressing == WRITE_ADDRESSING[operation_name], operation_name
        assert plane in {"planning", "architecture", "execution", "general"} or callable(plane)


def test_render_branch_mode_derives_every_plane_sentence_from_the_matrix() -> None:
    for plane in ("planning", "architecture", "execution", "general"):
        sentence = render_branch_mode(plane)
        if plane in _MODE_ALLOWS["plan"]:
            assert sentence == (
                f"`explore` refuses; `plan` and `execute` admit {plane}-plane writes."
            )
        else:
            assert sentence == (
                f"`explore` and `plan` refuse; `execute` admits {plane}-plane writes."
            )
    assert render_branch_mode(None) == "read-only; every branch mode admits this tool."


def test_dynamic_branch_mode_renderers_match_the_matrix_per_branch() -> None:
    record = render_record_branch_mode()
    assert "`explore` refuses every write" in record
    assert "`plan` admits planning- and general-plane record types" in record
    assert "refuses execution-plane types" in record
    assert "`execute` admits all record types" in record

    lifecycle = render_lifecycle_branch_mode()
    assert "`explore` refuses" in lifecycle
    assert "`plan` and `execute` admit" in lifecycle
    assert "planning- and general-plane lifecycle actions" in lifecycle
