"""Pure V2 projections from one immutable committed project snapshot."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TypeVar, cast

from pydantic import BaseModel, ValidationError

from asgs.errors import AsgsError, ErrorCode
from asgs.core_records.models import CONTRACT_RECORD_TYPES, TEST_CASE_RECORD_TYPES
from asgs.local_store.store import LocalStore
from asgs.local_store.todo_deque import LocalTodo, TodoDeque, todo_migration_imported
from asgs.migration.read_compat import reject_pruned_legacy_lowercase
from asgs.plans.dependency_graph import build_plan_stage_dependency_graph
from asgs.plans.models import (
    PlanStageComponent,
    PlanStageDependencyEdge,
    PlanStageDependencyGraph,
    PlanStageDependencyNode,
    PlanStageGraphDiagnostic,
)
from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import Registry
from asgs.visualization.git_snapshot import CommittedProjectSnapshot
from asgs.visualization.models_v2 import (
    AgentProfileDefinitionV2,
    BusinessFlowV2,
    ContractDefinitionV2,
    CorePlanPreviewV2,
    CorePlanV2,
    DefinitionsResponseV2,
    ModuleV2,
    OverviewResponseV2,
    OverviewSummaryV2,
    PlanGraphComponentV2,
    PlanGraphDiagnosticCode,
    PlanGraphDiagnosticV2,
    PlanGraphEdgeV2,
    PlanGraphNodeV2,
    PlanGraphV2,
    PlanRequirementV2,
    PlanStageV2,
    PlanTaskV2,
    PlanPreviewV2,
    PlanV2,
    PlansResponseV2,
    ProjectStructureResponseV2,
    RequirementDefinitionV2,
    SnapshotMetaV2,
    TaskPreviewV2,
    TaskV2,
    TasksResponseV2,
    TestBindingDefinitionV2,
    TestCaseDefinitionV2,
    TestCaseV2,
    TestCasesResponseV2,
    TodoPreviewV2,
    TodoV2,
    TodosResponseV2,
)

_CURRENT_TASK_STATUSES = frozenset({"active", "in_progress", "blocked"})
# The "open" Todo statuses (mirrors the UI OPEN_WORK_STATUSES.todo set): in
# flight, not finished, not cancelled.
_OPEN_TODO_STATUSES = frozenset({"pending", "active", "in_progress", "blocked"})
# The "open" Task statuses (mirrors the UI OPEN_WORK_STATUSES.task set).  The
# aggregated open_work_item_count is the union of both open sets.
_OPEN_TASK_STATUSES = frozenset({"planned", "active", "in_progress", "blocked"})
_ModelT = TypeVar("_ModelT")


def _invalid_record(record: LoadedRecord) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Invalid ASGS record.",
        details={"record": record.repo_path},
    )


def _invalid_structure() -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_PROJECT_STRUCTURE,
        "Invalid project structure.",
    )


def _required_string(record: LoadedRecord, field: str) -> str:
    value = record.data[field]
    if type(value) is not str or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _optional_string(record: LoadedRecord, field: str) -> str | None:
    if field not in record.data:
        return None
    value = record.data[field]
    if value is None:
        return None
    if type(value) is not str or not value:
        raise ValueError(f"{field} must be a non-empty string or null")
    return value


def _required_strings(record: LoadedRecord, field: str) -> tuple[str, ...]:
    value = record.data[field]
    if type(value) not in (list, tuple):
        raise TypeError(f"{field} must be a list or tuple")
    values = tuple(cast(list[object] | tuple[object, ...], value))
    if any(type(item) is not str or not item for item in values):
        raise ValueError(f"{field} must contain non-empty strings")
    return tuple(cast(str, item) for item in values)


def _required_int(record: LoadedRecord, field: str) -> int:
    value = record.data[field]
    if type(value) is not int:
        raise TypeError(f"{field} must be an integer")
    return value


def _required_object_list(record: LoadedRecord, field: str) -> tuple[dict[str, object], ...]:
    value = record.data[field]
    if type(value) not in (list, tuple):
        raise TypeError(f"{field} must be a list or tuple")
    items = tuple(cast(list[object] | tuple[object, ...], value))
    if any(not isinstance(item, Mapping) for item in items):
        raise TypeError(f"{field} must contain mappings")
    # Frozen LoadedRecord data wraps nested mappings in MappingProxyType;
    # rebuild plain dicts because the strict V2 models accept only dicts.
    return tuple(dict(cast(Mapping[str, object], item)) for item in items)


def _required_mapping(record: LoadedRecord, field: str) -> dict[str, object]:
    value = record.data[field]
    if not isinstance(value, Mapping):
        raise TypeError(f"{field} must be a mapping")
    return dict(value)


def _validate_identity(record: LoadedRecord) -> None:
    if _required_string(record, "id") != record.record_id:
        raise ValueError("record id does not match its data")
    if _required_string(record, "type") != record.type:
        raise ValueError("record type does not match its data")


def _project_record(record: LoadedRecord, factory: Callable[[], _ModelT]) -> _ModelT:
    try:
        _validate_identity(record)
        return factory()
    except AsgsError:
        raise
    except (
        AttributeError,
        KeyError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
        ValidationError,
    ):
        raise _invalid_record(record) from None


def _plan(record: LoadedRecord) -> PlanV2:
    return _project_record(
        record,
        lambda: PlanV2.model_validate(
            {
                "id": record.record_id,
                "summary": _required_string(record, "summary"),
                "status": _required_string(record, "status"),
            }
        ),
    )


def _todo(record: LoadedRecord) -> TodoV2:
    return _project_record(
        record,
        lambda: TodoV2.model_validate(
            {
                "id": record.record_id,
                "summary": _required_string(record, "summary"),
                "status": _required_string(record, "status"),
                "priority": _required_string(record, "priority"),
                "module_id": _optional_string(record, "module_id"),
            }
        ),
    )


def _project_local_todo(todo: LocalTodo) -> TodoV2:
    """Project one local deque Todo onto the public Todo resource shape."""
    return TodoV2.model_validate(
        {
            "id": todo.id,
            "summary": todo.summary,
            "status": todo.status,
            "priority": todo.priority,
            "module_id": todo.module_id,
        }
    )


def _task(record: LoadedRecord) -> TaskV2:
    return _project_record(
        record,
        lambda: TaskV2.model_validate(
            {
                "id": record.record_id,
                "summary": _required_string(record, "summary"),
                "status": _required_string(record, "status"),
                "plan_id": _optional_string(record, "derived_from"),
                "module_id": _optional_string(record, "module_id"),
            }
        ),
    )


def _module(record: LoadedRecord) -> ModuleV2:
    return _project_record(
        record,
        lambda: ModuleV2.model_validate(
            {
                "id": record.record_id,
                "name": _required_string(record, "name"),
                "summary": _optional_string(record, "summary"),
                "kind": _optional_string(record, "kind"),
                "status": _required_string(record, "status"),
                "parent_module_id": _optional_string(record, "parent_module_id"),
                "inputs": _required_strings(record, "inputs"),
                "outputs": _required_strings(record, "outputs"),
            }
        ),
    )


def _flow(record: LoadedRecord) -> BusinessFlowV2:
    return _project_record(
        record,
        lambda: BusinessFlowV2.model_validate(
            {
                "id": record.record_id,
                "name": _required_string(record, "name"),
                "source_module_id": _required_string(record, "source_module"),
                "target_module_id": _required_string(record, "target_module"),
                "data": _required_string(record, "data"),
                "status": _required_string(record, "status"),
            }
        ),
    )


def _test_case(record: LoadedRecord) -> TestCaseV2:
    return _project_record(
        record,
        lambda: TestCaseV2.model_validate(
            {
                "id": record.record_id,
                "summary": _required_string(record, "summary"),
                "status": _required_string(record, "status"),
                "level": _required_string(record, "level"),
                "module_id": _optional_string(record, "module_id"),
                "inputs": _required_strings(record, "inputs"),
                "expected_outputs": _required_strings(record, "expected_outputs"),
                "required_properties": _required_strings(record, "required_properties"),
                "failure_conditions": _required_strings(record, "failure_conditions"),
            }
        ),
    )


def project_core_plan_card(record: LoadedRecord) -> CorePlanV2:
    """Project one validated core Plan card from any loaded record source."""
    return _project_record(
        record,
        lambda: CorePlanV2.model_validate(
            {
                "id": record.record_id,
                "summary": _required_string(record, "summary"),
                "description": _required_string(record, "description"),
                "requirement_ids": _required_strings(record, "requirement_ids"),
                "execution_status": _required_string(record, "execution_status"),
            }
        ),
    )


def _plan_requirement(record: LoadedRecord) -> PlanRequirementV2:
    return _project_record(
        record,
        lambda: PlanRequirementV2.model_validate(
            {
                "id": record.record_id,
                "summary": _required_string(record, "summary"),
                "description": _required_string(record, "description"),
                "request_type": _required_string(record, "request_type"),
                "user_stories": _required_object_list(record, "user_stories"),
                "acceptance_criteria": _required_object_list(record, "acceptance_criteria"),
                "lifecycle_status": _required_string(record, "lifecycle_status"),
            }
        ),
    )


def project_plan_stage_card(record: LoadedRecord) -> PlanStageV2:
    """Project one validated core PlanStage card from any loaded record source."""
    return _project_record(
        record,
        lambda: PlanStageV2.model_validate(
            {
                "id": record.record_id,
                "plan_id": _required_string(record, "plan_id"),
                "ordinal": _required_int(record, "ordinal"),
                "summary": _required_string(record, "summary"),
                "description": _required_string(record, "description"),
                "status": _required_string(record, "status"),
                "depends_on_stage_ids": _required_strings(record, "depends_on_stage_ids"),
                "speculative_start_forbidden": (
                    record.data.get("speculative_start_forbidden") is True
                ),
            }
        ),
    )


def _plan_task(record: LoadedRecord) -> PlanTaskV2:
    return _project_record(
        record,
        lambda: PlanTaskV2.model_validate(
            {
                "id": record.record_id,
                "stage_id": _required_string(record, "stage_id"),
                "summary": _required_string(record, "summary"),
                "description": _required_string(record, "description"),
                "status": _required_string(record, "status"),
            }
        ),
    )


def project_worktree_resource_items(
    records: RecordSet, registry: Registry, resource: str
) -> tuple[BaseModel, ...]:
    """Project one worktree committed resource into a flat tuple of item models.

    Item-level projections only (no V2 meta envelope): the worktree query
    reply carries its own worktree-level identity, so no ``SnapshotMetaV2``
    is attached.  ``registry`` is accepted for signature stability with the
    worktree query service; item projection needs no registry lookups today.

    - ``plans``: legacy ``plan`` cards (``_plan``) then the core DAG cards
      from ``_core_cards`` (``CorePlanV2`` / ``PlanRequirementV2`` /
      ``PlanStageV2`` / ``PlanTaskV2``);
    - ``stages``: ``PlanStage`` cards via ``project_plan_stage_card``;
    - ``tasks``: legacy ``task`` cards via ``_task``;
    - ``test_cases``: legacy ``test_case`` cards via ``_test_case``;
    - ``todo``: legacy ``todo`` records via ``_todo`` (``exec_traj`` is
      assembled by the worktree query service from Task annotations).
    """
    if resource == "plans":
        core = _core_cards(records)
        legacy_plans = tuple(
            sorted(
                (_plan(record) for record in records.by_id.values() if record.type == "plan"),
                key=lambda item: item.id,
            )
        )
        return (*legacy_plans, *core.plans, *core.plan_requirements, *core.stages, *core.tasks)
    if resource == "stages":
        return tuple(
            sorted(
                (
                    project_plan_stage_card(record)
                    for record in records.by_id.values()
                    if record.type == "PlanStage"
                ),
                key=lambda item: (item.plan_id, item.ordinal, item.id),
            )
        )
    if resource == "tasks":
        return tuple(
            sorted(
                (_task(record) for record in records.by_id.values() if record.type == "task"),
                key=lambda item: item.id,
            )
        )
    if resource == "test_cases":
        return tuple(
            sorted(
                (
                    _test_case(record)
                    for record in records.by_id.values()
                    if record.type == "test_case"
                ),
                key=lambda item: item.id,
            )
        )
    if resource == "todo":
        return tuple(
            sorted(
                (_todo(record) for record in records.by_id.values() if record.type == "todo"),
                key=lambda item: item.id,
            )
        )
    raise ValueError(f"unknown worktree resource: {resource}")


def _definition_requirement(record: LoadedRecord) -> RequirementDefinitionV2:
    return _project_record(
        record,
        lambda: RequirementDefinitionV2.model_validate(
            {
                "id": record.record_id,
                "type": record.type,
                "summary": _required_string(record, "summary"),
                "description": _required_string(record, "description"),
                "request_type": _required_string(record, "request_type"),
                "request_details": _required_mapping(record, "request_details"),
                "user_stories": _required_object_list(record, "user_stories"),
                "acceptance_criteria": _required_object_list(record, "acceptance_criteria"),
                "must_not_happen": _required_strings(record, "must_not_happen"),
                "must_not_change": _required_object_list(record, "must_not_change"),
                "lifecycle_status": _required_string(record, "lifecycle_status"),
            }
        ),
    )


def _agent_profile(record: LoadedRecord) -> AgentProfileDefinitionV2:
    return _project_record(
        record,
        lambda: AgentProfileDefinitionV2.model_validate(
            {
                "id": record.record_id,
                "type": record.type,
                "name": _required_string(record, "name"),
                "purpose": _required_string(record, "purpose"),
                "status": _required_string(record, "status"),
            }
        ),
    )


def _contract(record: LoadedRecord) -> ContractDefinitionV2:
    return _project_record(
        record,
        lambda: ContractDefinitionV2.model_validate(
            {
                "id": record.record_id,
                "type": record.type,
                "owner_component_id": _required_string(record, "owner_component_id"),
                "version": _required_string(record, "version"),
                "status": _required_string(record, "status"),
            }
        ),
    )


def _core_test_case(record: LoadedRecord) -> TestCaseDefinitionV2:
    return _project_record(
        record,
        lambda: TestCaseDefinitionV2.model_validate(
            {
                "id": record.record_id,
                "type": record.type,
                "summary": _required_string(record, "summary"),
                "purpose": _required_string(record, "purpose"),
                "definition_status": _required_string(record, "definition_status"),
            }
        ),
    )


def _test_binding(record: LoadedRecord) -> TestBindingDefinitionV2:
    return _project_record(
        record,
        lambda: TestBindingDefinitionV2.model_validate(
            {
                "id": record.record_id,
                "type": record.type,
                "test_case_id": _required_string(record, "test_case_id"),
                "test_method": _required_string(record, "test_method"),
                "binding_state": "unchecked",
            }
        ),
    )


@dataclass(frozen=True)
class _CoreProjection:
    """Core cards and the one global PlanStage graph from a committed snapshot."""

    plans: tuple[CorePlanV2, ...]
    plan_requirements: tuple[PlanRequirementV2, ...]
    stages: tuple[PlanStageV2, ...]
    tasks: tuple[PlanTaskV2, ...]
    requirements: tuple[RequirementDefinitionV2, ...]
    agent_profiles: tuple[AgentProfileDefinitionV2, ...]
    contracts: tuple[ContractDefinitionV2, ...]
    test_cases: tuple[TestCaseDefinitionV2, ...]
    test_bindings: tuple[TestBindingDefinitionV2, ...]
    graph: PlanStageDependencyGraph


def _core_cards(records: RecordSet) -> _CoreProjection:
    """Project every core DAG card from one record set (no snapshot envelope)."""
    plans: list[CorePlanV2] = []
    plan_requirements: list[PlanRequirementV2] = []
    stages: list[PlanStageV2] = []
    tasks: list[PlanTaskV2] = []
    requirements: list[RequirementDefinitionV2] = []
    agent_profiles: list[AgentProfileDefinitionV2] = []
    contracts: list[ContractDefinitionV2] = []
    test_cases: list[TestCaseDefinitionV2] = []
    test_bindings: list[TestBindingDefinitionV2] = []

    for record in records.by_id.values():
        if record.type == "Plan":
            plans.append(project_core_plan_card(record))
        elif record.type == "Requirement":
            plan_requirements.append(_plan_requirement(record))
            requirements.append(_definition_requirement(record))
        elif record.type == "PlanStage":
            stages.append(project_plan_stage_card(record))
        elif record.type == "Task":
            tasks.append(_plan_task(record))
        elif record.type == "AgentBootstrapProfile":
            agent_profiles.append(_agent_profile(record))
        elif record.type in CONTRACT_RECORD_TYPES:
            contracts.append(_contract(record))
        elif record.type in TEST_CASE_RECORD_TYPES:
            test_cases.append(_core_test_case(record))
        elif record.type == "TestBinding":
            test_bindings.append(_test_binding(record))

    projected_stages = tuple(sorted(stages, key=lambda item: (item.plan_id, item.ordinal, item.id)))
    graph = build_plan_stage_dependency_graph(
        PlanStageDependencyNode(
            stage_id=stage.id,
            plan_id=stage.plan_id,
            dependency_ids=stage.depends_on_stage_ids,
        )
        for stage in projected_stages
    )
    return _CoreProjection(
        plans=tuple(sorted(plans, key=lambda item: item.id)),
        plan_requirements=tuple(sorted(plan_requirements, key=lambda item: item.id)),
        stages=projected_stages,
        tasks=tuple(sorted(tasks, key=lambda item: item.id)),
        requirements=tuple(sorted(requirements, key=lambda item: item.id)),
        agent_profiles=tuple(sorted(agent_profiles, key=lambda item: item.id)),
        contracts=tuple(sorted(contracts, key=lambda item: item.id)),
        test_cases=tuple(sorted(test_cases, key=lambda item: item.id)),
        test_bindings=tuple(sorted(test_bindings, key=lambda item: item.id)),
        graph=graph,
    )


def _project_core_resources(snapshot: CommittedProjectSnapshot) -> _CoreProjection:
    return _core_cards(snapshot.records)


def _edge_v2(edge: PlanStageDependencyEdge) -> PlanGraphEdgeV2:
    return PlanGraphEdgeV2(
        dependency_stage_id=edge.dependency_stage_id,
        dependent_stage_id=edge.dependent_stage_id,
    )


def _diagnostic_code_v2(code: ErrorCode) -> PlanGraphDiagnosticCode:
    """Close domain diagnostic codes to the public Plan graph diagnostic vocabulary."""
    if code is ErrorCode.INVALID_RECORD:
        return "invalid_record"
    if code is ErrorCode.INVALID_REFERENCE:
        return "invalid_reference"
    if code is ErrorCode.DEPENDENCY_CYCLE:
        return "dependency_cycle"
    if code is ErrorCode.DEPENDENCY_CROSS_PLAN:
        return "dependency_cross_plan"
    raise ValueError(f"unsupported Plan graph diagnostic code: {code.value}")


def _diagnostic_v2(diagnostic: PlanStageGraphDiagnostic) -> PlanGraphDiagnosticV2:
    return PlanGraphDiagnosticV2(
        code=_diagnostic_code_v2(diagnostic.code),
        reason=diagnostic.reason,
        plan_id=diagnostic.plan_id,
        stage_ids=diagnostic.stage_ids,
        edge=None if diagnostic.edge is None else _edge_v2(diagnostic.edge),
    )


def _component_v2(component: PlanStageComponent) -> PlanGraphComponentV2:
    return PlanGraphComponentV2(stage_ids=component.stage_ids)


def _project_plan_graphs(core: _CoreProjection) -> tuple[PlanGraphV2, ...]:
    """Partition an already-built global graph without losing cross-plan diagnostics."""
    graph = core.graph
    node_by_stage_id = {node.stage_id: node for node in graph.nodes}
    plan_ids = tuple(
        sorted({plan.id for plan in core.plans} | {stage.plan_id for stage in core.stages})
    )
    nodes_by_plan: dict[str, list[PlanStageDependencyNode]] = {plan_id: [] for plan_id in plan_ids}
    edges_by_plan: dict[str, list[PlanStageDependencyEdge]] = {plan_id: [] for plan_id in plan_ids}
    components_by_plan: dict[str, list[PlanStageComponent]] = {plan_id: [] for plan_id in plan_ids}
    isolated_by_plan: dict[str, list[str]] = {plan_id: [] for plan_id in plan_ids}
    diagnostics_by_plan: dict[str, list[PlanStageGraphDiagnostic]] = {
        plan_id: [] for plan_id in plan_ids
    }

    for node in graph.nodes:
        nodes_by_plan[node.plan_id].append(node)
    for edge in graph.edges:
        edges_by_plan[node_by_stage_id[edge.dependent_stage_id].plan_id].append(edge)
    for component in graph.components:
        component_plan_ids = {
            node_by_stage_id[stage_id].plan_id for stage_id in component.stage_ids
        }
        for plan_id in component_plan_ids:
            components_by_plan[plan_id].append(component)
    for stage_id in graph.isolated_stage_ids:
        isolated_by_plan[node_by_stage_id[stage_id].plan_id].append(stage_id)
    for diagnostic in graph.diagnostics:
        diagnostics_by_plan[diagnostic.plan_id].append(diagnostic)

    return tuple(
        PlanGraphV2(
            plan_id=plan_id,
            nodes=tuple(
                PlanGraphNodeV2(
                    stage_id=node.stage_id,
                    plan_id=node.plan_id,
                    dependency_ids=node.dependency_ids,
                )
                for node in nodes_by_plan[plan_id]
            ),
            edges=tuple(_edge_v2(edge) for edge in edges_by_plan[plan_id]),
            components=tuple(_component_v2(component) for component in components_by_plan[plan_id]),
            isolated_stage_ids=tuple(isolated_by_plan[plan_id]),
            diagnostics=tuple(
                _diagnostic_v2(diagnostic) for diagnostic in diagnostics_by_plan[plan_id]
            ),
        )
        for plan_id in plan_ids
    )


def _validate_structure(modules: tuple[ModuleV2, ...], flows: tuple[BusinessFlowV2, ...]) -> None:
    module_by_id: dict[str, ModuleV2] = {}
    for module in modules:
        if module.id in module_by_id:
            raise _invalid_structure()
        module_by_id[module.id] = module

    for module in modules:
        parent_id = module.parent_module_id
        if parent_id is None:
            continue
        if parent_id == module.id or parent_id not in module_by_id:
            raise _invalid_structure()

    state_by_id: dict[str, int] = {}

    def visit(module_id: str) -> None:
        state = state_by_id.get(module_id, 0)
        if state == 1:
            raise _invalid_structure()
        if state == 2:
            return
        state_by_id[module_id] = 1
        parent_id = module_by_id[module_id].parent_module_id
        if parent_id is not None:
            visit(parent_id)
        state_by_id[module_id] = 2

    for module in modules:
        visit(module.id)

    for flow in flows:
        if flow.source_module_id not in module_by_id or flow.target_module_id not in module_by_id:
            raise _invalid_structure()


def _project_resources(
    snapshot: CommittedProjectSnapshot,
) -> tuple[
    tuple[PlanV2, ...],
    tuple[TaskV2, ...],
    tuple[ModuleV2, ...],
    tuple[BusinessFlowV2, ...],
    tuple[TestCaseV2, ...],
]:
    reject_pruned_legacy_lowercase(snapshot.records)
    plans: list[PlanV2] = []
    tasks: list[TaskV2] = []
    modules: list[ModuleV2] = []
    flows: list[BusinessFlowV2] = []
    test_cases: list[TestCaseV2] = []

    for record in snapshot.records.by_id.values():
        if record.type == "plan":
            plans.append(_plan(record))
        elif record.type == "task":
            tasks.append(_task(record))
        elif record.type == "module":
            modules.append(_module(record))
        elif record.type == "business_flow":
            flows.append(_flow(record))
        elif record.type == "test_case":
            test_cases.append(_test_case(record))

    projected_modules = tuple(sorted(modules, key=lambda item: (item.name, item.id)))
    projected_flows = tuple(
        sorted(flows, key=lambda item: (item.source_module_id, item.target_module_id, item.id))
    )
    _validate_structure(projected_modules, projected_flows)
    return (
        tuple(sorted(plans, key=lambda item: item.id)),
        tuple(sorted(tasks, key=lambda item: item.id)),
        projected_modules,
        projected_flows,
        tuple(sorted(test_cases, key=lambda item: item.id)),
    )


def _meta(snapshot: CommittedProjectSnapshot) -> SnapshotMetaV2:
    return SnapshotMetaV2.from_committed_snapshot_meta(snapshot.meta)


def project_overview(
    snapshot: CommittedProjectSnapshot,
    *,
    local_store: LocalStore | None = None,
) -> OverviewResponseV2:
    """Return fixed-count, bounded previews from one committed snapshot.

    The overview is a committed-snapshot projection.  Todo content follows the
    migration flag contract (see ``project_todos``): once the local migration
    imported the legacy Git ``todo`` records, the TodoDeque is the only read
    source and its items are *local real-time* data streamed beside the
    committed projection; before import the committed v1 records stay
    read-compatible.  Every non-Todo section is always the committed snapshot.
    """
    plans, tasks, modules, flows, test_cases = _project_resources(snapshot)
    core = _project_core_resources(snapshot)
    active_plans = tuple(item for item in plans if item.status == "active")
    current_tasks = tuple(item for item in tasks if item.status in _CURRENT_TASK_STATUSES)
    open_todos = tuple(
        item
        for item in project_todos(snapshot, local_store=local_store).todos
        if item.status in _OPEN_TODO_STATUSES
    )
    open_tasks = tuple(item for item in tasks if item.status in _OPEN_TASK_STATUSES)
    active_core_plans = tuple(
        item for item in core.plans if item.execution_status == "active"
    )
    open_core_tasks = tuple(
        item for item in core.tasks if item.status in _OPEN_TASK_STATUSES
    )
    return OverviewResponseV2(
        meta=_meta(snapshot),
        project_name=snapshot.project_name,
        summary=OverviewSummaryV2(
            active_plan_count=len(active_plans),
            open_work_item_count=len(open_todos) + len(open_tasks) + len(open_core_tasks),
            current_task_count=len(current_tasks),
            module_count=len(modules),
            flow_count=len(flows),
            active_test_case_count=sum(item.status == "active" for item in test_cases),
            core_plan_count=len(core.plans),
            core_active_plan_count=len(active_core_plans),
            core_task_count=len(core.tasks),
            core_open_task_count=len(open_core_tasks),
            core_requirement_count=len(core.plan_requirements),
            core_test_case_count=len(core.test_cases),
        ),
        active_plans=PlanPreviewV2(total_count=len(active_plans), items=active_plans[:5]),
        open_todos=TodoPreviewV2(total_count=len(open_todos), items=open_todos[:5]),
        current_tasks=TaskPreviewV2(total_count=len(current_tasks), items=current_tasks[:5]),
        active_core_plans=CorePlanPreviewV2(
            total_count=len(active_core_plans), items=active_core_plans[:5]
        ),
    )


def project_structure(snapshot: CommittedProjectSnapshot) -> ProjectStructureResponseV2:
    """Return the validated, flat module hierarchy and business-flow graph."""
    _, _, modules, flows, _ = _project_resources(snapshot)
    return ProjectStructureResponseV2(meta=_meta(snapshot), modules=modules, flows=flows)


def project_plans(snapshot: CommittedProjectSnapshot) -> PlansResponseV2:
    """Return legacy Plans plus the committed core Plan DAG from one snapshot."""
    legacy_plans, _, _, _, _ = _project_resources(snapshot)
    core = _project_core_resources(snapshot)
    return PlansResponseV2(
        meta=_meta(snapshot),
        plans=tuple(sorted((*legacy_plans, *core.plans), key=lambda item: item.id)),
        requirements=core.plan_requirements,
        stages=core.stages,
        tasks=core.tasks,
        graphs=_project_plan_graphs(core),
    )


def project_definitions(snapshot: CommittedProjectSnapshot) -> DefinitionsResponseV2:
    """Return all committed core definition cards from exactly one snapshot."""
    core = _project_core_resources(snapshot)
    return DefinitionsResponseV2(
        meta=_meta(snapshot),
        requirements=core.requirements,
        agent_profiles=core.agent_profiles,
        contracts=core.contracts,
        test_cases=core.test_cases,
        test_bindings=core.test_bindings,
    )


def project_todos(
    snapshot: CommittedProjectSnapshot,
    *,
    local_store: LocalStore | None = None,
) -> TodosResponseV2:
    """Return all declared TODOs for one committed snapshot.

    Retired read source (spec §19.3 step 9): once the migration has imported
    the legacy Git ``todo`` records (``migration.todo_imported`` set), the
    local TodoDeque is the only read source — including a sealed or dumped
    branch deque, whose content is a local object and never part of the
    committed snapshot.  Inside the pre-import retirement window (flag clear)
    the v1 Git ``todo`` records stay read-compatible, gated like the Phase 1D
    read-compat gate; the committed files remain read-only history either way.
    """
    if local_store is not None and todo_migration_imported(local_store):
        todos = tuple(_project_local_todo(todo) for todo in TodoDeque(local_store).all())
    else:
        todos = tuple(
            sorted(
                (
                    _todo(record)
                    for record in snapshot.records.by_id.values()
                    if record.type == "todo"
                ),
                key=lambda item: item.id,
            )
        )
    return TodosResponseV2(meta=_meta(snapshot), todos=todos)


def project_tasks(snapshot: CommittedProjectSnapshot) -> TasksResponseV2:
    """Return all declared tasks from one committed snapshot."""
    _, tasks, _, _, _ = _project_resources(snapshot)
    return TasksResponseV2(meta=_meta(snapshot), tasks=tasks)


def project_test_cases(snapshot: CommittedProjectSnapshot) -> TestCasesResponseV2:
    """Return all declarative test cases from one committed snapshot."""
    _, _, _, _, test_cases = _project_resources(snapshot)
    return TestCasesResponseV2(meta=_meta(snapshot), test_cases=test_cases)


_RESOURCE_RECORD_TYPES: dict[str, tuple[str, ...]] = {
    # The overview is the single-version dataset: it carries every record type
    # of one commit, legacy and core, so the dashboard counts and previews never
    # mix resources.  Core type families (Plan / PlanStage / Task / Requirement
    # / ModuleTestCase / UserJourneyTestCase) stream beside the legacy v1 cards.
    "overview": (
        "plan",
        "task",
        "module",
        "business_flow",
        "test_case",
        "todo",
        "Plan",
        "PlanStage",
        "Task",
        "Requirement",
        *TEST_CASE_RECORD_TYPES,
    ),
    "plans": ("plan",),
    "todos": (),
    "tasks": ("task",),
    "test-cases": ("test_case",),
    "testCases": ("test_case",),
    "project-structure": ("module", "business_flow"),
    "projectStructure": ("module", "business_flow"),
}


def _project_item_model(record: LoadedRecord) -> BaseModel:
    if record.type == "plan":
        return _plan(record)
    if record.type == "task":
        return _task(record)
    if record.type == "module":
        return _module(record)
    if record.type == "business_flow":
        return _flow(record)
    if record.type == "test_case":
        return _test_case(record)
    if record.type == "todo":
        return _todo(record)
    if record.type == "Plan":
        return project_core_plan_card(record)
    if record.type == "PlanStage":
        return project_plan_stage_card(record)
    if record.type == "Task":
        return _plan_task(record)
    if record.type == "Requirement":
        return _plan_requirement(record)
    if record.type in TEST_CASE_RECORD_TYPES:
        return _core_test_case(record)
    raise _invalid_record(record)


def project_stream_item(record: LoadedRecord, resource: str) -> dict[str, object] | None:
    """Project one record into a streamed resource item, or None when excluded."""
    record_types = _RESOURCE_RECORD_TYPES.get(resource)
    if record_types is None or record.type not in record_types:
        return None
    return _project_item_model(record).model_dump(mode="json")


def project_resource(
    snapshot: CommittedProjectSnapshot,
    resource: str,
    *,
    local_store: LocalStore | None = None,
) -> BaseModel:
    """Dispatch one committed snapshot to the requested resource response.

    ``local_store`` is the working-tree local area consulted by the overview
    and todos resources through the migration flag contract; the remaining
    resources are always committed-only projections.
    """
    if resource == "overview":
        return project_overview(snapshot, local_store=local_store)
    if resource == "plans":
        return project_plans(snapshot)
    if resource == "definitions":
        return project_definitions(snapshot)
    if resource == "todos":
        return project_todos(snapshot, local_store=local_store)
    if resource == "tasks":
        return project_tasks(snapshot)
    if resource in ("test-cases", "testCases"):
        return project_test_cases(snapshot)
    if resource in ("project-structure", "projectStructure"):
        return project_structure(snapshot)
    raise ValueError(f"unknown streamed resource: {resource}")


__all__ = [
    "project_core_plan_card",
    "project_definitions",
    "project_overview",
    "project_plans",
    "project_plan_stage_card",
    "project_resource",
    "project_stream_item",
    "project_structure",
    "project_tasks",
    "project_test_cases",
    "project_todos",
    "project_worktree_resource_items",
]
