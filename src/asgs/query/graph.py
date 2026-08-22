"""Registry-aware, deterministic reference graph construction."""

from __future__ import annotations

from collections import deque

from asgs.errors import AsgsError, ErrorCode
from asgs.records import RecordSet, parse_record_metadata
from asgs.records.validation import iter_reference_occurrences
from asgs.schema.models import Registry

from asgs.query.models import RecordNode, ReferenceEdge, ReferenceGraph


def _require_inputs(records: RecordSet, registry: Registry) -> None:
    if type(records) is not RecordSet:
        raise AsgsError(ErrorCode.INVALID_RECORD, "Invalid ASGS record set.")
    if type(registry) is not Registry:
        raise AsgsError(ErrorCode.INVALID_REGISTRY, "Invalid ASGS registry.")


def build_reference_graph(records: RecordSet, registry: Registry, record_id: str) -> ReferenceGraph:
    """Return the reachable declared-reference graph rooted at ``record_id``.

    Repeated target references are represented once, using the first stable field
    path. Dangling targets stay visible as edges but never become synthetic nodes.
    """
    _require_inputs(records, registry)
    if type(record_id) is not str or not record_id or record_id not in records.by_id:
        raise AsgsError(
            ErrorCode.RECORD_NOT_FOUND,
            "ASGS record not found.",
            details={"record_id": record_id},
        )

    pending = deque([record_id])
    queued = {record_id}
    visited: set[str] = set()
    node_ids: set[str] = set()
    edge_by_key: dict[tuple[str, str, str | None], ReferenceEdge] = {}
    while pending:
        source_id = pending.popleft()
        if source_id in visited:
            continue
        source = records.by_id.get(source_id)
        if source is None:  # dangling IDs are intentionally never queued.
            continue
        visited.add(source_id)
        node_ids.add(source_id)
        declaration = registry.record_types.get(source.type)
        if declaration is None:
            continue
        metadata = parse_record_metadata(source.data)
        for occurrence in iter_reference_occurrences(
            source.data,
            declaration,
            registry,
            metadata=metadata,
        ):
            target_id = occurrence.target_id
            anchor = occurrence.anchor
            if not target_id:
                continue
            key = (source_id, target_id, anchor)
            if key in edge_by_key:
                continue
            edge_by_key[key] = ReferenceEdge(
                source_id=source_id,
                target_id=target_id,
                raw_reference=occurrence.raw_reference,
                anchor=anchor,
                field_path=occurrence.field_path,
            )
            if target_id in records.by_id and target_id not in queued:
                node_ids.add(target_id)
                queued.add(target_id)
                pending.append(target_id)

    nodes = tuple(
        RecordNode(
            record_id=item, record_type=records.by_id[item].type, data=records.by_id[item].data
        )
        for item in sorted(node_ids)
    )
    edges = tuple(
        sorted(
            edge_by_key.values(),
            key=lambda edge: (edge.source_id, edge.field_path, edge.target_id, edge.raw_reference),
        )
    )
    return ReferenceGraph(nodes=nodes, edges=edges)
