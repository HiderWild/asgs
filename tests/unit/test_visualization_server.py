"""Tests for the loopback-only visualization API server entry point."""

from __future__ import annotations

from pathlib import Path

import pytest

import asgs.visualization.server as server


def test_arguments_use_loopback_defaults() -> None:
    arguments = server._arguments([])  # noqa: SLF001

    assert arguments.host == "127.0.0.1"
    assert arguments.port == 9125
    assert arguments.catalog is None
    assert arguments.ui_origin == "http://127.0.0.1:8125"


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_arguments_accept_loopback_hosts(host: str) -> None:
    arguments = server._arguments(["--host", host])  # noqa: SLF001

    assert arguments.host == host


@pytest.mark.parametrize("port", [1, 65535])
def test_arguments_accept_port_boundaries(port: int) -> None:
    arguments = server._arguments(["--port", str(port)])  # noqa: SLF001

    assert arguments.port == port


@pytest.mark.parametrize("host", ["localhost", "0.0.0.0", "::", "127.0.0.2"])
def test_arguments_reject_non_loopback_hosts(host: str) -> None:
    with pytest.raises(SystemExit) as raised:
        server._arguments(["--host", host])  # noqa: SLF001

    assert raised.value.code == 2


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_arguments_reject_out_of_range_ports(port: int) -> None:
    with pytest.raises(SystemExit) as raised:
        server._arguments(["--port", str(port)])  # noqa: SLF001

    assert raised.value.code == 2


def test_arguments_parse_catalog_as_path(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.yaml"

    arguments = server._arguments(["--catalog", str(catalog)])  # noqa: SLF001

    assert arguments.catalog == catalog


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:8125",
        "https://127.0.0.1:8125",
        "http://127.0.0.1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:8125/path",
        "http://example.test:8125",
        "null",
    ],
)
def test_arguments_reject_noncanonical_ui_origins(origin: str) -> None:
    with pytest.raises(SystemExit) as raised:
        server._arguments(["--ui-origin", origin])  # noqa: SLF001

    assert raised.value.code == 2


def test_main_wires_catalog_host_port_and_exact_ui_origin_without_starting_a_real_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path = tmp_path / "catalog.yaml"
    catalog = object()
    app = object()
    observed: dict[str, object] = {}

    def workspace_catalog(path: Path) -> object:
        observed["catalog_path"] = path
        return catalog

    def create_app(received_catalog: object, *, ui_origin: str) -> object:
        observed["catalog"] = received_catalog
        observed["ui_origin"] = ui_origin
        return app

    def run(received_app: object, *, host: str, port: int) -> None:
        observed["app"] = received_app
        observed["host"] = host
        observed["port"] = port

    monkeypatch.setattr(server, "WorkspaceCatalog", workspace_catalog)
    monkeypatch.setattr(server, "create_app", create_app)
    monkeypatch.setattr(server.uvicorn, "run", run)

    server.main(
        [
            "--catalog",
            str(catalog_path),
            "--host",
            "::1",
            "--port",
            "4321",
            "--ui-origin",
            "http://[::1]:8126",
        ]
    )

    assert observed == {
        "catalog_path": catalog_path,
        "catalog": catalog,
        "ui_origin": "http://[::1]:8126",
        "app": app,
        "host": "::1",
        "port": 4321,
    }
