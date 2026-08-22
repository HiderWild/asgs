"""Schema contracts for the installable Phase 1C core Registry v2 template."""

from __future__ import annotations

from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from typing import Any, cast

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.records import (
    LoadedRecord,
    RecordSet,
    load_record_bytes,
    parse_record_metadata,
    validate_field_value,
)
from asgs.records.validation import iter_reference_occurrences, validate_reference_occurrence
from asgs.schema.models import FieldSpec
from asgs.schema.registry import load_registry_bytes


_ROOT = Path(__file__).parents[2]
_FIXTURE_REGISTRY = (
    _ROOT / "tests" / "fixtures" / "phase1c_core_project" / ".agent-state" / "registry"
)
_TXN_ID = "mcp-" + "a" * 64

_CORE_RECORD_TYPES = {
    "Requirement",
    "Plan",
    "PlanStage",
    "Task",
    "AgentBootstrapProfile",
    "HttpContract",
    "CliContract",
    "EventContract",
    "FileContract",
    "CallableContract",
    "ModuleTestCase",
    "UserJourneyTestCase",
    "TestBinding",
    "TestEvidence",
    "TaskResult",
    "StageResult",
}

_EXPECTED_RECORD_SHAPES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Requirement": (
        (
            "id",
            "type",
            "summary",
            "description",
            "request_type",
            "request_details",
            "user_stories",
            "acceptance_criteria",
            "must_not_happen",
            "must_not_change",
            "lifecycle_status",
        ),
        (),
    ),
    "Plan": (
        (
            "id",
            "type",
            "summary",
            "description",
            "requirement_ids",
            "included_components",
            "included_paths",
            "included_behaviors",
            "excluded_components",
            "excluded_paths",
            "excluded_behaviors",
            "execution_status",
        ),
        (),
    ),
    "PlanStage": (
        (
            "id",
            "type",
            "plan_id",
            "ordinal",
            "summary",
            "description",
            "status",
            "depends_on_stage_ids",
            "entry_conditions",
            "expected_results",
            "completion_conditions",
        ),
        (
            "speculative_start_forbidden",
            "default_agent_profile_id",
            "default_agent_profile_revision",
            "default_agent_profile_digest",
            "coordinator_profile_id",
            "coordinator_profile_revision",
            "coordinator_profile_digest",
            "blocked_reason",
            "rework_reason",
        ),
    ),
    "Task": (
        (
            "id",
            "type",
            "stage_id",
            "summary",
            "description",
            "status",
            "completion_requirement",
            "planned_changes",
            "completion_conditions",
        ),
        (
            "depends_on_task_ids",
            "contract_refs",
            "satisfies_criterion_ids",
            "implements_test_case_ids",
            "agent_profile_id",
            "agent_profile_revision",
            "agent_profile_digest",
            "blocked_reason",
            "rework_reason",
            "exec_traj",
        ),
    ),
    "AgentBootstrapProfile": (
        ("id", "type", "name", "purpose", "bootstrap_instructions", "status"),
        (
            "focus",
            "working_method",
            "personality",
            "communication_style",
            "context_paths",
            "preferred_tools",
            "default_checks",
            "common_failure_warnings",
            "lifecycle_guidance",
            "extensions",
        ),
    ),
    "HttpContract": (
        (
            "id",
            "type",
            "owner_component_id",
            "version",
            "status",
            "method",
            "route",
            "request_schema",
            "response_status",
            "response_schema",
            "authentication_requirement",
        ),
        (
            "specification_path",
            "contract_tests",
            "mock_path",
            "mock_digest",
            "mock_contract_digest",
        ),
    ),
    "CliContract": (
        (
            "id",
            "type",
            "owner_component_id",
            "version",
            "status",
            "executable",
            "subcommand",
            "arguments",
            "stdin_format",
            "stdout_format",
            "stderr_format",
            "exit_codes",
        ),
        (
            "specification_path",
            "contract_tests",
            "mock_path",
            "mock_digest",
            "mock_contract_digest",
        ),
    ),
    "EventContract": (
        (
            "id",
            "type",
            "owner_component_id",
            "version",
            "status",
            "topic",
            "payload_schema",
            "ordering",
            "delivery_rules",
            "retry_rules",
        ),
        (
            "specification_path",
            "contract_tests",
            "mock_path",
            "mock_digest",
            "mock_contract_digest",
        ),
    ),
    "FileContract": (
        (
            "id",
            "type",
            "owner_component_id",
            "version",
            "status",
            "path_rule",
            "format",
            "encoding",
            "atomic_write_required",
            "compatibility_rules",
        ),
        (
            "specification_path",
            "contract_tests",
            "mock_path",
            "mock_digest",
            "mock_contract_digest",
        ),
    ),
    "CallableContract": (
        (
            "id",
            "type",
            "owner_component_id",
            "version",
            "status",
            "language",
            "module",
            "symbol",
            "input_types",
            "output_types",
            "declared_errors",
        ),
        (
            "specification_path",
            "contract_tests",
            "mock_path",
            "mock_digest",
            "mock_contract_digest",
        ),
    ),
    "ModuleTestCase": (
        (
            "id",
            "type",
            "summary",
            "purpose",
            "definition_status",
            "verifies_criterion_ids",
            "required_platforms",
            "required_evidence_kinds",
            "target_module_id",
            "inputs",
            "expected_outputs",
            "setup",
            "fixtures",
            "assertions",
            "cleanup",
        ),
        (),
    ),
    "UserJourneyTestCase": (
        (
            "id",
            "type",
            "summary",
            "purpose",
            "definition_status",
            "verifies_criterion_ids",
            "required_platforms",
            "required_evidence_kinds",
            "actor",
            "starting_state",
            "steps",
            "cleanup",
        ),
        (),
    ),
    "TestBinding": (
        (
            "id",
            "type",
            "test_case_id",
            "test_method",
            "paths",
            "supported_platforms",
            "artifact_role",
            "covers_step_ids",
            "produces_evidence_kinds",
        ),
        ("selector", "native_test_id", "runner_id", "build_command_id"),
    ),
    "TestEvidence": (
        (
            "id",
            "type",
            "test_case_id",
            "test_binding_id",
            "test_case_definition_digest",
            "test_binding_definition_digest",
            "tested_commit",
            "tested_tree_digest",
            "outcome",
            "evidence_kind",
            "observed_at",
        ),
        ("tested_paths_digest", "failure_class", "artifact_location", "artifact_digest"),
    ),
    "TaskResult": (
        (
            "id",
            "type",
            "task_id",
            "stage_id",
            "plan_id",
            "subject_type",
            "subject_id",
            "outcome",
            "test_evidence_ids",
            "observed_at",
        ),
        ("summary", "failure_class"),
    ),
    "StageResult": (
        (
            "id",
            "type",
            "stage_id",
            "plan_id",
            "subject_type",
            "subject_id",
            "outcome",
            "test_evidence_ids",
            "observed_at",
        ),
        ("summary", "failure_class", "dependency_inputs"),
    ),
}

_EXPECTED_OBJECT_SHAPES: dict[str, tuple[tuple[str, ...], tuple[str, ...], str | None]] = {
    "user_story": (
        ("story_id", "actor", "situation", "action", "expected_result"),
        (),
        "story_id",
    ),
    "acceptance_criterion": (
        ("criterion_id", "description", "verification_method", "required_evidence_kinds"),
        (),
        "criterion_id",
    ),
    "journey_step": (
        ("step_id", "action", "execution_method", "required_evidence_kinds"),
        ("expected_ui_change", "expected_backend_effect", "real_resource_check"),
        "step_id",
    ),
    "contract_ref": (("contract_id", "contract_revision", "definition_digest"), (), None),
}

_EXPECTED_TAGGED_UNION_SHAPES: dict[str, dict[str, tuple[tuple[str, ...], tuple[str, ...]]]] = {
    "request_details": {
        "new_feature": (("request_type", "desired_behavior", "affected_users"), ()),
        "behavior_change": (("request_type", "current_behavior", "expected_behavior"), ()),
        "bug_fix": (
            (
                "request_type",
                "reproduction_steps",
                "actual_result",
                "expected_result",
                "affected_environments",
            ),
            (),
        ),
        "performance_target": (
            (
                "request_type",
                "metric",
                "current_value",
                "target_value",
                "unit",
                "measurement_environment",
            ),
            (),
        ),
        "stability_problem": (
            ("request_type", "failure_pattern", "triggering_conditions", "expected_reliability"),
            (),
        ),
        "security_problem": (
            ("request_type", "affected_boundary", "observable_risk", "protected_detail_refs"),
            (),
        ),
        "platform_support": (
            ("request_type", "target_platforms", "current_support", "expected_support"),
            (),
        ),
        "data_migration": (
            (
                "request_type",
                "source_data",
                "target_format",
                "compatibility_period",
                "recovery_method",
            ),
            (),
        ),
    },
    "change_restriction": {
        "path": (("rule_id", "kind", "path_rule", "description"), ("reason",)),
        "behavior": (("rule_id", "kind", "description"), ("reason",)),
        "interface": (("rule_id", "kind", "description"), ("reason",)),
        "data": (("rule_id", "kind", "description"), ("reason",)),
    },
    "planned_change": {
        "create": (
            ("operation", "target_paths", "expected_after"),
            ("module_id", "component_id", "must_not_change"),
        ),
        "modify": (
            ("operation", "target_paths", "expected_after"),
            ("module_id", "component_id", "current_behavior", "must_not_change"),
        ),
        "delete": (
            ("operation", "target_paths", "expected_absence"),
            ("module_id", "component_id", "must_not_change"),
        ),
        "rename": (
            ("operation", "from_path", "to_path"),
            ("module_id", "component_id", "expected_after", "must_not_change"),
        ),
        "migrate": (
            (
                "operation",
                "migration_kind",
                "source_paths",
                "destination_paths",
                "compatibility_strategy",
                "recovery_method",
                "expected_after",
            ),
            ("module_id", "component_id", "must_not_change"),
        ),
    },
    "dependency_input": {
        "result": (("dependency_stage_id", "source", "result_id"), ()),
        "mock": (("dependency_stage_id", "source", "mock_digest"), ("contract_digest",)),
    },
}

_EXPECTED_UNION_DISCRIMINATORS = {
    "request_details": "request_type",
    "change_restriction": "kind",
    "planned_change": "operation",
    "dependency_input": "source",
}

_EXPECTED_LIST_CONSTRAINTS: dict[str, tuple[int, int | None, bool]] = {
    "text_list": (0, None, False),
    "nonempty_text_list": (1, None, False),
    "unique_text_list": (0, None, True),
    "unique_nonempty_text_list": (1, None, True),
    "evidence_kind_list": (0, None, True),
    "nonempty_evidence_kind_list": (1, None, True),
    "user_story_list": (1, 100, False),
    "acceptance_criterion_list": (1, 100, False),
    "journey_step_list": (1, 100, False),
    "change_restriction_list": (0, 100, False),
    "planned_change_list": (1, 100, False),
    "dependency_input_list": (0, 14, False),
    "requirement_reference_list": (1, 100, True),
    "stage_reference_list": (0, 14, False),
    "task_reference_list": (0, None, True),
    "contract_ref_list": (0, None, True),
    "criterion_reference_list": (0, None, True),
    "test_case_reference_list": (0, None, True),
    "journey_step_reference_list": (0, None, True),
    "test_evidence_reference_list": (1, None, True),
    "path_list": (0, None, True),
    "nonempty_path_list": (1, None, True),
}

_EXPECTED_REFERENCE_CONSTRAINTS: dict[str, tuple[tuple[str, ...], str]] = {
    "requirement_reference": (("Requirement",), "forbidden"),
    "plan_reference": (("Plan",), "forbidden"),
    "stage_reference": (("PlanStage",), "forbidden"),
    "task_reference": (("Task",), "forbidden"),
    "profile_reference": (("AgentBootstrapProfile",), "forbidden"),
    "contract_reference": (
        ("HttpContract", "CliContract", "EventContract", "FileContract", "CallableContract"),
        "forbidden",
    ),
    "criterion_reference": (("Requirement",), "required"),
    "test_case_reference": (("ModuleTestCase", "UserJourneyTestCase"), "forbidden"),
    "journey_step_reference": (("UserJourneyTestCase",), "required"),
    "test_binding_reference": (("TestBinding",), "forbidden"),
    "test_evidence_reference": (("TestEvidence",), "forbidden"),
}


_EXPECTED_ENUM_VALUES: dict[str, tuple[str, ...]] = {
    "request_type": (
        "new_feature",
        "behavior_change",
        "bug_fix",
        "performance_target",
        "stability_problem",
        "security_problem",
        "platform_support",
        "data_migration",
    ),
    "lifecycle_status": ("active", "retired"),
    "execution_status": ("not_started", "active", "paused", "blocked", "completed", "cancelled"),
    "status": (
        "active",
        "retired",
        "provisional",
        "planned",
        "paused",
        "blocked",
        "completed",
        "rework_required",
        "cancelled",
    ),
    "completion_requirement": ("required", "optional"),
    "verification_method": (
        "module_test",
        "user_journey",
        "measurement",
        "manual_inspection",
    ),
    "operation": ("create", "modify", "delete", "rename", "migrate"),
    "migration_kind": ("file", "schema", "data"),
    "restriction_kind": ("path", "behavior", "interface", "data"),
    "definition_status": ("active", "retired"),
    "test_method": ("manual", "script", "framework_test", "binary", "hybrid"),
    "journey_execution_method": ("manual", "automated"),
    "outcome": ("passed", "failed", "error", "inconclusive", "not_run"),
    "evidence_kind": (
        "assertion_report",
        "ui_observation",
        "backend_effect",
        "real_resource_access",
        "measurement",
        "manual_observation",
        "build_result",
        "artifact",
    ),
    "failure_class": (
        "definition_invalid",
        "binding_missing",
        "binding_changed",
        "test_driver_error",
        "observer_error",
        "environment_unavailable",
        "assertion_failed",
        "system_under_test_crashed",
        "evidence_invalid",
        "inconclusive",
    ),
    "subject_type": ("task", "stage", "plan"),
}


# This is deliberately a literal table, rather than an oracle derived from the
# loaded Registry.  A field name can otherwise silently be rebound from a
# reference/list/object/union type to a plain text field without changing any
# of the shape-specific fixed-contract tables above.
_EXPECTED_FIELD_TYPE_ASSIGNMENTS: dict[str, str] = {
    "id": "text",
    "type": "text",
    "summary": "text",
    "description": "text",
    "request_type": "request_type",
    "request_details": "request_details",
    "desired_behavior": "text",
    "affected_users": "nonempty_text_list",
    "current_behavior": "text",
    "expected_behavior": "text",
    "expected_after": "text",
    "reproduction_steps": "nonempty_text_list",
    "actual_result": "text",
    "expected_result": "text",
    "affected_environments": "nonempty_text_list",
    "metric": "text",
    "current_value": "text",
    "target_value": "text",
    "unit": "text",
    "measurement_environment": "text",
    "failure_pattern": "text",
    "triggering_conditions": "nonempty_text_list",
    "expected_reliability": "text",
    "affected_boundary": "text",
    "observable_risk": "text",
    "protected_detail_refs": "nonempty_text_list",
    "target_platforms": "nonempty_text_list",
    "current_support": "text",
    "expected_support": "text",
    "source_data": "text",
    "target_format": "text",
    "compatibility_period": "text",
    "recovery_method": "text",
    "user_stories": "user_story_list",
    "story_id": "text",
    "actor": "text",
    "situation": "text",
    "action": "text",
    "acceptance_criteria": "acceptance_criterion_list",
    "criterion_id": "text",
    "verification_method": "verification_method",
    "required_evidence_kinds": "nonempty_evidence_kind_list",
    "must_not_happen": "text_list",
    "must_not_change": "change_restriction_list",
    "rule_id": "text",
    "kind": "restriction_kind",
    "path_rule": "text",
    "reason": "text",
    "lifecycle_status": "lifecycle_status",
    "requirement_ids": "requirement_reference_list",
    "included_components": "unique_text_list",
    "included_paths": "nonempty_path_list",
    "included_behaviors": "unique_text_list",
    "excluded_components": "unique_text_list",
    "excluded_paths": "path_list",
    "excluded_behaviors": "unique_text_list",
    "execution_status": "execution_status",
    "plan_id": "plan_reference",
    "ordinal": "integer",
    "status": "status",
    "depends_on_stage_ids": "stage_reference_list",
    "speculative_start_forbidden": "boolean",
    "entry_conditions": "text_list",
    "expected_results": "text_list",
    "completion_conditions": "nonempty_text_list",
    "default_agent_profile_id": "profile_reference",
    "default_agent_profile_revision": "integer",
    "default_agent_profile_digest": "text",
    "coordinator_profile_id": "profile_reference",
    "coordinator_profile_revision": "integer",
    "coordinator_profile_digest": "text",
    "blocked_reason": "text",
    "rework_reason": "text",
    "stage_id": "stage_reference",
    "task_id": "task_reference",
    "completion_requirement": "completion_requirement",
    "planned_changes": "planned_change_list",
    "operation": "operation",
    "module_id": "text",
    "component_id": "text",
    "target_paths": "nonempty_path_list",
    "expected_absence": "text",
    "from_path": "text",
    "to_path": "text",
    "migration_kind": "migration_kind",
    "source_paths": "nonempty_path_list",
    "destination_paths": "nonempty_path_list",
    "compatibility_strategy": "text",
    "depends_on_task_ids": "task_reference_list",
    "contract_refs": "contract_ref_list",
    "contract_id": "contract_reference",
    "contract_revision": "integer",
    "definition_digest": "text",
    "satisfies_criterion_ids": "criterion_reference_list",
    "implements_test_case_ids": "test_case_reference_list",
    "agent_profile_id": "profile_reference",
    "agent_profile_revision": "integer",
    "agent_profile_digest": "text",
    "name": "text",
    "purpose": "text",
    "bootstrap_instructions": "text",
    "focus": "text",
    "working_method": "text",
    "personality": "text",
    "communication_style": "text",
    "context_paths": "path_list",
    "preferred_tools": "unique_text_list",
    "default_checks": "unique_text_list",
    "common_failure_warnings": "text_list",
    "lifecycle_guidance": "text",
    "extensions": "annotations",
    "owner_component_id": "text",
    "version": "text",
    "specification_path": "text",
    "contract_tests": "test_case_reference_list",
    "mock_path": "text",
    "mock_digest": "text",
    "mock_contract_digest": "text",
    "method": "text",
    "route": "text",
    "request_schema": "text",
    "response_status": "text",
    "response_schema": "text",
    "authentication_requirement": "text",
    "executable": "text",
    "subcommand": "text",
    "arguments": "text_list",
    "stdin_format": "text",
    "stdout_format": "text",
    "stderr_format": "text",
    "exit_codes": "nonempty_text_list",
    "topic": "text",
    "payload_schema": "text",
    "ordering": "text",
    "delivery_rules": "text",
    "retry_rules": "text",
    "format": "text",
    "encoding": "text",
    "atomic_write_required": "boolean",
    "compatibility_rules": "text",
    "language": "text",
    "module": "text",
    "symbol": "text",
    "input_types": "text_list",
    "output_types": "text_list",
    "declared_errors": "text_list",
    "definition_status": "definition_status",
    "verifies_criterion_ids": "criterion_reference_list",
    "required_platforms": "unique_text_list",
    "target_module_id": "text",
    "inputs": "nonempty_text_list",
    "expected_outputs": "nonempty_text_list",
    "setup": "nonempty_text_list",
    "fixtures": "nonempty_text_list",
    "assertions": "nonempty_text_list",
    "cleanup": "nonempty_text_list",
    "starting_state": "text",
    "steps": "journey_step_list",
    "step_id": "text",
    "execution_method": "journey_execution_method",
    "expected_ui_change": "text",
    "expected_backend_effect": "text",
    "real_resource_check": "text",
    "test_case_id": "test_case_reference",
    "test_method": "test_method",
    "paths": "path_list",
    "selector": "text",
    "native_test_id": "text",
    "runner_id": "text",
    "build_command_id": "text",
    "supported_platforms": "unique_text_list",
    "artifact_role": "text",
    "covers_step_ids": "journey_step_reference_list",
    "produces_evidence_kinds": "nonempty_evidence_kind_list",
    "test_binding_id": "test_binding_reference",
    "test_case_definition_digest": "text",
    "test_binding_definition_digest": "text",
    "tested_commit": "text",
    "tested_tree_digest": "text",
    "tested_paths_digest": "text",
    "outcome": "outcome",
    "evidence_kind": "evidence_kind",
    "failure_class": "failure_class",
    "artifact_location": "text",
    "artifact_digest": "text",
    "observed_at": "text",
    "subject_type": "subject_type",
    "subject_id": "text",
    "test_evidence_ids": "test_evidence_reference_list",
    "exec_traj": "annotations",
    "dependency_stage_id": "text",
    "source": "text",
    "result_id": "text",
    "contract_digest": "text",
    "dependency_inputs": "dependency_input_list",
}


def _template_bytes() -> tuple[bytes, bytes]:
    root = files("asgs.templates.core_registry")
    return (root / "field-types.yaml").read_bytes(), (root / "fields.yaml").read_bytes()


def _registry():  # type: ignore[no-untyped-def]
    field_types, fields = _template_bytes()
    return load_registry_bytes(
        field_types,
        fields,
        repo_registry_root=".agent-state/registry",
    )


def _template_documents() -> tuple[dict[str, Any], dict[str, Any]]:
    field_types, fields = _template_bytes()
    return (
        cast(dict[str, Any], yaml.safe_load(field_types)),
        cast(dict[str, Any], yaml.safe_load(fields)),
    )


def _assert_fixed_core_registry_contract(registry: Any) -> None:
    assert set(registry.fields) == set(_EXPECTED_FIELD_TYPE_ASSIGNMENTS)
    for field_name, expected_type in _EXPECTED_FIELD_TYPE_ASSIGNMENTS.items():
        assert registry.fields[field_name].type == expected_type

    assert set(registry.record_types) == set(_EXPECTED_RECORD_SHAPES) == _CORE_RECORD_TYPES
    for record_name, (required, optional) in _EXPECTED_RECORD_SHAPES.items():
        record = registry.record_types[record_name]
        assert record.required == required
        assert record.optional == optional

    assert set(registry.object_types) == set(_EXPECTED_OBJECT_SHAPES)
    for object_name, (required, optional, stable_id_field) in _EXPECTED_OBJECT_SHAPES.items():
        object_type = registry.object_types[object_name]
        assert object_type.required == required
        assert object_type.optional == optional
        assert object_type.stable_id_field == stable_id_field

    assert set(registry.tagged_unions) == set(_EXPECTED_TAGGED_UNION_SHAPES)
    for union_name, expected_variants in _EXPECTED_TAGGED_UNION_SHAPES.items():
        union = registry.tagged_unions[union_name]
        assert union.discriminator == _EXPECTED_UNION_DISCRIMINATORS[union_name]
        assert set(union.variants) == set(expected_variants)
        for tag, (required, optional) in expected_variants.items():
            variant = union.variants[tag]
            assert variant.required == required
            assert variant.optional == optional

    actual_enums = {
        name: field_type
        for name, field_type in registry.field_types.items()
        if field_type.kind == "enum"
    }
    assert set(actual_enums) == set(_EXPECTED_ENUM_VALUES)
    for enum_name, expected_values in _EXPECTED_ENUM_VALUES.items():
        assert actual_enums[enum_name].enum_values == expected_values

    actual_lists = {
        name: field_type
        for name, field_type in registry.field_types.items()
        if field_type.kind == "list"
    }
    assert set(actual_lists) == set(_EXPECTED_LIST_CONSTRAINTS)
    for list_name, expected in _EXPECTED_LIST_CONSTRAINTS.items():
        field_type = actual_lists[list_name]
        assert (field_type.min_items, field_type.max_items, field_type.unique_items) == expected

    actual_references = {
        name: field_type
        for name, field_type in registry.field_types.items()
        if field_type.kind == "reference"
    }
    assert set(actual_references) == set(_EXPECTED_REFERENCE_CONSTRAINTS)
    for reference_name, (target_types, anchor_mode) in _EXPECTED_REFERENCE_CONSTRAINTS.items():
        reference = actual_references[reference_name]
        assert reference.target_types == target_types
        assert reference.anchor_mode == anchor_mode


def _list_item_type(registry: object, field_name: str):  # type: ignore[no-untyped-def]
    field = registry.fields[field_name]
    assert field.kind == "list"
    assert field.item_type is not None
    return registry.field_types[field.item_type]


def _strict_record(record_type: str, **data: object) -> LoadedRecord:
    document = _strict_document(record_type, data)
    return load_record_bytes(
        yaml.safe_dump(document, sort_keys=False).encode("utf-8"),
        f".agent-state/records/{record_type}.yaml",
        _registry(),
    )


def _strict_document(record_type: str, data: Mapping[str, object]) -> dict[str, object]:
    return {
        "id": f"{record_type.lower()}.example",
        "type": record_type,
        **dict(data),
        "_meta": {
            "revision": 1,
            "last_transaction": _TXN_ID,
            "schema_version": f"asgs-record/{record_type}/v1",
        },
    }


def _requirement_data() -> dict[str, object]:
    return {
        "summary": "Add export workflow",
        "description": "An administrator can export one report.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "Create an export file.",
            "affected_users": ["administrator"],
        },
        "user_stories": [
            {
                "story_id": "admin-export",
                "actor": "administrator",
                "situation": "a report is open",
                "action": "requests export",
                "expected_result": "a download is available",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "export-ready",
                "description": "The requested report can be exported.",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        "must_not_happen": ["Export must not leak another tenant's data."],
        "must_not_change": [
            {
                "rule_id": "retain-api",
                "kind": "interface",
                "description": "Keep the existing report API compatible.",
            }
        ],
        "lifecycle_status": "active",
    }


def _plan_data() -> dict[str, object]:
    return {
        "summary": "Plan report export",
        "description": "Implement the approved export requirement.",
        "requirement_ids": ["requirement.example"],
        "included_components": ["reporting"],
        "included_paths": ["src/reporting"],
        "included_behaviors": ["export report"],
        "excluded_components": [],
        "excluded_paths": [],
        "excluded_behaviors": [],
        "execution_status": "not_started",
    }


def _stage_data() -> dict[str, object]:
    return {
        "plan_id": "plan.example",
        "ordinal": 1,
        "summary": "Build export path",
        "description": "Create the isolated export implementation.",
        "status": "planned",
        "depends_on_stage_ids": [],
        "entry_conditions": ["Requirement is approved."],
        "expected_results": ["Export implementation exists."],
        "completion_conditions": ["Module tests pass."],
    }


def _task_data() -> dict[str, object]:
    return {
        "stage_id": "planstage.example",
        "summary": "Implement export service",
        "description": "Implement the export service in its target module.",
        "status": "planned",
        "completion_requirement": "required",
        "planned_changes": [
            {
                "operation": "create",
                "target_paths": ["src/reporting/export.py"],
                "expected_after": "The export service is present.",
                "must_not_change": [
                    {
                        "rule_id": "no-public-api-change",
                        "kind": "path",
                        "path_rule": "src/public_api",
                        "description": "Do not change the public API package.",
                    }
                ],
            }
        ],
        "completion_conditions": ["The service returns the expected export."],
        "satisfies_criterion_ids": ["requirement.example#export-ready"],
    }


def _profile_data() -> dict[str, object]:
    return {
        "name": "Export implementer",
        "purpose": "Implement a report export task.",
        "bootstrap_instructions": "Read the Task and execute only its declared scope.",
        "status": "active",
        "context_paths": ["src/reporting"],
    }


def _contract_data(record_type: str) -> dict[str, object]:
    common: dict[str, object] = {
        "owner_component_id": "reporting",
        "version": "v1",
        "status": "active",
    }
    specific: dict[str, dict[str, object]] = {
        "HttpContract": {
            "method": "POST",
            "route": "/reports/export",
            "request_schema": "ExportRequest",
            "response_status": "200",
            "response_schema": "ExportResponse",
            "authentication_requirement": "administrator",
        },
        "CliContract": {
            "executable": "asgs",
            "subcommand": "export-report",
            "arguments": ["--format", "csv"],
            "stdin_format": "none",
            "stdout_format": "json",
            "stderr_format": "text",
            "exit_codes": ["0", "1"],
        },
        "EventContract": {
            "topic": "report.exported",
            "payload_schema": "ExportedEvent",
            "ordering": "per-report",
            "delivery_rules": "at-least-once",
            "retry_rules": "retry transient errors",
        },
        "FileContract": {
            "path_rule": "exports/*.csv",
            "format": "csv",
            "encoding": "utf-8",
            "atomic_write_required": True,
            "compatibility_rules": "header remains stable",
        },
        "CallableContract": {
            "language": "python",
            "module": "asgs.reporting.export",
            "symbol": "export_report",
            "input_types": ["ExportRequest"],
            "output_types": ["ExportResponse"],
            "declared_errors": ["ExportDenied"],
        },
    }
    return common | specific[record_type]


def _module_test_case_data() -> dict[str, object]:
    return {
        "summary": "Export service test",
        "purpose": "Verify the service creates one export.",
        "definition_status": "active",
        "verifies_criterion_ids": ["requirement.example#export-ready"],
        "required_platforms": ["windows"],
        "required_evidence_kinds": ["assertion_report"],
        "target_module_id": "reporting.export",
        "inputs": ["one approved report"],
        "expected_outputs": ["one export artifact"],
        "setup": ["seed report"],
        "fixtures": ["tests/fixtures/report.yaml"],
        "assertions": ["artifact is readable"],
        "cleanup": ["remove artifact"],
    }


def _journey_test_case_data() -> dict[str, object]:
    return {
        "summary": "Administrator export journey",
        "purpose": "Verify an administrator can request and download an export.",
        "definition_status": "active",
        "verifies_criterion_ids": ["requirement.example#export-ready"],
        "required_platforms": ["windows"],
        "required_evidence_kinds": ["ui_observation"],
        "actor": "administrator",
        "starting_state": "an approved report exists",
        "steps": [
            {
                "step_id": "open-export",
                "action": "open the export dialog",
                "execution_method": "automated",
                "expected_ui_change": "dialog is visible",
                "required_evidence_kinds": ["ui_observation"],
            }
        ],
        "cleanup": ["delete downloaded artifact"],
    }


def _binding_data() -> dict[str, object]:
    return {
        "test_case_id": "userjourneytestcase.example",
        "test_method": "framework_test",
        "paths": ["tests/product/test_export.py"],
        "selector": "test_administrator_export",
        "supported_platforms": ["windows"],
        "artifact_role": "source_test",
        "covers_step_ids": ["userjourneytestcase.example#open-export"],
        "produces_evidence_kinds": ["ui_observation"],
    }


def _evidence_data() -> dict[str, object]:
    return {
        "test_case_id": "moduletestcase.example",
        "test_binding_id": "testbinding.example",
        "test_case_definition_digest": "sha256:" + "b" * 64,
        "test_binding_definition_digest": "sha256:" + "c" * 64,
        "tested_commit": "d" * 40,
        "tested_tree_digest": "sha256:" + "e" * 64,
        "outcome": "passed",
        "evidence_kind": "assertion_report",
        "observed_at": "2026-08-12T00:00:00Z",
    }


def _task_result_data() -> dict[str, object]:
    return {
        "task_id": "task.example",
        "stage_id": "stage.example",
        "plan_id": "plan.example",
        "subject_type": "task",
        "subject_id": "task.example",
        "outcome": "passed",
        "test_evidence_ids": ["evidence.example"],
        "observed_at": "2026-08-12T00:00:00Z",
    }


def _stage_result_data() -> dict[str, object]:
    return {
        "stage_id": "stage.example",
        "plan_id": "plan.example",
        "subject_type": "stage",
        "subject_id": "stage.example",
        "outcome": "passed",
        "test_evidence_ids": ["evidence.example"],
        "observed_at": "2026-08-12T00:00:00Z",
    }


def _record_data(record_type: str) -> dict[str, object]:
    if record_type == "Requirement":
        return _requirement_data()
    if record_type == "Plan":
        return _plan_data()
    if record_type == "PlanStage":
        return _stage_data()
    if record_type == "Task":
        return _task_data()
    if record_type == "AgentBootstrapProfile":
        return _profile_data()
    if record_type in {
        "HttpContract",
        "CliContract",
        "EventContract",
        "FileContract",
        "CallableContract",
    }:
        return _contract_data(record_type)
    if record_type == "ModuleTestCase":
        return _module_test_case_data()
    if record_type == "UserJourneyTestCase":
        return _journey_test_case_data()
    if record_type == "TestBinding":
        return _binding_data()
    if record_type == "TestEvidence":
        return _evidence_data()
    if record_type == "TaskResult":
        return _task_result_data()
    if record_type == "StageResult":
        return _stage_result_data()
    raise AssertionError(f"unhandled core record type: {record_type}")


def _invalid_record(record_type: str, data: Mapping[str, object]) -> AsgsError:
    with pytest.raises(AsgsError) as caught:
        _strict_record(record_type, **data)
    return caught.value


def _field_spec_for_type(registry: Any, type_name: str) -> FieldSpec:
    field_type = registry.field_types[type_name]
    return FieldSpec(
        name=f"test_{type_name}",
        type=type_name,
        kind=field_type.kind,
        item_kind=field_type.item_kind,
        enum_values=field_type.enum_values,
        item_type=field_type.item_type,
        object_type=field_type.object_type,
        union_type=field_type.union_type,
        target_types=field_type.target_types,
        anchor_mode=field_type.anchor_mode,
        min_items=field_type.min_items,
        max_items=field_type.max_items,
        unique_items=field_type.unique_items,
    )


_LIST_TYPE_SAMPLES: dict[str, tuple[object, object]] = {
    "text_list": ("first", "second"),
    "nonempty_text_list": ("first", "second"),
    "unique_text_list": ("first", "second"),
    "unique_nonempty_text_list": ("first", "second"),
    "evidence_kind_list": ("assertion_report", "ui_observation"),
    "nonempty_evidence_kind_list": ("assertion_report", "ui_observation"),
    "user_story_list": (
        {
            "story_id": "first-story",
            "actor": "administrator",
            "situation": "a report exists",
            "action": "exports it",
            "expected_result": "a download appears",
        },
        {
            "story_id": "second-story",
            "actor": "administrator",
            "situation": "a report exists",
            "action": "exports it again",
            "expected_result": "a second download appears",
        },
    ),
    "acceptance_criterion_list": (
        {
            "criterion_id": "first-criterion",
            "description": "The first behavior is verified.",
            "verification_method": "module_test",
            "required_evidence_kinds": ["assertion_report"],
        },
        {
            "criterion_id": "second-criterion",
            "description": "The second behavior is verified.",
            "verification_method": "user_journey",
            "required_evidence_kinds": ["ui_observation"],
        },
    ),
    "journey_step_list": (
        {
            "step_id": "first-step",
            "action": "open export",
            "execution_method": "automated",
            "required_evidence_kinds": ["ui_observation"],
        },
        {
            "step_id": "second-step",
            "action": "confirm export",
            "execution_method": "manual",
            "required_evidence_kinds": ["manual_observation"],
        },
    ),
    "change_restriction_list": (
        {
            "rule_id": "first-rule",
            "kind": "path",
            "path_rule": "src/api",
            "description": "Keep public API files unchanged.",
        },
        {
            "rule_id": "second-rule",
            "kind": "behavior",
            "description": "Keep authorization behavior unchanged.",
        },
    ),
    "planned_change_list": (
        {
            "operation": "create",
            "target_paths": ["src/export.py"],
            "expected_after": "The export module exists.",
        },
        {
            "operation": "modify",
            "target_paths": ["src/report.py"],
            "expected_after": "The report module exports reports.",
        },
    ),
    "dependency_input_list": (
        {
            "dependency_stage_id": "stage.first",
            "source": "result",
            "result_id": "result.first",
        },
        {
            "dependency_stage_id": "stage.second",
            "source": "mock",
            "mock_digest": "a" * 64,
        },
    ),
    "requirement_reference_list": ("requirement.first", "requirement.second"),
    "stage_reference_list": ("stage.first", "stage.second"),
    "task_reference_list": ("task.first", "task.second"),
    "contract_ref_list": (
        {
            "contract_id": "http.first",
            "contract_revision": 1,
            "definition_digest": "sha256:" + "1" * 64,
        },
        {
            "contract_id": "http.second",
            "contract_revision": 2,
            "definition_digest": "sha256:" + "2" * 64,
        },
    ),
    "criterion_reference_list": (
        "requirement.first#first-criterion",
        "requirement.second#second-criterion",
    ),
    "test_case_reference_list": ("module.first", "journey.second"),
    "journey_step_reference_list": ("journey.first#first-step", "journey.second#second-step"),
    "test_evidence_reference_list": ("evidence.first", "evidence.second"),
    "path_list": ("src/first.py", "src/second.py"),
    "nonempty_path_list": ("src/first.py", "src/second.py"),
}

_TAGGED_UNION_VARIANTS = (
    tuple(
        ("request_details", tag)
        for tag in (
            "new_feature",
            "behavior_change",
            "bug_fix",
            "performance_target",
            "stability_problem",
            "security_problem",
            "platform_support",
            "data_migration",
        )
    )
    + tuple(("change_restriction", tag) for tag in ("path", "behavior", "interface", "data"))
    + tuple(("planned_change", tag) for tag in ("create", "modify", "delete", "rename", "migrate"))
    + tuple(("dependency_input", tag) for tag in ("result", "mock"))
)


def _sample_for_field(registry: Any, field_name: str) -> object:
    field = registry.fields[field_name]
    if field.kind == "string":
        return f"{field_name}-value"
    if field.kind == "enum":
        assert field.enum_values
        return field.enum_values[0]
    if field.kind == "list":
        return [_LIST_TYPE_SAMPLES[field.type][0]]
    raise AssertionError(f"no tagged-union sample declared for {field_name}: {field.kind}")


def _valid_tagged_union_value(registry: Any, union_name: str, tag: str) -> dict[str, object]:
    union = registry.tagged_unions[union_name]
    variant = union.variants[tag]
    return {
        field_name: tag
        if field_name == union.discriminator
        else _sample_for_field(registry, field_name)
        for field_name in variant.required
    }


def _validate_tagged_union_value(
    registry: Any,
    union_name: str,
    value: Mapping[str, object],
) -> None:
    if union_name == "request_details":
        validate_field_value(value, registry.fields["request_details"], registry, "union.yaml")
        return
    if union_name == "change_restriction":
        validate_field_value([value], registry.fields["must_not_change"], registry, "union.yaml")
        return
    if union_name == "planned_change":
        validate_field_value([value], registry.fields["planned_changes"], registry, "union.yaml")
        return
    assert union_name == "dependency_input"
    validate_field_value([value], registry.fields["dependency_inputs"], registry, "union.yaml")


def test_packaged_core_registry_declares_entity_semantics_for_dogfood_types() -> None:
    """PRD 5.1 semantic fields are declared for the dogfood-mapped types only."""
    registry = _registry()

    for name in ("Plan", "Task", "ModuleTestCase", "UserJourneyTestCase"):
        record = registry.record_types[name]
        assert record.purpose and record.purpose.strip()
        assert record.when_to_create and record.when_to_create.strip()
        assert record.lifecycle and record.lifecycle.strip()
    for name in (
        "Requirement",
        "PlanStage",
        "AgentBootstrapProfile",
        "HttpContract",
        "CliContract",
        "EventContract",
        "FileContract",
        "CallableContract",
        "TestBinding",
        "TestEvidence",
        "TaskResult",
        "StageResult",
    ):
        record = registry.record_types[name]
        assert record.purpose is None
        assert record.when_to_create is None
        assert record.lifecycle is None


def test_packaged_core_registry_declares_every_static_record_type() -> None:
    registry = _registry()

    assert registry.format_version == 2
    assert set(registry.record_types) == _CORE_RECORD_TYPES
    assert registry.fields["test_method"].enum_values == (
        "manual",
        "script",
        "framework_test",
        "binary",
        "hybrid",
    )
    assert registry.fields["method"].kind == "string"
    assert registry.fields["status"].enum_values == (
        "active",
        "retired",
        "provisional",
        "planned",
        "paused",
        "blocked",
        "completed",
        "rework_required",
        "cancelled",
    )


def test_packaged_template_and_phase1c_fixture_are_byte_identical() -> None:
    field_types, fields = _template_bytes()

    assert (_FIXTURE_REGISTRY / "field-types.yaml").read_bytes() == field_types
    assert (_FIXTURE_REGISTRY / "fields.yaml").read_bytes() == fields


def test_packaged_core_registry_matches_the_fixed_schema_contract() -> None:
    _assert_fixed_core_registry_contract(_registry())


@pytest.mark.parametrize(
    "mutation",
    (
        "record_required",
        "object_shape",
        "union_variant",
        "list_constraint",
        "reference_target",
        "reference_anchor",
        "field_type_assignment",
        "enum_value_domain",
    ),
)
def test_fixed_schema_contract_detects_in_memory_declaration_mutations(mutation: str) -> None:
    field_types_document, fields_document = _template_documents()
    if mutation == "record_required":
        record = fields_document["record_types"]["Plan"]
        record["required"].remove("execution_status")
        record["optional"].append("execution_status")
    elif mutation == "object_shape":
        object_type = fields_document["object_types"]["journey_step"]
        object_type["optional"].remove("real_resource_check")
        object_type["required"].append("real_resource_check")
    elif mutation == "union_variant":
        variant = fields_document["tagged_unions"]["change_restriction"]["variants"]["path"]
        variant["required"].remove("path_rule")
        variant["optional"].append("path_rule")
    elif mutation == "list_constraint":
        field_types_document["types"]["nonempty_text_list"]["min_items"] = 0
    elif mutation == "reference_target":
        field_types_document["types"]["plan_reference"]["target_types"] = ["Requirement"]
    elif mutation == "reference_anchor":
        field_types_document["types"]["criterion_reference"]["anchor_mode"] = "forbidden"
    elif mutation == "field_type_assignment":
        assert mutation == "field_type_assignment"
        fields_document["fields"]["plan_id"]["type"] = "text"
    else:
        assert mutation == "enum_value_domain"
        field_types_document["types"]["execution_status"]["values"].remove("paused")

    mutated_registry = load_registry_bytes(
        yaml.safe_dump(field_types_document, sort_keys=False).encode("utf-8"),
        yaml.safe_dump(fields_document, sort_keys=False).encode("utf-8"),
        repo_registry_root=".agent-state/registry",
    )
    with pytest.raises(AssertionError):
        _assert_fixed_core_registry_contract(mutated_registry)


@pytest.mark.parametrize("record_type", sorted(_CORE_RECORD_TYPES))
def test_every_declared_required_top_level_field_is_enforced(record_type: str) -> None:
    registry = _registry()
    required_fields = registry.record_types[record_type].required

    for field_name in required_fields:
        document = _strict_document(record_type, _record_data(record_type))
        document.pop(field_name)
        with pytest.raises(AsgsError) as caught:
            load_record_bytes(
                yaml.safe_dump(document, sort_keys=False).encode("utf-8"),
                f".agent-state/records/{record_type}.yaml",
                registry,
            )
        assert caught.value.code is ErrorCode.INVALID_RECORD


@pytest.mark.parametrize("list_type", sorted(_LIST_TYPE_SAMPLES))
def test_every_declared_list_type_enforces_its_bounds_and_uniqueness(list_type: str) -> None:
    registry = _registry()
    field = _field_spec_for_type(registry, list_type)
    field_type = registry.field_types[list_type]
    first, second = _LIST_TYPE_SAMPLES[list_type]

    assert field_type.kind == "list"
    validate_field_value([first], field, registry, "list.yaml")

    if field_type.min_items and field_type.min_items > 0:
        with pytest.raises(AsgsError) as caught:
            validate_field_value([], field, registry, "list.yaml")
        assert caught.value.code is ErrorCode.INVALID_RECORD
    if field_type.max_items is not None:
        with pytest.raises(AsgsError) as caught:
            validate_field_value(
                [first] * (field_type.max_items + 1),
                field,
                registry,
                "list.yaml",
            )
        assert caught.value.code is ErrorCode.INVALID_RECORD
    if field_type.unique_items:
        with pytest.raises(AsgsError) as caught:
            validate_field_value([first, first], field, registry, "list.yaml")
        assert caught.value.code is ErrorCode.INVALID_RECORD
    else:
        validate_field_value([first, second], field, registry, "list.yaml")


def test_list_samples_cover_every_declared_list_type() -> None:
    registry = _registry()

    assert {
        name for name, field_type in registry.field_types.items() if field_type.kind == "list"
    } == set(_LIST_TYPE_SAMPLES)


def test_requirement_request_details_variants_are_closed_and_complete() -> None:
    registry = _registry()
    request_details = registry.fields["request_details"]
    variants = registry.tagged_unions["request_details"].variants

    assert tuple(variants) == (
        "new_feature",
        "behavior_change",
        "bug_fix",
        "performance_target",
        "stability_problem",
        "security_problem",
        "platform_support",
        "data_migration",
    )
    assert request_details.kind == "tagged_union"
    assert variants["new_feature"].required == (
        "request_type",
        "desired_behavior",
        "affected_users",
    )
    assert variants["data_migration"].required == (
        "request_type",
        "source_data",
        "target_format",
        "compatibility_period",
        "recovery_method",
    )

    valid_variants = (
        {
            "request_type": "new_feature",
            "desired_behavior": "export reports",
            "affected_users": ["administrator"],
        },
        {
            "request_type": "behavior_change",
            "current_behavior": "exports are absent",
            "expected_behavior": "exports are present",
        },
        {
            "request_type": "bug_fix",
            "reproduction_steps": ["open export"],
            "actual_result": "failure",
            "expected_result": "export",
            "affected_environments": ["windows"],
        },
        {
            "request_type": "performance_target",
            "metric": "duration",
            "current_value": "10",
            "target_value": "2",
            "unit": "seconds",
            "measurement_environment": "CI",
        },
        {
            "request_type": "stability_problem",
            "failure_pattern": "intermittent timeout",
            "triggering_conditions": ["large report"],
            "expected_reliability": "99.9%",
        },
        {
            "request_type": "security_problem",
            "affected_boundary": "report export",
            "observable_risk": "tenant data leak",
            "protected_detail_refs": ["SEC-1"],
        },
        {
            "request_type": "platform_support",
            "target_platforms": ["windows"],
            "current_support": "none",
            "expected_support": "supported",
        },
        {
            "request_type": "data_migration",
            "source_data": "legacy exports",
            "target_format": "csv",
            "compatibility_period": "30 days",
            "recovery_method": "restore backup",
        },
    )
    for value in valid_variants:
        validate_field_value(value, request_details, registry, "requirement.yaml")

    invalid = dict(valid_variants[0])
    invalid["unknown"] = "forbidden"
    with pytest.raises(AsgsError) as caught:
        validate_field_value(invalid, request_details, registry, "requirement.yaml")
    assert caught.value.code is ErrorCode.INVALID_RECORD


@pytest.mark.parametrize(("union_name", "tag"), _TAGGED_UNION_VARIANTS)
def test_every_tagged_union_variant_rejects_missing_and_foreign_fields(
    union_name: str,
    tag: str,
) -> None:
    registry = _registry()
    union = registry.tagged_unions[union_name]
    variant = union.variants[tag]
    valid = _valid_tagged_union_value(registry, union_name, tag)
    _validate_tagged_union_value(registry, union_name, valid)

    for required_field in variant.required:
        missing = dict(valid)
        missing.pop(required_field)
        with pytest.raises(AsgsError) as caught:
            _validate_tagged_union_value(registry, union_name, missing)
        assert caught.value.code is ErrorCode.INVALID_RECORD

    foreign_fields = tuple(
        field_name
        for foreign_tag, foreign_variant in union.variants.items()
        if foreign_tag != tag
        for field_name in foreign_variant.required
        if field_name not in variant.required
    )
    if foreign_fields:
        foreign = dict(valid)
        foreign[foreign_fields[0]] = _sample_for_field(registry, foreign_fields[0])
        with pytest.raises(AsgsError) as caught:
            _validate_tagged_union_value(registry, union_name, foreign)
        assert caught.value.code is ErrorCode.INVALID_RECORD
        return

    # `path` is the sole structural superset: the other restriction variants add no field
    # absent from it. Retagging its path-only field makes that field foreign to each sibling.
    assert (union_name, tag) == ("change_restriction", "path")
    for sibling_tag in ("behavior", "interface", "data"):
        foreign = dict(valid)
        foreign[union.discriminator] = sibling_tag
        with pytest.raises(AsgsError) as caught:
            _validate_tagged_union_value(registry, union_name, foreign)
        assert caught.value.code is ErrorCode.INVALID_RECORD


def test_requirement_embedded_anchors_are_stable_and_unique() -> None:
    valid = _requirement_data()
    _strict_record("Requirement", **valid)

    duplicate = cast(dict[str, Any], yaml.safe_load(yaml.safe_dump(valid)))
    duplicate["acceptance_criteria"].append(
        {
            "criterion_id": "admin-export",
            "description": "A duplicate across embedded child lists is forbidden.",
            "verification_method": "manual_inspection",
            "required_evidence_kinds": ["manual_observation"],
        }
    )
    error = _invalid_record("Requirement", duplicate)
    assert error.code is ErrorCode.INVALID_RECORD


def test_declared_list_bounds_reject_underflow_and_overflow() -> None:
    registry = _registry()
    user_stories = registry.fields["user_stories"]

    assert (user_stories.min_items, user_stories.max_items, user_stories.unique_items) == (
        1,
        100,
        False,
    )
    with pytest.raises(AsgsError) as caught:
        validate_field_value([], user_stories, registry, "requirement.yaml")
    assert caught.value.code is ErrorCode.INVALID_RECORD

    with pytest.raises(AsgsError) as caught:
        validate_field_value([object()] * 101, user_stories, registry, "requirement.yaml")
    assert caught.value.code is ErrorCode.INVALID_RECORD


@pytest.mark.parametrize(
    "field_name",
    ("inputs", "expected_outputs", "setup", "fixtures", "assertions", "cleanup"),
)
def test_module_test_case_sections_require_nonempty_ordered_strings(field_name: str) -> None:
    empty = _module_test_case_data()
    empty[field_name] = []
    assert _invalid_record("ModuleTestCase", empty).code is ErrorCode.INVALID_RECORD

    repeated = _module_test_case_data()
    repeated[field_name] = [f"{field_name} first", f"{field_name} first", f"{field_name} second"]
    _strict_record("ModuleTestCase", **repeated)


def test_plan_stage_and_task_declarations_preserve_reference_and_list_contracts() -> None:
    registry = _registry()

    assert _list_item_type(registry, "requirement_ids").target_types == ("Requirement",)
    assert _list_item_type(registry, "depends_on_stage_ids").target_types == ("PlanStage",)
    assert registry.fields["depends_on_stage_ids"].unique_items is False
    assert _list_item_type(registry, "depends_on_task_ids").target_types == ("Task",)
    assert _list_item_type(registry, "satisfies_criterion_ids").anchor_mode == "required"
    assert _list_item_type(registry, "implements_test_case_ids").target_types == (
        "ModuleTestCase",
        "UserJourneyTestCase",
    )
    assert registry.object_types["contract_ref"].required == (
        "contract_id",
        "contract_revision",
        "definition_digest",
    )

    _strict_record("Plan", **_plan_data())
    _strict_record("PlanStage", **_stage_data())
    _strict_record("Task", **_task_data())

    missing_plan_scope = _plan_data()
    missing_plan_scope.pop("included_paths")
    assert _invalid_record("Plan", missing_plan_scope).code is ErrorCode.INVALID_RECORD

    duplicate_requirements = _plan_data()
    duplicate_requirements["requirement_ids"] = ["requirement.example", "requirement.example"]
    assert _invalid_record("Plan", duplicate_requirements).code is ErrorCode.INVALID_RECORD

    duplicate_stage_dependencies = _stage_data()
    duplicate_stage_dependencies["depends_on_stage_ids"] = [
        "planstage.previous",
        "planstage.previous",
    ]
    _strict_record("PlanStage", **duplicate_stage_dependencies)


@pytest.mark.parametrize(
    "change",
    [
        {
            "operation": "create",
            "target_paths": ["src/new.py"],
            "expected_after": "new module exists",
        },
        {
            "operation": "modify",
            "target_paths": ["src/existing.py"],
            "current_behavior": "old behavior",
            "expected_after": "new behavior",
        },
        {
            "operation": "delete",
            "target_paths": ["src/old.py"],
            "expected_absence": "old module is gone",
        },
        {
            "operation": "rename",
            "from_path": "src/old.py",
            "to_path": "src/new.py",
        },
        {
            "operation": "migrate",
            "migration_kind": "schema",
            "source_paths": ["src/old.yaml"],
            "destination_paths": ["src/new.yaml"],
            "compatibility_strategy": "read old and new",
            "recovery_method": "restore backup",
            "expected_after": "new schema is present",
        },
    ],
)
def test_task_planned_change_variants_are_closed(change: dict[str, object]) -> None:
    registry = _registry()
    planned_changes = registry.fields["planned_changes"]
    value = [change]

    validate_field_value(value, planned_changes, registry, "task.yaml")
    invalid = dict(change)
    invalid["unexpected"] = True
    with pytest.raises(AsgsError) as caught:
        validate_field_value([invalid], planned_changes, registry, "task.yaml")
    assert caught.value.code is ErrorCode.INVALID_RECORD


@pytest.mark.parametrize(
    "record_type",
    [
        "AgentBootstrapProfile",
        "HttpContract",
        "CliContract",
        "EventContract",
        "FileContract",
        "CallableContract",
        "ModuleTestCase",
        "UserJourneyTestCase",
        "TestBinding",
        "TestEvidence",
    ],
)
def test_every_supporting_static_record_has_a_closed_strict_shape(record_type: str) -> None:
    valid = _record_data(record_type)
    _strict_record(record_type, **valid)

    invalid = cast(dict[str, Any], yaml.safe_load(yaml.safe_dump(valid)))
    invalid["undeclared_field"] = "forbidden"
    assert _invalid_record(record_type, invalid).code is ErrorCode.INVALID_RECORD


def test_test_binding_method_is_distinct_from_http_method_and_has_all_variants() -> None:
    registry = _registry()
    binding = _binding_data()
    test_method = registry.fields["test_method"]

    for value in ("manual", "script", "framework_test", "binary", "hybrid"):
        validate_field_value(value, test_method, registry, "binding.yaml")
    with pytest.raises(AsgsError):
        validate_field_value("http", test_method, registry, "binding.yaml")

    _strict_record("TestBinding", **binding)
    wrong_field = dict(binding)
    wrong_field["method"] = "GET"
    assert _invalid_record("TestBinding", wrong_field).code is ErrorCode.INVALID_RECORD


def test_typed_reference_target_and_required_anchor_are_checked_against_records() -> None:
    registry = _registry()
    requirement = _strict_record("Requirement", **_requirement_data())
    plan = _strict_record("Plan", **_plan_data())
    stage = _strict_record("PlanStage", **_stage_data())
    task = _strict_record("Task", **_task_data())
    module_case = _strict_record("ModuleTestCase", **_module_test_case_data())
    journey_case = _strict_record("UserJourneyTestCase", **_journey_test_case_data())
    binding = _strict_record("TestBinding", **_binding_data())
    evidence = _strict_record("TestEvidence", **_evidence_data())
    records = RecordSet(
        {
            record.record_id: record
            for record in (
                requirement,
                plan,
                stage,
                task,
                module_case,
                journey_case,
                binding,
                evidence,
            )
        }
    )

    task_type = registry.record_types["Task"]
    task_metadata = parse_record_metadata(task.data)
    task_references = iter_reference_occurrences(
        task.data,
        task_type,
        registry,
        metadata=task_metadata,
    )
    criterion_reference = next(
        reference
        for reference in task_references
        if reference.field_path == "satisfies_criterion_ids[0]"
    )
    validate_reference_occurrence(
        criterion_reference,
        records,
        registry,
        task.repo_path,
    )

    missing_anchor_task = _task_data()
    missing_anchor_task["satisfies_criterion_ids"] = ["requirement.example"]
    missing_anchor = _strict_record("Task", **missing_anchor_task)
    missing_reference = next(
        reference
        for reference in iter_reference_occurrences(
            missing_anchor.data,
            task_type,
            registry,
            metadata=parse_record_metadata(missing_anchor.data),
        )
        if reference.field_path == "satisfies_criterion_ids[0]"
    )
    with pytest.raises(AsgsError) as caught:
        validate_reference_occurrence(
            missing_reference,
            records,
            registry,
            missing_anchor.repo_path,
        )
    assert caught.value.code is ErrorCode.REFERENCE_ANCHOR_MISSING

    wrong_target_plan = _strict_record("Plan", **_plan_data())
    plan_references = iter_reference_occurrences(
        plan.data,
        registry.record_types["Plan"],
        registry,
        metadata=parse_record_metadata(plan.data),
    )
    requirement_reference = next(
        reference for reference in plan_references if reference.field_path == "requirement_ids[0]"
    )
    wrong_target = LoadedRecord(
        "requirement.example",
        "Plan",
        wrong_target_plan.repo_path,
        {**wrong_target_plan.data, "id": "requirement.example"},
        wrong_target_plan.raw_bytes,
    )
    wrong_targets = RecordSet({"requirement.example": wrong_target})
    with pytest.raises(AsgsError) as caught:
        validate_reference_occurrence(
            requirement_reference,
            wrong_targets,
            registry,
            plan.repo_path,
        )
    assert caught.value.code is ErrorCode.REFERENCE_TYPE_MISMATCH


def test_evidence_enums_and_restriction_variants_are_closed() -> None:
    registry = _registry()

    assert registry.fields["outcome"].enum_values == (
        "passed",
        "failed",
        "error",
        "inconclusive",
        "not_run",
    )
    assert registry.fields["evidence_kind"].enum_values == (
        "assertion_report",
        "ui_observation",
        "backend_effect",
        "real_resource_access",
        "measurement",
        "manual_observation",
        "build_result",
        "artifact",
    )
    assert tuple(registry.tagged_unions["change_restriction"].variants) == (
        "path",
        "behavior",
        "interface",
        "data",
    )

    invalid_path_rule = _requirement_data()
    invalid_path_rule["must_not_change"] = [
        {
            "rule_id": "path-missing-rule",
            "kind": "path",
            "description": "The path rule is mandatory for a path restriction.",
        }
    ]
    assert _invalid_record("Requirement", invalid_path_rule).code is ErrorCode.INVALID_RECORD
