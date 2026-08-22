"""Static definition lifecycle commands must remain narrow v3 bundles."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from uuid import UUID

import pytest

from asgs.application import AsgsApplication
from asgs.commands import (
    RecordBundleCommand,
    SetOperation,
    UnsetOperation,
    UpdateRecordCommand,
    plan_record_bundle,
    plan_record_mutation,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext, ProjectManifest
from asgs.query import ReferenceGraph
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes
from asgs.workspaces import WorkspaceCatalog


_TXN = "mcp-" + "a" * 64
_WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")


def _registry():  # type: ignore[no-untyped-def]
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _record(record_type: str, record_id: str, fields: dict[str, object]) -> LoadedRecord:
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
        record_id, record_type, path, data, canonical_record_bytes(record_type, data, registry)
    )


def _opened(tmp_path: Path, *records: LoadedRecord) -> AsgsApplication:
    root = tmp_path / "project"
    root.mkdir()
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "definition-lifecycle",
            "state_root": ".agent-state",
            "engine_version": "0.2.0",
            "registry_revision": 2,
        }
    )
    return AsgsApplication(
        context=ProjectContext(root, root / ".agent-state", root / ".asgs.yaml", manifest),
        registry=_registry(),
        records=RecordSet({record.record_id: record for record in records}),
        reference_graph=ReferenceGraph(nodes=(), edges=()),
    )


def _profile(record_id: str = "profile.one") -> LoadedRecord:
    return _record(
        "AgentBootstrapProfile",
        record_id,
        {
            "name": "Planner",
            "purpose": "Plan bounded work.",
            "bootstrap_instructions": "Read the plan first.",
            "status": "active",
        },
    )


def _requirement() -> LoadedRecord:
    return _record(
        "Requirement",
        "requirement.one",
        {
            "summary": "Make lifecycle transitions explicit",
            "description": "Definitions must retire through narrow commands.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Retire definitions safely.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.one",
                    "actor": "maintainer",
                    "situation": "a definition is obsolete",
                    "action": "retires it",
                    "expected_result": "future work cannot select it",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.one",
                    "description": "The transition is durable.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
    )


def _module_test_case() -> LoadedRecord:
    return _record(
        "ModuleTestCase",
        "test-case.one",
        {
            "summary": "Retire a test definition",
            "purpose": "Exercise the test-case lifecycle command.",
            "definition_status": "active",
            "verifies_criterion_ids": ["requirement.one#criterion.one"],
            "required_platforms": ["windows"],
            "required_evidence_kinds": ["assertion_report"],
            "target_module_id": "asgs.core",
            "inputs": ["a valid definition"],
            "expected_outputs": ["a retired definition"],
            "setup": ["create the test case"],
            "fixtures": ["core registry"],
            "assertions": ["the state is retired"],
            "cleanup": ["remove the project"],
        },
    )


def _unbound_contract() -> LoadedRecord:
    return _record(
        "HttpContract",
        "contract.one",
        {
            "owner_component_id": "api",
            "version": "v1",
            "status": "provisional",
            "method": "GET",
            "route": "/plans",
            "request_schema": "none",
            "response_status": "200",
            "response_schema": "PlanList",
            "authentication_requirement": "required",
        },
    )


def _contract() -> LoadedRecord:
    return _record(
        "HttpContract",
        "contract.one",
        {
            "owner_component_id": "api",
            "version": "v1",
            "status": "provisional",
            "method": "GET",
            "route": "/plans",
            "request_schema": "none",
            "response_status": "200",
            "response_schema": "PlanList",
            "authentication_requirement": "required",
            "mock_path": "src/mocks/plans.py",
            "mock_digest": "sha256:" + "b" * 64,
            "mock_contract_digest": "sha256:" + "c" * 64,
        },
    )


def _bound_contract() -> LoadedRecord:
    """Return a Contract whose mock binding matches its current definition."""
    from asgs.definitions import definition_digest

    plain = _record(
        "HttpContract",
        "contract.one",
        {
            "owner_component_id": "api",
            "version": "v1",
            "status": "provisional",
            "method": "GET",
            "route": "/plans",
            "request_schema": "none",
            "response_status": "200",
            "response_schema": "PlanList",
            "authentication_requirement": "required",
        },
    )
    return _record(
        "HttpContract",
        "contract.one",
        {
            **{
                field: value
                for field, value in plain.data.items()
                if field not in {"id", "type", "_meta"}
            },
            "mock_path": "src/mocks/plans.py",
            "mock_digest": "sha256:" + "b" * 64,
            "mock_contract_digest": definition_digest(plain, _registry()),
        },
    )


def _capture_commit(monkeypatch: pytest.MonkeyPatch, opened: AsgsApplication):
    from asgs.core_records import service

    captured: list[object] = []
    sentinel = object()

    def semantic_commit(
        _context: object, _catalog: object, action: object, **_kwargs: object
    ) -> object:
        captured.append(action.resolve_bundle(opened))
        return sentinel

    monkeypatch.setattr(
        service,
        "commit_mcp_semantic_bundle_action",
        semantic_commit,
    )
    return captured, sentinel


def test_lifecycle_service_defers_live_bundle_resolution_to_semantic_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lifecycle entry point must not open state before durable replay can win."""
    from asgs.core_records import service

    opened = _opened(tmp_path, _profile())
    captured: list[object] = []
    sentinel = object()

    def semantic_commit(
        _context: object, _catalog: object, action: object, **_kwargs: object
    ) -> object:
        captured.append(action)
        return sentinel

    monkeypatch.setattr(
        service.AsgsApplication,
        "open",
        classmethod(lambda _cls, _root: pytest.fail("lifecycle entry must not open state")),
    )
    monkeypatch.setattr(
        service, "commit_mcp_semantic_bundle_action", semantic_commit, raising=False
    )

    result = service.retire_agent_profile(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="deferred-profile",
        profile_id="profile.one",
        expected_revision=1,
    )

    assert result is sentinel
    assert len(captured) == 1
    action = captured[0]
    assert action.command_name == "retire_agent_profile"
    assert action.request_id == "deferred-profile"
    assert action.workspace_id == _WORKSPACE_ID


def test_retire_profile_emits_one_exact_lifecycle_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.core_records.service import retire_agent_profile

    opened = _opened(tmp_path, _profile())
    captured, sentinel = _capture_commit(monkeypatch, opened)

    result = retire_agent_profile(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="retire-profile",
        profile_id="profile.one",
        expected_revision=1,
    )

    assert result is sentinel
    assert len(captured) == 1
    command = captured[0]
    assert command.command_name == "retire_agent_profile"
    assert len(command.commands) == 1
    inner = command.commands[0]
    assert inner.record_type == "AgentBootstrapProfile"
    assert inner.record_id == "profile.one"
    assert inner.expected_revision == 1
    assert [(operation.field, operation.value) for operation in inner.operations] == [
        ("status", "retired")
    ]


@pytest.mark.parametrize(
    ("record_factory", "action_name", "record_id_argument", "state_field", "target_state"),
    [
        (_requirement, "retire_requirement", "requirement_id", "lifecycle_status", "retired"),
        (_module_test_case, "retire_test_case", "test_case_id", "definition_status", "retired"),
        (_unbound_contract, "retire_contract", "contract_id", "status", "retired"),
    ],
)
def test_each_remaining_lifecycle_service_emits_one_named_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_factory,
    action_name: str,
    record_id_argument: str,
    state_field: str,
    target_state: str,
) -> None:  # type: ignore[no-untyped-def]
    from asgs.core_records import service

    record = record_factory()
    opened = _opened(tmp_path, record)
    captured, sentinel = _capture_commit(monkeypatch, opened)
    action = getattr(service, action_name)

    result = action(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id=f"{action_name}-request",
        expected_revision=1,
        **{record_id_argument: record.record_id},
    )

    assert result is sentinel
    assert len(captured) == 1
    command = captured[0]
    assert command.command_name == action_name
    assert len(command.commands) == 1
    inner = command.commands[0]
    assert inner.record_type == record.type
    assert inner.record_id == record.record_id
    assert [(operation.field, operation.value) for operation in inner.operations] == [
        (state_field, target_state)
    ]


def test_activate_mocked_contract_rebinds_its_after_state_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.core_records.service import activate_contract
    from asgs.definitions import definition_digest

    contract = _contract()
    opened = _opened(tmp_path, contract)
    captured, _sentinel = _capture_commit(monkeypatch, opened)

    activate_contract(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="activate-contract",
        contract_id="contract.one",
        expected_revision=1,
    )

    command = captured[0]
    assert command.command_name == "activate_contract"
    inner = command.commands[0]
    fields = {operation.field: operation.value for operation in inner.operations}
    after = LoadedRecord(
        contract.record_id,
        contract.type,
        contract.repo_path,
        {**contract.data, "status": "active"},
        contract.raw_bytes,
    )
    assert fields == {
        "status": "active",
        "mock_contract_digest": definition_digest(after, opened.registry),
    }
    planned = plan_record_bundle(opened, command)
    assert planned.final_records.by_id["contract.one"].data["status"] == "active"


def test_activate_unbound_contract_emits_only_a_status_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.core_records.service import activate_contract

    contract = _unbound_contract()
    opened = _opened(tmp_path, contract)
    captured, _sentinel = _capture_commit(monkeypatch, opened)

    activate_contract(
        opened.context,
        WorkspaceCatalog(tmp_path / "catalog.yaml"),
        _WORKSPACE_ID,
        request_id="activate-unbound-contract",
        contract_id="contract.one",
        expected_revision=1,
    )

    command = captured[0]
    inner = command.commands[0]
    assert [(operation.field, operation.value) for operation in inner.operations] == [
        ("status", "active")
    ]
    planned = plan_record_bundle(opened, command)
    assert planned.final_records.by_id["contract.one"].data["status"] == "active"


def test_only_the_exact_lifecycle_bundle_may_change_a_profile_status(tmp_path: Path) -> None:
    opened = _opened(tmp_path, _profile())

    authorized = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="retire-profile",
        command_name="retire_agent_profile",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="retire-profile",
                record_type="AgentBootstrapProfile",
                record_id="profile.one",
                expected_revision=1,
                operations=(SetOperation(field="status", value="retired"),),
            ),
        ),
    )
    forbidden_extra_write = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="retire-profile-extra",
        command_name="retire_agent_profile",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="retire-profile-extra",
                record_type="AgentBootstrapProfile",
                record_id="profile.one",
                expected_revision=1,
                operations=(
                    SetOperation(field="status", value="retired"),
                    SetOperation(field="purpose", value="A hidden unrelated rewrite."),
                ),
            ),
        ),
    )

    intent = plan_record_bundle(opened, authorized)
    assert intent.final_records.by_id["profile.one"].data["status"] == "retired"
    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, forbidden_extra_write)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_lifecycle_command_cannot_transition_more_than_one_record(tmp_path: Path) -> None:
    first = _profile("profile.one")
    second = _profile("profile.two")
    opened = _opened(tmp_path, first, second)
    command = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="retire-two-profiles",
        command_name="retire_agent_profile",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="retire-two-profiles",
                record_type="AgentBootstrapProfile",
                record_id="profile.one",
                expected_revision=1,
                operations=(SetOperation(field="status", value="retired"),),
            ),
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="retire-two-profiles",
                record_type="AgentBootstrapProfile",
                record_id="profile.two",
                expected_revision=1,
                operations=(SetOperation(field="status", value="retired"),),
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, command)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "retire_agent_profile"


def test_single_record_write_path_cannot_spoof_a_named_lifecycle_transition(
    tmp_path: Path,
) -> None:
    """The old v2-shaped single-record path has no lifecycle command name."""
    profile = _profile()
    opened = _opened(tmp_path, profile)
    command = UpdateRecordCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="v2-style-retire-profile",
        record_type="AgentBootstrapProfile",
        record_id="profile.one",
        expected_revision=1,
        operations=(SetOperation(field="status", value="retired"),),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(opened, command, _TXN)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "lifecycle_command"


def test_normal_contract_update_must_refresh_or_clear_a_bound_mock(tmp_path: Path) -> None:
    """A definition edit cannot silently retain a mock built for the old contract."""
    from asgs.definitions import definition_digest

    contract = _bound_contract()
    opened = _opened(tmp_path, contract)
    after_data = {**contract.data, "version": "v2"}
    after_without_mock = LoadedRecord(
        contract.record_id,
        contract.type,
        contract.repo_path,
        after_data,
        contract.raw_bytes,
    )
    new_contract_digest = definition_digest(after_without_mock, opened.registry)

    stale_artifact = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="ordinary-contract-edit",
        command_name="ordinary_contract_edit",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="ordinary-contract-edit",
                record_type="HttpContract",
                record_id="contract.one",
                expected_revision=1,
                operations=(
                    SetOperation(field="version", value="v2"),
                    SetOperation(field="mock_contract_digest", value=new_contract_digest),
                ),
            ),
        ),
    )
    refreshed_artifact = stale_artifact.model_copy(
        update={
            "request_id": "refreshed-contract-edit",
            "commands": (
                stale_artifact.commands[0].model_copy(
                    update={
                        "request_id": "refreshed-contract-edit",
                        "operations": (
                            SetOperation(field="version", value="v2"),
                            SetOperation(field="mock_digest", value="sha256:" + "d" * 64),
                            SetOperation(field="mock_contract_digest", value=new_contract_digest),
                        ),
                    }
                ),
            ),
        }
    )
    cleared_binding = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="clear-contract-mock",
        command_name="ordinary_contract_edit",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="clear-contract-mock",
                record_type="HttpContract",
                record_id="contract.one",
                expected_revision=1,
                operations=(
                    SetOperation(field="version", value="v2"),
                    UnsetOperation(field="mock_path"),
                    UnsetOperation(field="mock_digest"),
                    UnsetOperation(field="mock_contract_digest"),
                ),
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(opened, stale_artifact)
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "mock_binding_not_refreshed"

    refreshed = plan_record_bundle(opened, refreshed_artifact)
    assert refreshed.final_records.by_id["contract.one"].data["mock_digest"] == "sha256:" + "d" * 64
    cleared = plan_record_bundle(opened, cleared_binding)
    assert "mock_contract_digest" not in cleared.final_records.by_id["contract.one"].data
