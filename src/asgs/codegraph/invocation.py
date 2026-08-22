"""Bounded invocation of the public CodeGraph command-line interface.

This module is the only place that starts the provider process. It returns raw
stdout bytes and never interprets them, so no caller can grow a dependency on
formatted provider output. It never opens the provider database, issues SQL, or
imports provider internals.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from asgs.errors import AsgsError, ErrorCode

__all__ = ["EXECUTABLE", "ProviderRunner", "cli_runner"]

ProviderRunner = Callable[[Sequence[str]], bytes]

EXECUTABLE = "codegraph"
_TIMEOUT = 20.0


def _unavailable(operation: str) -> AsgsError:
    """Return the stable unavailable error without leaking a filesystem path."""
    return AsgsError(
        ErrorCode.CODEGRAPH_UNAVAILABLE,
        "CodeGraph provider is unavailable.",
        details={"executable": EXECUTABLE, "operation": operation},
    )


def cli_runner(project_root: Path) -> ProviderRunner:
    """Return a bounded runner that invokes the public provider CLI in one root."""

    def run(arguments: Sequence[str]) -> bytes:
        operation = arguments[0] if arguments else ""
        resolved = shutil.which(EXECUTABLE)
        if resolved is None:
            raise _unavailable(operation)
        try:
            completed = subprocess.run(
                [resolved, *arguments],
                cwd=project_root,
                check=True,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=_TIMEOUT,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            raise _unavailable(operation) from None
        stdout = completed.stdout
        if not isinstance(stdout, bytes):
            raise _unavailable(operation)
        return stdout

    return run
