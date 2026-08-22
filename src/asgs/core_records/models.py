"""Shared type-family facts for the strict Phase 1C core records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from typing import Literal, cast

from asgs.schema.models import Registry, _deep_freeze
from asgs.schema.registry import load_registry_bytes


CONTRACT_RECORD_TYPES = frozenset(
    {
        "HttpContract",
        "CliContract",
        "EventContract",
        "FileContract",
        "CallableContract",
    }
)
TEST_CASE_RECORD_TYPES = frozenset({"ModuleTestCase", "UserJourneyTestCase"})
CORE_RECORD_TYPES = frozenset(
    {
        "Requirement",
        "Plan",
        "PlanStage",
        "Task",
        "AgentBootstrapProfile",
        *CONTRACT_RECORD_TYPES,
        *TEST_CASE_RECORD_TYPES,
        "TestBinding",
        "TestEvidence",
        "TaskResult",
        "StageResult",
    }
)


def is_core_record_type(record_type: object) -> bool:
    """Return whether one exact type name belongs to the strict core family."""
    return type(record_type) is str and record_type in CORE_RECORD_TYPES


@lru_cache(maxsize=1)
def _installed_core_registry() -> Registry:
    """Load the one packaged Registry that opts a project into core semantics."""
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def is_core_registry(registry: Registry) -> bool:
    """Identify the installed core template without hijacking a similar custom Registry."""
    return type(registry) is Registry and registry == _installed_core_registry()


_MISSING = object()
_MUTATION_IDENTITY_FIELDS = frozenset({"id", "type", "_meta"})


def _strict_value_equal(left: object, right: object) -> bool:
    """Compare frozen JSON-like values without Python numeric coercion."""
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping):
        if not isinstance(right, Mapping) or set(left) != set(right):
            return False
        return all(_strict_value_equal(left[key], right[key]) for key in left)
    if type(left) is tuple:
        return (
            isinstance(right, tuple)
            and len(left) == len(right)
            and all(
                _strict_value_equal(left_item, right_item)
                for left_item, right_item in zip(left, right, strict=True)
            )
        )
    return left == right


def _actual_updated_fields(
    before_data: Mapping[str, object] | None, after_data: Mapping[str, object] | None
) -> frozenset[str]:
    if before_data is None or after_data is None:
        return frozenset()
    return frozenset(
        field
        for field in set(before_data) | set(after_data)
        if field not in _MUTATION_IDENTITY_FIELDS
        and not _strict_value_equal(
            before_data.get(field, _MISSING), after_data.get(field, _MISSING)
        )
    )


@dataclass(frozen=True)
class CoreMutationContext:
    """The mutation facts needed to judge a final state without blaming providers.

    A final RecordSet alone cannot tell whether a retired Requirement was just
    added to a Plan, or whether an existing Plan merely outlived a provider
    change.  The same distinction is needed for explicit embedded-anchor
    removal versus a silent whole-list replacement.
    """

    record_id: str
    record_type: str
    operation: Literal["create", "update", "delete"]
    before_data: Mapping[str, object] | None
    after_data: Mapping[str, object] | None
    changed_fields: frozenset[str]
    explicit_embedded_removals: frozenset[tuple[str, str]]
    operation_shapes: tuple[tuple[str, str], ...] = ()
    command_name: str | None = None

    def __post_init__(self) -> None:
        if type(self.record_id) is not str or not self.record_id:
            raise TypeError("record_id must be a non-empty string")
        if type(self.record_type) is not str or not self.record_type:
            raise TypeError("record_type must be a non-empty string")
        if self.operation not in {"create", "update", "delete"}:
            raise ValueError("operation must be create, update, or delete")
        if self.command_name is not None and (
            type(self.command_name) is not str or not self.command_name
        ):
            raise TypeError("command_name must be a non-empty string or None")
        for name, data in (("before_data", self.before_data), ("after_data", self.after_data)):
            if data is not None and not isinstance(data, Mapping):
                raise TypeError(f"{name} must be a string-keyed mapping or None")
            if data is not None:
                frozen = _deep_freeze(data)
                if not isinstance(frozen, Mapping) or any(type(key) is not str for key in frozen):
                    raise TypeError(f"{name} must be a string-keyed mapping or None")
                object.__setattr__(self, name, cast(Mapping[str, object], frozen))
        for data in (self.before_data, self.after_data):
            if data is not None and (
                data.get("id") != self.record_id or data.get("type") != self.record_type
            ):
                raise ValueError("mutation context data must match its record identity")
        if self.operation == "create" and (self.before_data is not None or self.after_data is None):
            raise ValueError("create contexts require only an after record")
        if self.operation == "update" and (self.before_data is None or self.after_data is None):
            raise ValueError("update contexts require before and after records")
        if self.operation == "delete" and (self.before_data is None or self.after_data is not None):
            raise ValueError("delete contexts require only a before record")
        if type(self.changed_fields) is not frozenset:
            raise TypeError("changed_fields must be a frozenset of strings")
        changed_fields = self.changed_fields
        if any(type(field) is not str for field in changed_fields):
            raise TypeError("changed_fields must contain strings")
        if type(self.operation_shapes) is not tuple or any(
            type(item) is not tuple
            or len(item) != 2
            or type(item[0]) is not str
            or type(item[1]) is not str
            for item in self.operation_shapes
        ):
            raise TypeError("operation_shapes must be a tuple of operation and field pairs")
        if type(self.explicit_embedded_removals) is not frozenset:
            raise TypeError("explicit_embedded_removals must be a frozenset of string pairs")
        removals = self.explicit_embedded_removals
        if any(
            type(item) is not tuple
            or len(item) != 2
            or type(item[0]) is not str
            or type(item[1]) is not str
            for item in removals
        ):
            raise TypeError("explicit embedded removals must contain string pairs")
        actual_changed_fields = (
            _actual_updated_fields(self.before_data, self.after_data)
            if self.operation == "update"
            else frozenset()
        )
        object.__setattr__(self, "changed_fields", changed_fields | actual_changed_fields)
        object.__setattr__(self, "explicit_embedded_removals", removals)


__all__ = [
    "CONTRACT_RECORD_TYPES",
    "CoreMutationContext",
    "CORE_RECORD_TYPES",
    "TEST_CASE_RECORD_TYPES",
    "is_core_record_type",
    "is_core_registry",
]
