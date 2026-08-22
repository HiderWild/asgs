"""Deterministic in-memory querying and exploration for loaded ASGS records."""

from __future__ import annotations

import re
from collections.abc import Mapping

from asgs.errors import AsgsError, ErrorCode
from asgs.migration.read_compat import reject_pruned_legacy_lowercase
from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import Registry

from asgs.query.graph import build_reference_graph
from asgs.query.models import (
    ExploreResult,
    Operator,
    QueryRequest,
    QueryResult,
    SearchMatch,
    WhereClause,
    _MAX_LIMIT,
    _copy_frozen,
)


_TOKEN = re.compile(r"\w+", re.UNICODE)


def _require_inputs(records: RecordSet, registry: Registry) -> None:
    if type(records) is not RecordSet:
        raise AsgsError(ErrorCode.INVALID_RECORD, "Invalid ASGS record set.")
    if type(registry) is not Registry:
        raise AsgsError(ErrorCode.INVALID_REGISTRY, "Invalid ASGS registry.")


def _strict_equal(left: object, right: object) -> bool:
    return type(left) is type(right) and left == right


def _matches_clause(data: Mapping[str, object], clause: WhereClause) -> bool:
    exists = clause.field in data
    if clause.operator is Operator.EXISTS:
        return exists if clause.value is not False else not exists
    if not exists:
        return False
    actual = data[clause.field]
    if clause.operator is Operator.EQ:
        return _strict_equal(actual, clause.value)
    expected = clause.value
    if type(actual) is str and type(expected) is str:
        return expected in actual
    if isinstance(actual, tuple):
        return any(_strict_equal(item, expected) for item in actual)
    return False


def _copy_card(record: LoadedRecord, select: tuple[str, ...]) -> Mapping[str, object]:
    if select:
        source = {name: record.data[name] for name in select if name in record.data}
    else:
        source = dict(record.data)
    copied = _copy_frozen(source)
    if not isinstance(copied, Mapping):  # pragma: no cover - ``source`` is always a mapping.
        raise AsgsError(ErrorCode.INVALID_RECORD, "Invalid ASGS record card.")
    return copied


def query_records(records: RecordSet, registry: Registry, request: QueryRequest) -> QueryResult:
    """Filter loaded records without mutating their immutable source collection."""
    _require_inputs(records, registry)
    reject_pruned_legacy_lowercase(records)
    if type(request) is not QueryRequest:
        raise AsgsError(ErrorCode.INVALID_RECORD, "Invalid ASGS query request.")
    selected: list[Mapping[str, object]] = []
    for record_id in sorted(records.by_id):
        record = records.by_id[record_id]
        if request.record_type is not None and record.type != request.record_type:
            continue
        if all(_matches_clause(record.data, clause) for clause in request.where):
            selected.append(_copy_card(record, request.select))
            if len(selected) == request.limit:
                break
    return QueryResult(records=tuple(selected), total=len(selected))


def _tokens(value: str) -> tuple[str, ...]:
    return tuple(_TOKEN.findall(value.casefold()))


def _contains_tokens(value: object, query_tokens: tuple[str, ...]) -> bool:
    return type(value) is str and all(token in _tokens(value) for token in query_tokens)


def _scalar_fields(data: Mapping[str, object]) -> tuple[tuple[str, object], ...]:
    return tuple((name, value) for name, value in data.items() if type(value) is str)


def _match_record(
    records: RecordSet, registry: Registry, record: LoadedRecord, query: str
) -> SearchMatch | None:
    query_folded = query.casefold()
    query_tokens = _tokens(query)
    fields: tuple[str, ...]
    if record.record_id.casefold() == query_folded:
        score, fields = 1_000.0, ("id",)
    elif any(
        _contains_tokens(record.data.get(name), query_tokens) for name in ("summary", "title")
    ):
        fields = tuple(
            name
            for name in ("summary", "title")
            if _contains_tokens(record.data.get(name), query_tokens)
        )
        score = 600.0
    else:
        other = tuple(
            name
            for name, value in _scalar_fields(record.data)
            if name not in {"id", "summary", "title"} and _contains_tokens(value, query_tokens)
        )
        if other:
            score, fields = 300.0, other
        else:
            graph = build_reference_graph(records, registry, record.record_id)
            related = tuple(
                edge.field_path
                for edge in graph.edges
                if edge.source_id == record.record_id
                and edge.target_id in records.by_id
                and _contains_tokens(
                    records.by_id[edge.target_id].data.get("summary"), query_tokens
                )
            )
            if not related:
                return None
            score, fields = 100.0, related
    return SearchMatch(
        record_id=record.record_id,
        record_type=record.type,
        score=score,
        matched_fields=fields,
        card=_copy_card(record, ()),
    )


def explore_records(
    records: RecordSet, registry: Registry, query: str, *, limit: int = 20
) -> ExploreResult:
    """Search IDs and card content using local deterministic scoring only."""
    _require_inputs(records, registry)
    reject_pruned_legacy_lowercase(records)
    if type(query) is not str:
        raise AsgsError(ErrorCode.INVALID_RECORD, "Invalid ASGS exploration query.")
    if type(limit) is not int or isinstance(limit, bool) or not 1 <= limit <= _MAX_LIMIT:
        raise AsgsError(ErrorCode.INVALID_RECORD, "Invalid ASGS exploration limit.")
    if not _tokens(query):
        return ExploreResult(query=query, limit=limit, matches=())
    matches = [
        match
        for record_id in sorted(records.by_id)
        if (match := _match_record(records, registry, records.by_id[record_id], query)) is not None
    ]
    return ExploreResult(
        query=query,
        limit=limit,
        matches=tuple(sorted(matches, key=lambda match: (-match.score, match.record_id))[:limit]),
    )
