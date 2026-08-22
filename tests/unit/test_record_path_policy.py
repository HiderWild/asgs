"""Canonical repository paths and path-rule behavior for core records."""

from __future__ import annotations

import pytest
import yaml  # type: ignore[import-untyped]
from importlib.resources import files
from pathlib import Path

from asgs.errors import AsgsError, ErrorCode
from asgs.records import with_record_meta
from asgs.records.loader import LoadedRecord
from asgs.records.loader import load_record, load_record_bytes, load_records

from asgs.core_records.path_rules import (
    PathRule,
    normalize_path_rule,
    path_rule_contains,
    path_rules_intersect,
)
from asgs.records.path_policy import canonical_record_repo_path, validate_record_repo_path
from asgs.schema.registry import load_registry_bytes


def _core_registry():  # type: ignore[no-untyped-def]
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def test_canonical_core_record_paths_use_the_explicit_directory_table() -> None:
    expected = {
        "Requirement": ".agent-state/records/requirements/requirement.one.yaml",
        "Plan": ".agent-state/records/plans/plan.one.yaml",
        "Task": ".agent-state/records/tasks/task.one.yaml",
        "AgentBootstrapProfile": (".agent-state/records/agent_bootstrap_profiles/profile.one.yaml"),
        "HttpContract": ".agent-state/records/interface_contracts/contract.one.yaml",
        "CliContract": ".agent-state/records/interface_contracts/contract.one.yaml",
        "EventContract": ".agent-state/records/interface_contracts/contract.one.yaml",
        "FileContract": ".agent-state/records/interface_contracts/contract.one.yaml",
        "CallableContract": ".agent-state/records/interface_contracts/contract.one.yaml",
        "ModuleTestCase": ".agent-state/records/module_test_cases/test.one.yaml",
        "UserJourneyTestCase": ".agent-state/records/user_journey_test_cases/test.one.yaml",
        "TestBinding": ".agent-state/records/test_bindings/binding.one.yaml",
        "TestEvidence": ".agent-state/records/test_evidence/evidence.one.yaml",
        "TaskResult": ".agent-state/records/task_results/result.one.yaml",
        "StageResult": ".agent-state/records/stage_results/result.one.yaml",
    }
    examples = {
        "Requirement": ("requirement.one", {}),
        "Plan": ("plan.one", {}),
        "Task": ("task.one", {}),
        "AgentBootstrapProfile": ("profile.one", {}),
        "HttpContract": ("contract.one", {}),
        "CliContract": ("contract.one", {}),
        "EventContract": ("contract.one", {}),
        "FileContract": ("contract.one", {}),
        "CallableContract": ("contract.one", {}),
        "ModuleTestCase": ("test.one", {}),
        "UserJourneyTestCase": ("test.one", {}),
        "TestBinding": ("binding.one", {}),
        "TestEvidence": ("evidence.one", {}),
        "TaskResult": ("result.one", {}),
        "StageResult": ("result.one", {}),
    }

    for record_type, (record_id, data) in examples.items():
        assert (
            canonical_record_repo_path(".agent-state", record_type, record_id, data)
            == expected[record_type]
        )

    assert (
        canonical_record_repo_path(
            ".agent-state", "PlanStage", "stage.one", {"plan_id": "plan.one"}
        )
        == ".agent-state/records/plan_stages/plan--plan.one/stage.one.yaml"
    )
    assert (
        canonical_record_repo_path(Path(".agent-state"), "Plan", "plan.one", {})
        == ".agent-state/records/plans/plan.one.yaml"
    )
    assert canonical_record_repo_path(".", "Plan", "plan.one", {}) == "records/plans/plan.one.yaml"


def test_strict_core_plan_stage_path_mismatch_has_a_stable_error() -> None:
    data = with_record_meta(
        {"id": "stage.one", "type": "PlanStage", "plan_id": "plan.one"},
        1,
        "mcp-" + "a" * 64,
        operation="create",
        new_schema_version="asgs-record/PlanStage/v1",
    )
    record = LoadedRecord(
        "stage.one",
        "PlanStage",
        ".agent-state/records/plan_stages/plan--wrong/stage.one.yaml",
        data,
        b"id: stage.one\n",
    )

    with pytest.raises(AsgsError) as caught:
        validate_record_repo_path(record, _core_registry())

    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH
    assert caught.value.details == {
        "record_id": "stage.one",
        "repo_path": ".agent-state/records/plan_stages/plan--wrong/stage.one.yaml",
        "expected_repo_path": ".agent-state/records/plan_stages/plan--plan.one/stage.one.yaml",
    }


def test_root_state_plan_stage_path_mismatch_cannot_bypass_strict_validation() -> None:
    data = with_record_meta(
        {"id": "stage.one", "type": "PlanStage", "plan_id": "plan.one"},
        1,
        "mcp-" + "a" * 64,
        operation="create",
        new_schema_version="asgs-record/PlanStage/v1",
    )
    record = LoadedRecord(
        "stage.one",
        "PlanStage",
        "records/plan_stages/plan--wrong/stage.one.yaml",
        data,
        b"id: stage.one\n",
    )

    with pytest.raises(AsgsError) as caught:
        validate_record_repo_path(record, _core_registry())

    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH
    assert caught.value.details == {
        "record_id": "stage.one",
        "repo_path": "records/plan_stages/plan--wrong/stage.one.yaml",
        "expected_repo_path": "records/plan_stages/plan--plan.one/stage.one.yaml",
    }


def test_legacy_core_named_record_keeps_its_existing_path_readable() -> None:
    record = LoadedRecord(
        "stage.one",
        "PlanStage",
        ".agent-state/records/planstage/stage.one.yaml",
        {"id": "stage.one", "type": "PlanStage", "plan_id": "plan.one"},
        b"id: stage.one\n",
    )

    validate_record_repo_path(record, _core_registry())


def test_loader_enforces_strict_core_path_only_when_the_records_segment_is_usable() -> None:
    document = {
        "id": "stage.one",
        "type": "PlanStage",
        "plan_id": "plan.one",
        "ordinal": 1,
        "summary": "Implement rules",
        "description": "Build validation.",
        "status": "planned",
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["Focused tests pass."],
        "_meta": {
            "revision": 1,
            "last_transaction": "mcp-" + "a" * 64,
            "schema_version": "asgs-record/PlanStage/v1",
        },
    }
    raw = yaml.safe_dump(document, sort_keys=False).encode("utf-8")

    with pytest.raises(AsgsError) as caught:
        load_record_bytes(
            raw,
            ".agent-state/records/plan_stages/plan--wrong/stage.one.yaml",
            _core_registry(),
        )
    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH

    # Direct byte parsing remains a useful schema-only API.  A caller that is
    # reading an actual repository path opts into disk-path enforcement.
    with pytest.raises(AsgsError) as caught:
        load_record_bytes(
            raw,
            ".agent-state/records/PlanStage.yaml",
            _core_registry(),
            enforce_disk_path=True,
        )
    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH

    # A synthetic parser path without a records subdirectory remains a shape
    # test, so existing registry parser tests do not need a filesystem layout.
    assert (
        load_record_bytes(raw, ".agent-state/records/PlanStage.yaml", _core_registry()).record_id
        == "stage.one"
    )

    # The state root itself may include a directory called ``records``.  The
    # final records segment, rather than the first, locates the record tree.
    assert (
        load_record_bytes(
            raw,
            "state/records/records/plan_stages/plan--plan.one/stage.one.yaml",
            _core_registry(),
        ).record_id
        == "stage.one"
    )

    # A state root can itself be named ``records``.  This is distinct from a
    # root-state record path, so the final marker must still win.
    assert (
        load_record_bytes(
            raw,
            "records/records/plan_stages/plan--plan.one/stage.one.yaml",
            _core_registry(),
        ).record_id
        == "stage.one"
    )
    with pytest.raises(AsgsError) as caught:
        load_record_bytes(
            raw,
            "records/records/plan_stages/plan--wrong/stage.one.yaml",
            _core_registry(),
        )
    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH


def test_load_records_enforces_canonical_path_for_real_disk_files(tmp_path: Path) -> None:
    document = {
        "id": "stage.one",
        "type": "PlanStage",
        "plan_id": "plan.one",
        "ordinal": 1,
        "summary": "Implement rules",
        "description": "Build validation.",
        "status": "planned",
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["Focused tests pass."],
        "_meta": {
            "revision": 1,
            "last_transaction": "mcp-" + "a" * 64,
            "schema_version": "asgs-record/PlanStage/v1",
        },
    }
    records_dir = tmp_path / "records"
    records_dir.mkdir()
    (records_dir / "PlanStage.yaml").write_bytes(
        yaml.safe_dump(document, sort_keys=False).encode("utf-8")
    )

    with pytest.raises(AsgsError) as caught:
        load_records(records_dir, _core_registry(), repo_records_root=".agent-state/records")

    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH


def test_load_record_enforces_canonical_path_for_a_real_disk_file_by_default(
    tmp_path: Path,
) -> None:
    document = {
        "id": "stage.one",
        "type": "PlanStage",
        "plan_id": "plan.one",
        "ordinal": 1,
        "summary": "Implement rules",
        "description": "Build validation.",
        "status": "planned",
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["Focused tests pass."],
        "_meta": {
            "revision": 1,
            "last_transaction": "mcp-" + "a" * 64,
            "schema_version": "asgs-record/PlanStage/v1",
        },
    }
    path = tmp_path / "PlanStage.yaml"
    path.write_bytes(yaml.safe_dump(document, sort_keys=False).encode("utf-8"))

    with pytest.raises(AsgsError) as caught:
        load_record(path, ".agent-state/records/PlanStage.yaml", _core_registry())

    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "/absolute",
        "C:/absolute",
        "src\\api.py",
        "src/../api.py",
        "CON/a.py",
        "src/*.py",
        "src/?pi.py",
        "src/[generated].py",
        "src/[generated]/**",
    ],
)
def test_path_rules_reject_nonportable_or_escaping_values(raw: str) -> None:
    with pytest.raises(AsgsError) as caught:
        normalize_path_rule(raw)

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH


def test_path_rules_distinguish_literals_prefixes_and_restricted_patterns() -> None:
    source_prefix = normalize_path_rule("src/**")
    source_file = normalize_path_rule("src/api/routes.py")
    docs_file = normalize_path_rule("docs/index.md")

    assert path_rule_contains(source_prefix, source_file)
    assert not path_rule_contains(source_file, source_prefix)
    assert path_rules_intersect(source_prefix, source_file)
    assert not path_rules_intersect(source_prefix, docs_file)
    assert not path_rules_intersect(source_prefix, normalize_path_rule("src2/api.py"))
    assert path_rule_contains(normalize_path_rule("**"), source_file)


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("all", "src/**"),
        ("literal", "src/**"),
        ("prefix", "src/**"),
        ("literal", "src/../api.py"),
        ("prefix", "src\\api"),
        ("literal", "src/[generated].py"),
        ("prefix", "src/[generated]"),
    ],
)
def test_direct_path_rule_construction_cannot_bypass_the_frozen_grammar(
    kind: str, value: str
) -> None:
    with pytest.raises(ValueError):
        PathRule(kind, value)


def test_direct_path_rule_construction_accepts_only_normal_form() -> None:
    assert PathRule("all", "**") == normalize_path_rule("**")
    assert PathRule("literal", "src/api.py") == normalize_path_rule("src/api.py")
    assert PathRule("prefix", "src") == normalize_path_rule("src/**")
