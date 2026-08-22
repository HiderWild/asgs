"""Tests for the loopback-only packaged visualization UI server."""

from __future__ import annotations

import httpx
import pytest

import asgs.visualization.ui_server as ui_server


@pytest.mark.asyncio
async def test_create_app_serves_health_and_packaged_ui_assets() -> None:
    app = ui_server.create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        health = await client.get("/healthz")
        index = await client.get("/")
        javascript = await client.get("/app.js")
        stylesheet = await client.get("/styles.css")
        tokens = await client.get("/styles/tokens.css")
        layout = await client.get("/styles/layout.css")
        components = await client.get("/styles/components.css")
        project_structure = await client.get("/styles/project-structure.css")
        motion = await client.get("/styles/motion.css")

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert index.status_code == 200
    assert "<title>ASGS 项目工作台</title>" in index.text
    assert '<script type="module" src="app.js"></script>' in index.text
    assert javascript.status_code == 200
    assert stylesheet.status_code == 200
    assert tokens.status_code == 200
    assert layout.status_code == 200
    assert components.status_code == 200
    assert project_structure.status_code == 200
    assert motion.status_code == 200


def test_arguments_use_loopback_defaults() -> None:
    arguments = ui_server._arguments([])  # noqa: SLF001

    assert arguments.host == "127.0.0.1"
    assert arguments.port == 8125


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_arguments_accept_loopback_hosts(host: str) -> None:
    arguments = ui_server._arguments(["--host", host])  # noqa: SLF001

    assert arguments.host == host


@pytest.mark.parametrize("host", ["localhost", "0.0.0.0", "::", "127.0.0.2"])
def test_arguments_reject_non_loopback_hosts(host: str) -> None:
    with pytest.raises(SystemExit) as raised:
        ui_server._arguments(["--host", host])  # noqa: SLF001

    assert raised.value.code == 2


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_arguments_reject_out_of_range_ports(port: int) -> None:
    with pytest.raises(SystemExit) as raised:
        ui_server._arguments(["--port", str(port)])  # noqa: SLF001

    assert raised.value.code == 2


def test_main_wires_the_packaged_app_to_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    app = object()
    observed: dict[str, object] = {}

    def create_app() -> object:
        observed["create_app"] = True
        return app

    def run(received_app: object, *, host: str, port: int) -> None:
        observed["app"] = received_app
        observed["host"] = host
        observed["port"] = port

    monkeypatch.setattr(ui_server, "create_app", create_app)
    monkeypatch.setattr(ui_server.uvicorn, "run", run)

    ui_server.main(["--host", "::1", "--port", "4321"])

    assert observed == {"create_app": True, "app": app, "host": "::1", "port": 4321}
