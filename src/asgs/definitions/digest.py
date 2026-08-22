"""Canonical semantic hashes for strict core-record definitions.

The transaction layer's ``semantic_hash`` intentionally preserves the exact
JSON values it receives.  Definition digests have a different contract: all
strings are Unicode-NFC normalized, selected list fields are semantic sets,
and each record type has an explicit projection.  Keeping that policy here
gives Approval, exact references, and later runtime checks one source of
truth instead of several nearly-identical field lists.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
import unicodedata

from asgs.core_records.models import CONTRACT_RECORD_TYPES, TEST_CASE_RECORD_TYPES, is_core_registry
from asgs.core_records.path_rules import normalize_path_rule
from asgs.paths import normalize_repo_path
from asgs.records import LoadedRecord, RecordSet, effective_revision
from asgs.schema.models import FieldSpec, FieldType, Registry
from asgs.transactions.hashing import blob_hash


_COMMON_EXCLUDED_FIELDS = frozenset({"id", "type"})
_CONTRACT_MOCK_FIELDS = frozenset({"mock_path", "mock_digest", "mock_contract_digest"})
_EXCLUDED_FIELDS: dict[str, frozenset[str]] = {
    "Requirement": frozenset(),
    "Plan": frozenset({"execution_status"}),
    "PlanStage": frozenset({"status", "blocked_reason", "rework_reason"}),
    # ``exec_traj`` is a weak execution credential, not part of the static
    # definition identity: a dump must never change the Task digest that
    # approvals and exact references pin.
    "Task": frozenset({"status", "blocked_reason", "rework_reason", "exec_traj"}),
    "AgentBootstrapProfile": frozenset(),
    **{record_type: _CONTRACT_MOCK_FIELDS for record_type in CONTRACT_RECORD_TYPES},
    "ModuleTestCase": frozenset(),
    "UserJourneyTestCase": frozenset(),
    "TestBinding": frozenset(),
}
_INCLUDED_FIELDS: dict[str, tuple[str, ...]] = {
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
_PATH_RULE_FIELD_NAMES = frozenset(
    {
        "included_paths",
        "excluded_paths",
        "target_paths",
        "source_paths",
        "destination_paths",
        "from_path",
        "to_path",
        "path_rule",
        "paths",
    }
)
_REPO_PATH_FIELD_NAMES = frozenset({"context_paths", "specification_path"})
_STAGE_FALSE_DEFAULT = "speculative_start_forbidden"


def _canonical_json_bytes(value: object) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as error:  # pragma: no cover - normalized callers cover this.
        raise ValueError("definition value cannot be canonically serialized") from error


def _normalize_text(value: object) -> str:
    if type(value) is not str:
        raise TypeError("definition strings must be strings")
    return unicodedata.normalize("NFC", value)


def _path_rule_value(value: object) -> dict[str, str]:
    rule = normalize_path_rule(_normalize_text(value))
    return {"kind": rule.kind, "value": rule.value}


def _repo_path_value(value: object) -> str:
    return unicodedata.normalize("NFC", normalize_repo_path(_normalize_text(value)))


def _generic_json_value(value: object, active_ids: set[int]) -> object:
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is str:
        return _normalize_text(value)
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("definition numbers must be finite")
        return value
    if not isinstance(value, Mapping) and type(value) not in (list, tuple):
        raise TypeError("definition values must be JSON-compatible")
    value_id = id(value)
    if value_id in active_ids:
        raise ValueError("definition values must be acyclic")
    active_ids.add(value_id)
    try:
        if isinstance(value, Mapping):
            result: dict[str, object] = {}
            for raw_key, item in value.items():
                key = _normalize_text(raw_key)
                if key in result:
                    raise ValueError("definition mapping keys collide after NFC normalization")
                result[key] = _generic_json_value(item, active_ids)
            return result
        if not isinstance(value, (list, tuple)):  # The guard above narrows only at runtime.
            raise TypeError("definition values must be JSON-compatible")
        return [_generic_json_value(item, active_ids) for item in value]
    finally:
        active_ids.remove(value_id)


def _declared_item_type(declaration: FieldSpec | FieldType, registry: Registry) -> FieldType:
    if declaration.item_type is None:
        raise ValueError("definition list is missing an item type")
    item_type = registry.field_types.get(declaration.item_type)
    if type(item_type) is not FieldType:
        raise ValueError("definition list item type is unknown")
    return item_type


def _sort_unique(values: Sequence[object]) -> list[object]:
    ordered: dict[bytes, object] = {}
    for value in values:
        ordered.setdefault(_canonical_json_bytes(value), value)
    return [ordered[key] for key in sorted(ordered)]


def _normalize_declared_value(
    value: object,
    declaration: FieldSpec | FieldType,
    registry: Registry,
    *,
    field_name: str,
    active_ids: set[int],
) -> object:
    kind = declaration.kind
    if kind == "string":
        if field_name in _PATH_RULE_FIELD_NAMES:
            return _path_rule_value(value)
        if field_name in _REPO_PATH_FIELD_NAMES:
            return _repo_path_value(value)
        return _normalize_text(value)
    if kind == "enum" or kind == "reference":
        return _normalize_text(value)
    if kind == "boolean":
        if type(value) is not bool:
            raise TypeError("definition booleans must be booleans")
        return value
    if kind == "integer":
        if type(value) is not int:
            raise TypeError("definition integers must be integers")
        return value
    if kind in {"float", "number"}:
        if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
            raise TypeError("definition numbers must be finite")
        return value
    if kind == "annotations":
        return _generic_json_value(value, active_ids)
    if kind == "list":
        if not isinstance(value, (list, tuple)):
            raise TypeError("definition lists must be sequences")
        value_id = id(value)
        if value_id in active_ids:
            raise ValueError("definition values must be acyclic")
        active_ids.add(value_id)
        try:
            item_type = _declared_item_type(declaration, registry)
            values = [
                _normalize_declared_value(
                    item,
                    item_type,
                    registry,
                    field_name=field_name,
                    active_ids=active_ids,
                )
                for item in value
            ]
        finally:
            active_ids.remove(value_id)
        reference_items = item_type.kind == "reference"
        if declaration.unique_items or reference_items or field_name == "depends_on_stage_ids":
            return _sort_unique(values)
        return values
    if kind == "object":
        if declaration.object_type is None or not isinstance(value, Mapping):
            raise TypeError("definition object fields require declared mappings")
        object_type = registry.object_types.get(declaration.object_type)
        if object_type is None:
            raise ValueError("definition object type is unknown")
        return _normalize_structured_mapping(
            value,
            object_type.required,
            object_type.optional,
            registry,
            active_ids,
        )
    if kind == "tagged_union":
        if declaration.union_type is None or not isinstance(value, Mapping):
            raise TypeError("definition unions require declared mappings")
        union = registry.tagged_unions.get(declaration.union_type)
        if union is None:
            raise ValueError("definition union type is unknown")
        discriminator = value.get(union.discriminator)
        if type(discriminator) is not str:
            raise TypeError("definition union discriminator must be a string")
        variant = union.variants.get(discriminator)
        if variant is None:
            raise ValueError("definition union variant is unknown")
        return _normalize_structured_mapping(
            value,
            variant.required,
            variant.optional,
            registry,
            active_ids,
        )
    raise ValueError("definition field kind is unsupported")


def _normalize_structured_mapping(
    value: Mapping[str, object],
    required: Sequence[str],
    optional: Sequence[str],
    registry: Registry,
    active_ids: set[int],
) -> dict[str, object]:
    value_id = id(value)
    if value_id in active_ids:
        raise ValueError("definition values must be acyclic")
    active_ids.add(value_id)
    try:
        allowed = set(required) | set(optional)
        if set(value) - allowed or set(required) - set(value):
            raise ValueError("definition object shape is incomplete")
        result: dict[str, object] = {}
        for field in (*required, *optional):
            if field not in value:
                continue
            declaration = registry.fields.get(field)
            if type(declaration) is not FieldSpec:
                raise ValueError("definition field declaration is missing")
            result[field] = _normalize_declared_value(
                value[field],
                declaration,
                registry,
                field_name=field,
                active_ids=active_ids,
            )
        return result
    finally:
        active_ids.remove(value_id)


def _verify_projection_contract(record: LoadedRecord, registry: Registry) -> tuple[str, ...]:
    if type(record) is not LoadedRecord:
        raise TypeError("definition digest requires an exact LoadedRecord")
    if not is_core_registry(registry):
        raise ValueError("definition digests require the installed core Registry")
    fields = _INCLUDED_FIELDS.get(record.type)
    if fields is None:
        raise ValueError("record type does not have a definition digest")
    declaration = registry.record_types.get(record.type)
    if declaration is None:
        raise ValueError("record type is not declared by the Registry")
    if record.data.get("id") != record.record_id or record.data.get("type") != record.type:
        raise ValueError("loaded record data does not match its identity")
    declared = set(declaration.required) | set(declaration.optional)
    expected = _COMMON_EXCLUDED_FIELDS | set(fields) | _EXCLUDED_FIELDS[record.type]
    if declared != expected:
        raise ValueError("definition projection must classify every declared record field")
    if set(record.data) - (declared | {"_meta"}) or set(declaration.required) - set(record.data):
        raise ValueError("definition record shape is incomplete")
    return fields


def _definition_payload(record: LoadedRecord, registry: Registry) -> dict[str, object]:
    fields = _verify_projection_contract(record, registry)
    projection: dict[str, object] = {}
    for field in fields:
        if field == _STAGE_FALSE_DEFAULT and field not in record.data:
            projection[field] = False
            continue
        if field not in record.data:
            continue
        declaration = registry.fields.get(field)
        if type(declaration) is not FieldSpec:
            raise ValueError("definition field declaration is missing")
        projection[field] = _normalize_declared_value(
            record.data[field],
            declaration,
            registry,
            field_name=field,
            active_ids=set(),
        )
    return {"schema": "asgs-definition-digest/v1", "record_type": record.type, "fields": projection}


def definition_digest(record: LoadedRecord, registry: Registry) -> str:
    """Return the NFC-normalized SHA-256 identity of one static definition."""
    return blob_hash(_canonical_json_bytes(_definition_payload(record, registry)))


def _reference_provider(
    records: RecordSet,
    identifier: object,
    revision: object,
    digest: object,
    *,
    expected_types: frozenset[str],
    label: str,
    registry: Registry,
) -> LoadedRecord:
    if type(identifier) is not str or type(revision) is not int or type(digest) is not str:
        raise ValueError(f"{label} reference must contain an exact ID, revision, and digest")
    provider = records.by_id.get(identifier)
    if provider is None or provider.type not in expected_types:
        raise ValueError(f"{label} reference target is unavailable")
    if (
        effective_revision(provider.data) != revision
        or definition_digest(provider, registry) != digest
    ):
        raise ValueError(f"{label} reference is stale")
    return provider


def _referenced_profiles(
    records: RecordSet, member: LoadedRecord, registry: Registry
) -> tuple[LoadedRecord, ...]:
    prefixes = (
        ("default_agent_profile", "coordinator_profile")
        if member.type == "PlanStage"
        else ("agent_profile",)
        if member.type == "Task"
        else ()
    )
    providers: list[LoadedRecord] = []
    for prefix in prefixes:
        identifier = member.data.get(f"{prefix}_id")
        revision = member.data.get(f"{prefix}_revision")
        digest = member.data.get(f"{prefix}_digest")
        supplied = (identifier is not None, revision is not None, digest is not None)
        if not any(supplied):
            continue
        if not all(supplied):
            raise ValueError("profile reference is incomplete")
        providers.append(
            _reference_provider(
                records,
                identifier,
                revision,
                digest,
                expected_types=frozenset({"AgentBootstrapProfile"}),
                label="profile",
                registry=registry,
            )
        )
    return tuple(providers)


def _referenced_contracts(
    records: RecordSet, task: LoadedRecord, registry: Registry
) -> tuple[LoadedRecord, ...]:
    references = task.data.get("contract_refs", ())
    if not isinstance(references, (list, tuple)):
        raise ValueError("contract references must be a sequence")
    providers: list[LoadedRecord] = []
    for reference in references:
        if not isinstance(reference, Mapping):
            raise ValueError("contract reference must be a mapping")
        providers.append(
            _reference_provider(
                records,
                reference.get("contract_id"),
                reference.get("contract_revision"),
                reference.get("definition_digest"),
                expected_types=CONTRACT_RECORD_TYPES,
                label="contract",
                registry=registry,
            )
        )
    return tuple(providers)


def _criterion_ids(requirement: LoadedRecord) -> frozenset[str]:
    criteria = requirement.data.get("acceptance_criteria", ())
    if not isinstance(criteria, (list, tuple)):
        raise ValueError("Requirement criteria must be a sequence")
    return frozenset(
        f"{requirement.record_id}#{criterion.get('criterion_id')}"
        for criterion in criteria
        if isinstance(criterion, Mapping) and type(criterion.get("criterion_id")) is str
    )


def _active_cases_for_criteria(
    records: RecordSet, criteria: frozenset[str]
) -> tuple[LoadedRecord, ...]:
    selected: list[LoadedRecord] = []
    for record in records.by_id.values():
        if (
            record.type not in TEST_CASE_RECORD_TYPES
            or record.data.get("definition_status") != "active"
        ):
            continue
        references = record.data.get("verifies_criterion_ids", ())
        if isinstance(references, (list, tuple)) and any(
            reference in criteria for reference in references
        ):
            selected.append(record)
    return tuple(selected)


def plan_aggregate_digest(records: RecordSet, plan_id: str, registry: Registry) -> str:
    """Hash one Plan's complete static definition membership in stable identity order."""
    if type(records) is not RecordSet:
        raise TypeError("plan aggregate digest requires an exact RecordSet")
    if type(plan_id) is not str or not plan_id:
        raise TypeError("plan_id must be a non-empty string")
    if not is_core_registry(registry):
        raise ValueError("plan aggregate digests require the installed core Registry")
    plan = records.by_id.get(plan_id)
    if plan is None or plan.type != "Plan":
        raise ValueError("plan aggregate target must be a Plan")
    requirement_ids = plan.data.get("requirement_ids", ())
    if not isinstance(requirement_ids, (list, tuple)):
        raise ValueError("Plan requirement IDs must be a sequence")
    requirements: list[LoadedRecord] = []
    for requirement_id in requirement_ids:
        requirement = records.by_id.get(requirement_id) if type(requirement_id) is str else None
        if requirement is None or requirement.type != "Requirement":
            raise ValueError("Plan requirement reference is unavailable")
        requirements.append(requirement)
    stages = tuple(
        record
        for record in records.by_id.values()
        if record.type == "PlanStage" and record.data.get("plan_id") == plan_id
    )
    stage_ids = frozenset(stage.record_id for stage in stages)
    tasks = tuple(
        record
        for record in records.by_id.values()
        if record.type == "Task" and record.data.get("stage_id") in stage_ids
    )
    profiles = [
        provider for stage in stages for provider in _referenced_profiles(records, stage, registry)
    ]
    profiles.extend(
        provider for task in tasks for provider in _referenced_profiles(records, task, registry)
    )
    contracts = [
        provider for task in tasks for provider in _referenced_contracts(records, task, registry)
    ]
    criteria = frozenset().union(*(_criterion_ids(requirement) for requirement in requirements))
    cases = _active_cases_for_criteria(records, criteria)
    members = {
        record.record_id: record
        for record in (plan, *requirements, *stages, *tasks, *profiles, *contracts, *cases)
    }
    projection = [
        {
            "record_type": member.type,
            "record_id": member.record_id,
            "definition_digest": definition_digest(member, registry),
        }
        for member in sorted(members.values(), key=lambda item: (item.type, item.record_id))
    ]
    return blob_hash(
        _canonical_json_bytes(
            {
                "schema": "asgs-plan-aggregate-digest/v1",
                "plan_id": _normalize_text(plan_id),
                "members": projection,
            }
        )
    )


__all__ = ["definition_digest", "plan_aggregate_digest"]
