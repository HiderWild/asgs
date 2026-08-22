"""Loopback-only server for the packaged ASGS visualization UI."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from importlib.resources import files
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})


class _NoStoreMiddleware:
    """Force the browser to refetch SPA assets instead of serving stale files."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(name == b"cache-control" for name, _value in headers):
                    headers.append((b"cache-control", b"no-store"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_header)


def _ui_directory() -> Path:
    """Return installed UI resources, with a source-tree fallback for editable use."""
    resource = files("asgs.visualization").joinpath("ui")
    if resource.is_dir():
        return Path(str(resource))
    source_ui = Path(__file__).resolve().parents[3] / "ui"
    if source_ui.is_dir():
        return source_ui
    raise RuntimeError("ASGS visualization UI assets are not installed")


async def _healthz(_request: Request) -> Response:
    return JSONResponse({"status": "ok"})


def create_app() -> Starlette:
    """Build the local UI app from resources installed with the ASGS package."""
    return Starlette(
        routes=[
            Route("/healthz", _healthz, methods=["GET"]),
            Mount("/", app=StaticFiles(directory=_ui_directory(), html=True), name="ui"),
        ],
        middleware=[Middleware(_NoStoreMiddleware)],
    )


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the local ASGS visualization UI.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8125, type=int)
    arguments = parser.parse_args(argv)
    if arguments.host not in _LOOPBACK_HOSTS:
        parser.error("--host must be 127.0.0.1 or ::1")
    if not 1 <= arguments.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    return arguments


def main(argv: Sequence[str] | None = None) -> None:
    """Start a loopback-bound ASGS visualization UI server."""
    arguments = _arguments(argv)
    uvicorn.run(create_app(), host=arguments.host, port=arguments.port)


if __name__ == "__main__":  # pragma: no cover - module entry point.
    main()
