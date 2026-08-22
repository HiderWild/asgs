"""Strict high-level requests for bounded Plan and PlanStage structure actions.

These DTOs deliberately describe planning concepts rather than exposing a
generic ``mutations[]`` or repository-path surface.  Their service translates
them into the existing durable v3 ``RecordBundleCommand`` while the writer's
evidence-first shared lock owns the current Plan/Stage snapshot.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal, TypeAlias, TypeVar
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
from typing_extensions import Self


_PlanModelT = TypeVar("_PlanModelT", bound="_PlanBundleModel")


def _tuple_input(value: object, label: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise TypeError(f"{label} must be an array")
    return tuple(value)


def _unique_ids(values: Sequence[object], attribute: str, label: str) -> None:
    identifiers = tuple(getattr(value, attribute, None) for value in values)
    if len(set(identifiers)) != len(identifiers):
        raise ValueError(f"{label} must not contain duplicate IDs")


class _PlanBundleModel(BaseModel):
    """Closed, frozen domain DTO base for Plan structure actions."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    @classmethod
    def rebuild(cls: type[_PlanModelT], value: _PlanModelT) -> _PlanModelT:
        """Defensively reconstruct a possibly ``model_copy``-mutated request."""
        if type(value) is not cls:
            raise TypeError(f"command must be an exact {cls.__name__}")
        return cls.model_validate(value.model_dump(mode="python", exclude_unset=True))


class PlanDraft(_PlanBundleModel):
    """All caller-owned Plan definition fields; lifecycle state is system-owned."""

    plan_id: StrictStr = Field(min_length=1)
    summary: StrictStr = Field(min_length=1)
    description: StrictStr = Field(min_length=1)
    requirement_ids: tuple[StrictStr, ...] = Field(min_length=1, max_length=100)
    included_components: tuple[StrictStr, ...] = Field(max_length=100)
    included_paths: tuple[StrictStr, ...] = Field(min_length=1, max_length=100)
    included_behaviors: tuple[StrictStr, ...] = Field(max_length=100)
    excluded_components: tuple[StrictStr, ...] = Field(max_length=100)
    excluded_paths: tuple[StrictStr, ...] = Field(max_length=100)
    excluded_behaviors: tuple[StrictStr, ...] = Field(max_length=100)

    @field_validator(
        "requirement_ids",
        "included_components",
        "included_paths",
        "included_behaviors",
        "excluded_components",
        "excluded_paths",
        "excluded_behaviors",
        mode="before",
    )
    @classmethod
    def _freeze_sequences(cls, value: object, info) -> tuple[object, ...]:  # type: ignore[no-untyped-def]
        return _tuple_input(value, info.field_name)

    @field_validator(
        "requirement_ids",
        "included_components",
        "included_paths",
        "included_behaviors",
        "excluded_components",
        "excluded_paths",
        "excluded_behaviors",
    )
    @classmethod
    def _unique_values(cls, value: tuple[str, ...], info) -> tuple[str, ...]:  # type: ignore[no-untyped-def]
        if len(set(value)) != len(value):
            raise ValueError(f"{info.field_name} must not contain duplicates")
        return value


class PlanStageDraft(_PlanBundleModel):
    """All caller-owned Stage definition fields; parent and status are action-owned."""

    stage_id: StrictStr = Field(min_length=1)
    ordinal: StrictInt = Field(ge=1)
    summary: StrictStr = Field(min_length=1)
    description: StrictStr = Field(min_length=1)
    depends_on_stage_ids: tuple[StrictStr, ...] = Field(max_length=14)
    entry_conditions: tuple[StrictStr, ...] = Field(max_length=100)
    expected_results: tuple[StrictStr, ...] = Field(max_length=100)
    completion_conditions: tuple[StrictStr, ...] = Field(min_length=1, max_length=100)
    speculative_start_forbidden: StrictBool | None = None
    default_agent_profile_id: StrictStr | None = Field(default=None, min_length=1)
    default_agent_profile_revision: StrictInt | None = Field(default=None, ge=1)
    default_agent_profile_digest: StrictStr | None = Field(default=None, min_length=1)
    coordinator_profile_id: StrictStr | None = Field(default=None, min_length=1)
    coordinator_profile_revision: StrictInt | None = Field(default=None, ge=1)
    coordinator_profile_digest: StrictStr | None = Field(default=None, min_length=1)

    @field_validator(
        "depends_on_stage_ids",
        "entry_conditions",
        "expected_results",
        "completion_conditions",
        mode="before",
    )
    @classmethod
    def _freeze_sequences(cls, value: object, info) -> tuple[object, ...]:  # type: ignore[no-untyped-def]
        return _tuple_input(value, info.field_name)

    def _validate_profile_triplet(self, prefix: str) -> None:
        values = tuple(
            getattr(self, f"{prefix}_{suffix}") for suffix in ("id", "revision", "digest")
        )
        if any(value is not None for value in values) and not all(
            value is not None for value in values
        ):
            raise ValueError(
                f"{prefix} profile references require ID, revision, and digest together"
            )

    @field_validator("speculative_start_forbidden")
    @classmethod
    def _boolean_or_omitted(cls, value: bool | None) -> bool | None:
        if value is not None and type(value) is not bool:
            raise TypeError("speculative_start_forbidden must be a boolean")
        return value

    @model_validator(mode="after")
    def _validate_optional_fields(self) -> Self:
        if (
            "speculative_start_forbidden" in self.model_fields_set
            and self.speculative_start_forbidden is None
        ):
            raise ValueError("speculative_start_forbidden must be omitted instead of null")
        self._validate_profile_triplet("default_agent_profile")
        self._validate_profile_triplet("coordinator_profile")
        return self


class PlanStageStructureUpdate(_PlanBundleModel):
    """One Stage's complete structural state for an atomic DAG update."""

    stage_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)
    ordinal: StrictInt = Field(ge=1)
    depends_on_stage_ids: tuple[StrictStr, ...] = Field(max_length=14)

    @field_validator("depends_on_stage_ids", mode="before")
    @classmethod
    def _freeze_dependencies(cls, value: object) -> tuple[object, ...]:
        return _tuple_input(value, "depends_on_stage_ids")


class PlanStageRevision(_PlanBundleModel):
    """One optimistic-concurrency precondition for a Stage deleted with its Plan."""

    stage_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)


class _PlanStructureAction(_PlanBundleModel):
    workspace_id: UUID
    request_id: StrictStr = Field(min_length=1, max_length=128)


class CreatePlanWithStagesCommand(_PlanStructureAction):
    action: Literal["create_plan_with_stages"] = "create_plan_with_stages"
    plan: PlanDraft
    stages: tuple[PlanStageDraft, ...] = Field(min_length=1, max_length=15)

    @field_validator("stages", mode="before")
    @classmethod
    def _freeze_stages(cls, value: object) -> tuple[object, ...]:
        return _tuple_input(value, "stages")

    @model_validator(mode="after")
    def _validate_stage_ids(self) -> Self:
        _unique_ids(self.stages, "stage_id", "stages")
        return self


class AddPlanStageCommand(_PlanStructureAction):
    action: Literal["add_plan_stage"] = "add_plan_stage"
    plan_id: StrictStr = Field(min_length=1)
    stage: PlanStageDraft


class UpdatePlanStructureCommand(_PlanStructureAction):
    action: Literal["update_plan_structure"] = "update_plan_structure"
    plan_id: StrictStr = Field(min_length=1)
    stage_updates: tuple[PlanStageStructureUpdate, ...] = Field(min_length=1, max_length=15)

    @field_validator("stage_updates", mode="before")
    @classmethod
    def _freeze_updates(cls, value: object) -> tuple[object, ...]:
        return _tuple_input(value, "stage_updates")

    @model_validator(mode="after")
    def _validate_stage_ids(self) -> Self:
        _unique_ids(self.stage_updates, "stage_id", "stage_updates")
        return self


class DeletePlanStageCommand(_PlanStructureAction):
    action: Literal["delete_plan_stage"] = "delete_plan_stage"
    plan_id: StrictStr = Field(min_length=1)
    stage_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)


class DeletePlanWithStagesCommand(_PlanStructureAction):
    action: Literal["delete_plan_with_stages"] = "delete_plan_with_stages"
    plan_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)
    stage_revisions: tuple[PlanStageRevision, ...] = Field(max_length=15)

    @field_validator("stage_revisions", mode="before")
    @classmethod
    def _freeze_revisions(cls, value: object) -> tuple[object, ...]:
        return _tuple_input(value, "stage_revisions")

    @model_validator(mode="after")
    def _validate_stage_ids(self) -> Self:
        _unique_ids(self.stage_revisions, "stage_id", "stage_revisions")
        return self


PlanBundleAction: TypeAlias = Annotated[
    CreatePlanWithStagesCommand
    | AddPlanStageCommand
    | UpdatePlanStructureCommand
    | DeletePlanStageCommand
    | DeletePlanWithStagesCommand,
    Field(discriminator="action"),
]
PlanBundleActionValue: TypeAlias = (
    CreatePlanWithStagesCommand
    | AddPlanStageCommand
    | UpdatePlanStructureCommand
    | DeletePlanStageCommand
    | DeletePlanWithStagesCommand
)


__all__ = [
    "AddPlanStageCommand",
    "CreatePlanWithStagesCommand",
    "DeletePlanStageCommand",
    "DeletePlanWithStagesCommand",
    "PlanBundleAction",
    "PlanBundleActionValue",
    "PlanDraft",
    "PlanStageDraft",
    "PlanStageRevision",
    "PlanStageStructureUpdate",
    "UpdatePlanStructureCommand",
]
