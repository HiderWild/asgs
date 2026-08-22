"""Immutable, registry-validated project records."""

from asgs.records.loader import (
    LoadedRecord,
    RecordSet,
    load_record,
    load_record_bytes,
    load_records,
)
from asgs.records.meta import (
    MetadataFailureReason,
    MetadataState,
    ParsedRecordMetadata,
    RecordMeta,
    RecordMetadataError,
    effective_revision,
    migration_missing_fields,
    parse_record_meta,
    parse_record_metadata,
    thaw_json,
    validate_live_record_metadata,
    with_migrated_meta,
    with_record_meta,
)
from asgs.records.set_validation import (
    RecordSetDiagnostic,
    diagnose_final_record_set,
    validate_final_record_set,
)
from asgs.records.validation import (
    collect_stable_anchors,
    stored_record_shape,
    validate_field_value,
    validate_record_shape,
    validate_value_kind,
)

__all__ = [
    "LoadedRecord",
    "MetadataFailureReason",
    "MetadataState",
    "ParsedRecordMetadata",
    "RecordMeta",
    "RecordMetadataError",
    "RecordSet",
    "RecordSetDiagnostic",
    "collect_stable_anchors",
    "effective_revision",
    "diagnose_final_record_set",
    "migration_missing_fields",
    "load_record",
    "load_record_bytes",
    "load_records",
    "parse_record_meta",
    "parse_record_metadata",
    "stored_record_shape",
    "thaw_json",
    "validate_field_value",
    "validate_final_record_set",
    "validate_record_shape",
    "validate_value_kind",
    "validate_live_record_metadata",
    "with_migrated_meta",
    "with_record_meta",
]
