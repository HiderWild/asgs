"""Stored record revision and optimistic concurrency gate behavior."""

from __future__ import annotations

from types import MappingProxyType

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.transactions.locking import record_revision, require_revision


def test_record_revision_defaults_to_zero_when_metadata_is_absent() -> None:
    assert record_revision(MappingProxyType({"id": "task.example"})) == 0


def test_record_revision_accepts_immutable_loader_mappings() -> None:
    metadata = MappingProxyType({"revision": 7})
    record = MappingProxyType({"_meta": metadata})

    assert record_revision(record) == 7


@pytest.mark.parametrize(
    "metadata",
    [None, [], "metadata", {}, {"revision": True}, {"revision": -1}, {"revision": 1.0}],
    ids=[
        "none",
        "list",
        "string",
        "missing-revision",
        "bool-revision",
        "negative-revision",
        "float-revision",
    ],
)
def test_record_revision_rejects_invalid_stored_metadata(metadata: object) -> None:
    with pytest.raises(AsgsError) as caught:
        record_revision({"_meta": metadata})

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_require_revision_returns_none_for_a_matching_revision() -> None:
    assert require_revision({"_meta": {"revision": 3}}, 3) is None


def test_require_revision_reports_expected_and_actual_without_mutating_the_record() -> None:
    record: dict[str, object] = {"id": "task.example", "_meta": {"revision": 4}}
    before = {"id": "task.example", "_meta": {"revision": 4}}

    with pytest.raises(AsgsError) as caught:
        require_revision(record, 5)

    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert caught.value.details == {"expected": 5, "actual": 4}
    assert record == before


@pytest.mark.parametrize("expected", [True, -1, 1.0], ids=["bool", "negative", "float"])
def test_require_revision_rejects_invalid_expected_revisions(expected: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        require_revision({}, expected)  # type: ignore[arg-type]


def test_require_revision_reports_invalid_stored_metadata_before_conflict() -> None:
    with pytest.raises(AsgsError) as caught:
        require_revision({"_meta": {"revision": "4"}}, 4)

    assert caught.value.code is ErrorCode.INVALID_RECORD
