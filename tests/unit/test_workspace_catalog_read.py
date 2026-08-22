"""Unit coverage for read-only workspace catalog listings."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.workspaces import WorkspaceCatalog


_PROJECT_A = UUID("11111111-1111-4111-8111-111111111111")
_PROJECT_B = UUID("22222222-2222-4222-8222-222222222222")
_WORKSPACE_A = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
_WORKSPACE_B = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
_WORKSPACE_C = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")


def _write_catalog(path: Path, roots: dict[str, Path]) -> None:
    document = {
        "schema": "asgs-workspace-catalog/v1",
        "workspaces": {
            str(_PROJECT_B): {
                str(_WORKSPACE_C): {
                    "branch": "third",
                    "project_name": "project-b",
                    "root": str(roots["third"]),
                }
            },
            str(_PROJECT_A): {
                str(_WORKSPACE_B): {
                    "branch": "second",
                    "project_name": "project-a",
                    "root": str(roots["second"]),
                },
                str(_WORKSPACE_A): {
                    "branch": "first",
                    "project_name": "project-a",
                    "root": str(roots["first"]),
                },
            },
        },
    }
    path.parent.mkdir()
    path.write_bytes(yaml.safe_dump(document, sort_keys=False).encode("utf-8"))


def test_list_all_returns_an_empty_tuple_when_the_catalog_does_not_exist(tmp_path: Path) -> None:
    catalog = WorkspaceCatalog(tmp_path / "local" / "workspaces.yaml")

    assert catalog.list_all() == ()


def test_list_all_sorts_records_by_project_and_workspace_identifier(tmp_path: Path) -> None:
    catalog_path = tmp_path / "local" / "workspaces.yaml"
    roots = {
        "first": tmp_path / "first",
        "second": tmp_path / "second",
        "third": tmp_path / "third",
    }
    _write_catalog(catalog_path, roots)

    workspaces = WorkspaceCatalog(catalog_path).list_all()

    assert [
        (str(workspace.project_id), str(workspace.workspace_id)) for workspace in workspaces
    ] == [
        (str(_PROJECT_A), str(_WORKSPACE_A)),
        (str(_PROJECT_A), str(_WORKSPACE_B)),
        (str(_PROJECT_B), str(_WORKSPACE_C)),
    ]


def test_list_all_does_not_modify_catalog_bytes(tmp_path: Path) -> None:
    catalog_path = tmp_path / "local" / "workspaces.yaml"
    roots = {
        "first": tmp_path / "first",
        "second": tmp_path / "second",
        "third": tmp_path / "third",
    }
    _write_catalog(catalog_path, roots)
    before = catalog_path.read_bytes()

    WorkspaceCatalog(catalog_path).list_all()

    assert catalog_path.read_bytes() == before


def test_list_all_rejects_duplicate_catalog_keys(tmp_path: Path) -> None:
    """A catalog with a repeated key is invalid, never silent last-wins."""
    catalog_path = tmp_path / "local" / "workspaces.yaml"
    catalog_path.parent.mkdir()
    catalog_path.write_text(
        "schema: asgs-workspace-catalog/v1\n"
        "schema: asgs-workspace-catalog/v1\n"
        "workspaces: {}\n",
        encoding="utf-8",
    )

    with pytest.raises(AsgsError) as caught:
        WorkspaceCatalog(catalog_path).list_all()

    assert caught.value.code is ErrorCode.INVALID_REGISTRY
