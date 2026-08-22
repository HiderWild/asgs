"""New-layout fixture (`tests/fixtures/project-new-layout`) load/read/write.

The fixture mirrors the old-layout sample `tests/fixtures/project` (kept as the
R5 legacy regression sample) under the new `.asgs/` artifact root defined by the
artifact-layout PRD (docs/prd-2026-08-17-asgs-artifact-layout.md §4.1 / §8.1):

- `.asgs/config.yaml` with ``state_root: .asgs`` (the manifest, schema
  asgs-project/v1),
- `.asgs/registry/fields.yaml` + `field-types.yaml`,
- `.asgs/records/tasks/task.example.yaml`,
- `.asgs/feedback/fallback/` empty skeleton,
- `.gitignore` carrying the §6.2 ignore rules.

These tests exercise the public load/read/write APIs directly against the
fixture tree so the sample stays verified without depending on manifest
discovery of `.asgs/config.yaml` (that double-probe lands with the manifest
migration task).
"""

from __future__ import annotations

import shutil
from pathlib import Path

from asgs.project import parse_project_manifest_bytes
from asgs.schema.models import FieldSpec
from asgs.schema.registry import load_registry_bytes

_FIXTURE = Path(__file__).parents[1] / "fixtures" / "project-new-layout"
_CONFIG = _FIXTURE / ".asgs" / "config.yaml"
_REGISTRY = _FIXTURE / ".asgs" / "registry"
_RECORDS = _FIXTURE / ".asgs" / "records"


def test_new_layout_manifest_parses_with_asgs_state_root() -> None:
    """The fixture manifest is a valid asgs-project/v1 manifest rooted at .asgs."""
    from asgs.project import ProjectManifest

    manifest = parse_project_manifest_bytes(_CONFIG.read_bytes(), repo_path=".asgs/config.yaml")
    assert manifest.manifest_schema == "asgs-project/v1"
    assert manifest.project_name == "new-layout-fixture"
    assert manifest.state_root == ".asgs"
    assert manifest.engine_version == "0.2.0"
    assert isinstance(manifest, ProjectManifest)


def test_new_layout_registry_loads_from_fixture_files() -> None:
    """The fixture registry mirrors the old fixture's v1 task surface."""
    from asgs.schema.models import Registry

    registry = load_registry_bytes(
        (_REGISTRY / "field-types.yaml").read_bytes(),
        (_REGISTRY / "fields.yaml").read_bytes(),
        repo_registry_root=".asgs/registry",
    )
    assert isinstance(registry, Registry)
    assert registry.format_version == 1
    task = registry.record_type("task")
    assert tuple(task.required) == ("id", "type", "summary", "status")
    derived_from = registry.field("derived_from")
    assert isinstance(derived_from, FieldSpec)
    assert derived_from.kind == "reference"


def test_new_layout_records_load_from_fixture_tree(tmp_path: Path) -> None:
    """The fixture's task record loads through the records loader."""
    from asgs.records import load_records

    registry = load_registry_bytes(
        (_REGISTRY / "field-types.yaml").read_bytes(),
        (_REGISTRY / "fields.yaml").read_bytes(),
        repo_registry_root=".asgs/registry",
    )
    record_set = load_records(_RECORDS, registry, repo_records_root=".asgs/records")
    assert tuple(record_set.by_id) == ("task.example",)
    task = record_set.by_id["task.example"]
    assert task.data["summary"] == "Example task"
    assert task.data["status"] == "active"


def test_new_layout_records_round_trip_write(tmp_path: Path) -> None:
    """A copy of the fixture tree accepts a write and reloads the new record."""
    from asgs.records import load_records

    registry = load_registry_bytes(
        (_REGISTRY / "field-types.yaml").read_bytes(),
        (_REGISTRY / "fields.yaml").read_bytes(),
        repo_registry_root=".asgs/registry",
    )
    work = tmp_path / "work"
    shutil.copytree(_FIXTURE, work)
    record_path = work / ".asgs" / "records" / "tasks" / "task.second.yaml"
    record_path.write_text(
        "id: task.second\ntype: task\nsummary: Second task\nstatus: active\n",
        encoding="utf-8",
    )

    record_set = load_records(
        work / ".asgs" / "records", registry, repo_records_root=".asgs/records"
    )
    assert tuple(record_set.by_id) == ("task.example", "task.second")
    assert record_set.by_id["task.second"].data["summary"] == "Second task"


def test_new_layout_gitignore_ignores_runtime_only() -> None:
    """The fixture .gitignore keeps committed declarations tracked (§6.2)."""
    rules = (_FIXTURE / ".gitignore").read_text(encoding="utf-8")
    for runtime in (".asgs/runtime.yaml", ".asgs/local/", ".asgs/artifacts/", ".asgs/tmp/"):
        assert runtime in rules
    for committed in (".asgs/config.yaml", ".asgs/records/", ".asgs/registry/", ".asgs/feedback/"):
        assert committed not in rules


def test_new_layout_feedback_skeleton_is_present() -> None:
    """The fixture carries an empty feedback skeleton with the fallback directory."""
    assert (_FIXTURE / ".asgs" / "feedback" / "fallback" / ".gitkeep").is_file()
