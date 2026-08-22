"""File gateway MCP wire DTO contracts (file gateway plan task 3).

The four ``asgs_file_*`` request DTOs are closed tagged actions (action
literal + canonical workspace id + request id) with a strict
``additionalProperties=False`` schema.  ``rel_path`` is a plain strict
string validated by the handler (so invalid paths keep the domain error
envelope), the read ``limit`` is bounded to the 8 MiB single-read cap, and
the replies are frozen, closed, and pin the reviewed wire shapes.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from asgs.mcp.models import (
    FileCloseReply,
    FileCloseRequestDto,
    FileOpenReply,
    FileOpenRequestDto,
    FileReadReply,
    FileReadRequestDto,
    FileWriteReply,
    FileWriteRequestDto,
)

_WORKSPACE_ID = str(uuid4())


def _open_dto(**overrides: object) -> FileOpenRequestDto:
    values: dict[str, object] = {
        "action": "file_open",
        "workspace_id": _WORKSPACE_ID,
        "request_id": "file-open-unit",
        "rel_path": "notes/contract.md",
        "mode": "read",
    }
    values.update(overrides)
    return FileOpenRequestDto.model_validate(values)


def test_open_dto_accepts_read_and_write_modes() -> None:
    for mode in ("read", "write"):
        dto = _open_dto(mode=mode)
        assert dto.action == "file_open"
        assert dto.workspace_id == _WORKSPACE_ID
        assert dto.rel_path == "notes/contract.md"
        assert dto.mode == mode


def test_open_dto_is_a_closed_tagged_action_schema() -> None:
    schema = FileOpenRequestDto.model_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {
        "action",
        "workspace_id",
        "request_id",
        "rel_path",
        "mode",
    }
    assert schema["properties"]["action"]["const"] == "file_open"
    assert schema["properties"]["mode"]["enum"] == ["read", "write"]
    for forbidden in ("record_type", "record_id", "repo_path", "yaml", "mutations"):
        assert forbidden not in schema["properties"]


def test_open_dto_rejects_unknown_action_and_mode() -> None:
    with pytest.raises(ValidationError):
        _open_dto(action="file_open_other")
    with pytest.raises(ValidationError):
        _open_dto(mode="append")


def test_open_dto_rejects_non_canonical_workspace_ids() -> None:
    for bad_id in ("not-a-uuid", "0" * 32, str(uuid4()).upper()):
        with pytest.raises(ValidationError):
            _open_dto(workspace_id=bad_id)


def test_open_dto_rejects_extra_fields_in_strict_closed_mode() -> None:
    with pytest.raises(ValidationError):
        _open_dto(extra="x")
    with pytest.raises(ValidationError):
        _open_dto(transaction_id="mcp-" + "0" * 64)


def test_open_dto_rejects_non_string_path_and_request_ids() -> None:
    with pytest.raises(ValidationError):
        _open_dto(rel_path=42)
    with pytest.raises(ValidationError):
        _open_dto(request_id=42)
    with pytest.raises(ValidationError):
        _open_dto(request_id="")  # min length 1
    with pytest.raises(ValidationError):
        _open_dto(request_id="x" * 129)  # max length 128


def test_read_dto_bounds_the_single_read_limit() -> None:
    for limit in (1, 8388608):
        dto = FileReadRequestDto(
            action="file_read",
            workspace_id=_WORKSPACE_ID,
            request_id="file-read-unit",
            handle_id="handle.1",
            limit=limit,
        )
        assert dto.limit == limit
    for bad_limit in (0, -1, 8388609):
        with pytest.raises(ValidationError):
            FileReadRequestDto(
                action="file_read",
                workspace_id=_WORKSPACE_ID,
                request_id="file-read-unit",
                handle_id="handle.1",
                limit=bad_limit,
            )


def test_read_dto_rejects_non_string_limit_in_strict_mode() -> None:
    with pytest.raises(ValidationError):
        FileReadRequestDto(
            action="file_read",
            workspace_id=_WORKSPACE_ID,
            request_id="file-read-unit",
            handle_id="handle.1",
            limit="1024",
        )


def test_read_dto_is_a_closed_schema_without_path_surface() -> None:
    schema = FileReadRequestDto.model_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {
        "action",
        "workspace_id",
        "request_id",
        "handle_id",
        "limit",
    }
    for forbidden in ("path", "path_abs", "root", "repo_path"):
        assert forbidden not in schema["properties"]


def test_write_dto_accepts_text_content_and_rejects_binary() -> None:
    dto = FileWriteRequestDto(
        action="file_write",
        workspace_id=_WORKSPACE_ID,
        request_id="file-write-unit",
        handle_id="handle.1",
        content="line one\nline two 中文\n",
    )
    assert dto.content == "line one\nline two 中文\n"
    with pytest.raises(ValidationError):
        FileWriteRequestDto(
            action="file_write",
            workspace_id=_WORKSPACE_ID,
            request_id="file-write-unit",
            handle_id="handle.1",
            content=b"\x00\x01",  # strict text only; base64 awaits v1.1
        )


def test_close_dto_accepts_only_the_closed_action_fields() -> None:
    dto = FileCloseRequestDto(
        action="file_close",
        workspace_id=_WORKSPACE_ID,
        request_id="file-close-unit",
        handle_id="handle.1",
    )
    assert dto.action == "file_close"
    with pytest.raises(ValidationError):
        FileCloseRequestDto(
            action="file_close",
            workspace_id=_WORKSPACE_ID,
            request_id="file-close-unit",
            handle_id="handle.1",
            extra="x",
        )


def test_open_reply_pins_the_wire_shape() -> None:
    reply = FileOpenReply(handle_id="token", size=17)
    assert reply.model_dump(mode="json") == {"handle_id": "token", "size": 17}
    with pytest.raises(ValidationError):
        FileOpenReply(handle_id="token", size="17")  # strict int


def test_read_reply_requires_text_content() -> None:
    reply = FileReadReply(content="payload")
    assert reply.model_dump(mode="json") == {"content": "payload"}
    with pytest.raises(ValidationError):
        FileReadReply(content=b"payload")  # strict text


def test_write_reply_pins_bytes_written() -> None:
    reply = FileWriteReply(bytes_written=5)
    assert reply.model_dump(mode="json") == {"bytes_written": 5}


def test_close_reply_is_the_empty_frozen_reply() -> None:
    assert FileCloseReply().model_dump(mode="json") == {}


def test_replies_are_frozen_and_reject_extra_fields() -> None:
    reply = FileOpenReply(handle_id="token", size=1)
    with pytest.raises(ValidationError):
        FileOpenReply(handle_id="token", size=1, extra="x")
    with pytest.raises(ValidationError):  # pydantic frozen_instance error
        reply.handle_id = "other"
