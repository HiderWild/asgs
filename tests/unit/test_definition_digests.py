"""Definition and aggregate digest contracts for strict core records."""

from __future__ import annotations

from copy import deepcopy
from importlib.resources import files

import pytest

from asgs.core_records.models import CoreMutationContext
from asgs.core_records.validation import diagnose_core_record_set, validate_core_final_record_set
from asgs.errors import AsgsError, ErrorCode
from asgs.records import LoadedRecord, RecordSet, thaw_json, with_record_meta
from asgs.schema.registry import load_registry_bytes


_TXN = "mcp-" + "a" * 64


def _registry():  # type: ignore[no-untyped-def]
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _record(record_type: str, record_id: str, fields: dict[str, object]) -> LoadedRecord:
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        1,
        _TXN,
        operation="create",
        new_schema_version=f"asgs-record/{record_type}/v1",
    )
    return LoadedRecord(
        record_id,
        record_type,
        f".agent-state/records/{record_id}.yaml",
        data,
        b"",
    )


def _requirement(*, summary: str = "Make planning strict") -> LoadedRecord:
    return _record(
        "Requirement",
        "requirement.one",
        {
            "summary": summary,
            "description": "The project must reject unsafe planning changes.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Validate planning records.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.one",
                    "actor": "maintainer",
                    "situation": "planning a change",
                    "action": "submits a plan",
                    "expected_result": "the plan is validated",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.one",
                    "description": "Plan records have bounded paths.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
    )


def _profile() -> LoadedRecord:
    return _record(
        "AgentBootstrapProfile",
        "profile.one",
        {
            "name": "Planner",
            "purpose": "Plan bounded work.",
            "bootstrap_instructions": "Read the plan before changing code.",
            "status": "active",
        },
    )


def _contract(*, mock_fields: dict[str, object] | None = None) -> LoadedRecord:
    return _record(
        "HttpContract",
        "contract.one",
        {
            "owner_component_id": "api",
            "version": "v1",
            "status": "active",
            "method": "GET",
            "route": "/plans",
            "request_schema": "none",
            "response_status": "200",
            "response_schema": "PlanList",
            "authentication_requirement": "required",
            **({} if mock_fields is None else mock_fields),
        },
    )


def _plan() -> LoadedRecord:
    return _record(
        "Plan",
        "plan.one",
        {
            "summary": "Implement strict planning",
            "description": "Add the core planning rules.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "not_started",
        },
    )


def _stage(profile_digest: str, *, speculation: object = None) -> LoadedRecord:
    fields: dict[str, object] = {
        "plan_id": "plan.one",
        "ordinal": 1,
        "summary": "Implement rules",
        "description": "Build the validation layer.",
        "status": "planned",
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["All focused tests pass."],
        "default_agent_profile_id": "profile.one",
        "default_agent_profile_revision": 1,
        "default_agent_profile_digest": profile_digest,
    }
    if speculation is not None:
        fields["speculative_start_forbidden"] = speculation
    return _record("PlanStage", "stage.one", fields)


def _task(profile_digest: str, contract_digest: str) -> LoadedRecord:
    return _record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Change a planned path",
            "description": "Exercise aggregate-digest membership.",
            "status": "planned",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/asgs/core.py"],
                    "expected_after": "The validation layer changes.",
                }
            ],
            "completion_conditions": ["Focused tests pass."],
            "contract_refs": [
                {
                    "contract_id": "contract.one",
                    "contract_revision": 1,
                    "definition_digest": contract_digest,
                }
            ],
            "satisfies_criterion_ids": ["requirement.one#criterion.one"],
            "agent_profile_id": "profile.one",
            "agent_profile_revision": 1,
            "agent_profile_digest": profile_digest,
        },
    )


def _test_case(*, status: str = "active") -> LoadedRecord:
    return _record(
        "ModuleTestCase",
        "test-case.one",
        {
            "summary": "Validate bounded paths",
            "purpose": "Prove the requirement criterion.",
            "definition_status": status,
            "verifies_criterion_ids": ["requirement.one#criterion.one"],
            "required_platforms": ["windows"],
            "required_evidence_kinds": ["assertion_report"],
            "target_module_id": "asgs.core",
            "inputs": ["valid record set"],
            "expected_outputs": ["accepted plan"],
            "setup": ["create project"],
            "fixtures": ["core registry"],
            "assertions": ["digest changes"],
            "cleanup": ["remove project"],
        },
    )


def _journey_case() -> LoadedRecord:
    return _record(
        "UserJourneyTestCase",
        "journey-case.one",
        {
            "summary": "Complete a planned journey",
            "purpose": "Verify the visible planning workflow.",
            "definition_status": "active",
            "verifies_criterion_ids": ["requirement.one#criterion.one"],
            "required_platforms": ["windows"],
            "required_evidence_kinds": ["ui_observation"],
            "actor": "maintainer",
            "starting_state": "a plan exists",
            "steps": [
                {
                    "step_id": "open-plan",
                    "action": "open the plan page",
                    "execution_method": "automated",
                    "expected_ui_change": "the plan is visible",
                    "expected_backend_effect": "the snapshot is loaded",
                    "real_resource_check": "the local API returns a plan",
                    "required_evidence_kinds": ["ui_observation"],
                }
            ],
            "cleanup": ["close the page"],
        },
    )


def _projection_samples() -> dict[str, LoadedRecord]:
    """One complete, non-null sample for every definition-digest type."""
    from asgs.definitions import definition_digest

    registry = _registry()
    profile = _record(
        "AgentBootstrapProfile",
        "profile.one",
        {
            "name": "Planner",
            "purpose": "Plan bounded work.",
            "bootstrap_instructions": "Read the plan before changing code.",
            "status": "active",
            "focus": "preserve scope",
            "working_method": "test first",
            "personality": "careful",
            "communication_style": "brief",
            "context_paths": ["src/asgs"],
            "preferred_tools": ["rg"],
            "default_checks": ["pytest"],
            "common_failure_warnings": ["check stale definitions"],
            "lifecycle_guidance": "retire after the work is complete",
            "extensions": {"review": ["inspect the diff"]},
        },
    )
    profile_digest = definition_digest(profile, registry)
    contracts: dict[str, LoadedRecord] = {}
    contract_common = {
        "owner_component_id": "api",
        "version": "v1",
        "status": "active",
        "specification_path": "docs/contracts.md",
        "contract_tests": ["test-case.one"],
        "mock_path": "src/mocks/contracts.py",
        "mock_digest": "sha256:" + "b" * 64,
        "mock_contract_digest": "sha256:" + "c" * 64,
    }
    contract_specific: dict[str, dict[str, object]] = {
        "HttpContract": {
            "method": "GET",
            "route": "/plans",
            "request_schema": "PlanRequest",
            "response_status": "200",
            "response_schema": "PlanResponse",
            "authentication_requirement": "required",
        },
        "CliContract": {
            "executable": "asgs",
            "subcommand": "plan",
            "arguments": ["--json"],
            "stdin_format": "none",
            "stdout_format": "json",
            "stderr_format": "text",
            "exit_codes": ["0", "1"],
        },
        "EventContract": {
            "topic": "plan.updated",
            "payload_schema": "PlanEvent",
            "ordering": "per-plan",
            "delivery_rules": "at-least-once",
            "retry_rules": "retry transient failures",
        },
        "FileContract": {
            "path_rule": "exports/**",
            "format": "json",
            "encoding": "utf-8",
            "atomic_write_required": True,
            "compatibility_rules": "keep the header stable",
        },
        "CallableContract": {
            "language": "python",
            "module": "asgs.plans.service",
            "symbol": "create_plan",
            "input_types": ["PlanInput"],
            "output_types": ["PlanOutput"],
            "declared_errors": ["PlanError"],
        },
    }
    for record_type, specific in contract_specific.items():
        contracts[record_type] = _record(
            record_type,
            f"{record_type.lower()}.one",
            {**contract_common, **specific},
        )
    http_contract = contracts["HttpContract"]
    contract_digest = definition_digest(http_contract, registry)
    requirement_fields = thaw_json(_requirement().data)
    assert type(requirement_fields) is dict
    for identity_field in ("id", "type", "_meta"):
        requirement_fields.pop(identity_field)
    requirement_fields["must_not_happen"] = ["Do not silently widen the plan."]
    requirement_fields["must_not_change"] = [
        {
            "rule_id": "rule.one",
            "kind": "path",
            "path_rule": "src/asgs/protected.py",
            "description": "Keep the protected module unchanged.",
        }
    ]
    requirement = _record("Requirement", "requirement.one", requirement_fields)
    plan = _record(
        "Plan",
        "plan.one",
        {
            "summary": "Implement strict planning",
            "description": "Add the core planning rules.",
            "requirement_ids": ["requirement.one"],
            "included_components": ["planner"],
            "included_paths": ["src/**"],
            "included_behaviors": ["validate plans"],
            "excluded_components": ["runtime"],
            "excluded_paths": ["tests/**"],
            "excluded_behaviors": ["change execution"],
            "execution_status": "not_started",
        },
    )
    stage = _record(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Implement rules",
            "description": "Build the validation layer.",
            "status": "planned",
            "blocked_reason": "not blocked",
            "rework_reason": "no rework",
            "depends_on_stage_ids": ["stage.previous"],
            "entry_conditions": ["the plan is approved"],
            "expected_results": ["the validator exists"],
            "completion_conditions": ["focused tests pass"],
            "speculative_start_forbidden": True,
            "default_agent_profile_id": "profile.one",
            "default_agent_profile_revision": 1,
            "default_agent_profile_digest": profile_digest,
            "coordinator_profile_id": "profile.one",
            "coordinator_profile_revision": 1,
            "coordinator_profile_digest": profile_digest,
        },
    )
    task = _record(
        "Task",
        "task.one",
        {
            "stage_id": "stage.one",
            "summary": "Change a planned path",
            "description": "Exercise every task projection field.",
            "status": "planned",
            "blocked_reason": "not blocked",
            "rework_reason": "no rework",
            "completion_requirement": "required",
            "planned_changes": [
                {
                    "operation": "modify",
                    "target_paths": ["src/asgs/core.py"],
                    "expected_after": "the validation layer changes",
                    "current_behavior": "validation is incomplete",
                    "module_id": "asgs.core",
                    "component_id": "core",
                    "must_not_change": [
                        {
                            "rule_id": "task-rule.one",
                            "kind": "path",
                            "path_rule": "src/asgs/protected.py",
                            "description": "do not change the protected module",
                        }
                    ],
                }
            ],
            "completion_conditions": ["focused tests pass"],
            "depends_on_task_ids": ["task.previous"],
            "contract_refs": [
                {
                    "contract_id": "httpcontract.one",
                    "contract_revision": 1,
                    "definition_digest": contract_digest,
                }
            ],
            "satisfies_criterion_ids": ["requirement.one#criterion.one"],
            "implements_test_case_ids": ["test-case.one"],
            "agent_profile_id": "profile.one",
            "agent_profile_revision": 1,
            "agent_profile_digest": profile_digest,
        },
    )
    binding = _record(
        "TestBinding",
        "binding.one",
        {
            "test_case_id": "journey-case.one",
            "test_method": "framework_test",
            "paths": ["tests/test_plans.py"],
            "selector": "test_plan",
            "native_test_id": "plan-case",
            "runner_id": "pytest",
            "build_command_id": "build-tests",
            "supported_platforms": ["windows"],
            "artifact_role": "source_test",
            "covers_step_ids": ["journey-case.one#open-plan"],
            "produces_evidence_kinds": ["ui_observation"],
        },
    )
    return {
        "Requirement": requirement,
        "Plan": plan,
        "PlanStage": stage,
        "Task": task,
        "AgentBootstrapProfile": profile,
        **contracts,
        "ModuleTestCase": _test_case(),
        "UserJourneyTestCase": _journey_case(),
        "TestBinding": binding,
    }


_EXPECTED_DEFINITION_FIELDS: dict[str, tuple[str, ...]] = {
    "Requirement": (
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
    "Plan": (
        "summary",
        "description",
        "requirement_ids",
        "included_components",
        "included_paths",
        "included_behaviors",
        "excluded_components",
        "excluded_paths",
        "excluded_behaviors",
    ),
    "PlanStage": (
        "plan_id",
        "ordinal",
        "summary",
        "description",
        "depends_on_stage_ids",
        "entry_conditions",
        "expected_results",
        "completion_conditions",
        "speculative_start_forbidden",
        "default_agent_profile_id",
        "default_agent_profile_revision",
        "default_agent_profile_digest",
        "coordinator_profile_id",
        "coordinator_profile_revision",
        "coordinator_profile_digest",
    ),
    "Task": (
        "stage_id",
        "summary",
        "description",
        "completion_requirement",
        "planned_changes",
        "completion_conditions",
        "depends_on_task_ids",
        "contract_refs",
        "satisfies_criterion_ids",
        "implements_test_case_ids",
        "agent_profile_id",
        "agent_profile_revision",
        "agent_profile_digest",
    ),
    "AgentBootstrapProfile": (
        "name",
        "purpose",
        "bootstrap_instructions",
        "status",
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
    "HttpContract": (
        "owner_component_id",
        "version",
        "status",
        "specification_path",
        "contract_tests",
        "method",
        "route",
        "request_schema",
        "response_status",
        "response_schema",
        "authentication_requirement",
    ),
    "CliContract": (
        "owner_component_id",
        "version",
        "status",
        "specification_path",
        "contract_tests",
        "executable",
        "subcommand",
        "arguments",
        "stdin_format",
        "stdout_format",
        "stderr_format",
        "exit_codes",
    ),
    "EventContract": (
        "owner_component_id",
        "version",
        "status",
        "specification_path",
        "contract_tests",
        "topic",
        "payload_schema",
        "ordering",
        "delivery_rules",
        "retry_rules",
    ),
    "FileContract": (
        "owner_component_id",
        "version",
        "status",
        "specification_path",
        "contract_tests",
        "path_rule",
        "format",
        "encoding",
        "atomic_write_required",
        "compatibility_rules",
    ),
    "CallableContract": (
        "owner_component_id",
        "version",
        "status",
        "specification_path",
        "contract_tests",
        "language",
        "module",
        "symbol",
        "input_types",
        "output_types",
        "declared_errors",
    ),
    "ModuleTestCase": (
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
    "UserJourneyTestCase": (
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
    "TestBinding": (
        "test_case_id",
        "test_method",
        "paths",
        "selector",
        "native_test_id",
        "runner_id",
        "build_command_id",
        "supported_platforms",
        "artifact_role",
        "covers_step_ids",
        "produces_evidence_kinds",
    ),
}
_EXPECTED_EXCLUDED_FIELDS: dict[str, frozenset[str]] = {
    "Requirement": frozenset(),
    "Plan": frozenset({"execution_status"}),
    "PlanStage": frozenset({"status", "blocked_reason", "rework_reason"}),
    "Task": frozenset({"status", "blocked_reason", "rework_reason", "exec_traj"}),
    "AgentBootstrapProfile": frozenset(),
    "HttpContract": frozenset({"mock_path", "mock_digest", "mock_contract_digest"}),
    "CliContract": frozenset({"mock_path", "mock_digest", "mock_contract_digest"}),
    "EventContract": frozenset({"mock_path", "mock_digest", "mock_contract_digest"}),
    "FileContract": frozenset({"mock_path", "mock_digest", "mock_contract_digest"}),
    "CallableContract": frozenset({"mock_path", "mock_digest", "mock_contract_digest"}),
    "ModuleTestCase": frozenset(),
    "UserJourneyTestCase": frozenset(),
    "TestBinding": frozenset(),
}


def _changed_projection_value(value: object) -> object:
    if value is None:
        return "changed"
    if type(value) is bool:
        return not value
    if type(value) is int:
        return value + 1
    if type(value) is float:
        return value + 1.0
    if type(value) is str:
        return "changed-value"
    if isinstance(value, list):
        assert value
        changed = deepcopy(value)
        changed[0] = _changed_projection_value(changed[0])
        return changed
    if isinstance(value, dict):
        changed = deepcopy(value)
        candidates = [key for key in changed if key not in {"request_type", "kind", "operation"}]
        assert candidates
        field = candidates[0]
        changed[field] = _changed_projection_value(changed[field])
        return changed
    raise AssertionError(f"no digest mutation is defined for {value!r}")


def test_definition_digest_normalizes_unicode_and_excludes_transaction_metadata() -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    nfd = _requirement(summary="cafe\u0301 planning")
    nfc = _requirement(summary="caf\u00e9 planning")
    reversioned = LoadedRecord(
        nfd.record_id,
        nfd.type,
        nfd.repo_path,
        with_record_meta(nfd.data, 2, "mcp-" + "b" * 64),
        nfd.raw_bytes,
    )

    assert definition_digest(nfd, registry) == definition_digest(nfc, registry)
    assert definition_digest(nfd, registry) == definition_digest(reversioned, registry)
    assert definition_digest(nfd, registry).startswith("sha256:")


def test_contract_digest_excludes_the_three_mock_binding_fields() -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    plain = _contract()
    bound = _contract(
        mock_fields={
            "mock_path": "src/mocks/plans.py",
            "mock_digest": "sha256:" + "b" * 64,
            "mock_contract_digest": "sha256:" + "c" * 64,
        }
    )

    assert definition_digest(plain, registry) == definition_digest(bound, registry)


def test_stage_missing_speculation_projects_as_false() -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    profile = _profile()
    profile_digest = definition_digest(profile, registry)

    assert definition_digest(_stage(profile_digest), registry) == definition_digest(
        _stage(profile_digest, speculation=False), registry
    )


def test_definition_projection_contract_is_literal_and_complete() -> None:
    """A future schema field cannot silently fall out of the digest contract."""
    from asgs.definitions import digest as digest_module

    assert digest_module._INCLUDED_FIELDS == _EXPECTED_DEFINITION_FIELDS
    assert digest_module._EXCLUDED_FIELDS == _EXPECTED_EXCLUDED_FIELDS


@pytest.mark.parametrize(
    ("record_type", "field"),
    [
        (record_type, field)
        for record_type, fields in _EXPECTED_DEFINITION_FIELDS.items()
        for field in fields
    ],
    ids=lambda value: str(value),
)
def test_every_declared_definition_field_changes_its_digest(record_type: str, field: str) -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    baseline = _projection_samples()[record_type]
    changed_data = thaw_json(baseline.data)
    assert type(changed_data) is dict
    changed_data.pop("_meta")
    changed_data[field] = _changed_projection_value(changed_data[field])
    changed = _record(record_type, baseline.record_id, changed_data)

    assert definition_digest(changed, registry) != definition_digest(baseline, registry)


@pytest.mark.parametrize(
    ("record_type", "field"),
    [
        (record_type, field)
        for record_type, fields in _EXPECTED_EXCLUDED_FIELDS.items()
        for field in fields
    ],
    ids=lambda value: str(value),
)
def test_every_explicitly_excluded_field_does_not_change_its_digest(
    record_type: str, field: str
) -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    baseline = _projection_samples()[record_type]
    changed_data = thaw_json(baseline.data)
    assert type(changed_data) is dict
    changed_data.pop("_meta")
    if field in changed_data:
        changed_data[field] = _changed_projection_value(changed_data[field])
    else:
        # An excluded field absent from the sample (e.g. ``exec_traj``)
        # must still be freely addable without changing the digest.
        changed_data[field] = _changed_projection_value(None)
    changed = _record(record_type, baseline.record_id, changed_data)

    assert definition_digest(changed, registry) == definition_digest(baseline, registry)


@pytest.mark.parametrize("record_type", sorted(_EXPECTED_DEFINITION_FIELDS))
def test_transaction_metadata_never_changes_a_definition_digest(record_type: str) -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    baseline = _projection_samples()[record_type]
    reversioned = LoadedRecord(
        baseline.record_id,
        baseline.type,
        baseline.repo_path,
        with_record_meta(baseline.data, 2, "mcp-" + "b" * 64),
        baseline.raw_bytes,
    )

    assert definition_digest(reversioned, registry) == definition_digest(baseline, registry)


def test_digest_sorts_reference_sets_but_keeps_business_sequences_ordered() -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    plan_fields = thaw_json(_projection_samples()["Plan"].data)
    assert type(plan_fields) is dict
    for identity_field in ("id", "type", "_meta"):
        plan_fields.pop(identity_field)
    forward = _record(
        "Plan",
        "plan.one",
        {**plan_fields, "requirement_ids": ["requirement.one", "requirement.two"]},
    )
    reverse = _record(
        "Plan",
        "plan.one",
        {**plan_fields, "requirement_ids": ["requirement.two", "requirement.one"]},
    )
    requirement_fields = thaw_json(_projection_samples()["Requirement"].data)
    assert type(requirement_fields) is dict
    for identity_field in ("id", "type", "_meta"):
        requirement_fields.pop(identity_field)
    first_story = requirement_fields["user_stories"][0]
    assert type(first_story) is dict
    second_story = {**first_story, "story_id": "story.two", "actor": "reviewer"}
    stories_forward = _record(
        "Requirement",
        "requirement.one",
        {**requirement_fields, "user_stories": [first_story, second_story]},
    )
    stories_reverse = _record(
        "Requirement",
        "requirement.one",
        {**requirement_fields, "user_stories": [second_story, first_story]},
    )

    assert definition_digest(forward, registry) == definition_digest(reverse, registry)
    assert definition_digest(stories_forward, registry) != definition_digest(
        stories_reverse, registry
    )


def test_optional_omission_is_distinct_from_an_invalid_null_value() -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    profile = _profile()
    with_null = _record(
        "AgentBootstrapProfile",
        "profile.one",
        {
            "name": "Planner",
            "purpose": "Plan bounded work.",
            "bootstrap_instructions": "Read the plan before changing code.",
            "status": "active",
            "focus": None,
        },
    )

    assert definition_digest(profile, registry)
    with pytest.raises(TypeError, match="definition strings"):
        definition_digest(with_null, registry)


def test_plan_aggregate_changes_for_case_relation_and_excludes_bindings() -> None:
    from asgs.definitions import definition_digest, plan_aggregate_digest

    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    profile = _profile()
    contract = _contract()
    stage = _stage(definition_digest(profile, registry))
    task = _task(definition_digest(profile, registry), definition_digest(contract, registry))
    case = _test_case()
    unrelated_case = _record(
        "ModuleTestCase",
        "test-case.one",
        {
            **{
                field: value
                for field, value in thaw_json(case.data).items()
                if field not in {"id", "type", "_meta"}
            },
            "verifies_criterion_ids": ["requirement.other#criterion.other"],
        },
    )
    binding = _record(
        "TestBinding",
        "binding.one",
        {
            "test_case_id": "test-case.one",
            "test_method": "framework_test",
            "paths": ["tests/test_plans.py"],
            "supported_platforms": ["windows"],
            "artifact_role": "source_test",
            "covers_step_ids": [],
            "produces_evidence_kinds": ["assertion_report"],
        },
    )
    base = RecordSet(
        {item.record_id: item for item in (requirement, plan, profile, contract, stage, task, case)}
    )
    unrelated = RecordSet({**base.by_id, case.record_id: unrelated_case})
    with_binding = RecordSet({**base.by_id, binding.record_id: binding})

    assert plan_aggregate_digest(base, "plan.one", registry) != plan_aggregate_digest(
        unrelated, "plan.one", registry
    )
    assert plan_aggregate_digest(base, "plan.one", registry) == plan_aggregate_digest(
        with_binding, "plan.one", registry
    )


def test_plan_aggregate_includes_active_criterion_cases_without_task_membership() -> None:
    from asgs.definitions import definition_digest, plan_aggregate_digest

    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    profile = _profile()
    contract = _contract()
    stage = _stage(definition_digest(profile, registry))
    task = _task(definition_digest(profile, registry), definition_digest(contract, registry))
    active_case = _test_case()
    retired_case = _test_case(status="retired")
    without_case = RecordSet(
        {item.record_id: item for item in (requirement, plan, profile, contract, stage, task)}
    )
    with_active_case = RecordSet({**without_case.by_id, active_case.record_id: active_case})
    with_retired_case = RecordSet({**without_case.by_id, retired_case.record_id: retired_case})

    assert plan_aggregate_digest(without_case, "plan.one", registry) != plan_aggregate_digest(
        with_active_case, "plan.one", registry
    )
    assert plan_aggregate_digest(without_case, "plan.one", registry) == plan_aggregate_digest(
        with_retired_case, "plan.one", registry
    )


@pytest.mark.parametrize(
    "field",
    [
        "summary",
        "description",
        "request_type",
        "request_details",
        "user_stories",
        "acceptance_criteria",
        "must_not_happen",
        "must_not_change",
        "lifecycle_status",
    ],
)
def test_every_requirement_projection_field_changes_the_digest(field: str) -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    baseline = _requirement()
    changed_fields = dict(baseline.data)
    replacements: dict[str, object] = {
        "summary": "Different planning rule",
        "description": "The project must also record all planning changes.",
        "request_type": "behavior_change",
        "request_details": {
            "request_type": "behavior_change",
            "current_behavior": "Plans are informal.",
            "expected_behavior": "Plans are validated.",
        },
        "user_stories": [
            {
                "story_id": "story.one",
                "actor": "maintainer",
                "situation": "reviewing a plan",
                "action": "submits a plan",
                "expected_result": "the plan is validated",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.one",
                "description": "Plan records reject unsupported paths.",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        "must_not_happen": ["The plan silently changes scope."],
        "must_not_change": [
            {
                "rule_id": "rule.one",
                "kind": "path",
                "path_rule": "src/protected.py",
                "description": "Keep the protected module unchanged.",
            }
        ],
        "lifecycle_status": "retired",
    }
    changed_fields[field] = replacements[field]
    changed_fields.pop("_meta")
    changed = _record("Requirement", "requirement.one", changed_fields)

    assert definition_digest(changed, registry) != definition_digest(baseline, registry)


@pytest.mark.parametrize(
    "field",
    ["execution_status", "_meta"],
)
def test_plan_runtime_and_metadata_fields_do_not_change_definition_digest(field: str) -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    baseline = _plan()
    data = dict(baseline.data)
    if field == "execution_status":
        data[field] = "active"
    else:
        data = with_record_meta(data, 2, "mcp-" + "b" * 64)
    changed = LoadedRecord(baseline.record_id, baseline.type, baseline.repo_path, data, b"")

    assert definition_digest(changed, registry) == definition_digest(baseline, registry)


def test_plan_aggregate_fails_closed_for_stale_exact_contract_references() -> None:
    from asgs.definitions import definition_digest, plan_aggregate_digest

    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    profile = _profile()
    contract = _contract()
    stage = _stage(definition_digest(profile, registry))
    task = _task(definition_digest(profile, registry), "sha256:" + "b" * 64)
    records = RecordSet(
        {item.record_id: item for item in (requirement, plan, profile, contract, stage, task)}
    )

    with pytest.raises(ValueError, match="contract reference is stale"):
        plan_aggregate_digest(records, "plan.one", registry)


def test_new_task_with_stale_profile_and_contract_exact_references_is_rejected() -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    profile = _profile()
    contract = _contract()
    stage = _stage(definition_digest(profile, registry))
    task = _task("sha256:" + "b" * 64, "sha256:" + "c" * 64)
    records = RecordSet(
        {item.record_id: item for item in (requirement, plan, profile, contract, stage, task)}
    )
    context = CoreMutationContext(
        record_id=task.record_id,
        record_type=task.type,
        operation="create",
        before_data=None,
        after_data=task.data,
        changed_fields=frozenset(task.data) - frozenset({"id", "type", "_meta"}),
        explicit_embedded_removals=frozenset(),
    )

    reasons = {item.details["reason"] for item in diagnose_core_record_set(records, registry)}
    assert {"stale_profile_reference", "stale_contract_reference"} <= reasons
    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, registry, contexts=(context,))

    assert caught.value.code is ErrorCode.INVALID_REFERENCE
    assert caught.value.details["reason"] in {
        "stale_profile_reference",
        "stale_contract_reference",
    }


def test_provider_update_leaves_existing_exact_consumers_stale_but_writable() -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    requirement = _requirement()
    plan = _plan()
    original_profile = _profile()
    changed_profile = _record(
        "AgentBootstrapProfile",
        "profile.one",
        {
            "name": "Planner v2",
            "purpose": "Plan bounded work.",
            "bootstrap_instructions": "Read the plan before changing code.",
            "status": "active",
        },
    )
    contract = _contract()
    stage = _stage(definition_digest(original_profile, registry))
    task = _task(
        definition_digest(original_profile, registry), definition_digest(contract, registry)
    )
    records = RecordSet(
        {
            item.record_id: item
            for item in (requirement, plan, changed_profile, contract, stage, task)
        }
    )
    context = CoreMutationContext(
        record_id=changed_profile.record_id,
        record_type=changed_profile.type,
        operation="update",
        before_data=original_profile.data,
        after_data=changed_profile.data,
        changed_fields=frozenset({"name"}),
        explicit_embedded_removals=frozenset(),
    )

    assert any(
        item.details.get("reason") == "stale_profile_reference"
        for item in diagnose_core_record_set(records, registry)
    )
    validate_core_final_record_set(records, registry, contexts=(context,))


def test_contract_mock_binding_must_match_its_excluded_field_digest() -> None:
    from asgs.definitions import definition_digest

    registry = _registry()
    plain = _contract()
    expected = definition_digest(plain, registry)
    valid = _contract(
        mock_fields={
            "mock_path": "src/mocks/plans.py",
            "mock_digest": "sha256:" + "b" * 64,
            "mock_contract_digest": expected,
        }
    )
    invalid = _contract(
        mock_fields={
            "mock_path": "src/mocks/plans.py",
            "mock_digest": "sha256:" + "b" * 64,
            "mock_contract_digest": "sha256:" + "c" * 64,
        }
    )

    assert not any(
        item.details.get("reason") == "mock_contract_digest_mismatch"
        for item in diagnose_core_record_set(RecordSet({valid.record_id: valid}), registry)
    )
    assert any(
        item.details.get("reason") == "mock_contract_digest_mismatch"
        for item in diagnose_core_record_set(RecordSet({invalid.record_id: invalid}), registry)
    )
