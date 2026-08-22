"""Gated retirement of legacy lowercase read-compat (Phase 1D Task 5).

These tests lock the read-compat gate: a core-family record type loses its
legacy lowercase read path only once every migrated record of that type is
``complete`` (no ``legacy_incomplete`` holes) *and* the migration has actually
touched the type (core records of that type are present).  A pre-migration v1
project (only lowercase records, no core records) therefore keeps read-compat.
Todo and old completed records always keep read-compat; the ``test_case``
family (one legacy type fanning onto ``ModuleTestCase`` /
``UserJourneyTestCase``) retires as a whole once any core record of the family
is complete and no lowercase record of the type remains.
"""

from __future__ import annotations

import pytest

import asgs.migration.read_compat as read_compat
from asgs.errors import AsgsError, ErrorCode
from asgs.records import LoadedRecord, RecordSet
from asgs.visualization.git_snapshot import CommittedProjectSnapshot, CommittedSnapshotMeta
from asgs.project import ProjectManifest
from asgs.schema.models import Registry
from asgs.visualization.projection_v2 import project_plans
from uuid import UUID


_PROJECT_ID = UUID("6f4d88c0-9b8f-4d3c-a36e-02e5a90ba555")
_WORKSPACE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
_COMMIT_ID = "a" * 40


def _record(
    record_id: str,
    record_type: str,
    *,
    status: str = "active",
    _meta: dict[str, object] | None = None,
    **fields: object,
) -> LoadedRecord:
    data: dict[str, object] = {"id": record_id, "type": record_type, "status": status, **fields}
    if _meta is not None:
        data["_meta"] = _meta
    return LoadedRecord(
        record_id=record_id,
        type=record_type,
        repo_path=f".agent-state/records/{record_type}/{record_id}.yaml",
        data=data,
        raw_bytes=b"",
    )


def _complete_meta(
    transaction: str = "mcp-" + "0" * 64, record_type: str = "Plan"
) -> dict[str, object]:
    return {
        "revision": 1,
        "last_transaction": transaction,
        "schema_version": f"asgs-record/{record_type}/v1",
        "migration_state": "complete",
        "missing_fields": [],
        "migration_notes": [],
    }


def _incomplete_meta(
    transaction: str = "mcp-" + "1" * 64, record_type: str = "Plan"
) -> dict[str, object]:
    return {
        "revision": 1,
        "last_transaction": transaction,
        "schema_version": f"asgs-record/{record_type}/legacy-incomplete/v0",
        "migration_state": "legacy_incomplete",
        "missing_fields": ["included_components"],
        "migration_notes": ["migrated from legacy lowercase record"],
    }


def _core_plan(record_id: str, *, _meta: dict[str, object] | None = None) -> LoadedRecord:
    # ``included_components`` is a core-schema required field that the
    # CorePlanV2 read card does not project, so a legacy_incomplete record
    # missing it still parses and projects in the read layer.
    return _record(
        record_id,
        "Plan",
        _meta=_meta,
        summary=f"{record_id} summary",
        description="A plan",
        requirement_ids=[],
        execution_status="active",
    )


def _lowercase_plan(record_id: str, *, status: str = "active") -> LoadedRecord:
    return _record(record_id, "plan", status=status, summary=f"{record_id} summary")


def _core_module_test_case(
    record_id: str, *, _meta: dict[str, object] | None = None
) -> LoadedRecord:
    return _record(record_id, "ModuleTestCase", _meta=_meta, summary=f"{record_id} summary")


def _core_journey_test_case(
    record_id: str, *, _meta: dict[str, object] | None = None
) -> LoadedRecord:
    return _record(record_id, "UserJourneyTestCase", _meta=_meta, summary=f"{record_id} summary")


def _lowercase_test_case(record_id: str, *, status: str = "active") -> LoadedRecord:
    return _record(record_id, "test_case", status=status, summary=f"{record_id} summary")


def _records(*records: LoadedRecord) -> RecordSet:
    return RecordSet({record.record_id: record for record in records})


def _snapshot(records: RecordSet) -> CommittedProjectSnapshot:
    return CommittedProjectSnapshot(
        meta=CommittedSnapshotMeta(
            asgs_version="0.2.0",
            project_id=_PROJECT_ID,
            workspace_id=_WORKSPACE_ID,
            commit_id=_COMMIT_ID,
            commit_short_id=_COMMIT_ID[:12],
            commit_subject="Migrated fixture",
            branch="main",
        ),
        project_name="Migrated fixture",
        manifest=ProjectManifest(
            schema="asgs-project/v1",
            project_id=_PROJECT_ID,
            project_name="Migrated fixture",
            state_root=".agent-state",
            engine_version="0.2.0",
            registry_revision=2,
        ),
        registry=Registry({}, {}, {}),
        records=records,
    )


# --- remaining_legacy_incomplete_by_type / type_has_remaining_legacy_incomplete ---


def test_remaining_legacy_incomplete_counts_only_incomplete_migrated_records() -> None:
    records = _records(
        _core_plan("plan.complete", _meta=_complete_meta()),
        _core_plan("plan.hole", _meta=_incomplete_meta()),
        _lowercase_plan("plan.legacy"),
    )
    assert read_compat.remaining_legacy_incomplete_by_type(records) == {"Plan": 1}
    assert read_compat.type_has_remaining_legacy_incomplete(records, "Plan") is True
    assert read_compat.type_has_remaining_legacy_incomplete(records, "Todo") is False


def test_remaining_legacy_incomplete_is_empty_for_a_fully_migrated_type() -> None:
    records = _records(
        _core_plan("plan.one", _meta=_complete_meta()),
        _core_plan("plan.two", _meta=_complete_meta()),
    )
    assert read_compat.remaining_legacy_incomplete_by_type(records) == {}
    assert read_compat.type_has_remaining_legacy_incomplete(records, "Plan") is False


def test_remaining_legacy_incomplete_ignores_unversioned_legacy_records() -> None:
    records = _records(_lowercase_plan("plan.legacy"))
    assert read_compat.remaining_legacy_incomplete_by_type(records) == {}


def test_remaining_legacy_incomplete_requires_an_exact_record_set() -> None:
    with pytest.raises(TypeError):
        read_compat.remaining_legacy_incomplete_by_type({})  # type: ignore[arg-type]


def test_type_has_remaining_legacy_incomplete_requires_a_string_type() -> None:
    records = _records(_core_plan("plan.one", _meta=_complete_meta()))
    with pytest.raises(TypeError):
        read_compat.type_has_remaining_legacy_incomplete(records, None)  # type: ignore[arg-type]


# --- gating helper: legacy_lowercase_read_retained ---


def test_fully_migrated_type_removes_legacy_lowercase_read_compat() -> None:
    records = _records(_core_plan("plan.one", _meta=_complete_meta()))
    assert read_compat.legacy_lowercase_read_retained(records, _lowercase_plan("ghost")) is False


def test_type_still_having_legacy_incomplete_keeps_read_compat() -> None:
    records = _records(
        _core_plan("plan.complete", _meta=_complete_meta()),
        _core_plan("plan.hole", _meta=_incomplete_meta()),
    )
    assert (
        read_compat.legacy_lowercase_read_retained(records, _lowercase_plan("plan.legacy")) is True
    )


def test_pre_migration_v1_project_keeps_read_compat() -> None:
    records = _records(_lowercase_plan("plan.alpha"))
    # No core Plan records exist, so the migration has not touched the type.
    assert (
        read_compat.legacy_lowercase_read_retained(records, _lowercase_plan("plan.alpha")) is True
    )


def test_todo_read_compat_is_always_retained() -> None:
    records = _records(_core_plan("plan.one", _meta=_complete_meta()))
    todo = _record("todo.alpha", "todo", status="pending", priority="high")
    assert read_compat.legacy_lowercase_read_retained(records, todo) is True


def test_unconverted_test_case_records_keep_read_compat() -> None:
    records = _records(_lowercase_test_case("test.alpha"), _lowercase_test_case("test.beta"))
    for record in records.by_id.values():
        assert read_compat.legacy_lowercase_read_retained(records, record) is True
    read_compat.reject_pruned_legacy_lowercase(records)  # no diagnostic


def test_pre_migration_test_case_without_family_core_records_keeps_read_compat() -> None:
    records = _records(_core_plan("plan.one", _meta=_complete_meta()))
    test_case = _record("test.alpha", "test_case", status="active")
    assert read_compat.legacy_lowercase_read_retained(records, test_case) is True


def test_fully_converted_test_case_family_rejects_reappeared_lowercase_record() -> None:
    records = _records(
        _core_module_test_case("mtc.one", _meta=_complete_meta(record_type="ModuleTestCase")),
        _lowercase_test_case("test.reappeared"),
    )
    reappeared = records.by_id["test.reappeared"]
    assert read_compat.legacy_lowercase_read_retained(records, reappeared) is False
    with pytest.raises(AsgsError) as raised:
        read_compat.reject_pruned_legacy_lowercase(records)
    assert raised.value.code is ErrorCode.INVALID_RECORD
    assert raised.value.details["reason"] == "legacy_read_compat_removed"
    assert raised.value.details["record_type"] == "test_case"
    assert raised.value.details["record_id"] == "test.reappeared"


def test_retired_test_case_family_rejects_a_ghost_lowercase_query() -> None:
    records = _records(
        _core_module_test_case("mtc.one", _meta=_complete_meta(record_type="ModuleTestCase"))
    )
    assert (
        read_compat.legacy_lowercase_read_retained(records, _lowercase_test_case("test.ghost"))
        is False
    )


def test_test_case_family_keeps_read_compat_while_any_lowercase_record_remains() -> None:
    records = _records(
        _core_module_test_case("mtc.one", _meta=_complete_meta(record_type="ModuleTestCase")),
        _lowercase_test_case("test.alpha"),
        _lowercase_test_case("test.beta"),
    )
    for record in records.by_id.values():
        if record.type == "test_case":
            assert read_compat.legacy_lowercase_read_retained(records, record) is True
    read_compat.reject_pruned_legacy_lowercase(records)  # no diagnostic


def test_test_case_family_with_legacy_incomplete_hole_keeps_read_compat() -> None:
    records = _records(
        _core_module_test_case("mtc.complete", _meta=_complete_meta(record_type="ModuleTestCase")),
        _core_journey_test_case(
            "ujtc.hole", _meta=_incomplete_meta(record_type="UserJourneyTestCase")
        ),
        _lowercase_test_case("test.legacy"),
    )
    legacy = records.by_id["test.legacy"]
    assert read_compat.legacy_lowercase_read_retained(records, legacy) is True
    read_compat.reject_pruned_legacy_lowercase(records)  # no diagnostic


def test_old_completed_test_case_read_compat_is_retained() -> None:
    records = _records(
        _core_module_test_case("mtc.one", _meta=_complete_meta(record_type="ModuleTestCase")),
        _lowercase_test_case("test.done", status="completed"),
    )
    assert read_compat.legacy_lowercase_read_retained(records, records.by_id["test.done"]) is True


def test_old_completed_record_read_compat_is_always_retained() -> None:
    records = _records(_core_plan("plan.one", _meta=_complete_meta()))
    completed = _lowercase_plan("plan.completed", status="completed")
    assert read_compat.legacy_lowercase_read_retained(records, completed) is True


# --- projection read-layer gating ---


def test_project_plans_reads_migrated_core_records_without_lowercase_inference() -> None:
    response = project_plans(_snapshot(_records(_core_plan("plan.one", _meta=_complete_meta()))))
    assert [plan.id for plan in response.plans] == ["plan.one"]
    assert response.plans[0].description == "A plan"
    assert response.meta.commit_id == _COMMIT_ID


def test_project_plans_rejects_a_reappeared_unmigrated_lowercase_plan_after_pruning() -> None:
    snapshot = _snapshot(
        _records(
            _core_plan("plan.one", _meta=_complete_meta()),
            _lowercase_plan("plan.reappeared"),
        )
    )
    with pytest.raises(AsgsError) as raised:
        project_plans(snapshot)
    assert raised.value.code is ErrorCode.INVALID_RECORD
    assert raised.value.details["reason"] == "legacy_read_compat_removed"
    assert raised.value.details["record_type"] == "plan"


def test_project_plans_still_reads_lowercase_plan_while_type_has_legacy_incomplete() -> None:
    snapshot = _snapshot(
        _records(
            _core_plan("plan.complete", _meta=_complete_meta()),
            _core_plan("plan.hole", _meta=_incomplete_meta()),
            _lowercase_plan("plan.legacy"),
        )
    )
    response = project_plans(snapshot)
    assert sorted(plan.id for plan in response.plans) == [
        "plan.complete",
        "plan.hole",
        "plan.legacy",
    ]


def test_project_plans_rejects_a_reappeared_lowercase_test_case_after_retirement() -> None:
    snapshot = _snapshot(
        _records(
            _core_plan("plan.one", _meta=_complete_meta()),
            _core_module_test_case("mtc.one", _meta=_complete_meta(record_type="ModuleTestCase")),
            _lowercase_test_case("test.reappeared"),
        )
    )
    with pytest.raises(AsgsError) as raised:
        project_plans(snapshot)
    assert raised.value.code is ErrorCode.INVALID_RECORD
    assert raised.value.details["reason"] == "legacy_read_compat_removed"
    assert raised.value.details["record_type"] == "test_case"
    assert raised.value.details["record_id"] == "test.reappeared"
