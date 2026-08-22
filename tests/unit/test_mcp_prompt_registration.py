"""Unit contracts for the four L3 onboarding MCP prompts (PRD 4.4)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.mcp.config import McpConfig
from asgs.mcp.server import (
    ASGS_PROMPT_NAMES,
    _load_entity_semantics,
    _read_retrieval_declaration,
    build_server,
)
from asgs.project import load_project_context

_SEMANTIC_REGISTRY = """version: 1
fields:
  id: {type: string}
  type: {type: string}
  summary: {type: string}
  status: {type: string}
record_types:
  task:
    required: [id, type, summary, status]
    optional: []
    purpose: "A unit of committed work with an owner."
    when_to_create: "Before implementing a discrete change."
    lifecycle: "open -> active -> done"
"""

_PLAIN_REGISTRY = """version: 1
fields:
  id: {type: string}
  type: {type: string}
  summary: {type: string}
  status: {type: string}
record_types:
  task:
    required: [id, type, summary, status]
    optional: []
"""


def _manifest(name: str, *, declared: bool = False) -> dict[str, object]:
    manifest: dict[str, object] = {
        "schema": "asgs-project/v1",
        "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
        "project_name": name,
        "state_root": ".asgs",
        "engine_version": "0.2.0",
        "registry_revision": 1,
    }
    if declared:
        manifest["retrieval_baseline"] = {
            "provider": "codegraph",
            "version": "0.4.0",
            "languages": ["python"],
        }
    return manifest


def _write_project(
    tmp_path: Path, name: str, *, semantics: bool, declared: bool
) -> Path:
    root = tmp_path / name
    state = root / ".asgs"
    (state / "registry").mkdir(parents=True)
    (state / "config.yaml").write_text(
        yaml.safe_dump(_manifest(name, declared=declared), sort_keys=True),
        encoding="utf-8",
    )
    (state / "registry" / "field-types.yaml").write_text(
        "version: 1\ntypes:\n  string: {kind: string}\n", encoding="utf-8"
    )
    (state / "registry" / "fields.yaml").write_text(
        _SEMANTIC_REGISTRY if semantics else _PLAIN_REGISTRY, encoding="utf-8"
    )
    return root


def _config(project_root: Path, tmp_path: Path) -> McpConfig:
    return McpConfig(
        project_root=project_root,
        transport="stdio",
        host=None,
        port=None,
        catalog_path=tmp_path / "catalog" / "workspaces.yaml",
        actor="agent:prompt-unit",
    )


def test_build_server_registers_the_four_onboarding_prompts(tmp_path: Path) -> None:
    server = build_server(_config(tmp_path / "missing-project", tmp_path))

    registered = tuple(prompt.name for prompt in server._prompt_manager.list_prompts())
    assert registered == ASGS_PROMPT_NAMES


def test_constant_prompts_render_without_project_state(tmp_path: Path) -> None:
    server = build_server(_config(tmp_path / "missing-project", tmp_path))

    instructions = asyncio.run(server.get_prompt("asgs_instructions"))
    workflow = asyncio.run(server.get_prompt("asgs_workflow"))

    assert "This repository is ASGS-controlled" in instructions.messages[0].content.text
    assert "## Modes" in workflow.messages[0].content.text


def test_load_entity_semantics_returns_metadata_and_degrades(tmp_path: Path) -> None:
    context = load_project_context(_write_project(tmp_path, "semantic", semantics=True, declared=False))
    entities = _load_entity_semantics(context)

    assert tuple(entity.name for entity in entities) == ("task",)
    entity = entities[0]
    assert entity.purpose == "A unit of committed work with an owner."
    assert entity.when_to_create == "Before implementing a discrete change."
    assert entity.lifecycle == "open -> active -> done"

    plain_context = load_project_context(
        _write_project(tmp_path, "plain", semantics=False, declared=False)
    )
    assert _load_entity_semantics(plain_context) == ()


def test_read_retrieval_declaration_covers_all_states(tmp_path: Path) -> None:
    declared_context = load_project_context(
        _write_project(tmp_path, "declared", semantics=False, declared=True)
    )
    assert _read_retrieval_declaration(declared_context.manifest) == {
        "provider": "codegraph",
        "version": "0.4.0",
        "languages": ["python"],
    }

    undeclared_context = load_project_context(
        _write_project(tmp_path, "undeclared", semantics=False, declared=False)
    )
    assert _read_retrieval_declaration(undeclared_context.manifest) is None


def test_read_retrieval_declaration_malformed_degrades_to_empty(tmp_path: Path) -> None:
    root = tmp_path / "malformed"
    state = root / ".asgs"
    state.mkdir(parents=True)
    manifest = _manifest("malformed")
    manifest["retrieval_baseline"] = "codegraph"  # scalar, not a mapping
    (state / "config.yaml").write_text(
        yaml.safe_dump(manifest, sort_keys=True), encoding="utf-8"
    )

    context = load_project_context(root)
    assert _read_retrieval_declaration(context.manifest) == {}


@pytest.mark.asyncio
async def test_entity_guide_renders_semantic_fields_from_registry(tmp_path: Path) -> None:
    root = _write_project(tmp_path, "semantic", semantics=True, declared=False)
    server = build_server(_config(root, tmp_path))

    result = await server.get_prompt("asgs_entity_guide")
    text = result.messages[0].content.text

    assert "### task" in text
    assert "A unit of committed work with an owner." in text
    assert "Before implementing a discrete change." in text
    assert "open -> active -> done" in text


@pytest.mark.asyncio
async def test_entity_guide_degrades_without_semantic_fields(tmp_path: Path) -> None:
    root = _write_project(tmp_path, "plain", semantics=False, declared=False)
    server = build_server(_config(root, tmp_path))

    result = await server.get_prompt("asgs_entity_guide")
    text = result.messages[0].content.text

    assert "### task" not in text
    assert "No entity semantics declared" in text


@pytest.mark.asyncio
async def test_entity_guide_degrades_when_registry_is_missing(tmp_path: Path) -> None:
    root = tmp_path / "no-registry"
    state = root / ".asgs"
    state.mkdir(parents=True)
    (state / "config.yaml").write_text(
        yaml.safe_dump(_manifest("no-registry"), sort_keys=True), encoding="utf-8"
    )
    server = build_server(_config(root, tmp_path))

    result = await server.get_prompt("asgs_entity_guide")
    text = result.messages[0].content.text

    assert "No entity semantics declared" in text


@pytest.mark.asyncio
async def test_code_retrieval_renders_declared_baseline(tmp_path: Path) -> None:
    root = _write_project(tmp_path, "declared", semantics=False, declared=True)
    server = build_server(_config(root, tmp_path))

    result = await server.get_prompt("asgs_code_retrieval")
    text = result.messages[0].content.text

    assert "Retrieval baseline: codegraph 0.4.0 — languages: python" in text
    assert "codegraph explore" in text


@pytest.mark.asyncio
async def test_code_retrieval_renders_pure_rg_when_undeclared(tmp_path: Path) -> None:
    root = _write_project(tmp_path, "undeclared", semantics=False, declared=False)
    server = build_server(_config(root, tmp_path))

    result = await server.get_prompt("asgs_code_retrieval")
    text = result.messages[0].content.text

    assert "Retrieval baseline: not declared for this repository." in text
    assert "Prefer `rg`" in text


@pytest.mark.asyncio
async def test_project_dependent_prompts_render_idempotently(tmp_path: Path) -> None:
    root = _write_project(tmp_path, "semantic", semantics=True, declared=True)
    server = build_server(_config(root, tmp_path))

    first_guide = await server.get_prompt("asgs_entity_guide")
    second_guide = await server.get_prompt("asgs_entity_guide")
    assert second_guide.messages[0].content.text == first_guide.messages[0].content.text

    first_retrieval = await server.get_prompt("asgs_code_retrieval")
    second_retrieval = await server.get_prompt("asgs_code_retrieval")
    assert second_retrieval.messages[0].content.text == first_retrieval.messages[0].content.text
