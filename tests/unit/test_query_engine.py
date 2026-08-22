"""Read-model query contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import FrozenInstanceError
import json
from types import MappingProxyType

import pytest

from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import FieldSpec, RecordType, Registry


@pytest.fixture
def records() -> RecordSet:
    return RecordSet(
        {
            "task.example": LoadedRecord(
                "task.example",
                "task",
                ".agent-state/records/tasks/task.example.yaml",
                {
                    "id": "task.example",
                    "type": "task",
                    "summary": "Example task",
                    "status": "active",
                    "priority": 1,
                    "tags": ["alpha", "research"],
                    "details": {"owner": "Ada"},
                },
                b"task",
            ),
            "task.boolean": LoadedRecord(
                "task.boolean",
                "task",
                ".agent-state/records/tasks/task.boolean.yaml",
                {
                    "id": "task.boolean",
                    "type": "task",
                    "summary": "Boolean task",
                    "status": "inactive",
                    "priority": True,
                    "tags": ["beta"],
                },
                b"boolean",
            ),
        }
    )


@pytest.fixture
def query_registry() -> Registry:
    fields = {
        name: FieldSpec(name, "string", "string") for name in ("id", "type", "summary", "status")
    }
    fields.update(
        {
            "priority": FieldSpec("priority", "integer", "integer"),
            "tags": FieldSpec("tags", "list", "list", "string"),
            "details": FieldSpec("details", "annotations", "annotations"),
        }
    )
    return Registry(
        {}, fields, {"task": RecordType("task", ("id", "type", "summary", "status"), ())}
    )


def test_query_records_applies_strict_and_filters_and_projection(
    records: RecordSet, query_registry: Registry
) -> None:
    from asgs.query import Operator, QueryRequest, WhereClause, query_records

    result = query_records(
        records,
        query_registry,
        QueryRequest(
            record_type="task",
            where=(
                WhereClause(field="priority", operator=Operator.EQ, value=1),
                WhereClause(field="tags", operator=Operator.CONTAINS, value="alpha"),
                WhereClause(field="missing", operator=Operator.EXISTS, value=False),
            ),
            select=("id", "summary", "missing"),
            limit=10,
        ),
    )

    assert result.records == (MappingProxyType({"id": "task.example", "summary": "Example task"}),)
    assert result.total == 1
    assert result.records[0] is not records.by_id["task.example"].data


def test_query_models_are_frozen_and_reject_invalid_limits() -> None:
    from pydantic import ValidationError

    from asgs.query import Operator, QueryRequest, WhereClause

    clause = WhereClause(field="status", operator=Operator.EQ, value="active")
    with pytest.raises((FrozenInstanceError, ValidationError, TypeError)):
        clause.field = "changed"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        QueryRequest(limit=0)


def test_where_clause_deep_freezes_caller_owned_value_and_request_rebuilds_subclasses() -> None:
    from pydantic import ConfigDict

    from asgs.query import Operator, QueryRequest, WhereClause

    source = [{"labels": ["alpha"]}]
    clause = WhereClause(field="tags", operator=Operator.CONTAINS, value=source)
    source[0]["labels"].append("changed")

    assert clause.value == (MappingProxyType({"labels": ("alpha",)}),)
    with pytest.raises(AttributeError):
        clause.value.append("changed")  # type: ignore[union-attr]
    frozen_item = clause.value[0]  # type: ignore[index]
    assert isinstance(frozen_item, Mapping)
    with pytest.raises(TypeError):
        frozen_item["labels"] = ()  # type: ignore[index]

    class MutableWhereClause(WhereClause):
        model_config = ConfigDict(extra="forbid", frozen=False, strict=True)

    mutable = MutableWhereClause(field="status", operator=Operator.EQ, value=["active"])
    request = QueryRequest(where=(mutable,))
    mutable.value = ["changed"]

    assert type(request.where[0]) is WhereClause
    assert request.where[0].value == ("active",)


@pytest.mark.parametrize("value", [object(), {1: "x"}])
def test_where_clause_normalizes_unsupported_values_to_validation_errors(value: object) -> None:
    from pydantic import ValidationError

    from asgs.query import Operator, WhereClause

    with pytest.raises(ValidationError):
        WhereClause(field="value", operator=Operator.EQ, value=value)


def test_where_clause_normalizes_cyclic_values_to_validation_errors() -> None:
    from pydantic import ValidationError

    from asgs.query import Operator, WhereClause

    cyclic: list[object] = []
    cyclic.append(cyclic)

    with pytest.raises(ValidationError):
        WhereClause(field="value", operator=Operator.EQ, value=cyclic)


def test_query_records_distinguishes_bool_from_integer_and_deep_copies_cards(
    records: RecordSet, query_registry: Registry
) -> None:
    from asgs.query import Operator, QueryRequest, WhereClause, query_records

    result = query_records(
        records,
        query_registry,
        QueryRequest(
            where=(WhereClause(field="priority", operator=Operator.EQ, value=1),), limit=10
        ),
    )

    assert tuple(card["id"] for card in result.records) == ("task.example",)
    card = result.records[0]
    assert isinstance(card, Mapping)
    assert isinstance(card["details"], MappingProxyType)
    assert card["details"] is not records.by_id["task.example"].data["details"]


def test_explore_records_ranks_exact_id_before_related_matches(
    records: RecordSet, query_registry: Registry
) -> None:
    from asgs.query import explore_records

    result = explore_records(records, query_registry, "TASK.EXAMPLE", limit=5)

    assert tuple(match.record_id for match in result.matches) == ("task.example",)
    assert result.matches[0].score > 0


def test_query_and_explore_results_are_json_serializable_without_losing_immutability(
    records: RecordSet, query_registry: Registry
) -> None:
    from asgs.query import QueryRequest, ExploreResult, QueryResult, explore_records, query_records

    query_result = query_records(records, query_registry, QueryRequest(limit=10))
    explore_result = explore_records(records, query_registry, "Example", limit=10)

    for result, result_type in (
        (query_result, QueryResult),
        (explore_result, ExploreResult),
    ):
        dumped = result.model_dump(mode="json")
        assert json.loads(result.model_dump_json()) == dumped
        assert (
            result_type.model_validate_json(result.model_dump_json()).model_dump(mode="json")
            == dumped
        )

    assert isinstance(query_result.model_dump()["records"][0], dict)
    assert isinstance(explore_result.model_dump()["matches"][0]["card"], dict)
    query_card = query_result.records[0]
    assert isinstance(query_card, MappingProxyType)
    with pytest.raises(TypeError):
        query_card["summary"] = "changed"
    assert query_card is not records.by_id["task.example"].data


def test_query_result_normalizes_invalid_nested_values_to_validation_errors() -> None:
    from pydantic import ValidationError

    from asgs.query import QueryResult

    with pytest.raises(ValidationError):
        QueryResult(records=({"x": object()},), total=1)


def test_shared_query_fixture_exposes_the_active_task_lineage(
    record_set: RecordSet, registry: Registry
) -> None:
    from asgs.query import build_reference_graph, explore_records

    graph = build_reference_graph(record_set, registry, "task.example")
    explored = explore_records(record_set, registry, "plan", limit=5)

    assert tuple(node.record_id for node in graph.nodes) == ("plan.example", "task.example")
    assert tuple(match.record_id for match in explored.matches) == ("plan.example", "task.example")
    assert explored.matches[0].score > explored.matches[1].score
