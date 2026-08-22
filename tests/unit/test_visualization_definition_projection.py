"""Committed core-definition projection contracts."""

from __future__ import annotations

from uuid import UUID

import pytest

from asgs.project import ProjectManifest
from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import Registry
from asgs.visualization.git_snapshot import CommittedProjectSnapshot, CommittedSnapshotMeta
from asgs.visualization.projection_v2 import project_resource

_PROJECT_ID = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")
_WORKSPACE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
_COMMIT_ID = "b" * 40


def _record(record_id: str, record_type: str, **fields: object) -> LoadedRecord:
    return LoadedRecord(
        record_id=record_id,
        type=record_type,
        repo_path=f".agent-state/records/{record_type}/{record_id}.yaml",
        data={"id": record_id, "type": record_type, **fields},
        raw_bytes=b"",
    )


def _snapshot(records: tuple[LoadedRecord, ...]) -> CommittedProjectSnapshot:
    return CommittedProjectSnapshot(
        meta=CommittedSnapshotMeta(
            asgs_version="0.2.0",
            project_id=_PROJECT_ID,
            workspace_id=_WORKSPACE_ID,
            commit_id=_COMMIT_ID,
            commit_short_id=_COMMIT_ID[:12],
            commit_subject="Committed definitions fixture",
            branch="main",
        ),
        project_name="Committed definitions fixture",
        manifest=ProjectManifest(
            schema="asgs-project/v1",
            project_id=_PROJECT_ID,
            project_name="Committed definitions fixture",
            state_root=".agent-state",
            engine_version="0.2.0",
            registry_revision=2,
        ),
        registry=Registry({}, {}, {}),
        records=RecordSet({record.record_id: record for record in records}),
    )


def _requirement(record_id: str) -> LoadedRecord:
    return _record(
        record_id,
        "Requirement",
        summary="Requirement summary",
        description="Requirement description",
        request_type="platform_support",
        request_details={
            "request_type": "platform_support",
            "target_platforms": ["linux", "windows"],
            "current_support": "linux only",
            "expected_support": "linux and windows",
        },
        user_stories=[
            {
                "story_id": "story.alpha",
                "actor": "maintainer",
                "situation": "the service runs on linux only",
                "action": "supports windows",
                "expected_result": "the service runs on both platforms",
            }
        ],
        acceptance_criteria=[
            {
                "criterion_id": "criterion.alpha",
                "description": "the service runs on windows",
                "verification_method": "user_journey",
                "required_evidence_kinds": ["ui_observation", "artifact"],
            }
        ],
        must_not_happen=["regress correctness for portability"],
        must_not_change=[
            {
                "rule_id": "rule.alpha",
                "kind": "behavior",
                "description": "Keep the shutdown ordering unchanged.",
            },
            {
                "rule_id": "rule.beta",
                "kind": "path",
                "path_rule": "src/asgs/protected.py",
                "description": "Keep the protected module unchanged.",
                "reason": "frozen for the release",
            },
        ],
        lifecycle_status="active",
    )


def _definitions(snapshot: CommittedProjectSnapshot) -> dict[str, object]:
    try:
        response = project_resource(snapshot, "definitions")
    except ValueError as error:
        pytest.fail(f"definitions must be a committed V2 resource: {error}")
    return response.model_dump(mode="json")


def test_definitions_projects_exact_contract_types_and_an_unchecked_test_binding() -> None:
    response = _definitions(
        _snapshot(
            (
                _requirement("requirement.alpha"),
                _record(
                    "profile.alpha",
                    "AgentBootstrapProfile",
                    name="Alpha profile",
                    purpose="Build governed changes",
                    status="active",
                ),
                *(
                    _record(
                        f"contract.{record_type}",
                        record_type,
                        owner_component_id="component.alpha",
                        version="1.0.0",
                        status="active",
                    )
                    for record_type in (
                        "HttpContract",
                        "CliContract",
                        "EventContract",
                        "FileContract",
                        "CallableContract",
                    )
                ),
                _record(
                    "test.module.alpha",
                    "ModuleTestCase",
                    summary="Module test",
                    purpose="Verify the module",
                    definition_status="active",
                ),
                _record(
                    "test.journey.alpha",
                    "UserJourneyTestCase",
                    summary="Journey test",
                    purpose="Verify the journey",
                    definition_status="retired",
                ),
                _record(
                    "binding.alpha",
                    "TestBinding",
                    test_case_id="test.module.alpha",
                    test_method="framework_test",
                ),
            )
        )
    )

    assert response == {
        "meta": {
            "api_version": "v2",
            "asgs_version": "0.2.0",
            "project_id": str(_PROJECT_ID),
            "workspace_id": str(_WORKSPACE_ID),
            "commit_id": _COMMIT_ID,
            "commit_short_id": _COMMIT_ID[:12],
            "commit_subject": "Committed definitions fixture",
            "branch": "main",
        },
        "requirements": [
            {
                "id": "requirement.alpha",
                "type": "Requirement",
                "summary": "Requirement summary",
                "description": "Requirement description",
                "request_type": "platform_support",
                "request_details": {
                    "request_type": "platform_support",
                    "target_platforms": ["linux", "windows"],
                    "current_support": "linux only",
                    "expected_support": "linux and windows",
                },
                "user_stories": [
                    {
                        "story_id": "story.alpha",
                        "actor": "maintainer",
                        "situation": "the service runs on linux only",
                        "action": "supports windows",
                        "expected_result": "the service runs on both platforms",
                    }
                ],
                "acceptance_criteria": [
                    {
                        "criterion_id": "criterion.alpha",
                        "description": "the service runs on windows",
                        "verification_method": "user_journey",
                        "required_evidence_kinds": ["ui_observation", "artifact"],
                    }
                ],
                "must_not_happen": ["regress correctness for portability"],
                "must_not_change": [
                    {
                        "rule_id": "rule.alpha",
                        "kind": "behavior",
                        "description": "Keep the shutdown ordering unchanged.",
                        "reason": None,
                    },
                    {
                        "rule_id": "rule.beta",
                        "kind": "path",
                        "path_rule": "src/asgs/protected.py",
                        "description": "Keep the protected module unchanged.",
                        "reason": "frozen for the release",
                    },
                ],
                "lifecycle_status": "active",
            }
        ],
        "agent_profiles": [
            {
                "id": "profile.alpha",
                "type": "AgentBootstrapProfile",
                "name": "Alpha profile",
                "purpose": "Build governed changes",
                "status": "active",
            }
        ],
        "contracts": [
            {
                "id": "contract.CallableContract",
                "type": "CallableContract",
                "owner_component_id": "component.alpha",
                "version": "1.0.0",
                "status": "active",
            },
            {
                "id": "contract.CliContract",
                "type": "CliContract",
                "owner_component_id": "component.alpha",
                "version": "1.0.0",
                "status": "active",
            },
            {
                "id": "contract.EventContract",
                "type": "EventContract",
                "owner_component_id": "component.alpha",
                "version": "1.0.0",
                "status": "active",
            },
            {
                "id": "contract.FileContract",
                "type": "FileContract",
                "owner_component_id": "component.alpha",
                "version": "1.0.0",
                "status": "active",
            },
            {
                "id": "contract.HttpContract",
                "type": "HttpContract",
                "owner_component_id": "component.alpha",
                "version": "1.0.0",
                "status": "active",
            },
        ],
        "test_cases": [
            {
                "id": "test.journey.alpha",
                "type": "UserJourneyTestCase",
                "summary": "Journey test",
                "purpose": "Verify the journey",
                "definition_status": "retired",
            },
            {
                "id": "test.module.alpha",
                "type": "ModuleTestCase",
                "summary": "Module test",
                "purpose": "Verify the module",
                "definition_status": "active",
            },
        ],
        "test_bindings": [
            {
                "id": "binding.alpha",
                "type": "TestBinding",
                "test_case_id": "test.module.alpha",
                "test_method": "framework_test",
                "binding_state": "unchecked",
            }
        ],
    }


def test_requirement_definition_projects_exact_public_fields() -> None:
    response = _definitions(_snapshot((_requirement("requirement.alpha"),)))

    requirement = response["requirements"][0]
    assert set(requirement) == {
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
    }
    assert requirement["request_details"]["request_type"] == "platform_support"
    assert requirement["request_details"]["target_platforms"] == ["linux", "windows"]
    assert requirement["must_not_happen"] == ["regress correctness for portability"]
    assert [rule["kind"] for rule in requirement["must_not_change"]] == [
        "behavior",
        "path",
    ]
