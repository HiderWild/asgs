"""Definition digests that anchor one minimal TestEvidence record.

``record_test_evidence`` must record the exact definition identities of the
referenced test case and test binding at observation time.  These functions
are deliberate wrappers over the shared ``definition_digest`` with an explicit
type boundary, so a caller cannot silently record the digest of the wrong kind
of record.
"""

from __future__ import annotations

from importlib.resources import files

import pytest

from asgs.core_records.evidence_digest import (
    test_binding_definition_digest as _test_binding_definition_digest,
)
from asgs.core_records.evidence_digest import (
    test_case_definition_digest as _test_case_definition_digest,
)
from asgs.definitions import definition_digest
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes

_TXN = "mcp-" + "a" * 64


def _registry():
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _loaded(record_type: str, record_id: str, fields: dict[str, object]) -> LoadedRecord:
    registry = _registry()
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        1,
        _TXN,
        operation="create",
        new_schema_version=f"asgs-record/{record_type}/v1",
    )
    path = canonical_record_repo_path(".agent-state", record_type, record_id, data)
    return LoadedRecord(
        record_id,
        record_type,
        path,
        data,
        canonical_record_bytes(record_type, data, registry),
    )


def _module_test_case() -> LoadedRecord:
    return _loaded(
        "ModuleTestCase",
        "moduletestcase.evidence",
        {
            "summary": "Evidence digest case",
            "purpose": "Pin the definition digest of a ModuleTestCase.",
            "definition_status": "active",
            "verifies_criterion_ids": ["requirement.evidence#criterion.evidence"],
            "required_platforms": ["windows"],
            "required_evidence_kinds": ["assertion_report"],
            "target_module_id": "asgs.evidence",
            "inputs": ["a completing task"],
            "expected_outputs": ["a passing focused test"],
            "setup": ["seed the fixture"],
            "fixtures": ["tests/fixtures/evidence.yaml"],
            "assertions": ["the test passes"],
            "cleanup": ["remove artifacts"],
        },
    )


def _journey_test_case() -> LoadedRecord:
    return _loaded(
        "UserJourneyTestCase",
        "userjourneytestcase.evidence",
        {
            "summary": "Evidence digest journey",
            "purpose": "Pin the definition digest of a UserJourneyTestCase.",
            "definition_status": "active",
            "verifies_criterion_ids": ["requirement.evidence#criterion.evidence"],
            "required_platforms": ["windows"],
            "required_evidence_kinds": ["manual_observation"],
            "actor": "maintainer",
            "starting_state": "a completing task exists",
            "steps": [
                {
                    "step_id": "observe-completion",
                    "action": "observe the completion",
                    "execution_method": "manual",
                    "expected_ui_change": "the completion is visible",
                    "required_evidence_kinds": ["manual_observation"],
                }
            ],
            "cleanup": ["remove artifacts"],
        },
    )


def _test_binding() -> LoadedRecord:
    return _loaded(
        "TestBinding",
        "testbinding.evidence",
        {
            "test_case_id": "moduletestcase.evidence",
            "test_method": "framework_test",
            "paths": ["tests/test_evidence.py"],
            "supported_platforms": ["windows"],
            "artifact_role": "source_test",
            "covers_step_ids": [],
            "produces_evidence_kinds": ["assertion_report"],
        },
    )


def _requirement() -> LoadedRecord:
    return _loaded(
        "Requirement",
        "requirement.evidence",
        {
            "summary": "Evidence digest requirement",
            "description": "Anchor one definition digest.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Evidence records are anchored.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.evidence",
                    "actor": "maintainer",
                    "situation": "a task completes",
                    "action": "records evidence",
                    "expected_result": "the definition digest is exact",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.evidence",
                    "description": "Evidence is definition-anchored.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
    )


def test_test_case_definition_digest_matches_the_shared_definition_digest() -> None:
    registry = _registry()
    module_case = _module_test_case()
    journey_case = _journey_test_case()
    RecordSet(
        {
            record.record_id: record
            for record in (module_case, journey_case, _test_binding(), _requirement())
        }
    )
    assert _test_case_definition_digest(module_case, registry) == definition_digest(
        module_case, registry
    )
    assert _test_case_definition_digest(journey_case, registry) == definition_digest(
        journey_case, registry
    )
    assert _test_case_definition_digest(module_case, registry) != _test_case_definition_digest(
        journey_case, registry
    )


def test_test_binding_definition_digest_matches_the_shared_definition_digest() -> None:
    registry = _registry()
    binding = _test_binding()
    RecordSet({binding.record_id: binding})
    assert _test_binding_definition_digest(binding, registry) == definition_digest(
        binding, registry
    )


def test_test_case_definition_digest_rejects_non_test_case_record_types() -> None:
    registry = _registry()
    for record in (_requirement(), _test_binding()):
        with pytest.raises(ValueError):
            _test_case_definition_digest(record, registry)


def test_test_binding_definition_digest_rejects_non_binding_record_types() -> None:
    registry = _registry()
    for record in (_module_test_case(), _journey_test_case(), _requirement()):
        with pytest.raises(ValueError):
            _test_binding_definition_digest(record, registry)
