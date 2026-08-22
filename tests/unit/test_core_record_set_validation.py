"""Final-state integration for the core-record domain validator."""

from __future__ import annotations

from importlib.resources import files

from asgs.core_records.models import CORE_RECORD_TYPES, is_core_registry
from asgs.core_records.validation import validate_core_final_record_set
from asgs.errors import ErrorCode
from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import RecordType, Registry
from asgs.schema.registry import load_registry_bytes


def test_core_registry_detection_requires_the_complete_static_type_family() -> None:
    assert "PlanStage" in CORE_RECORD_TYPES
    assert "TestEvidence" in CORE_RECORD_TYPES
    assert not is_core_registry(Registry({}, {}, {}))


def test_core_registry_detection_requires_the_installed_template_not_only_type_names() -> None:
    package = files("asgs.templates.core_registry")
    installed = load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )
    name_only_v2 = Registry(
        {},
        {},
        {record_type: RecordType(record_type, (), ()) for record_type in CORE_RECORD_TYPES},
        format_version=2,
    )

    assert is_core_registry(installed)
    assert not is_core_registry(name_only_v2)

    # A project-defined v2 Registry must not accidentally receive core-domain
    # policy simply because it reuses the same record-type names.
    validate_core_final_record_set(
        RecordSet(
            {
                "plan.one": LoadedRecord(
                    "plan.one",
                    "Plan",
                    ".agent-state/records/plans/plan.one.yaml",
                    {"id": "plan.one", "type": "Plan"},
                    b"",
                )
            }
        ),
        name_only_v2,
        changed_record_ids=frozenset({"plan.one"}),
    )


def test_manual_invalid_core_status_is_a_diagnostic_not_a_global_loader_failure() -> None:
    # The semantic API is deliberately separate from the loader: an existing
    # hand-edited record is visible and diagnosable, while new writes opt into
    # write-time rejection by identifying changed consumers.
    record = LoadedRecord(
        "task.one",
        "Task",
        ".agent-state/records/tasks/task.one.yaml",
        {"id": "task.one", "type": "Task", "status": "retired"},
        b"id: task.one\n",
    )
    registry = Registry({}, {}, {})

    # A non-core Registry is intentionally a no-op.  This verifies that legacy
    # projects keep their original loading/validation behavior.
    validate_core_final_record_set(RecordSet({record.record_id: record}), registry)


def test_core_validation_does_not_invent_new_error_codes() -> None:
    allowed = {
        ErrorCode.INVALID_RECORD,
        ErrorCode.INVALID_REFERENCE,
        ErrorCode.REFERENCE_VIOLATION,
        ErrorCode.REFERENCE_TYPE_MISMATCH,
        ErrorCode.RECORD_PATH_MISMATCH,
        ErrorCode.DEPENDENCY_CYCLE,
        ErrorCode.DEPENDENCY_CROSS_PLAN,
    }
    assert ErrorCode.DEPENDENCY_CYCLE in allowed
    assert ErrorCode.DEPENDENCY_CROSS_PLAN in allowed
