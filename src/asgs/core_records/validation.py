"""Final-state domain semantics for the strict core-record family.

The generic Registry owns closed shapes and typed-reference syntax.  This
module deliberately owns the rules that require several records, repository
path algebra, or lifecycle-aware treatment of stale exact references.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
import re

from asgs.core_records.models import (
    CONTRACT_RECORD_TYPES,
    CoreMutationContext,
    TEST_CASE_RECORD_TYPES,
    _strict_value_equal,
    is_core_registry,
)
from asgs.core_records.mutation_policy import (
    validate_cancellation_bundle_contexts,
    validate_completion_bundle_contexts,
    validate_frontier_activation_contexts,
    validate_generic_mutation,
    validate_lifecycle_bundle_contexts,
    validate_plan_structure_bundle_contexts,
    validate_exec_traj_dump_bundle_contexts,
    validate_exec_traj_undo_bundle_contexts,
)
from asgs.core_records.path_rules import (
    normalize_path_rule,
    path_rule_contains,
    path_rules_intersect,
)
from asgs.definitions import definition_digest
from asgs.errors import AsgsError, ErrorCode
from asgs.plans.dependency_graph import build_plan_stage_dependency_graph
from asgs.plans.models import PlanStageDependencyNode
from asgs.records.loader import LoadedRecord, RecordSet
from asgs.records.meta import effective_revision, parse_record_metadata
from asgs.records.path_policy import canonical_record_repo_path, validate_record_repo_path
from asgs.records.set_validation import RecordSetDiagnostic
from asgs.records.validation import iter_reference_occurrences
from asgs.schema.models import Registry


_STATUS_VALUES = {
    "AgentBootstrapProfile": frozenset({"active", "retired"}),
    "PlanStage": frozenset(
        {
            "planned",
            "active",
            "paused",
            "blocked",
            "completed",
            "rework_required",
            "cancelled",
        }
    ),
    "Task": frozenset(
        {
            "planned",
            "active",
            "paused",
            "blocked",
            "completed",
            "rework_required",
            "cancelled",
        }
    ),
    **{
        record_type: frozenset({"provisional", "active", "retired"})
        for record_type in CONTRACT_RECORD_TYPES
    },
}
_STALE_REASONS = frozenset(
    {
        "retired_requirement_reference",
        "criterion_verification_method_mismatch",
        "stale_profile_reference",
        "stale_contract_reference",
    }
)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_MOCK_BINDING_FIELDS = ("mock_path", "mock_digest", "mock_contract_digest")
_CONTRACT_LIFECYCLE_COMMANDS = frozenset({"activate_contract", "retire_contract"})
_PLAN_SCOPE_PREREQUISITE_REASONS = frozenset(
    {
        "plan_requires_requirement",
        "plan_requires_included_path",
        "invalid_path_rule",
        "plan_requirement_missing",
    }
)
_CONTEXT_FIELD_MISSING = object()
_PLANNED_CHANGE_FIELD_PATH = re.compile(r"^planned_changes\[(\d+)\](?:\.(.*))?$")


def _message(code: ErrorCode) -> str:
    if code is ErrorCode.DEPENDENCY_CYCLE:
        return "PlanStage dependency graph contains a cycle."
    if code is ErrorCode.DEPENDENCY_CROSS_PLAN:
        return "PlanStage dependency crosses Plan boundaries."
    if code is ErrorCode.INVALID_REFERENCE:
        return "ASGS core-record reference is invalid."
    if code is ErrorCode.RECORD_PATH_MISMATCH:
        return "ASGS record path does not match its canonical core-record path."
    return "ASGS core-record semantic validation failed."


def _diagnostic(
    record: LoadedRecord,
    code: ErrorCode,
    reason: str,
    **details: object,
) -> RecordSetDiagnostic:
    payload: dict[str, object] = {"record_id": record.record_id, "reason": reason}
    payload.update(details)
    return RecordSetDiagnostic(code, _message(code), payload, record.repo_path)


def _sequence(data: Mapping[str, object], field: str) -> tuple[object, ...]:
    value = data.get(field, ())
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def _mapping(value: object) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping) or any(type(key) is not str for key in value):
        return None
    return value


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def _ambiguous_id(value: object) -> bool:
    return type(value) is not str or not value.strip() or "#" in value


def _reference_parts(value: object) -> tuple[str, str | None]:
    if type(value) is not str or not value:
        return "", None
    target, separator, anchor = value.partition("#")
    if not target or (separator and not anchor):
        return "", None
    return target, anchor if separator else None


def _record_field_path(record: LoadedRecord, field: str, index: int | None = None) -> str:
    return field if index is None else f"{field}[{index}]"


def _append_nonempty_text_diagnostics(
    record: LoadedRecord,
    value: object,
    field_path: str,
    result: list[RecordSetDiagnostic],
) -> None:
    if field_path.startswith(("_meta", "extensions")):
        return
    if type(value) is str:
        if not value.strip():
            details: dict[str, object] = {"field": field_path}
            match = _PLANNED_CHANGE_FIELD_PATH.fullmatch(field_path)
            if record.type == "Task" and match is not None:
                details["planned_change_index"] = int(match.group(1))
            result.append(
                _diagnostic(record, ErrorCode.INVALID_RECORD, "empty_business_text", **details)
            )
        return
    mapping = _mapping(value)
    if mapping is not None:
        for key in sorted(mapping):
            _append_nonempty_text_diagnostics(
                record,
                mapping[key],
                f"{field_path}.{key}" if field_path else key,
                result,
            )
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _append_nonempty_text_diagnostics(record, item, f"{field_path}[{index}]", result)


def _ids_and_requirement_shape(record: LoadedRecord) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    if _ambiguous_id(record.record_id):
        diagnostics.append(_diagnostic(record, ErrorCode.INVALID_RECORD, "ambiguous_record_id"))
    _append_nonempty_text_diagnostics(record, record.data, "", diagnostics)
    if record.type != "Requirement":
        return diagnostics
    embedded_ids: set[str] = set()
    for field, identifier_set, identifier_name in (
        ("user_stories", embedded_ids, "story_id"),
        ("acceptance_criteria", embedded_ids, "criterion_id"),
    ):
        for index, item in enumerate(_sequence(record.data, field)):
            mapping = _mapping(item)
            identifier = mapping.get(identifier_name) if mapping is not None else None
            if _ambiguous_id(identifier) or identifier in identifier_set:
                diagnostics.append(
                    _diagnostic(
                        record,
                        ErrorCode.INVALID_RECORD,
                        "ambiguous_embedded_id",
                        field=_record_field_path(record, field, index),
                    )
                )
            elif type(identifier) is str:
                identifier_set.add(identifier)
    request_type = record.data.get("request_type")
    details = _mapping(record.data.get("request_details"))
    if details is None or details.get("request_type") != request_type:
        diagnostics.append(
            _diagnostic(record, ErrorCode.INVALID_RECORD, "request_details_variant_mismatch")
        )
    diagnostics.extend(_restriction_diagnostics(record, "must_not_change", require_path_only=False))
    return diagnostics


def _restriction_diagnostics(
    record: LoadedRecord,
    field: str,
    *,
    require_path_only: bool,
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    rule_ids: set[str] = set()
    for index, item in enumerate(_sequence(record.data, field)):
        rule = _mapping(item)
        kind = rule.get("kind") if rule is not None else None
        rule_id = rule.get("rule_id") if rule is not None else None
        if _ambiguous_id(rule_id) or rule_id in rule_ids:
            diagnostics.append(
                _diagnostic(
                    record,
                    ErrorCode.INVALID_RECORD,
                    "ambiguous_restriction_id",
                    field=_record_field_path(record, field, index),
                )
            )
        elif type(rule_id) is str:
            rule_ids.add(rule_id)
        if require_path_only and kind != "path":
            diagnostics.append(
                _diagnostic(
                    record,
                    ErrorCode.INVALID_RECORD,
                    "task_restriction_must_be_path",
                    field=_record_field_path(record, field, index),
                )
            )
        if kind == "path":
            try:
                normalize_path_rule(rule.get("path_rule") if rule is not None else None)
            except AsgsError:
                diagnostics.append(
                    _diagnostic(
                        record,
                        ErrorCode.INVALID_RECORD,
                        "invalid_path_rule",
                        field=_record_field_path(record, field, index),
                    )
                )
    return diagnostics


def _status_diagnostics(record: LoadedRecord) -> list[RecordSetDiagnostic]:
    expected = _STATUS_VALUES.get(record.type)
    if expected is None:
        return []
    value = record.data.get("status")
    if value in expected:
        return []
    return [_diagnostic(record, ErrorCode.INVALID_RECORD, "invalid_status", status=value)]


def _path_rules(record: LoadedRecord, field: str) -> tuple[object, ...]:
    return _sequence(record.data, field)


def _plan_diagnostics(
    record: LoadedRecord,
    records: Mapping[str, LoadedRecord],
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    requirements = _sequence(record.data, "requirement_ids")
    included = _path_rules(record, "included_paths")
    excluded = _path_rules(record, "excluded_paths")
    if not requirements:
        diagnostics.append(
            _diagnostic(record, ErrorCode.INVALID_RECORD, "plan_requires_requirement")
        )
    if not included:
        diagnostics.append(
            _diagnostic(record, ErrorCode.INVALID_RECORD, "plan_requires_included_path")
        )
    for field, values in (("included_paths", included), ("excluded_paths", excluded)):
        for index, value in enumerate(values):
            try:
                normalize_path_rule(value)
            except AsgsError:
                diagnostics.append(
                    _diagnostic(
                        record,
                        ErrorCode.INVALID_RECORD,
                        "invalid_path_rule",
                        field=_record_field_path(record, field, index),
                    )
                )
    for requirement_id in requirements:
        target = records.get(requirement_id) if type(requirement_id) is str else None
        if target is None or target.type != "Requirement":
            diagnostics.append(
                _diagnostic(
                    record,
                    ErrorCode.INVALID_REFERENCE,
                    "plan_requirement_missing",
                    requirement_id=requirement_id,
                )
            )
        elif target.data.get("lifecycle_status") != "active":
            diagnostics.append(
                _diagnostic(
                    record,
                    ErrorCode.INVALID_REFERENCE,
                    "retired_requirement_reference",
                    requirement_id=requirement_id,
                )
            )
    return diagnostics


def _stages_by_plan(records: Iterable[LoadedRecord]) -> dict[str, list[LoadedRecord]]:
    staged: dict[str, list[LoadedRecord]] = defaultdict(list)
    for record in records:
        plan_id = record.data.get("plan_id")
        if record.type == "PlanStage" and type(plan_id) is str:
            staged[plan_id].append(record)
    return staged


def _stage_count_and_ordinal_diagnostics(
    records: Mapping[str, LoadedRecord],
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    stages_by_plan = _stages_by_plan(records.values())
    for plan in sorted(
        (item for item in records.values() if item.type == "Plan"), key=lambda item: item.record_id
    ):
        stages = stages_by_plan.get(plan.record_id, [])
        if not 1 <= len(stages) <= 15:
            diagnostics.append(
                _diagnostic(
                    plan, ErrorCode.INVALID_RECORD, "plan_stage_count", stage_count=len(stages)
                )
            )
    for plan_id, stages in sorted(stages_by_plan.items()):
        seen: set[int] = set()
        for stage in sorted(stages, key=lambda item: item.record_id):
            ordinal = stage.data.get("ordinal")
            if type(ordinal) is not int or ordinal < 1:
                diagnostics.append(
                    _diagnostic(stage, ErrorCode.INVALID_RECORD, "invalid_stage_ordinal")
                )
            elif ordinal in seen:
                diagnostics.append(
                    _diagnostic(stage, ErrorCode.INVALID_RECORD, "duplicate_stage_ordinal")
                )
            else:
                seen.add(ordinal)
        del plan_id
    return diagnostics


def _stage_parent_diagnostics(
    stage: LoadedRecord,
    records: Mapping[str, LoadedRecord],
) -> list[RecordSetDiagnostic]:
    plan_id = stage.data.get("plan_id")
    plan = records.get(plan_id) if type(plan_id) is str else None
    if plan is not None and plan.type == "Plan":
        return []
    return [
        _diagnostic(
            stage,
            ErrorCode.INVALID_REFERENCE,
            "stage_plan_missing",
            plan_id=plan_id,
        )
    ]


def _stage_graph_diagnostics(records: Mapping[str, LoadedRecord]) -> list[RecordSetDiagnostic]:
    stages = [record for record in records.values() if record.type == "PlanStage"]
    nodes: list[PlanStageDependencyNode] = []
    for stage in stages:
        plan_id = stage.data.get("plan_id")
        nodes.append(
            PlanStageDependencyNode(
                stage_id=stage.record_id,
                plan_id=plan_id if type(plan_id) is str else "",
                dependency_ids=tuple(
                    value
                    for value in _sequence(stage.data, "depends_on_stage_ids")
                    if type(value) is str
                ),
            )
        )
    graph = build_plan_stage_dependency_graph(nodes)
    by_id = {stage.record_id: stage for stage in stages}
    diagnostics: list[RecordSetDiagnostic] = []
    for item in graph.diagnostics:
        owner_id = item.edge.dependent_stage_id if item.edge is not None else item.stage_ids[0]
        owner = by_id[owner_id]
        if item.code is ErrorCode.DEPENDENCY_CYCLE:
            details: dict[str, object] = {
                "plan_id": item.plan_id,
                "reason": item.reason,
                "stage_ids": item.stage_ids,
            }
            if item.reason == "self_reference" and item.edge is not None:
                details["stage_id"] = item.edge.dependent_stage_id
            diagnostics.append(
                RecordSetDiagnostic(item.code, _message(item.code), details, owner.repo_path)
            )
        elif item.code is ErrorCode.DEPENDENCY_CROSS_PLAN and item.edge is not None:
            dependency = by_id.get(item.edge.dependency_stage_id)
            diagnostics.append(
                RecordSetDiagnostic(
                    item.code,
                    _message(item.code),
                    {
                        "plan_id": item.plan_id,
                        "stage_id": item.edge.dependent_stage_id,
                        "dependency_stage_id": item.edge.dependency_stage_id,
                        "dependency_plan_id": (
                            dependency.data.get("plan_id") if dependency is not None else ""
                        ),
                    },
                    owner.repo_path,
                )
            )
        elif item.code is ErrorCode.INVALID_REFERENCE and item.edge is not None:
            diagnostics.append(
                _diagnostic(
                    owner,
                    ErrorCode.INVALID_REFERENCE,
                    "stage_dependency_missing",
                    plan_id=item.plan_id,
                    stage_id=item.edge.dependent_stage_id,
                    dependency_stage_id=item.edge.dependency_stage_id,
                )
            )
        elif item.reason == "duplicate_dependency" and item.edge is not None:
            diagnostics.append(
                _diagnostic(
                    owner,
                    ErrorCode.INVALID_RECORD,
                    "duplicate_dependency",
                    plan_id=item.plan_id,
                    stage_id=item.edge.dependent_stage_id,
                    dependency_stage_id=item.edge.dependency_stage_id,
                )
            )
    return diagnostics


def _criterion(record: LoadedRecord, anchor: str) -> Mapping[str, object] | None:
    for item in _sequence(record.data, "acceptance_criteria"):
        candidate = _mapping(item)
        if candidate is not None and candidate.get("criterion_id") == anchor:
            return candidate
    return None


def _path_restrictions(record: LoadedRecord, field: str) -> list[tuple[object, object]]:
    """Return each path restriction together with its stable rule identifier."""
    paths: list[tuple[object, object]] = []
    for restriction in _sequence(record.data, field):
        mapping = _mapping(restriction)
        if mapping is not None and mapping.get("kind") == "path":
            paths.append((mapping.get("path_rule"), mapping.get("rule_id")))
    return paths


def _planned_change_paths(change: Mapping[str, object]) -> tuple[object, ...]:
    operation = change.get("operation")
    if operation in {"create", "modify", "delete"}:
        return _sequence(change, "target_paths")
    if operation == "rename":
        return (change.get("from_path"), change.get("to_path"))
    if operation == "migrate":
        return _sequence(change, "source_paths") + _sequence(change, "destination_paths")
    return ()


def _task_scope_diagnostics(
    task: LoadedRecord,
    plan: LoadedRecord,
    requirements: Sequence[LoadedRecord],
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    included: list[tuple[object, object]] = []
    for item in _path_rules(plan, "included_paths"):
        try:
            included.append((normalize_path_rule(item), item))
        except AsgsError:
            # The Plan itself reports this malformed source.  Do not let one
            # bad legacy declaration suppress valid exclusions or Requirement
            # protections that may be newly relevant to this Task.
            continue
    excluded: list[tuple[object, object]] = []
    for item in _path_rules(plan, "excluded_paths"):
        try:
            excluded.append((normalize_path_rule(item), item))
        except AsgsError:
            continue
    protected: list[tuple[object, str, object, object]] = []
    for requirement in requirements:
        for path, rule_id in _path_restrictions(requirement, "must_not_change"):
            try:
                protected.append((normalize_path_rule(path), requirement.record_id, rule_id, path))
            except AsgsError:
                continue
    for index, change in enumerate(_sequence(task.data, "planned_changes")):
        mapping = _mapping(change)
        if mapping is None:
            continue
        planned_change_operation = mapping.get("operation")
        diagnostics.extend(_restriction_diagnostics_for_mapping(task, mapping, index))
        targets = []
        for path in _planned_change_paths(mapping):
            try:
                target = normalize_path_rule(path)
            except AsgsError:
                diagnostics.append(
                    _diagnostic(
                        task,
                        ErrorCode.INVALID_RECORD,
                        "invalid_path_rule",
                        planned_change_index=index,
                    )
                )
                continue
            targets.append(target)
            if not any(path_rule_contains(scope, target) for scope, _ in included):
                diagnostics.append(
                    _diagnostic(
                        task,
                        ErrorCode.INVALID_RECORD,
                        "task_path_outside_plan_scope",
                        path=path,
                        planned_change_index=index,
                        planned_change_operation=planned_change_operation,
                    )
                )
            for scope, scope_path in excluded:
                if not path_rules_intersect(scope, target):
                    continue
                diagnostics.append(
                    _diagnostic(
                        task,
                        ErrorCode.INVALID_RECORD,
                        "task_path_intersects_protected_scope",
                        path=path,
                        planned_change_index=index,
                        planned_change_operation=planned_change_operation,
                        scope_source="plan_excluded",
                        scope_path_rule=scope_path,
                    )
                )
            for scope, requirement_id, rule_id, scope_path in protected:
                if not path_rules_intersect(scope, target):
                    continue
                diagnostics.append(
                    _diagnostic(
                        task,
                        ErrorCode.INVALID_RECORD,
                        "task_path_intersects_protected_scope",
                        path=path,
                        planned_change_index=index,
                        planned_change_operation=planned_change_operation,
                        scope_source="requirement_protection",
                        source_requirement_id=requirement_id,
                        source_rule_id=rule_id,
                        scope_path_rule=scope_path,
                    )
                )
        for protected_path in _restriction_paths_mapping(mapping):
            try:
                rule = normalize_path_rule(protected_path)
            except AsgsError:
                continue
            if any(path_rules_intersect(rule, target) for target in targets):
                diagnostics.append(
                    _diagnostic(
                        task,
                        ErrorCode.INVALID_RECORD,
                        "task_path_intersects_own_restriction",
                        planned_change_index=index,
                        planned_change_operation=planned_change_operation,
                    )
                )
    return diagnostics


def _restriction_paths_mapping(change: Mapping[str, object]) -> list[object]:
    paths: list[object] = []
    for restriction in _sequence(change, "must_not_change"):
        mapping = _mapping(restriction)
        if mapping is not None and mapping.get("kind") == "path":
            paths.append(mapping.get("path_rule"))
    return paths


def _restriction_diagnostics_for_mapping(
    record: LoadedRecord, change: Mapping[str, object], index: int
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    for restriction_index, restriction in enumerate(_sequence(change, "must_not_change")):
        mapping = _mapping(restriction)
        if mapping is None or mapping.get("kind") != "path":
            diagnostics.append(
                _diagnostic(
                    record,
                    ErrorCode.INVALID_RECORD,
                    "task_restriction_must_be_path",
                    field=f"planned_changes[{index}].must_not_change[{restriction_index}]",
                    planned_change_index=index,
                )
            )
            continue
        try:
            normalize_path_rule(mapping.get("path_rule"))
        except AsgsError:
            diagnostics.append(
                _diagnostic(
                    record,
                    ErrorCode.INVALID_RECORD,
                    "invalid_path_rule",
                    field=f"planned_changes[{index}].must_not_change[{restriction_index}]",
                    planned_change_index=index,
                )
            )
    return diagnostics


def _profile_reference_diagnostics(
    record: LoadedRecord,
    prefix: str,
    records: Mapping[str, LoadedRecord],
    registry: Registry,
) -> list[RecordSetDiagnostic]:
    identifier = record.data.get(f"{prefix}_id")
    revision = record.data.get(f"{prefix}_revision")
    digest = record.data.get(f"{prefix}_digest")
    supplied = (identifier is not None, revision is not None, digest is not None)
    if not any(supplied):
        return []
    if not all(supplied):
        return [_diagnostic(record, ErrorCode.INVALID_RECORD, "incomplete_profile_reference")]
    if (
        not _text(identifier)
        or type(revision) is not int
        or revision < 1
        or type(digest) is not str
        or _DIGEST.fullmatch(digest) is None
    ):
        return [_diagnostic(record, ErrorCode.INVALID_RECORD, "invalid_profile_reference")]
    assert type(identifier) is str  # The preceding shape check establishes the Mapping key type.
    profile = records.get(identifier)
    if profile is None or profile.type != "AgentBootstrapProfile":
        return [
            _diagnostic(
                record,
                ErrorCode.INVALID_REFERENCE,
                "profile_reference_target_missing",
                profile_id=identifier,
            )
        ]
    try:
        current_digest = definition_digest(profile, registry)
    except (TypeError, ValueError):
        return [
            _diagnostic(
                record,
                ErrorCode.INVALID_REFERENCE,
                "profile_reference_target_invalid",
                profile_id=identifier,
            )
        ]
    if effective_revision(profile.data) != revision or current_digest != digest:
        return [
            _diagnostic(
                record,
                ErrorCode.INVALID_REFERENCE,
                "stale_profile_reference",
                profile_id=identifier,
            )
        ]
    return []


def _contract_reference_diagnostics(
    task: LoadedRecord,
    records: Mapping[str, LoadedRecord],
    registry: Registry,
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    for index, item in enumerate(_sequence(task.data, "contract_refs")):
        reference = _mapping(item)
        contract_id = reference.get("contract_id") if reference is not None else None
        revision = reference.get("contract_revision") if reference is not None else None
        digest = reference.get("definition_digest") if reference is not None else None
        if (
            not _text(contract_id)
            or type(revision) is not int
            or revision < 1
            or type(digest) is not str
            or _DIGEST.fullmatch(digest) is None
        ):
            diagnostics.append(
                _diagnostic(
                    task,
                    ErrorCode.INVALID_RECORD,
                    "invalid_contract_reference",
                    field=f"contract_refs[{index}]",
                    contract_id=contract_id,
                )
            )
            continue
        assert (
            type(contract_id) is str
        )  # The preceding shape check establishes the Mapping key type.
        contract = records.get(contract_id)
        if contract is None or contract.type not in CONTRACT_RECORD_TYPES:
            diagnostics.append(
                _diagnostic(
                    task,
                    ErrorCode.INVALID_REFERENCE,
                    "contract_reference_target_missing",
                    field=f"contract_refs[{index}]",
                    contract_id=contract_id,
                )
            )
            continue
        try:
            current_digest = definition_digest(contract, registry)
        except (TypeError, ValueError):
            diagnostics.append(
                _diagnostic(
                    task,
                    ErrorCode.INVALID_REFERENCE,
                    "contract_reference_target_invalid",
                    field=f"contract_refs[{index}]",
                    contract_id=contract_id,
                )
            )
            continue
        if effective_revision(contract.data) != revision or current_digest != digest:
            diagnostics.append(
                _diagnostic(
                    task,
                    ErrorCode.INVALID_REFERENCE,
                    "stale_contract_reference",
                    field=f"contract_refs[{index}]",
                    contract_id=contract_id,
                )
            )
    return diagnostics


def _task_diagnostics(
    task: LoadedRecord,
    records: Mapping[str, LoadedRecord],
    registry: Registry,
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    stage_id = task.data.get("stage_id")
    stage = records.get(stage_id) if type(stage_id) is str else None
    if stage is None or stage.type != "PlanStage":
        return [_diagnostic(task, ErrorCode.INVALID_REFERENCE, "task_stage_missing")]
    plan_id = stage.data.get("plan_id")
    plan = records.get(plan_id) if type(plan_id) is str else None
    if plan is None or plan.type != "Plan":
        return [_diagnostic(task, ErrorCode.INVALID_REFERENCE, "task_plan_missing")]
    requirements = [
        target
        for requirement_id in _sequence(plan.data, "requirement_ids")
        if type(requirement_id) is str
        if (target := records.get(requirement_id)) is not None and target.type == "Requirement"
    ]
    for dependency_id in _sequence(task.data, "depends_on_task_ids"):
        dependency = records.get(dependency_id) if type(dependency_id) is str else None
        if dependency is None or dependency.type != "Task":
            diagnostics.append(
                _diagnostic(
                    task,
                    ErrorCode.INVALID_REFERENCE,
                    "task_dependency_missing",
                    dependency_task_id=dependency_id,
                )
            )
            continue
        dependency_stage_id = dependency.data.get("stage_id")
        target_stage = (
            records.get(dependency_stage_id) if type(dependency_stage_id) is str else None
        )
        if target_stage is None or target_stage.type != "PlanStage":
            diagnostics.append(
                _diagnostic(
                    task,
                    ErrorCode.INVALID_REFERENCE,
                    "task_dependency_stage_missing",
                    dependency_task_id=dependency_id,
                )
            )
            continue
        if target_stage.data.get("plan_id") != plan.record_id:
            diagnostics.append(
                _diagnostic(
                    task,
                    ErrorCode.DEPENDENCY_CROSS_PLAN,
                    "task_dependency_cross_plan",
                    dependency_task_id=dependency_id,
                )
            )
        elif target_stage.record_id != stage.record_id and target_stage.record_id not in _sequence(
            stage.data, "depends_on_stage_ids"
        ):
            diagnostics.append(
                _diagnostic(
                    task,
                    ErrorCode.INVALID_REFERENCE,
                    "task_dependency_not_direct_stage_predecessor",
                    dependency_task_id=dependency_id,
                )
            )
    for criterion_reference in _sequence(task.data, "satisfies_criterion_ids"):
        requirement_id, anchor = _reference_parts(criterion_reference)
        requirement = records.get(requirement_id)
        if (
            requirement is None
            or requirement not in requirements
            or anchor is None
            or _criterion(requirement, anchor) is None
        ):
            diagnostics.append(
                _diagnostic(
                    task,
                    ErrorCode.INVALID_REFERENCE,
                    "criterion_not_in_parent_plan",
                    criterion_reference=criterion_reference,
                )
            )
    diagnostics.extend(_task_scope_diagnostics(task, plan, requirements))
    diagnostics.extend(_contract_reference_diagnostics(task, records, registry))
    diagnostics.extend(_profile_reference_diagnostics(task, "agent_profile", records, registry))
    return diagnostics


def _completion_dependency_diagnostics(
    records: Mapping[str, LoadedRecord],
) -> list[RecordSetDiagnostic]:
    """Diagnose cycles in the one-way *completion* graph.

    The graph has exactly three edge kinds: direct Stage dependency
    ``predecessor_stage -> dependent_stage``; direct Task dependency
    ``predecessor_task -> dependent_task``; and Task completion
    ``task -> own_stage``.  It intentionally has no ``stage -> task`` edge:
    a Stage containing a Task is an execution/start relationship, not a claim
    that Stage completion depends on every task node in this static graph.
    """
    stages = {record.record_id: record for record in records.values() if record.type == "PlanStage"}
    tasks = {record.record_id: record for record in records.values() if record.type == "Task"}
    successors: dict[str, set[str]] = {
        **{f"stage:{record_id}": set() for record_id in stages},
        **{f"task:{record_id}": set() for record_id in tasks},
    }
    owners: dict[str, LoadedRecord] = {
        **{f"stage:{record_id}": record for record_id, record in stages.items()},
        **{f"task:{record_id}": record for record_id, record in tasks.items()},
    }
    for stage_id, stage in stages.items():
        for dependency_id in _sequence(stage.data, "depends_on_stage_ids"):
            if type(dependency_id) is str and dependency_id in stages:
                successors[f"stage:{dependency_id}"].add(f"stage:{stage_id}")
    for task_id, task in tasks.items():
        for dependency_id in _sequence(task.data, "depends_on_task_ids"):
            if type(dependency_id) is str and dependency_id in tasks:
                successors[f"task:{dependency_id}"].add(f"task:{task_id}")
        task_stage_id = task.data.get("stage_id")
        if type(task_stage_id) is str and task_stage_id in stages:
            successors[f"task:{task_id}"].add(f"stage:{task_stage_id}")

    # Use an iterative two-pass SCC walk rather than recursive DFS.  A legal
    # dependency chain can be longer than Python's recursion limit, and DFS
    # trail copying turns a long chain into quadratic allocation.  An SCC is
    # also the stable cycle diagnostic unit: its sorted node IDs are unique,
    # rather than a path with the closing node repeated.
    finished: list[str] = []
    visited: set[str] = set()
    for start in sorted(successors):
        if start in visited:
            continue
        visited.add(start)
        stack: list[tuple[str, tuple[str, ...], int]] = [
            (start, tuple(sorted(successors[start])), 0)
        ]
        while stack:
            node_id, outgoing, index = stack[-1]
            if index == len(outgoing):
                finished.append(node_id)
                stack.pop()
                continue
            successor = outgoing[index]
            stack[-1] = (node_id, outgoing, index + 1)
            if successor not in visited:
                visited.add(successor)
                stack.append((successor, tuple(sorted(successors[successor])), 0))

    predecessors: dict[str, set[str]] = {node_id: set() for node_id in successors}
    for node_id, successor_ids in successors.items():
        for successor in successor_ids:
            predecessors[successor].add(node_id)
    assigned: set[str] = set()
    components: list[tuple[str, ...]] = []
    for start in reversed(finished):
        if start in assigned:
            continue
        assigned.add(start)
        component: list[str] = []
        reverse_stack: list[str] = [start]
        while reverse_stack:
            node_id = reverse_stack.pop()
            component.append(node_id)
            for predecessor in sorted(predecessors[node_id], reverse=True):
                if predecessor not in assigned:
                    assigned.add(predecessor)
                    reverse_stack.append(predecessor)
        node_ids = tuple(sorted(component))
        if len(node_ids) > 1 or node_ids[0] in successors[node_ids[0]]:
            components.append(node_ids)
    diagnostics: list[RecordSetDiagnostic] = []
    for node_ids in sorted(components):
        has_stage = any(node_id.startswith("stage:") for node_id in node_ids)
        has_task = any(node_id.startswith("task:") for node_id in node_ids)
        # Pure Stage cycles retain Phase 1B's exact diagnostics.  Task-only and
        # cross-layer cycles are both retained by this completion graph.
        if has_stage and not has_task:
            continue
        owner = owners[node_ids[0]]
        owner_stage_id = owner.data.get("stage_id")
        cycle_stage = (
            owner
            if owner.type == "PlanStage"
            else stages.get(owner_stage_id)
            if type(owner_stage_id) is str
            else None
        )
        diagnostics.append(
            _diagnostic(
                owner,
                ErrorCode.DEPENDENCY_CYCLE,
                "completion_dependency_cycle" if has_stage else "task_cycle",
                plan_id=cycle_stage.data.get("plan_id") if cycle_stage is not None else "",
                node_ids=node_ids,
            )
        )
    return diagnostics


def _contract_diagnostics(record: LoadedRecord, registry: Registry) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    mock_fields = ("mock_path", "mock_digest", "mock_contract_digest")
    present = tuple(field in record.data for field in mock_fields)
    if any(present) and not all(present):
        diagnostics.append(_diagnostic(record, ErrorCode.INVALID_RECORD, "incomplete_mock_binding"))
    if record.type == "HttpContract":
        method = record.data.get("method")
        route = record.data.get("route")
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} or not (
            type(route) is str and route.startswith("/")
        ):
            diagnostics.append(
                _diagnostic(record, ErrorCode.INVALID_RECORD, "invalid_http_contract")
            )
    if record.type == "FileContract":
        try:
            normalize_path_rule(record.data.get("path_rule"))
        except AsgsError:
            diagnostics.append(
                _diagnostic(record, ErrorCode.INVALID_RECORD, "invalid_file_contract_path")
            )
    if all(present):
        try:
            normalize_path_rule(record.data.get("mock_path"))
        except AsgsError:
            diagnostics.append(_diagnostic(record, ErrorCode.INVALID_RECORD, "invalid_mock_path"))
        for field in ("mock_digest", "mock_contract_digest"):
            digest = record.data.get(field)
            if type(digest) is not str or _DIGEST.fullmatch(digest) is None:
                diagnostics.append(
                    _diagnostic(
                        record,
                        ErrorCode.INVALID_RECORD,
                        "invalid_mock_digest",
                        field=field,
                    )
                )
        mock_contract_digest = record.data.get("mock_contract_digest")
        if (
            type(mock_contract_digest) is str
            and _DIGEST.fullmatch(mock_contract_digest) is not None
        ):
            try:
                current_digest = definition_digest(record, registry)
            except (TypeError, ValueError):
                diagnostics.append(
                    _diagnostic(record, ErrorCode.INVALID_RECORD, "invalid_contract_definition")
                )
            else:
                if mock_contract_digest != current_digest:
                    diagnostics.append(
                        _diagnostic(
                            record,
                            ErrorCode.INVALID_RECORD,
                            "mock_contract_digest_mismatch",
                        )
                    )
    return diagnostics


def _contract_mock_refresh_diagnostics(
    records: RecordSet,
    registry: Registry,
    contexts: Sequence[CoreMutationContext],
) -> list[RecordSetDiagnostic]:
    """Require a new artifact whenever a bound Contract definition changes.

    The three mock fields are deliberately excluded from a Contract's
    definition digest.  That prevents self-reference, but it also means a
    caller could otherwise change a Contract, recompute only
    ``mock_contract_digest``, and falsely retain an artifact built for the old
    definition.  Lifecycle transitions are the sole exception: their narrow
    command policy permits only status plus the recomputed binding digest.
    """
    diagnostics: list[RecordSetDiagnostic] = []
    for context in contexts:
        if context.operation != "update" or context.record_type not in CONTRACT_RECORD_TYPES:
            continue
        before = context.before_data
        after_record = records.by_id.get(context.record_id)
        if before is None or after_record is None:
            continue  # CoreMutationContext final-state validation owns this invariant.
        after = after_record.data
        if not all(field in before for field in _MOCK_BINDING_FIELDS) or not all(
            field in after for field in _MOCK_BINDING_FIELDS
        ):
            continue
        before_record = LoadedRecord(
            context.record_id,
            context.record_type,
            after_record.repo_path,
            before,
            b"",
        )
        try:
            definition_changed = definition_digest(before_record, registry) != definition_digest(
                after_record, registry
            )
        except (TypeError, ValueError):
            continue  # The normal RecordSet diagnostics report malformed definitions.
        if (
            definition_changed
            and context.command_name not in _CONTRACT_LIFECYCLE_COMMANDS
            and before.get("mock_digest") == after.get("mock_digest")
        ):
            diagnostics.append(
                _diagnostic(
                    after_record,
                    ErrorCode.INVALID_RECORD,
                    "mock_binding_not_refreshed",
                )
            )
    return diagnostics


def _case_criterion_diagnostics(
    case: LoadedRecord,
    records: Mapping[str, LoadedRecord],
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    allowed = (
        {"module_test", "measurement"}
        if case.type == "ModuleTestCase"
        else {"user_journey", "manual_inspection", "measurement"}
    )
    for criterion_reference in _sequence(case.data, "verifies_criterion_ids"):
        requirement_id, anchor = _reference_parts(criterion_reference)
        requirement = records.get(requirement_id)
        criterion = (
            _criterion(requirement, anchor)
            if requirement is not None and anchor is not None
            else None
        )
        if criterion is None:
            diagnostics.append(
                _diagnostic(
                    case,
                    ErrorCode.INVALID_REFERENCE,
                    "test_case_criterion_missing",
                    criterion_reference=criterion_reference,
                )
            )
        elif criterion.get("verification_method") not in allowed:
            diagnostics.append(
                _diagnostic(
                    case,
                    ErrorCode.INVALID_REFERENCE,
                    "criterion_verification_method_mismatch",
                    criterion_reference=criterion_reference,
                )
            )
    if case.type == "UserJourneyTestCase":
        steps = _sequence(case.data, "steps")
        if not steps:
            diagnostics.append(_diagnostic(case, ErrorCode.INVALID_RECORD, "journey_requires_step"))
        step_ids: set[str] = set()
        for index, step in enumerate(steps):
            mapping = _mapping(step)
            identifier = mapping.get("step_id") if mapping is not None else None
            if _ambiguous_id(identifier) or identifier in step_ids:
                diagnostics.append(
                    _diagnostic(
                        case,
                        ErrorCode.INVALID_RECORD,
                        "ambiguous_embedded_id",
                        field=f"steps[{index}]",
                    )
                )
            elif type(identifier) is str:
                step_ids.add(identifier)
            observable = any(
                _text(mapping.get(field)) if mapping is not None else False
                for field in (
                    "expected_ui_change",
                    "expected_backend_effect",
                    "real_resource_check",
                )
            )
            evidence = _sequence(mapping or {}, "required_evidence_kinds")
            if not observable and not evidence:
                diagnostics.append(
                    _diagnostic(
                        case,
                        ErrorCode.INVALID_RECORD,
                        "journey_step_not_observable",
                        step_id=identifier,
                    )
                )
    return diagnostics


def _binding_diagnostics(
    binding: LoadedRecord, records: Mapping[str, LoadedRecord]
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    if "binding_state" in binding.data:
        diagnostics.append(
            _diagnostic(binding, ErrorCode.INVALID_RECORD, "binding_state_persisted")
        )
    method = binding.data.get("test_method")
    paths = _sequence(binding.data, "paths")
    allowed_methods = {"manual", "script", "framework_test", "binary", "hybrid"}
    if method not in allowed_methods:
        diagnostics.append(_diagnostic(binding, ErrorCode.INVALID_RECORD, "invalid_test_method"))
    elif method != "manual" and not paths:
        diagnostics.append(_diagnostic(binding, ErrorCode.INVALID_RECORD, "binding_path_required"))
    for path in paths:
        try:
            normalize_path_rule(path)
        except AsgsError:
            diagnostics.append(
                _diagnostic(binding, ErrorCode.INVALID_RECORD, "invalid_binding_path")
            )
    target_id = binding.data.get("test_case_id")
    case = records.get(target_id) if type(target_id) is str else None
    covers = _sequence(binding.data, "covers_step_ids")
    if case is None or case.type not in TEST_CASE_RECORD_TYPES:
        diagnostics.append(
            _diagnostic(
                binding,
                ErrorCode.INVALID_REFERENCE,
                "binding_test_case_missing",
                test_case_id=target_id,
            )
        )
        return diagnostics
    if case.type == "ModuleTestCase" and covers:
        diagnostics.append(
            _diagnostic(binding, ErrorCode.INVALID_RECORD, "module_binding_covers_steps")
        )
    if case.type == "UserJourneyTestCase":
        step_ids: set[object] = set()
        for step in _sequence(case.data, "steps"):
            mapping = _mapping(step)
            if mapping is not None:
                step_ids.add(mapping.get("step_id"))
        seen: set[str] = set()
        for reference in covers:
            target, anchor = _reference_parts(reference)
            if target != case.record_id or anchor is None or anchor not in step_ids:
                diagnostics.append(
                    _diagnostic(
                        binding,
                        ErrorCode.INVALID_REFERENCE,
                        "binding_step_coverage_missing",
                        step_reference=reference,
                    )
                )
            elif reference in seen:
                diagnostics.append(
                    _diagnostic(
                        binding, ErrorCode.INVALID_RECORD, "duplicate_binding_step_coverage"
                    )
                )
            elif type(reference) is str:
                seen.add(reference)
    return diagnostics


def _path_diagnostics(
    records: Iterable[LoadedRecord], registry: Registry
) -> list[RecordSetDiagnostic]:
    diagnostics: list[RecordSetDiagnostic] = []
    for record in records:
        try:
            validate_record_repo_path(record, registry)
        except AsgsError as error:
            details = error.details if isinstance(error.details, Mapping) else {}
            diagnostics.append(
                RecordSetDiagnostic(error.code, str(error), details, record.repo_path)
            )
    return diagnostics


def _diagnostic_sort_key(item: RecordSetDiagnostic) -> tuple[str, str, str, str, str]:
    return (
        item.repo_path,
        item.field_path,
        item.target,
        item.code.value,
        str(item.details.get("reason", "")),
    )


def diagnose_core_record_set(
    records: RecordSet, registry: Registry
) -> tuple[RecordSetDiagnostic, ...]:
    """Return core-only semantic diagnostics without making legacy projects unreadable."""
    if not is_core_registry(registry):
        return ()
    diagnostics = _path_diagnostics(records.by_id.values(), registry)
    for record in sorted(records.by_id.values(), key=lambda item: (item.repo_path, item.record_id)):
        if record.type not in registry.record_types:
            continue
        diagnostics.extend(_ids_and_requirement_shape(record))
        diagnostics.extend(_status_diagnostics(record))
        if record.type == "Plan":
            diagnostics.extend(_plan_diagnostics(record, records.by_id))
        if record.type in CONTRACT_RECORD_TYPES:
            diagnostics.extend(_contract_diagnostics(record, registry))
        if record.type in TEST_CASE_RECORD_TYPES:
            diagnostics.extend(_case_criterion_diagnostics(record, records.by_id))
        if record.type == "TestBinding":
            diagnostics.extend(_binding_diagnostics(record, records.by_id))
        if record.type == "PlanStage":
            diagnostics.extend(_stage_parent_diagnostics(record, records.by_id))
            diagnostics.extend(
                _profile_reference_diagnostics(
                    record, "default_agent_profile", records.by_id, registry
                )
            )
            diagnostics.extend(
                _profile_reference_diagnostics(
                    record, "coordinator_profile", records.by_id, registry
                )
            )
        if record.type == "Task":
            diagnostics.extend(_task_diagnostics(record, records.by_id, registry))
    diagnostics.extend(_stage_count_and_ordinal_diagnostics(records.by_id))
    diagnostics.extend(_stage_graph_diagnostics(records.by_id))
    diagnostics.extend(_completion_dependency_diagnostics(records.by_id))
    return tuple(sorted(diagnostics, key=_diagnostic_sort_key))


def _validation_priority(item: RecordSetDiagnostic) -> int:
    if item.code is ErrorCode.RECORD_PATH_MISMATCH:
        return 0
    if item.code is ErrorCode.DEPENDENCY_CROSS_PLAN:
        return 1
    if item.code is ErrorCode.DEPENDENCY_CYCLE:
        return 2
    if item.code is ErrorCode.INVALID_REFERENCE:
        return 3
    return 4


def _plan_ids_for_context(records: RecordSet, context: CoreMutationContext) -> set[str]:
    """Resolve the final/previous parent Plan IDs relevant to one mutation."""
    if context.record_type == "Plan":
        return {context.record_id}
    plan_ids: set[str] = set()
    for data in (context.before_data, context.after_data):
        if data is None:
            continue
        if context.record_type == "PlanStage":
            plan_id = data.get("plan_id")
            if type(plan_id) is str:
                plan_ids.add(plan_id)
        elif context.record_type == "Task":
            stage_id = data.get("stage_id")
            stage = records.by_id.get(stage_id) if type(stage_id) is str else None
            if stage is not None:
                plan_id = stage.data.get("plan_id")
                if type(plan_id) is str:
                    plan_ids.add(plan_id)
    return plan_ids


def _requirement_ids_for_plans(records: RecordSet, plan_ids: Iterable[str]) -> set[str]:
    requirement_ids: set[str] = set()
    for plan_id in plan_ids:
        plan = records.by_id.get(plan_id)
        if plan is None or plan.type != "Plan":
            continue
        requirement_ids.update(
            requirement_id
            for requirement_id in _sequence(plan.data, "requirement_ids")
            if type(requirement_id) is str
        )
    return requirement_ids


def _plans_referencing_requirements(records: RecordSet, requirement_ids: Iterable[str]) -> set[str]:
    requested = frozenset(requirement_ids)
    if not requested:
        return set()
    return {
        plan.record_id
        for plan in records.by_id.values()
        if plan.type == "Plan"
        and any(
            requirement_id in requested
            for requirement_id in _sequence(plan.data, "requirement_ids")
        )
    }


def _context_field_value_changed(context: CoreMutationContext, field: str) -> bool:
    """Compare actual record data, not the declared operation field list.

    ``CoreMutationContext.changed_fields`` intentionally includes declared
    no-op fields so generic mutation policy cannot be bypassed by a forged
    provenance declaration.  Cross-record impact is different: it must only
    follow semantic before/after changes, otherwise a no-op Set would revive
    unrelated historic diagnostics.
    """
    if context.operation == "create":
        return context.after_data is not None and field in context.after_data
    if context.operation != "update":
        return False
    before = context.before_data or {}
    after = context.after_data or {}
    return not _strict_value_equal(
        before.get(field, _CONTEXT_FIELD_MISSING),
        after.get(field, _CONTEXT_FIELD_MISSING),
    )


def _normalized_path_field(
    data: Mapping[str, object] | None, field: str
) -> frozenset[object] | None:
    if data is None:
        return frozenset()
    try:
        return frozenset(normalize_path_rule(value) for value in _sequence(data, field))
    except AsgsError:
        return None


def _path_field_semantically_changed(context: CoreMutationContext, field: str) -> bool:
    if not _context_field_value_changed(context, field):
        return False
    before = _normalized_path_field(context.before_data, field)
    after = _normalized_path_field(context.after_data, field)
    # If both declarations normalize successfully, list ordering and duplicate
    # textual spelling do not change scope.  Broken syntax remains
    # conservative when its raw content changed; the direct owner diagnostic
    # still has priority in that case.
    return before is None or after is None or before != after


def _normalized_reference_id_set(
    data: Mapping[str, object] | None, field: str
) -> frozenset[str] | None:
    values = _sequence(data or {}, field)
    if any(type(value) is not str for value in values):
        return None
    return frozenset(value for value in values if type(value) is str)


def _plan_requirement_ids_changed(context: CoreMutationContext) -> bool:
    if context.record_type != "Plan" or not _context_field_value_changed(
        context, "requirement_ids"
    ):
        return False
    before = _normalized_reference_id_set(context.before_data, "requirement_ids")
    after = _normalized_reference_id_set(context.after_data, "requirement_ids")
    return before is None or after is None or before != after


def _validate_contexts_against_final_record_set(
    records: RecordSet, contexts: Sequence[CoreMutationContext]
) -> None:
    """Ensure public mutation provenance cannot describe a different final state."""
    seen_record_ids: set[str] = set()
    for context in contexts:
        if context.record_id in seen_record_ids:
            raise AsgsError(
                ErrorCode.INVALID_RECORD,
                "ASGS core-record mutation contexts must have unique record IDs.",
                details={
                    "record_id": context.record_id,
                    "reason": "duplicate_mutation_context_record_id",
                },
            )
        seen_record_ids.add(context.record_id)
        final_record = records.by_id.get(context.record_id)
        if context.operation == "delete":
            matches = final_record is None
        else:
            matches = (
                final_record is not None
                and final_record.record_id == context.record_id
                and final_record.type == context.record_type
                and context.after_data is not None
                and _strict_value_equal(final_record.data, context.after_data)
            )
        if not matches:
            raise AsgsError(
                ErrorCode.INVALID_RECORD,
                "ASGS core-record mutation context does not match the final RecordSet.",
                details={
                    "record_id": context.record_id,
                    "reason": "mutation_context_final_state_mismatch",
                },
            )


def _diagnostic_record_id(item: RecordSetDiagnostic, records: RecordSet) -> str | None:
    record_id = item.details.get("record_id")
    if type(record_id) is str:
        return record_id
    return next(
        (
            record.record_id
            for record in records.by_id.values()
            if record.repo_path == item.repo_path
        ),
        None,
    )


def _diagnostic_signature_value(value: object) -> object:
    """Build a hashable, type-strict value for before/final diagnostic diffing."""
    if isinstance(value, Mapping):
        return (
            "mapping",
            tuple((key, _diagnostic_signature_value(item)) for key, item in sorted(value.items())),
        )
    if isinstance(value, (list, tuple)):
        return ("sequence", tuple(_diagnostic_signature_value(item) for item in value))
    if isinstance(value, (set, frozenset)):
        return (
            "set",
            tuple(sorted((_diagnostic_signature_value(item) for item in value), key=repr)),
        )
    if value is None or type(value) in {bool, int, float, str}:
        return (type(value).__qualname__, value)
    return (type(value).__qualname__, repr(value))


def _semantic_scope_path_signature(value: object) -> object:
    """Use path-rule algebra rather than source spelling for diagnostic diffing."""
    try:
        normalized = normalize_path_rule(value)
    except AsgsError:
        return value
    return (normalized.kind, normalized.value)


def _planned_change_semantic_signature(change: Mapping[str, object]) -> object:
    """Normalize path algebra while retaining every other Task business field."""
    normalized = dict(change)
    for field in ("target_paths", "source_paths", "destination_paths"):
        if field in normalized:
            normalized[field] = tuple(
                _semantic_scope_path_signature(value) for value in _sequence(change, field)
            )
    for field in ("from_path", "to_path"):
        if field in normalized:
            normalized[field] = _semantic_scope_path_signature(change.get(field))
    restrictions: list[object] = []
    for restriction in _sequence(change, "must_not_change"):
        mapping = _mapping(restriction)
        if mapping is None:
            restrictions.append(restriction)
            continue
        normalized_restriction = dict(mapping)
        if mapping.get("kind") == "path" and "path_rule" in mapping:
            normalized_restriction["path_rule"] = _semantic_scope_path_signature(
                mapping["path_rule"]
            )
        restrictions.append(normalized_restriction)
    if "must_not_change" in normalized:
        normalized["must_not_change"] = tuple(restrictions)
    return _diagnostic_signature_value(normalized)


def _diagnostic_planned_change_signature(
    item: RecordSetDiagnostic, records: RecordSet
) -> object | None:
    index = item.details.get("planned_change_index")
    record_id = _diagnostic_record_id(item, records)
    task = records.by_id.get(record_id) if record_id is not None else None
    if task is None or task.type != "Task" or type(index) is not int or index < 0:
        return None
    changes = _sequence(task.data, "planned_changes")
    if index >= len(changes):
        return None
    change = _mapping(changes[index])
    return _planned_change_semantic_signature(change) if change is not None else None


def _planned_change_relative_field_path(value: object) -> object:
    if type(value) is not str:
        return value
    match = _PLANNED_CHANGE_FIELD_PATH.fullmatch(value)
    if match is None:
        return value
    return match.group(2) or ""


def _diagnostic_signature(item: RecordSetDiagnostic, records: RecordSet) -> tuple[object, ...]:
    details = dict(item.details)
    reason = details.get("reason")
    planned_change = _diagnostic_planned_change_signature(item, records)
    if planned_change is not None:
        # The index locates the occurrence in its source RecordSet but is not
        # semantic identity: a list reordering retains the same unsafe action,
        # whereas changing any business field of that action must be rechecked.
        details.pop("planned_change_index", None)
        if "field" in details:
            details["field"] = _planned_change_relative_field_path(details["field"])
        details["planned_change"] = planned_change
    if reason in {"task_path_outside_plan_scope", "task_path_intersects_protected_scope"}:
        for field in ("path", "scope_path_rule"):
            if field in details:
                details[field] = _semantic_scope_path_signature(details[field])
        if details.get("scope_source") == "requirement_protection":
            # ``rule_id`` identifies the embedded provenance item for users,
            # but changing it alone does not alter the protected path
            # relationship.  Keep it in the emitted diagnostic while
            # excluding it from before/final equivalence so an old Task
            # conflict is not revived by a metadata-only rename.
            details.pop("source_rule_id", None)
    return (
        item.code.value,
        item.message,
        item.repo_path,
        item.field_path,
        item.target,
        _diagnostic_signature_value(details),
    )


def _synthetic_before_record(context: CoreMutationContext) -> LoadedRecord:
    """Supply a deleted record to a diagnostic-only before-state reconstruction."""
    before = context.before_data
    if before is None:  # pragma: no cover - CoreMutationContext enforces operation shape.
        raise TypeError("a non-create context requires before data")
    try:
        repo_path = canonical_record_repo_path(
            ".agent-state", context.record_type, context.record_id, before
        )
    except (AsgsError, TypeError, ValueError):
        repo_path = f".agent-state/records/.before/{context.record_id}.yaml"
    return LoadedRecord(context.record_id, context.record_type, repo_path, before, b"")


def _before_record_set(records: RecordSet, contexts: Sequence[CoreMutationContext]) -> RecordSet:
    """Rebuild the one shared pre-mutation record set from trusted contexts.

    Every production bundle first plans all candidates from one opened snapshot,
    so replacing each final record with its documented ``before_data`` recreates
    the same semantic state that existed before the atomic command.  We compare
    diagnostics instead of trying to guess every downstream graph edge by hand.
    """
    before_records = dict(records.by_id)
    for context in contexts:
        if context.operation == "create":
            before_records.pop(context.record_id, None)
            continue
        current = before_records.get(context.record_id)
        if current is None:
            before_records[context.record_id] = _synthetic_before_record(context)
            continue
        before = context.before_data
        if before is None:  # pragma: no cover - CoreMutationContext enforces operation shape.
            raise TypeError("a non-create context requires before data")
        before_records[context.record_id] = LoadedRecord(
            context.record_id,
            context.record_type,
            current.repo_path,
            before,
            current.raw_bytes,
        )
    return RecordSet(before_records)


def _plan_ids_for_record(records: RecordSet, record: LoadedRecord) -> set[str]:
    if record.type == "Plan":
        return {record.record_id}
    if record.type == "PlanStage":
        plan_id = record.data.get("plan_id")
        return {plan_id} if type(plan_id) is str else set()
    if record.type == "Task":
        stage_id = record.data.get("stage_id")
        stage = records.by_id.get(stage_id) if type(stage_id) is str else None
        plan_id = stage.data.get("plan_id") if stage is not None else None
        return {plan_id} if type(plan_id) is str else set()
    return set()


def _conservative_affected_record_ids(
    records: RecordSet, registry: Registry, changed_record_ids: Iterable[str]
) -> set[str]:
    """Preserve the old broad behavior only when field provenance is absent."""
    affected = set(changed_record_ids)
    plan_ids: set[str] = set()
    requirement_ids: set[str] = set()
    for record_id in affected:
        record = records.by_id.get(record_id)
        if record is None:
            continue
        plan_ids.update(_plan_ids_for_record(records, record))
        if record.type == "Requirement":
            requirement_ids.add(record_id)
    plan_ids.update(_plans_referencing_requirements(records, requirement_ids))
    for record in records.by_id.values():
        if record.type == "Plan" and record.record_id in plan_ids:
            affected.add(record.record_id)
        elif record.type == "PlanStage" and record.data.get("plan_id") in plan_ids:
            affected.add(record.record_id)
        elif record.type == "Task" and _plan_ids_for_record(records, record) & plan_ids:
            affected.add(record.record_id)
    reference_target_ids = frozenset(affected)
    if not reference_target_ids:
        return affected
    # A provider can be absent from the final set or survive under an
    # incompatible type.  Both situations are a deletion from the viewpoint
    # of a typed consumer.  Walk the active Registry's typed references in
    # surviving records for every changed ID instead of hard-coding only
    # Requirement ownership.
    for record in records.by_id.values():
        record_type = registry.record_types.get(record.type)
        if record_type is None:
            continue
        try:
            occurrences = iter_reference_occurrences(
                record.data,
                record_type,
                registry,
                metadata=parse_record_metadata(record.data),
            )
        except (AsgsError, TypeError, ValueError):
            continue
        if any(occurrence.target_id in reference_target_ids for occurrence in occurrences):
            affected.add(record.record_id)
    return affected


def _scope_prerequisite_record_ids(
    records: RecordSet, contexts: Sequence[CoreMutationContext]
) -> tuple[frozenset[str], frozenset[str]]:
    """Return only parent scopes a real Task/Plan scope change must be able to parse."""
    plan_ids: set[str] = set()
    requirement_ids: set[str] = set()
    for context in contexts:
        context_plan_ids = _plan_ids_for_context(records, context)
        needs_scope_prerequisites = (
            context.record_type == "Task"
            and _context_field_value_changed(context, "planned_changes")
        ) or (
            context.record_type == "Plan"
            and (
                _path_field_semantically_changed(context, "included_paths")
                or _path_field_semantically_changed(context, "excluded_paths")
                or _plan_requirement_ids_changed(context)
            )
        )
        if not needs_scope_prerequisites:
            continue
        plan_ids.update(context_plan_ids)
        requirement_ids.update(_requirement_ids_for_plans(records, context_plan_ids))
    return frozenset(plan_ids), frozenset(requirement_ids)


def _is_scope_prerequisite_diagnostic(
    item: RecordSetDiagnostic,
    records: RecordSet,
    *,
    plan_ids: frozenset[str],
    requirement_ids: frozenset[str],
) -> bool:
    record_id = _diagnostic_record_id(item, records)
    reason = item.details.get("reason")
    return (record_id in plan_ids and reason in _PLAN_SCOPE_PREREQUISITE_REASONS) or (
        record_id in requirement_ids and reason == "invalid_path_rule"
    )


def _is_stale_consumer_diagnostic(
    item: RecordSetDiagnostic,
    contexts: Sequence[CoreMutationContext],
    fallback_changed_record_ids: frozenset[str],
) -> bool:
    """Keep provider evolution from retroactively invalidating old consumers."""
    reason = item.details.get("reason")
    if reason not in _STALE_REASONS:
        return True
    record_id = item.details.get("record_id")
    if type(record_id) is not str:
        return False
    if reason in {"stale_profile_reference", "stale_contract_reference"}:
        return (
            any(
                context.record_id == record_id and context.operation in {"create", "update"}
                for context in contexts
            )
            or record_id in fallback_changed_record_ids
        )
    if reason == "retired_requirement_reference":
        requirement_id = item.details.get("requirement_id")
        field = "requirement_ids"
    else:
        requirement_id = item.details.get("criterion_reference")
        field = "verifies_criterion_ids"
    for context in contexts:
        if context.record_id != record_id:
            continue
        if context.operation == "create":
            return requirement_id in _sequence(context.after_data or {}, field)
        if context.operation == "update":
            before = _sequence(context.before_data or {}, field)
            after = _sequence(context.after_data or {}, field)
            return requirement_id in after and requirement_id not in before
    return record_id in fallback_changed_record_ids


def _dependency_inputs_error(
    context: CoreMutationContext,
    reason: str,
    details: Mapping[str, object],
) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "StageResult dependency_inputs violate the frozen-input shape.",
        details={"record_id": context.record_id, "reason": reason, **details},
    )


def validate_dependency_inputs(
    contexts: Sequence[CoreMutationContext],
    final_records: "RecordSet",
) -> None:
    """Enforce the §2.3 ⑤ shape of ``StageResult.dependency_inputs``.

    Lazy, like the other bundle validators: only contexts whose create data
    carries the field are checked, so an ordinary completion without frozen
    inputs is untouched.  Every entry must name exactly one discriminator —
    this phase only the stage form ``dependency_stage_id`` (a
    ``dependency_task_id`` task discriminator is rejected; the check is
    written to keep the two-form union pure for the future Task-level slice)
    — with a ``source`` of ``result`` or ``mock`` and the exact fields of
    that source: ``result`` only ``result_id``, ``mock`` always
    ``mock_digest`` (``contract_digest`` optional).  For a StageResult the
    entries must name every direct dependency of its Stage exactly once —
    no more, no fewer, no duplicates — matching the freeze at extreme
    activation, so a hand-forged result cannot diverge from the frozen
    assignment.
    """
    for context in contexts:
        after = context.after_data
        if context.operation != "create" or after is None or "dependency_inputs" not in after:
            continue
        entries = after.get("dependency_inputs")
        if not isinstance(entries, (list, tuple)):
            raise _dependency_inputs_error(
                context,
                "dependency_inputs_malformed",
                {"field": "dependency_inputs", "type": type(entries).__name__},
            )
        seen: dict[str, int] = {}
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise _dependency_inputs_error(
                    context,
                    "dependency_inputs_malformed",
                    {"entry_type": type(entry).__name__},
                )
            if "dependency_task_id" in entry:
                raise _dependency_inputs_error(
                    context,
                    "dependency_inputs_discriminator",
                    {"dependency_task_id": entry.get("dependency_task_id")},
                )
            dependency_stage_id = entry.get("dependency_stage_id")
            if type(dependency_stage_id) is not str or not dependency_stage_id:
                raise _dependency_inputs_error(
                    context,
                    "dependency_inputs_discriminator",
                    {"entry": entry},
                )
            source = entry.get("source")
            if source == "result":
                result_id = entry.get("result_id")
                if type(result_id) is not str or not result_id:
                    raise _dependency_inputs_error(
                        context,
                        "dependency_inputs_source_shape",
                        {"dependency_stage_id": dependency_stage_id, "source": source},
                    )
                if "mock_digest" in entry or "contract_digest" in entry:
                    raise _dependency_inputs_error(
                        context,
                        "dependency_inputs_source_shape",
                        {"dependency_stage_id": dependency_stage_id, "source": source},
                    )
            elif source == "mock":
                mock_digest = entry.get("mock_digest")
                if type(mock_digest) is not str or not mock_digest:
                    raise _dependency_inputs_error(
                        context,
                        "dependency_inputs_source_shape",
                        {"dependency_stage_id": dependency_stage_id, "source": source},
                    )
                if "result_id" in entry:
                    raise _dependency_inputs_error(
                        context,
                        "dependency_inputs_source_shape",
                        {"dependency_stage_id": dependency_stage_id, "source": source},
                    )
                contract_digest = entry.get("contract_digest")
                if contract_digest is not None and type(contract_digest) is not str:
                    raise _dependency_inputs_error(
                        context,
                        "dependency_inputs_source_shape",
                        {"dependency_stage_id": dependency_stage_id, "source": source},
                    )
            else:
                raise _dependency_inputs_error(
                    context,
                    "dependency_inputs_source_shape",
                    {"dependency_stage_id": dependency_stage_id, "source": source},
                )
            seen[dependency_stage_id] = seen.get(dependency_stage_id, 0) + 1
        if context.record_type != "StageResult":
            continue
        stage_id = after.get("stage_id")
        if type(stage_id) is not str:
            continue
        stage = final_records.by_id.get(stage_id)
        if stage is None or stage.type != "PlanStage":
            continue
        declared = tuple(
            dependency_stage_id
            for dependency_stage_id in _sequence(stage.data, "depends_on_stage_ids")
            if type(dependency_stage_id) is str
        )
        expected = {dependency_stage_id: 1 for dependency_stage_id in declared}
        if seen != expected:
            raise _dependency_inputs_error(
                context,
                "dependency_inputs_exactly_once",
                {
                    "stage_id": stage_id,
                    "declared": list(declared),
                    "entries": [dict(entry) for entry in entries if isinstance(entry, Mapping)],
                },
            )


def validate_core_final_record_set(
    records: RecordSet,
    registry: Registry,
    *,
    contexts: tuple[CoreMutationContext, ...] = (),
    changed_record_ids: frozenset[str] = frozenset(),
) -> None:
    """Reject final-state core errors using the actual mutation provenance.

    ``changed_record_ids`` remains a diagnostic/test convenience.  Production
    callers pass ``contexts`` so a provider edit cannot be mistaken for a
    consumer newly introducing a retired/stale dependency.
    """
    if not is_core_registry(registry):
        return
    _validate_contexts_against_final_record_set(records, contexts)
    validate_core_generic_mutation_contexts(contexts, registry)
    validate_plan_structure_bundle_contexts(contexts, records)
    validate_completion_bundle_contexts(contexts, records)
    validate_cancellation_bundle_contexts(contexts, records)
    validate_exec_traj_dump_bundle_contexts(contexts, records)
    validate_exec_traj_undo_bundle_contexts(contexts, records)
    validate_frontier_activation_contexts(contexts, records)
    validate_dependency_inputs(contexts, records)
    diagnostics = [
        *diagnose_core_record_set(records, registry),
        *_contract_mock_refresh_diagnostics(records, registry, contexts),
    ]
    context_record_ids = {context.record_id for context in contexts}
    fallback_changed_record_ids = frozenset(changed_record_ids - context_record_ids)
    conservative_record_ids = _conservative_affected_record_ids(
        records, registry, fallback_changed_record_ids
    )
    before_records = _before_record_set(records, contexts) if contexts else None
    baseline_signature_counts = (
        Counter(
            _diagnostic_signature(item, before_records)
            for item in diagnose_core_record_set(before_records, registry)
        )
        if before_records is not None
        else Counter()
    )
    introduced_signature_counts = (
        Counter(_diagnostic_signature(item, records) for item in diagnostics)
        - baseline_signature_counts
    )
    prerequisite_plan_ids, prerequisite_requirement_ids = _scope_prerequisite_record_ids(
        records, contexts
    )
    blocking: list[RecordSetDiagnostic] = []
    for item in diagnostics:
        signature = _diagnostic_signature(item, records)
        introduced_by_diff = bool(contexts) and introduced_signature_counts[signature] > 0
        if introduced_by_diff:
            introduced_signature_counts[signature] -= 1
        if (
            item.details.get("reason") not in _STALE_REASONS
            or _is_stale_consumer_diagnostic(item, contexts, fallback_changed_record_ids)
        ) and (
            introduced_by_diff
            or _is_scope_prerequisite_diagnostic(
                item,
                records,
                plan_ids=prerequisite_plan_ids,
                requirement_ids=prerequisite_requirement_ids,
            )
            or _diagnostic_record_id(item, records) in conservative_record_ids
        ):
            blocking.append(item)
    if not blocking:
        return
    selected = min(
        blocking, key=lambda item: (_validation_priority(item), _diagnostic_sort_key(item))
    )
    raise AsgsError(selected.code, selected.message, details=dict(selected.details))


def validate_core_generic_mutation_contexts(
    contexts: Sequence[CoreMutationContext],
    registry: Registry,
) -> None:
    """Apply the generic CRUD boundary before reference/shape error selection.

    The command layer invokes this before its normal reference validators, so
    a reserved lifecycle operation cannot be masked by an unrelated final-set
    problem.  ``validate_core_final_record_set`` calls it too for direct users
    of the after-state validator.
    """
    if not is_core_registry(registry):
        return
    validate_lifecycle_bundle_contexts(contexts)
    for context in contexts:
        validate_generic_mutation(
            operation=context.operation,
            record_id=context.record_id,
            record_type=context.record_type,
            before=context.before_data,
            after=context.after_data,
            changed_fields=context.changed_fields,
            explicit_embedded_removals=context.explicit_embedded_removals,
            command_name=context.command_name,
        )


__all__ = [
    "diagnose_core_record_set",
    "validate_core_final_record_set",
    "validate_core_generic_mutation_contexts",
    "validate_dependency_inputs",
]
