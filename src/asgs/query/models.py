"""Immutable public value objects for record querying and exploration."""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from types import MappingProxyType
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_serializer,
    field_validator,
)


_MAX_LIMIT = 1_000


def _copy_frozen(value: object, active_ids: set[int] | None = None) -> object:
    """Return a recursively immutable, caller-independent value."""
    if type(value) in (type(None), bool, int, float, str):
        return value
    if not isinstance(value, (Mapping, list, tuple)):
        raise TypeError("record values must be JSON-like")
    if active_ids is None:
        active_ids = set()
    value_id = id(value)
    if value_id in active_ids:
        raise TypeError("record values must not be cyclic")
    active_ids.add(value_id)
    try:
        if isinstance(value, Mapping):
            copied: dict[str, object] = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("record mappings must have string keys")
                copied[key] = _copy_frozen(item, active_ids)
            return MappingProxyType(copied)
        return tuple(_copy_frozen(item, active_ids) for item in value)
    finally:
        active_ids.remove(value_id)


def _validation_freeze(value: object) -> object:
    """Convert internal immutable-copy failures into Pydantic validation failures."""
    try:
        return _copy_frozen(value)
    except (RecursionError, TypeError) as error:
        raise ValueError("value must be acyclic JSON-like data with string mapping keys") from error


def _serializable_copy(value: object) -> object:
    """Return a mutable JSON-compatible view without exposing model state."""
    if type(value) in (type(None), bool, int, float, str):
        return value
    if isinstance(value, Mapping):
        return {key: _serializable_copy(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(_serializable_copy(item) for item in value)
    raise TypeError("record values must be JSON-like")


def _freeze_cards(value: object) -> tuple[Mapping[str, object], ...]:
    if not isinstance(value, (tuple, list)):
        raise TypeError("records must be a sequence of mappings")
    frozen: list[Mapping[str, object]] = []
    for card in value:
        copied = _copy_frozen(card)
        if not isinstance(copied, Mapping):
            raise TypeError("records must contain mappings")
        frozen.append(copied)
    return tuple(frozen)


def _validation_cards(value: object) -> tuple[Mapping[str, object], ...]:
    try:
        return _freeze_cards(value)
    except (RecursionError, TypeError) as error:
        raise ValueError("records must contain acyclic JSON-like mappings") from error


class _FrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, arbitrary_types_allowed=True
    )


class Operator(str, Enum):
    """Supported strict field predicates."""

    EQ = "eq"
    EXISTS = "exists"
    CONTAINS = "contains"


class WhereClause(_FrozenModel):
    field: StrictStr = Field(min_length=1)
    operator: Operator
    value: object | None = None

    @field_validator("value")
    @classmethod
    def _validate_exists_value(cls, value: object | None, info: Any) -> object | None:
        if (
            info.data.get("operator") is Operator.EXISTS
            and value is not None
            and type(value) is not bool
        ):
            raise ValueError("exists predicates accept only bool or None")
        return _validation_freeze(value) if value is not None else None

    @field_serializer("value")
    def _serialize_value(self, value: object | None) -> object | None:
        return _serializable_copy(value) if value is not None else None


class QueryRequest(_FrozenModel):
    record_type: StrictStr | None = Field(default=None, min_length=1)
    where: tuple[WhereClause, ...] = ()
    select: tuple[StrictStr, ...] = ()
    limit: StrictInt = Field(default=100, ge=1, le=_MAX_LIMIT)

    @field_validator("where")
    @classmethod
    def _normalize_where(cls, value: tuple[WhereClause, ...]) -> tuple[WhereClause, ...]:
        return tuple(
            WhereClause(field=clause.field, operator=clause.operator, value=clause.value)
            for clause in value
        )

    @field_validator("select")
    @classmethod
    def _validate_select(cls, value: tuple[StrictStr, ...]) -> tuple[StrictStr, ...]:
        if any(not name for name in value):
            raise ValueError("select field names must be non-empty")
        return tuple(value)


class QueryResult(_FrozenModel):
    records: tuple[Mapping[str, object], ...]
    total: StrictInt = Field(ge=0)

    @field_validator("records")
    @classmethod
    def _freeze_records(
        cls, value: tuple[Mapping[str, object], ...]
    ) -> tuple[Mapping[str, object], ...]:
        return _validation_cards(value)

    @field_serializer("records")
    def _serialize_records(self, value: tuple[Mapping[str, object], ...]) -> object:
        return _serializable_copy(value)


class RecordNode(_FrozenModel):
    record_id: StrictStr = Field(min_length=1)
    record_type: StrictStr = Field(min_length=1)
    data: Mapping[str, object]

    @field_validator("data")
    @classmethod
    def _freeze_data(cls, value: Mapping[str, object]) -> Mapping[str, object]:
        copied = _validation_freeze(value)
        if not isinstance(copied, Mapping):  # pragma: no cover - validator input is a Mapping.
            raise TypeError("node data must be a mapping")
        return copied

    @field_serializer("data")
    def _serialize_data(self, value: Mapping[str, object]) -> object:
        return _serializable_copy(value)


class ReferenceEdge(_FrozenModel):
    source_id: StrictStr = Field(min_length=1)
    target_id: StrictStr = Field(min_length=1)
    raw_reference: StrictStr = Field(min_length=1)
    anchor: StrictStr | None = None
    field_path: StrictStr = Field(min_length=1)


class ReferenceGraph(_FrozenModel):
    nodes: tuple[RecordNode, ...]
    edges: tuple[ReferenceEdge, ...]

    @field_validator("nodes")
    @classmethod
    def _normalize_nodes(cls, value: tuple[RecordNode, ...]) -> tuple[RecordNode, ...]:
        return tuple(
            RecordNode(record_id=node.record_id, record_type=node.record_type, data=node.data)
            for node in value
        )

    @field_validator("edges")
    @classmethod
    def _normalize_edges(cls, value: tuple[ReferenceEdge, ...]) -> tuple[ReferenceEdge, ...]:
        return tuple(
            ReferenceEdge(
                source_id=edge.source_id,
                target_id=edge.target_id,
                raw_reference=edge.raw_reference,
                anchor=edge.anchor,
                field_path=edge.field_path,
            )
            for edge in value
        )


class SearchMatch(_FrozenModel):
    record_id: StrictStr = Field(min_length=1)
    record_type: StrictStr = Field(min_length=1)
    score: StrictFloat = Field(gt=0)
    matched_fields: tuple[StrictStr, ...]
    card: Mapping[str, object]

    @field_validator("card")
    @classmethod
    def _freeze_card(cls, value: Mapping[str, object]) -> Mapping[str, object]:
        copied = _validation_freeze(value)
        if not isinstance(copied, Mapping):  # pragma: no cover - validator input is a Mapping.
            raise TypeError("match card must be a mapping")
        return copied

    @field_serializer("card")
    def _serialize_card(self, value: Mapping[str, object]) -> object:
        return _serializable_copy(value)


class ExploreResult(_FrozenModel):
    query: StrictStr
    limit: StrictInt = Field(ge=1, le=_MAX_LIMIT)
    matches: tuple[SearchMatch, ...]

    @field_validator("matches")
    @classmethod
    def _normalize_matches(cls, value: tuple[SearchMatch, ...]) -> tuple[SearchMatch, ...]:
        return tuple(
            SearchMatch(
                record_id=match.record_id,
                record_type=match.record_type,
                score=match.score,
                matched_fields=match.matched_fields,
                card=match.card,
            )
            for match in value
        )
