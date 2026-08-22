"""Stable application error identifiers and exception shape."""

from __future__ import annotations

import sys
from enum import Enum
from typing import Any


class _StrEnumCompat(str, Enum):
    """Python 3.10 fallback matching the string form of ``enum.StrEnum``."""

    __str__ = str.__str__


if sys.version_info >= (3, 11):
    from enum import StrEnum
else:  # pragma: no cover - exercised only on Python 3.10.
    StrEnum = _StrEnumCompat


__all__ = ["AsgsError", "ErrorCode", "StrEnum"]


class ErrorCode(StrEnum):
    """Machine-readable failures emitted by the read model."""

    PROJECT_NOT_FOUND = "project_not_found"
    INVALID_PROJECT = "invalid_project"
    INVALID_REPO_PATH = "invalid_repo_path"
    RECORD_PATH_MISMATCH = "record_path_mismatch"
    INVALID_REGISTRY = "invalid_registry"
    INVALID_RECORD = "invalid_record"
    INVALID_REFERENCE = "invalid_reference"
    REFERENCE_TYPE_MISMATCH = "reference_type_mismatch"
    REFERENCE_ANCHOR_MISSING = "reference_anchor_missing"
    INVALID_STATE_TRANSITION = "invalid_state_transition"
    DEPENDENCY_CYCLE = "dependency_cycle"
    DEPENDENCY_CROSS_PLAN = "dependency_cross_plan"
    DEPENDENCY_RESULT_UNAVAILABLE = "dependency_result_unavailable"
    SPECULATIVE_START_FORBIDDEN = "speculative_start_forbidden"
    MOCK_UNAVAILABLE = "mock_unavailable"
    INVALID_QUERY = "invalid_query"
    RECORD_NOT_FOUND = "record_not_found"
    WORKSPACE_AMBIGUOUS = "workspace_ambiguous"
    WORKSPACE_NOT_FOUND = "workspace_not_found"
    INVALID_WORKSPACE = "invalid_workspace"
    WORKTREE_NOT_FOUND = "worktree_not_found"
    REFERENCE_VIOLATION = "REFERENCE_VIOLATION"
    REVISION_CONFLICT = "REVISION_CONFLICT"
    WRITE_LOCKED = "WRITE_LOCKED"
    WRITE_FORBIDDEN = "write_forbidden"
    DAEMON_UNAVAILABLE = "DAEMON_UNAVAILABLE"
    SCHEMA_VERSION_MISMATCH = "SCHEMA_VERSION_MISMATCH"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    UNTRUSTED_CONTENT = "UNTRUSTED_CONTENT"
    REQUEST_ID_REUSED = "REQUEST_ID_REUSED"
    VERSION_UNAVAILABLE = "VERSION_UNAVAILABLE"
    ENGINE_VERSION_UNSUPPORTED = "ENGINE_VERSION_UNSUPPORTED"
    GIT_SNAPSHOT_READ_FAILED = "GIT_SNAPSHOT_READ_FAILED"
    GIT_HEAD_UNAVAILABLE = "GIT_HEAD_UNAVAILABLE"
    GIT_HEAD_CHANGED = "GIT_HEAD_CHANGED"
    TEST_FIX_STALE = "test_fix_stale"
    TEST_FIX_AMBIGUOUS = "test_fix_ambiguous"
    COMMITTED_ASGS_STATE_NOT_FOUND = "COMMITTED_ASGS_STATE_NOT_FOUND"
    INVALID_PROJECT_STRUCTURE = "INVALID_PROJECT_STRUCTURE"
    CODEGRAPH_UNAVAILABLE = "CODEGRAPH_UNAVAILABLE"
    CODEGRAPH_NOT_INITIALIZED = "CODEGRAPH_NOT_INITIALIZED"
    CODEGRAPH_STATUS_UNREADABLE = "CODEGRAPH_STATUS_UNREADABLE"
    FILE_NOT_FOUND = "file_not_found"
    FILE_HANDLE_INVALID = "file_handle_invalid"
    FILE_HANDLE_LIMIT = "file_handle_limit"
    FILE_IO_ERROR = "file_io_error"
    FILE_DECODE_ERROR = "file_decode_error"
    FILE_GATEWAY_TIMEOUT = "file_gateway_timeout"
    FILE_GATEWAY_INIT_FAILED = "file_gateway_init_failed"
    FILE_GATEWAY_UNAVAILABLE = "file_gateway_unavailable"
    FILE_TOO_LARGE = "file_too_large"


class AsgsError(RuntimeError):
    """A domain error with a stable code and optional structured details."""

    def __init__(self, code: ErrorCode, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.args = (code, message, details)

    def __str__(self) -> str:
        return self.message
