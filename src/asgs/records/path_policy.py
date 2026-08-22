"""One explicit canonical on-disk path table for strict core records."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from asgs.core_records.models import (
    CONTRACT_RECORD_TYPES,
    is_core_record_type,
    is_core_registry,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.paths import normalize_repo_path
from asgs.records.meta import MetadataState, parse_record_metadata
from asgs.schema.models import Registry

if TYPE_CHECKING:
    from asgs.records.loader import LoadedRecord


_DIRECTORIES = {
    "Requirement": "requirements",
    "Plan": "plans",
    "Task": "tasks",
    "AgentBootstrapProfile": "agent_bootstrap_profiles",
    "ModuleTestCase": "module_test_cases",
    "UserJourneyTestCase": "user_journey_test_cases",
    "TestBinding": "test_bindings",
    "TestEvidence": "test_evidence",
    "TaskResult": "task_results",
    "StageResult": "stage_results",
    **{record_type: "interface_contracts" for record_type in CONTRACT_RECORD_TYPES},
}


def _invalid_component(value: object) -> ValueError:
    return ValueError(f"record path component is invalid: {value!r}")


def _repo_state_root(state_root: str | Path) -> str:
    raw = state_root.as_posix() if isinstance(state_root, Path) else state_root
    if type(raw) is not str or "\\" in raw:
        raise _invalid_component(raw)
    # A project may deliberately keep its ASGS state at repository root.  The
    # root marker is represented by an empty prefix internally so emitted
    # repository paths begin with ``records/`` rather than ``./records/``.
    if raw in {"", "."}:
        return ""
    return normalize_repo_path(raw)


def _component(value: object) -> str:
    if type(value) is not str or not value or "\\" in value:
        raise _invalid_component(value)
    normalized = normalize_repo_path(value)
    if normalized != value or "/" in normalized:
        raise _invalid_component(value)
    return normalized


def canonical_record_repo_path(
    state_root: str | Path,
    record_type: str,
    record_id: str,
    data: Mapping[str, object],
) -> str:
    """Return the only supported strict-core record repository path.

    The table is intentionally literal; pluralising type names would create
    different paths for contracts and PlanStage records.
    """
    root = _repo_state_root(state_root)
    record_id = _component(record_id)
    if record_type == "PlanStage":
        plan_id = _component(data.get("plan_id"))
        directory = f"plan_stages/plan--{plan_id}"
    else:
        try:
            directory = _DIRECTORIES[record_type]
        except KeyError:
            raise ValueError("record type does not have a canonical core path") from None
    records_root = "records" if not root else f"{root}/records"
    return f"{records_root}/{directory}/{record_id}.yaml"


def _state_root_from_record_path(repo_path: str) -> tuple[str, str]:
    """Split a usable records path at its final record-tree marker.

    ``records/...`` is a real root-state path.  A non-root state directory may
    itself contain a segment named ``records`` (for example
    ``state/records``), so only the final marker identifies the record tree.
    Paths with no usable record-tree marker remain parser-only synthetic paths.
    """
    root, separator, remainder = repo_path.rpartition("/records/")
    if separator and root and remainder:
        return root, remainder
    if repo_path.startswith("records/"):
        return "", repo_path.removeprefix("records/")
    raise ValueError("record path has no state-root records directory")


def validate_record_repo_path(
    record: LoadedRecord,
    registry: Registry | None = None,
    *,
    enforce_disk_path: bool = False,
) -> None:
    """Reject a strict-core path only in an opted-in complete core Registry.

    Unit-level byte parsing deliberately remains usable with synthetic paths.
    Real repository readers pass ``enforce_disk_path=True`` so even a strict
    record directly below ``records/`` cannot bypass canonical-path checks.
    """
    if registry is None or not is_core_registry(registry) or not is_core_record_type(record.type):
        return
    if type(enforce_disk_path) is not bool:
        raise TypeError("enforce_disk_path must be a boolean")
    try:
        metadata = parse_record_metadata(record.data)
    except ValueError:
        # The loader already rejects malformed metadata.  A standalone
        # diagnostic caller cannot establish that an ad-hoc record is strict,
        # so it must not accidentally migrate a legacy path into the strict
        # canonical-path policy.
        return
    if metadata.state is not MetadataState.STRICT:
        return
    try:
        state_root, remainder = _state_root_from_record_path(record.repo_path)
    except ValueError:
        if not enforce_disk_path:
            return
        expected = ""
    else:
        if "/" not in remainder and not enforce_disk_path:
            return
        try:
            expected = canonical_record_repo_path(
                state_root,
                record.type,
                record.record_id,
                record.data,
            )
        except (AsgsError, TypeError, ValueError):
            expected = ""
    if expected == record.repo_path:
        return
    if not expected:
        expected = "<unresolvable>"
    raise AsgsError(
        ErrorCode.RECORD_PATH_MISMATCH,
        "ASGS record path does not match its canonical core-record path.",
        details={
            "record_id": record.record_id,
            "repo_path": record.repo_path,
            "expected_repo_path": expected,
        },
    )


__all__ = ["canonical_record_repo_path", "validate_record_repo_path"]
