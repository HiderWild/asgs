"""Application boundary for one consistent ASGS read snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from platformdirs import user_state_path
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from asgs.audit import AdoptionReport, audit_adoption
from asgs.project import ProjectContext, load_project_context
from asgs.query import (
    ExploreResult,
    QueryRequest,
    QueryResult,
    RecordNode,
    ReferenceEdge,
    ReferenceGraph,
    build_reference_graph,
    explore_records,
    query_records,
)
from asgs.records import RecordSet, load_records
from asgs.schema.models import Registry
from asgs.schema.registry import load_registry
from asgs.workspaces import Workspace, WorkspaceCatalog


class _ResultModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class StatusResult(_ResultModel):
    """Stable project summary returned by ``asgs status``."""

    project_id: UUID
    project_name: StrictStr = Field(min_length=1)
    state_root: StrictStr = Field(min_length=1)
    engine_version: StrictStr = Field(min_length=1)
    registry_revision: StrictInt = Field(ge=1)
    records: StrictInt = Field(ge=0)
    references: StrictInt = Field(ge=0)


class WorkspaceResult(_ResultModel):
    """JSON-safe view of a locally attached workspace."""

    project_id: UUID
    workspace_id: UUID
    project_name: StrictStr = Field(min_length=1)
    branch: StrictStr = Field(min_length=1)
    root: Path


class WorkspaceBindResult(WorkspaceResult):
    """JSON-safe view of a business-face-bound branch (never a real worktree)."""

    git_connected: bool = False


class WorkspaceScanResult(_ResultModel):
    """Reconciliation summary of one ``asgs workspace scan`` run."""

    project_id: UUID
    project_name: StrictStr = Field(min_length=1)
    total_worktrees: StrictInt = Field(ge=0)
    registered: StrictInt = Field(ge=0)
    upgraded: StrictInt = Field(ge=0)
    disconnected: StrictInt = Field(ge=0)


def build_project_reference_graph(records: RecordSet, registry: Registry) -> ReferenceGraph:
    """Combine existing per-root graphs into one deterministic project graph."""
    nodes: dict[str, RecordNode] = {}
    edges: dict[tuple[str, str, str | None, str], ReferenceEdge] = {}
    for record_id in sorted(records.by_id):
        graph = build_reference_graph(records, registry, record_id)
        for node in graph.nodes:
            nodes[node.record_id] = node
        for edge in graph.edges:
            key = (edge.source_id, edge.target_id, edge.anchor, edge.field_path)
            edges[key] = edge
    return ReferenceGraph(
        nodes=tuple(nodes[record_id] for record_id in sorted(nodes)),
        edges=tuple(
            edges[key] for key in sorted(edges, key=lambda item: tuple(part or "" for part in item))
        ),
    )


@dataclass(frozen=True)
class AsgsApplication:
    """Immutable application facade loaded exactly once per CLI command."""

    context: ProjectContext
    registry: Registry
    records: RecordSet
    reference_graph: ReferenceGraph

    @classmethod
    def open(cls, project_root: Path) -> AsgsApplication:
        """Load context, registry, records, and references in one read-only opening."""
        context = load_project_context(Path(project_root))
        registry = load_registry(context)
        repo_records_root = (context.state_root / "records").relative_to(context.root).as_posix()
        records = load_records(
            context.state_root / "records", registry, repo_records_root=repo_records_root
        )
        reference_graph = build_project_reference_graph(records, registry)
        return cls(context, registry, records, reference_graph)

    def status(self) -> StatusResult:
        manifest = self.context.manifest
        return StatusResult(
            project_id=manifest.project_id,
            project_name=manifest.project_name,
            state_root=manifest.state_root,
            engine_version=manifest.engine_version,
            registry_revision=manifest.registry_revision,
            records=len(self.records.by_id),
            references=len(self.reference_graph.edges),
        )

    def query(self, request: QueryRequest) -> QueryResult:
        return query_records(self.records, self.registry, request)

    def node(self, record_id: str) -> ReferenceGraph:
        return build_reference_graph(self.records, self.registry, record_id)

    def explore(self, text: str, *, limit: int) -> ExploreResult:
        return explore_records(self.records, self.registry, text, limit=limit)


@dataclass(frozen=True)
class AdoptionAuditApplication:
    """One Git-snapshot adoption audit that does not require a valid live registry."""

    context: ProjectContext
    report: AdoptionReport

    @classmethod
    def open(cls, project_root: Path) -> AdoptionAuditApplication:
        context = load_project_context(Path(project_root))
        return cls(context=context, report=audit_adoption(context))


def workspace_catalog_path() -> Path:
    """Return the machine-local platformdirs catalog location."""
    return Path(user_state_path("asgs", "ASGS")) / "workspaces.yaml"


def attach_workspace(project_root: Path) -> WorkspaceResult:
    """Attach one workspace through the existing local catalog domain API."""
    workspace: Workspace = WorkspaceCatalog(workspace_catalog_path()).attach(project_root)
    return WorkspaceResult(
        project_id=workspace.project_id,
        workspace_id=workspace.workspace_id,
        project_name=workspace.project_name,
        branch=workspace.branch,
        root=workspace.root,
    )


def scan_workspaces(project_root: Path) -> WorkspaceScanResult:
    """Reconcile the catalog against the repository's real Git worktrees."""
    catalog = WorkspaceCatalog(workspace_catalog_path())
    outcome = catalog.scan(project_root)
    context = load_project_context(project_root)
    return WorkspaceScanResult(
        project_id=context.manifest.project_id,
        project_name=context.manifest.project_name,
        total_worktrees=outcome.worktrees,
        registered=outcome.registered,
        upgraded=outcome.upgraded,
        disconnected=outcome.disconnected,
    )


def bind_workspace(branch: str, project_root: Path) -> WorkspaceBindResult:
    """Bind one branch to the business face without creating a worktree."""
    workspace: Workspace = WorkspaceCatalog(workspace_catalog_path()).bind(branch, project_root)
    return WorkspaceBindResult(
        project_id=workspace.project_id,
        workspace_id=workspace.workspace_id,
        project_name=workspace.project_name,
        branch=workspace.branch,
        root=workspace.root,
    )


__all__ = [
    "AdoptionAuditApplication",
    "AsgsApplication",
    "StatusResult",
    "WorkspaceBindResult",
    "WorkspaceResult",
    "WorkspaceScanResult",
    "attach_workspace",
    "bind_workspace",
    "build_project_reference_graph",
    "scan_workspaces",
    "workspace_catalog_path",
]
