"""Registry-aware lineage graph contracts."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import FrozenInstanceError
import json

import pytest
from pydantic import ValidationError

from asgs.errors import AsgsError, ErrorCode
from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import (
    FieldSpec,
    FieldType,
    ObjectType,
    RecordType,
    Registry,
    StoredRecordShape,
)


@pytest.fixture
def records() -> RecordSet:
    return RecordSet(
        {
            "plan.example": LoadedRecord(
                "plan.example",
                "plan",
                ".agent-state/records/plans/plan.example.yaml",
                {"id": "plan.example", "type": "plan", "summary": "Plan example"},
                b"plan",
            ),
            "task.example": LoadedRecord(
                "task.example",
                "task",
                ".agent-state/records/tasks/task.example.yaml",
                {
                    "id": "task.example",
                    "type": "task",
                    "summary": "Example task",
                    "derived_from": "plan.example#stage-0",
                    "links": ["plan.example", "missing.record", "plan.example"],
                    "note": "plan.example",
                    "annotations": {"example.com": {"link": "plan.example"}},
                },
                b"task",
            ),
        }
    )


@pytest.fixture
def registry() -> Registry:
    fields = {
        "id": FieldSpec("id", "string", "string"),
        "type": FieldSpec("type", "string", "string"),
        "summary": FieldSpec("summary", "string", "string"),
        "derived_from": FieldSpec("derived_from", "reference", "reference"),
        "links": FieldSpec("links", "list_of_references", "list", "reference"),
        "note": FieldSpec("note", "string", "string"),
        "annotations": FieldSpec("annotations", "annotations", "annotations"),
    }
    return Registry(
        {},
        fields,
        {
            "plan": RecordType("plan", ("id", "type", "summary"), ()),
            "task": RecordType(
                "task",
                ("id", "type", "summary"),
                ("derived_from", "links", "note", "annotations"),
            ),
        },
    )


def _resolved_field(name: str, type_name: str, field_type: FieldType) -> FieldSpec:
    return FieldSpec(
        name=name,
        type=type_name,
        kind=field_type.kind,
        item_kind=field_type.item_kind,
        enum_values=field_type.enum_values,
        item_type=field_type.item_type,
        object_type=field_type.object_type,
        union_type=field_type.union_type,
        target_types=field_type.target_types,
        anchor_mode=field_type.anchor_mode,
        min_items=field_type.min_items,
        max_items=field_type.max_items,
        unique_items=field_type.unique_items,
    )


def _v2_registry() -> Registry:
    types = {
        "text": FieldType("text", "string"),
        "task_ref": FieldType(
            "task_ref", "reference", target_types=("task",), anchor_mode="optional"
        ),
        "item": FieldType("item", "object", object_type="item"),
        "items": FieldType("items", "list", item_type="item"),
    }
    fields = {
        "id": _resolved_field("id", "text", types["text"]),
        "type": _resolved_field("type", "text", types["text"]),
        "item_id": _resolved_field("item_id", "text", types["text"]),
        "link": _resolved_field("link", "task_ref", types["task_ref"]),
        "items": _resolved_field("items", "items", types["items"]),
        "legacy_link": _resolved_field("legacy_link", "task_ref", types["task_ref"]),
    }
    task_legacy = StoredRecordShape(("id", "type"), ("legacy_link",))
    plan_legacy = StoredRecordShape(("id", "type"), ())
    return Registry(
        types,
        fields,
        {
            "task": RecordType(
                "task",
                ("id", "type"),
                ("items",),
                current_schema="asgs-record/task/v1",
                legacy_read={
                    "legacy/unversioned": task_legacy,
                    "asgs-record/legacy-registry/v0": task_legacy,
                },
            ),
            "plan": RecordType(
                "plan",
                ("id", "type"),
                (),
                current_schema="asgs-record/plan/v1",
                legacy_read={
                    "legacy/unversioned": plan_legacy,
                    "asgs-record/legacy-registry/v0": plan_legacy,
                },
            ),
        },
        format_version=2,
        object_types={"item": ObjectType("item", ("item_id",), ("link",), "item_id")},
    )


def test_build_reference_graph_uses_only_declared_reference_shapes(
    records: RecordSet, registry: Registry
) -> None:
    from asgs.query import build_reference_graph

    graph = build_reference_graph(records, registry, "task.example")

    assert tuple(node.record_id for node in graph.nodes) == ("plan.example", "task.example")
    assert [(edge.field_path, edge.target_id, edge.anchor) for edge in graph.edges] == [
        ("derived_from", "plan.example", "stage-0"),
        ("links[0]", "plan.example", None),
        ("links[1]", "missing.record", None),
    ]
    assert all(
        edge.raw_reference != "plan.example" or edge.field_path != "note" for edge in graph.edges
    )
    assert all(edge.field_path != "annotations.example.com.link" for edge in graph.edges)


def test_graph_dangling_refs_are_edges_without_synthetic_nodes_and_models_are_frozen(
    records: RecordSet, registry: Registry
) -> None:
    from asgs.query import build_reference_graph

    graph = build_reference_graph(records, registry, "task.example")
    dangling = next(edge for edge in graph.edges if edge.target_id == "missing.record")

    assert dangling.raw_reference == "missing.record"
    assert "missing.record" not in {node.record_id for node in graph.nodes}
    with pytest.raises((FrozenInstanceError, ValidationError)):
        dangling.target_id = "changed"  # type: ignore[misc]


def test_build_reference_graph_rejects_missing_start_record(
    records: RecordSet, registry: Registry
) -> None:
    from asgs.query import build_reference_graph

    with pytest.raises(AsgsError) as caught:
        build_reference_graph(records, registry, "missing.record")

    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND


def test_reference_graph_json_dump_round_trips_with_immutable_nested_node_data(
    records: RecordSet, registry: Registry
) -> None:
    from asgs.query import ReferenceGraph, build_reference_graph

    graph = build_reference_graph(records, registry, "task.example")

    dumped = graph.model_dump(mode="json")
    assert json.loads(graph.model_dump_json()) == dumped
    assert (
        ReferenceGraph.model_validate_json(graph.model_dump_json()).model_dump(mode="json")
        == dumped
    )
    assert isinstance(graph.model_dump()["nodes"][0]["data"], dict)
    task_node = next(node for node in graph.nodes if node.record_id == "task.example")
    assert isinstance(task_node.data, Mapping)
    with pytest.raises(TypeError):
        task_node.data["summary"] = "changed"
    nested = task_node.data["annotations"]
    assert isinstance(nested, Mapping)
    with pytest.raises(TypeError):
        nested["example.com"] = {}


@pytest.mark.parametrize("factory", ["node", "match"])
def test_graph_dto_card_validators_normalize_invalid_nested_values(factory: str) -> None:
    from pydantic import ValidationError

    from asgs.query import RecordNode, SearchMatch

    with pytest.raises(ValidationError):
        if factory == "node":
            RecordNode(record_id="task.example", record_type="task", data={"value": object()})
        else:
            SearchMatch(
                record_id="task.example",
                record_type="task",
                score=1.0,
                matched_fields=("summary",),
                card={"value": object()},
            )


def test_reference_graph_rebuilds_mutable_record_node_subclasses() -> None:
    from pydantic import ConfigDict

    from asgs.query import RecordNode, ReferenceGraph

    class MutableNode(RecordNode):
        model_config = ConfigDict(extra="forbid", frozen=False, strict=True)

    node = MutableNode(record_id="task.example", record_type="task", data={"summary": "before"})
    graph = ReferenceGraph(nodes=(node,), edges=())
    node.record_id = "changed"

    assert type(graph.nodes[0]) is RecordNode
    assert graph.nodes[0].record_id == "task.example"


def test_reference_graph_rebuilds_mutable_reference_edge_subclasses() -> None:
    from pydantic import ConfigDict

    from asgs.query import ReferenceEdge, ReferenceGraph

    class MutableEdge(ReferenceEdge):
        model_config = ConfigDict(extra="forbid", frozen=False, strict=True)

    edge = MutableEdge(
        source_id="task.example",
        target_id="plan.example",
        raw_reference="plan.example",
        field_path="derived_from",
    )
    graph = ReferenceGraph(nodes=(), edges=(edge,))
    edge.target_id = "changed"

    assert type(graph.edges[0]) is ReferenceEdge
    assert graph.edges[0].target_id == "plan.example"


def test_explore_result_rebuilds_mutable_search_match_subclasses() -> None:
    from pydantic import ConfigDict

    from asgs.query import ExploreResult, SearchMatch

    class MutableMatch(SearchMatch):
        model_config = ConfigDict(extra="forbid", frozen=False, strict=True)

    match = MutableMatch(
        record_id="task.example",
        record_type="task",
        score=1.0,
        matched_fields=("summary",),
        card={"summary": "before"},
    )
    result = ExploreResult(query="task", limit=1, matches=(match,))
    match.record_id = "changed"

    assert type(result.matches[0]) is SearchMatch
    assert result.matches[0].record_id == "task.example"


def test_reference_graph_queues_each_dense_graph_node_once(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asgs.query.graph as graph_module

    class CountingDeque(deque[str]):
        append_count = 0

        def append(self, item: str) -> None:
            type(self).append_count += 1
            super().append(item)

    monkeypatch.setattr(graph_module, "deque", CountingDeque, raising=False)

    def dense_record(record_id: str, links: list[str]) -> LoadedRecord:
        return LoadedRecord(
            record_id,
            "task",
            f".agent-state/records/tasks/{record_id}.yaml",
            {"id": record_id, "type": "task", "summary": record_id, "links": links},
            record_id.encode(),
        )

    records = RecordSet(
        {
            "task.0": dense_record("task.0", ["task.1", "task.2", "task.3"]),
            "task.1": dense_record("task.1", ["task.2", "task.3"]),
            "task.2": dense_record("task.2", ["task.3"]),
            "task.3": dense_record("task.3", []),
        }
    )

    graph = graph_module.build_reference_graph(records, registry, "task.0")

    assert CountingDeque.append_count == 3
    assert tuple(node.record_id for node in graph.nodes) == (
        "task.0",
        "task.1",
        "task.2",
        "task.3",
    )
    assert len(graph.edges) == 6


def test_v2_graph_uses_shared_nested_and_legacy_shape_walker_without_strict_rejection() -> None:
    from asgs.query import build_reference_graph

    registry = _v2_registry()
    metadata = {
        "revision": 1,
        "last_transaction": "mcp-" + "a" * 64,
    }
    source_meta = {**metadata, "schema_version": "asgs-record/task/v1"}
    plan_meta = {**metadata, "schema_version": "asgs-record/plan/v1"}
    records = RecordSet(
        {
            "task.source": LoadedRecord(
                "task.source",
                "task",
                ".agent-state/records/task/task.source.yaml",
                {
                    "id": "task.source",
                    "type": "task",
                    "items": (
                        {"item_id": "one", "link": "task.target#unknown"},
                        {"item_id": "two", "link": "missing.target"},
                        {"item_id": "three", "link": "plan.wrong-type"},
                        {"item_id": "four", "link": "task.legacy"},
                    ),
                    "_meta": source_meta,
                },
                b"source",
            ),
            "task.target": LoadedRecord(
                "task.target",
                "task",
                ".agent-state/records/task/task.target.yaml",
                {"id": "task.target", "type": "task", "_meta": source_meta},
                b"target",
            ),
            "plan.wrong-type": LoadedRecord(
                "plan.wrong-type",
                "plan",
                ".agent-state/records/plan/plan.wrong-type.yaml",
                {"id": "plan.wrong-type", "type": "plan", "_meta": plan_meta},
                b"plan",
            ),
            "task.legacy": LoadedRecord(
                "task.legacy",
                "task",
                ".agent-state/records/task/task.legacy.yaml",
                {
                    "id": "task.legacy",
                    "type": "task",
                    "legacy_link": "missing.legacy",
                },
                b"legacy",
            ),
        }
    )

    graph = build_reference_graph(records, registry, "task.source")

    assert [
        (edge.source_id, edge.field_path, edge.target_id, edge.anchor) for edge in graph.edges
    ] == [
        ("task.legacy", "legacy_link", "missing.legacy", None),
        ("task.source", "items[0].link", "task.target", "unknown"),
        ("task.source", "items[1].link", "missing.target", None),
        ("task.source", "items[2].link", "plan.wrong-type", None),
        ("task.source", "items[3].link", "task.legacy", None),
    ]
    assert {node.record_id for node in graph.nodes} == {
        "task.source",
        "task.target",
        "task.legacy",
        "plan.wrong-type",
    }
