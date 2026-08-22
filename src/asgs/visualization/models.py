"""Strict JSON response models for the visualization API."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr


class _ResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Worktree(_ResponseModel):
    workspace_id: UUID
    branch: StrictStr = Field(min_length=1)
    root: StrictStr = Field(min_length=1)
    available: StrictBool


class Repository(_ResponseModel):
    project_id: UUID
    project_name: StrictStr = Field(min_length=1)
    worktrees: tuple[Worktree, ...]


class RepositoriesResponse(_ResponseModel):
    repositories: tuple[Repository, ...]


class OverviewRepository(_ResponseModel):
    project_id: UUID
    project_name: StrictStr = Field(min_length=1)


class OverviewWorktree(_ResponseModel):
    workspace_id: UUID
    branch: StrictStr = Field(min_length=1)
    root: StrictStr = Field(min_length=1)


class OverviewSummary(_ResponseModel):
    plan_count: StrictInt = Field(ge=0)
    todo_count: StrictInt = Field(ge=0)
    current_task_count: StrictInt = Field(ge=0)
    module_count: StrictInt = Field(ge=0)
    flow_count: StrictInt = Field(ge=0)


class Plan(_ResponseModel):
    id: StrictStr = Field(min_length=1)
    summary: StrictStr = Field(min_length=1)
    status: StrictStr = Field(min_length=1)


class Todo(_ResponseModel):
    id: StrictStr = Field(min_length=1)
    summary: StrictStr = Field(min_length=1)
    status: StrictStr = Field(min_length=1)
    priority: StrictStr = Field(min_length=1)
    module_id: StrictStr | None = None


class Task(_ResponseModel):
    id: StrictStr = Field(min_length=1)
    summary: StrictStr = Field(min_length=1)
    status: StrictStr = Field(min_length=1)
    plan_id: StrictStr | None = None
    module_id: StrictStr | None = None


class Module(_ResponseModel):
    id: StrictStr = Field(min_length=1)
    name: StrictStr = Field(min_length=1)
    summary: StrictStr | None = None
    kind: StrictStr | None = None
    status: StrictStr | None = None
    inputs: tuple[StrictStr, ...] = ()
    outputs: tuple[StrictStr, ...] = ()


class BusinessFlow(_ResponseModel):
    id: StrictStr = Field(min_length=1)
    name: StrictStr = Field(min_length=1)
    source_module_id: StrictStr = Field(min_length=1)
    target_module_id: StrictStr = Field(min_length=1)
    data: StrictStr = Field(min_length=1)
    status: StrictStr = Field(min_length=1)


class Overview(_ResponseModel):
    repository: OverviewRepository
    worktree: OverviewWorktree
    summary: OverviewSummary
    plans: tuple[Plan, ...]
    todos: tuple[Todo, ...]
    tasks: tuple[Task, ...]
    modules: tuple[Module, ...]
    flows: tuple[BusinessFlow, ...]


class Health(_ResponseModel):
    status: StrictStr = "ok"
    mode: StrictStr = "read_only"


class ErrorBody(_ResponseModel):
    code: StrictStr = Field(min_length=1)
    message: StrictStr = Field(min_length=1)
    details: object = None


class ErrorResponse(_ResponseModel):
    error: ErrorBody


__all__ = [
    "BusinessFlow",
    "ErrorBody",
    "ErrorResponse",
    "Health",
    "Module",
    "Overview",
    "OverviewRepository",
    "OverviewSummary",
    "OverviewWorktree",
    "Plan",
    "Repository",
    "RepositoriesResponse",
    "Task",
    "Todo",
    "Worktree",
]
