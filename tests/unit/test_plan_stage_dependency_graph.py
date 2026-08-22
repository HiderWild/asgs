"""Deterministic PlanStage dependency graph contracts."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import importlib
from types import ModuleType

import pytest

from asgs.errors import AsgsError, ErrorCode


def _plans() -> ModuleType:
    try:
        return importlib.import_module("asgs.plans")
    except ModuleNotFoundError as error:
        pytest.fail(f"public asgs.plans API is missing: {error}")


def _node(stage_id: str, plan_id: str = "plan.one", *dependencies: str) -> object:
    return _plans().PlanStageDependencyNode(
        stage_id=stage_id,
        plan_id=plan_id,
        dependency_ids=dependencies,
    )


def test_public_api_builds_a_frozen_single_node_component() -> None:
    plans = _plans()
    node = _node("stage.only")

    graph = plans.build_plan_stage_dependency_graph((node,))

    assert graph == plans.PlanStageDependencyGraph(
        nodes=(node,),
        edges=(),
        components=(plans.PlanStageComponent(stage_ids=("stage.only",)),),
        isolated_stage_ids=("stage.only",),
        diagnostics=(),
    )
    with pytest.raises(FrozenInstanceError):
        node.stage_id = "stage.changed"
    with pytest.raises(FrozenInstanceError):
        graph.edges = ()


def test_diamond_uses_dependency_to_dependent_edges() -> None:
    plans = _plans()
    nodes = (
        _node("stage.finish", "plan.one", "stage.left", "stage.right"),
        _node("stage.root"),
        _node("stage.right", "plan.one", "stage.root"),
        _node("stage.left", "plan.one", "stage.root"),
    )

    graph = plans.build_plan_stage_dependency_graph(nodes)

    assert graph.edges == (
        plans.PlanStageDependencyEdge("stage.left", "stage.finish"),
        plans.PlanStageDependencyEdge("stage.right", "stage.finish"),
        plans.PlanStageDependencyEdge("stage.root", "stage.left"),
        plans.PlanStageDependencyEdge("stage.root", "stage.right"),
    )
    assert graph.components == (
        plans.PlanStageComponent(
            stage_ids=("stage.finish", "stage.left", "stage.right", "stage.root")
        ),
    )
    assert graph.isolated_stage_ids == ()
    assert graph.diagnostics == ()


def test_cross_plan_dependency_is_diagnostic_not_an_edge_and_validator_rejects_it() -> None:
    plans = _plans()
    nodes = (
        _node("stage.consumer", "plan.one", "stage.foreign"),
        _node("stage.foreign", "plan.two"),
    )

    graph = plans.build_plan_stage_dependency_graph(nodes)

    assert graph.edges == ()
    assert graph.components == (
        plans.PlanStageComponent(("stage.consumer",)),
        plans.PlanStageComponent(("stage.foreign",)),
    )
    diagnostic = graph.diagnostics[0]
    assert diagnostic == plans.PlanStageGraphDiagnostic(
        code=ErrorCode.DEPENDENCY_CROSS_PLAN,
        reason="cross_plan",
        plan_id="plan.one",
        stage_ids=("stage.consumer", "stage.foreign"),
        edge=plans.PlanStageDependencyEdge("stage.foreign", "stage.consumer"),
    )

    with pytest.raises(AsgsError) as caught:
        plans.validate_plan_stage_dependency_graph(nodes)

    assert caught.value.code is ErrorCode.DEPENDENCY_CROSS_PLAN
    assert caught.value.details == {
        "plan_id": "plan.one",
        "stage_id": "stage.consumer",
        "dependency_stage_id": "stage.foreign",
        "dependency_plan_id": "plan.two",
    }


def test_self_dependency_is_diagnostic_not_an_edge_and_validator_rejects_it() -> None:
    plans = _plans()
    nodes = (_node("stage.self", "plan.one", "stage.self"),)

    graph = plans.build_plan_stage_dependency_graph(nodes)

    assert graph.edges == ()
    assert graph.isolated_stage_ids == ("stage.self",)
    assert graph.diagnostics == (
        plans.PlanStageGraphDiagnostic(
            code=ErrorCode.DEPENDENCY_CYCLE,
            reason="self_reference",
            plan_id="plan.one",
            stage_ids=("stage.self",),
            edge=plans.PlanStageDependencyEdge("stage.self", "stage.self"),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plans.validate_plan_stage_dependency_graph(nodes)

    assert caught.value.code is ErrorCode.DEPENDENCY_CYCLE
    assert caught.value.details == {
        "plan_id": "plan.one",
        "reason": "self_reference",
        "stage_ids": ("stage.self",),
        "stage_id": "stage.self",
    }


@pytest.mark.parametrize(
    "node_specs",
    [
        (
            ("stage.a", "stage.b"),
            ("stage.b", "stage.a"),
        ),
        (
            ("stage.a", "stage.c"),
            ("stage.b", "stage.a"),
            ("stage.c", "stage.b"),
        ),
    ],
)
def test_two_and_three_node_cycles_are_reported_once(
    node_specs: tuple[tuple[str, str], ...],
) -> None:
    plans = _plans()
    nodes = tuple(
        _node(stage_id, "plan.one", dependency_id) for stage_id, dependency_id in node_specs
    )
    expected_stage_ids = tuple(sorted(node.stage_id for node in nodes))

    graph = plans.build_plan_stage_dependency_graph(nodes)

    cycle_diagnostics = [item for item in graph.diagnostics if item.reason == "cycle"]
    assert cycle_diagnostics == [
        plans.PlanStageGraphDiagnostic(
            code=ErrorCode.DEPENDENCY_CYCLE,
            reason="cycle",
            plan_id="plan.one",
            stage_ids=expected_stage_ids,
        )
    ]

    with pytest.raises(AsgsError) as caught:
        plans.validate_plan_stage_dependency_graph(nodes)

    assert caught.value.code is ErrorCode.DEPENDENCY_CYCLE
    assert caught.value.details == {
        "plan_id": "plan.one",
        "reason": "cycle",
        "stage_ids": expected_stage_ids,
    }


def test_every_public_dto_is_frozen() -> None:
    plans = _plans()
    node = _node("stage.one")
    edge = plans.PlanStageDependencyEdge("stage.one", "stage.two")
    diagnostic = plans.PlanStageGraphDiagnostic(
        code=ErrorCode.INVALID_RECORD,
        reason="duplicate_dependency",
        plan_id="plan.one",
        stage_ids=("stage.one", "stage.two"),
        edge=edge,
    )
    component = plans.PlanStageComponent(("stage.one", "stage.two"))
    graph = plans.PlanStageDependencyGraph(
        nodes=(node,),
        edges=(edge,),
        components=(component,),
        isolated_stage_ids=(),
        diagnostics=(diagnostic,),
    )

    for value, field_name in (
        (node, "stage_id"),
        (edge, "dependency_stage_id"),
        (diagnostic, "reason"),
        (component, "stage_ids"),
        (graph, "nodes"),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(value, field_name, getattr(value, field_name))


def test_multiple_components_and_isolated_nodes_stay_separate_by_plan() -> None:
    plans = _plans()
    nodes = (
        _node("stage.f", "plan.two"),
        _node("stage.b", "plan.one", "stage.a"),
        _node("stage.e", "plan.two", "stage.d"),
        _node("stage.c"),
        _node("stage.d", "plan.two"),
        _node("stage.a"),
    )

    graph = plans.build_plan_stage_dependency_graph(nodes)

    assert graph.components == (
        plans.PlanStageComponent(("stage.a", "stage.b")),
        plans.PlanStageComponent(("stage.c",)),
        plans.PlanStageComponent(("stage.d", "stage.e")),
        plans.PlanStageComponent(("stage.f",)),
    )
    assert graph.isolated_stage_ids == ("stage.c", "stage.f")


def test_duplicate_dependency_keeps_one_edge_and_reports_each_later_occurrence() -> None:
    plans = _plans()
    nodes = (
        _node("stage.consumer", "plan.one", "stage.root", "stage.root", "stage.root"),
        _node("stage.root"),
    )

    graph = plans.build_plan_stage_dependency_graph(nodes)

    edge = plans.PlanStageDependencyEdge("stage.root", "stage.consumer")
    assert graph.edges == (edge,)
    assert graph.diagnostics == (
        plans.PlanStageGraphDiagnostic(
            code=ErrorCode.INVALID_RECORD,
            reason="duplicate_dependency",
            plan_id="plan.one",
            stage_ids=("stage.consumer", "stage.root"),
            edge=edge,
        ),
        plans.PlanStageGraphDiagnostic(
            code=ErrorCode.INVALID_RECORD,
            reason="duplicate_dependency",
            plan_id="plan.one",
            stage_ids=("stage.consumer", "stage.root"),
            edge=edge,
        ),
    )

    with pytest.raises(AsgsError) as caught:
        plans.validate_plan_stage_dependency_graph(nodes)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {
        "reason": "duplicate_dependency",
        "plan_id": "plan.one",
        "stage_id": "stage.consumer",
        "dependency_stage_id": "stage.root",
    }


def test_missing_dependency_is_builder_diagnostic_not_an_effective_edge() -> None:
    plans = _plans()
    nodes = (_node("stage.consumer", "plan.one", "stage.missing"),)

    graph = plans.build_plan_stage_dependency_graph(nodes)

    assert graph.edges == ()
    assert graph.components == (plans.PlanStageComponent(("stage.consumer",)),)
    assert graph.isolated_stage_ids == ("stage.consumer",)
    assert graph.diagnostics == (
        plans.PlanStageGraphDiagnostic(
            code=ErrorCode.INVALID_REFERENCE,
            reason="target_missing",
            plan_id="plan.one",
            stage_ids=("stage.consumer", "stage.missing"),
            edge=plans.PlanStageDependencyEdge("stage.missing", "stage.consumer"),
        ),
    )
    assert plans.validate_plan_stage_dependency_graph(nodes) == graph


def test_multiple_unrelated_cycles_have_stable_separate_diagnostics() -> None:
    plans = _plans()
    nodes = (
        _node("stage.z", "plan.one", "stage.x"),
        _node("stage.b", "plan.one", "stage.a"),
        _node("stage.x", "plan.one", "stage.y"),
        _node("stage.a", "plan.one", "stage.b"),
        _node("stage.y", "plan.one", "stage.z"),
        _node("stage.isolated"),
    )

    graph = plans.build_plan_stage_dependency_graph(nodes)

    assert graph.components == (
        plans.PlanStageComponent(("stage.a", "stage.b")),
        plans.PlanStageComponent(("stage.isolated",)),
        plans.PlanStageComponent(("stage.x", "stage.y", "stage.z")),
    )
    assert tuple(item for item in graph.diagnostics if item.reason == "cycle") == (
        plans.PlanStageGraphDiagnostic(
            code=ErrorCode.DEPENDENCY_CYCLE,
            reason="cycle",
            plan_id="plan.one",
            stage_ids=("stage.a", "stage.b"),
        ),
        plans.PlanStageGraphDiagnostic(
            code=ErrorCode.DEPENDENCY_CYCLE,
            reason="cycle",
            plan_id="plan.one",
            stage_ids=("stage.x", "stage.y", "stage.z"),
        ),
    )


def test_node_dependency_and_diagnostic_output_is_independent_of_input_order() -> None:
    plans = _plans()
    first = (
        _node("stage.join", "plan.one", "stage.right", "stage.left", "stage.left"),
        _node("stage.right", "plan.one", "stage.root"),
        _node("stage.root"),
        _node("stage.left", "plan.one", "stage.root"),
    )
    reordered = (
        _node("stage.left", "plan.one", "stage.root"),
        _node("stage.root"),
        _node("stage.join", "plan.one", "stage.left", "stage.right", "stage.left"),
        _node("stage.right", "plan.one", "stage.root"),
    )

    first_graph = plans.build_plan_stage_dependency_graph(first)
    reordered_graph = plans.build_plan_stage_dependency_graph(reordered)

    assert first_graph == reordered_graph
    assert tuple(node.stage_id for node in first_graph.nodes) == (
        "stage.join",
        "stage.left",
        "stage.right",
        "stage.root",
    )
    assert first_graph.nodes[0].dependency_ids == (
        "stage.left",
        "stage.left",
        "stage.right",
    )


def test_validator_priority_is_cross_plan_then_duplicate_then_self_then_cycle() -> None:
    plans = _plans()
    cross_nodes = (
        _node("stage.cross", "plan.one", "stage.foreign"),
        _node("stage.foreign", "plan.two"),
    )
    duplicate_nodes = (
        _node("stage.duplicate", "plan.one", "stage.root", "stage.root"),
        _node("stage.root"),
    )
    self_nodes = (_node("stage.self", "plan.one", "stage.self"),)
    cycle_nodes = (
        _node("stage.cycle.a", "plan.one", "stage.cycle.b"),
        _node("stage.cycle.b", "plan.one", "stage.cycle.a"),
    )

    with pytest.raises(AsgsError) as caught:
        plans.validate_plan_stage_dependency_graph(
            (*cycle_nodes, *self_nodes, *duplicate_nodes, *cross_nodes)
        )
    assert caught.value.code is ErrorCode.DEPENDENCY_CROSS_PLAN

    with pytest.raises(AsgsError) as caught:
        plans.validate_plan_stage_dependency_graph((*cycle_nodes, *self_nodes, *duplicate_nodes))
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "duplicate_dependency"

    with pytest.raises(AsgsError) as caught:
        plans.validate_plan_stage_dependency_graph((*cycle_nodes, *self_nodes))
    assert caught.value.code is ErrorCode.DEPENDENCY_CYCLE
    assert caught.value.details["reason"] == "self_reference"


def test_long_acyclic_chain_does_not_depend_on_python_recursion_limit() -> None:
    plans = _plans()
    stage_count = 1_500
    nodes = tuple(
        _node(f"stage.{index:04d}")
        if index == 0
        else _node(f"stage.{index:04d}", "plan.one", f"stage.{index - 1:04d}")
        for index in range(stage_count)
    )

    graph = plans.build_plan_stage_dependency_graph(nodes)

    assert len(graph.nodes) == stage_count
    assert len(graph.edges) == stage_count - 1
    assert graph.components == (
        plans.PlanStageComponent(tuple(f"stage.{index:04d}" for index in range(stage_count))),
    )
    assert graph.isolated_stage_ids == ()
    assert graph.diagnostics == ()


def test_dependency_error_codes_have_stable_wire_values() -> None:
    assert getattr(ErrorCode, "DEPENDENCY_CYCLE", None) == "dependency_cycle"
    assert getattr(ErrorCode, "DEPENDENCY_CROSS_PLAN", None) == "dependency_cross_plan"
