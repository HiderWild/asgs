"""Output helpers that preserve host terminal configuration."""

from __future__ import annotations

import errno
import io
import os
import stat
import sys
from typing import Any


class ClosedPipeError(RuntimeError):
    """The stdout pipe reader closed during an explicit CLI write."""


def _stream_is_pipe(stream: Any) -> bool:
    try:
        descriptor = stream.fileno()
        return stat.S_ISFIFO(os.fstat(descriptor).st_mode)
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _is_closed_pipe_error(error: OSError, stream: Any) -> bool:
    if isinstance(error, BrokenPipeError) or error.errno == errno.EPIPE:
        return True
    if getattr(error, "winerror", None) in {109, 232}:
        return True
    return os.name == "nt" and error.errno == errno.EINVAL and _stream_is_pipe(stream)


def _write_and_flush(stream: Any, output: bytes | str) -> None:
    try:
        stream.write(output)
        stream.flush()
    except OSError as error:
        if _is_closed_pipe_error(error, stream):
            raise ClosedPipeError from None
        raise


def configure_human_stdio() -> None:
    """Make human-facing streams resilient to unencodable terminal output."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="backslashreplace")
            except (ValueError, OSError, io.UnsupportedOperation, TypeError):
                continue


def write_json_bytes(payload: bytes) -> None:
    """Write JSON bytes with exactly a trailing LF to standard output."""
    output = payload.rstrip(b"\r\n") + b"\n"
    stream = sys.stdout
    buffer: Any = getattr(stream, "buffer", None)
    if buffer is not None:
        _write_and_flush(buffer, output)
        return

    _write_and_flush(stream, output.decode("utf-8"))


def silence_stdout_after_closed_pipe() -> None:
    """Prevent interpreter-shutdown flushes from re-reporting a handled pipe close."""
    replacement: int | None = None
    try:
        descriptor = sys.stdout.fileno()
        replacement = os.open(os.devnull, os.O_WRONLY)
        os.dup2(replacement, descriptor)
    except (AttributeError, OSError, TypeError, ValueError):
        return
    finally:
        if replacement is not None:
            try:
                os.close(replacement)
            except OSError:
                pass
