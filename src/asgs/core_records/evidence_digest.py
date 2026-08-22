"""Definition digest anchors for one minimal TestEvidence record.

``record_test_evidence`` records the exact definition identity of the test
case and test binding it observed.  These are deliberate typed wrappers over
the shared ``definition_digest`` so a caller cannot silently record the digest
of the wrong kind of record.
"""

from __future__ import annotations

from asgs.core_records.models import TEST_CASE_RECORD_TYPES
from asgs.definitions import definition_digest
from asgs.records import LoadedRecord
from asgs.schema.models import Registry


def test_case_definition_digest(record: LoadedRecord, registry: Registry) -> str:
    """Return the definition digest of one declared test case record."""
    if type(record) is not LoadedRecord or record.type not in TEST_CASE_RECORD_TYPES:
        raise ValueError("test case definition digest requires a test case record")
    return definition_digest(record, registry)


def test_binding_definition_digest(record: LoadedRecord, registry: Registry) -> str:
    """Return the definition digest of one declared TestBinding record."""
    if type(record) is not LoadedRecord or record.type != "TestBinding":
        raise ValueError("test binding definition digest requires a TestBinding record")
    return definition_digest(record, registry)


__all__ = ["test_binding_definition_digest", "test_case_definition_digest"]
