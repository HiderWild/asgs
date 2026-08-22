"""Loopback-only Uvicorn entry point for the visualization API."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from asgs.application import workspace_catalog_path
from asgs.visualization.api import _validate_ui_origin, create_app
from asgs.workspaces import WorkspaceCatalog


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the local ASGS visualization API.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=9125, type=int)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--ui-origin", default="http://127.0.0.1:8125")
    arguments = parser.parse_args(argv)
    if arguments.host not in _LOOPBACK_HOSTS:
        parser.error("--host must be 127.0.0.1 or ::1")
    if not 1 <= arguments.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        arguments.ui_origin = _validate_ui_origin(arguments.ui_origin)
    except (TypeError, ValueError):
        parser.error("--ui-origin must be an exact HTTP loopback origin with a port")
    return arguments


def main(argv: Sequence[str] | None = None) -> None:
    """Start a loopback-bound ASGS visualization API for one exact UI origin."""
    arguments = _arguments(argv)
    catalog_path = arguments.catalog if arguments.catalog is not None else workspace_catalog_path()
    uvicorn.run(
        create_app(WorkspaceCatalog(catalog_path), ui_origin=arguments.ui_origin),
        host=arguments.host,
        port=arguments.port,
    )


if __name__ == "__main__":  # pragma: no cover - module entry point.
    main()
