"""ProjectManifest ``extreme_parallel`` capability contracts (Phase 6B Task B1).

``extreme_parallel`` is the repository-level gate for speculative parallel
execution (design §2): only repos that opt in are affected.  It is an
optional StrictBool defaulting to False, so legacy manifests without the key
parse unchanged and ``extra="forbid"`` still rejects unknown fields.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectManifest, load_project_context, parse_project_manifest_bytes

_MANIFEST: dict[str, object] = {
    "schema": "asgs-project/v1",
    "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
    "project_name": "fixture",
    "state_root": ".agent-state",
    "engine_version": "0.1.0",
    "registry_revision": 1,
}


def _parse(data: dict[str, object]) -> ProjectManifest:
    return parse_project_manifest_bytes(
        yaml.safe_dump(data).encode("utf-8"), repo_path=".asgs.yaml"
    )


def test_extreme_parallel_defaults_to_false_when_absent() -> None:
    manifest = _parse(_MANIFEST)

    assert manifest.extreme_parallel is False


def test_extreme_parallel_accepts_explicit_true_and_false() -> None:
    enabled = _parse({**_MANIFEST, "extreme_parallel": True})
    assert enabled.extreme_parallel is True

    disabled = _parse({**_MANIFEST, "extreme_parallel": False})
    assert disabled.extreme_parallel is False


@pytest.mark.parametrize("value", ["true", "yes", "1", 1, 0, None, [], {}])
def test_extreme_parallel_rejects_non_boolean_values(value: object) -> None:
    with pytest.raises(AsgsError) as raised:
        _parse({**_MANIFEST, "extreme_parallel": value})

    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_extreme_parallel_non_bool_is_a_pydantic_validation_error() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ProjectManifest.model_validate({**_MANIFEST, "extreme_parallel": "true"})


def test_manifest_extra_forbid_still_rejects_unknown_fields() -> None:
    with pytest.raises(AsgsError) as raised:
        _parse({**_MANIFEST, "extreme_parallel": True, "unexpected": "field"})

    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_legacy_manifest_without_the_field_loads_as_false(tmp_path: Path) -> None:
    manifest_path = tmp_path / ".asgs.yaml"
    manifest_path.write_text(yaml.safe_dump(_MANIFEST), encoding="utf-8")

    context = load_project_context(tmp_path)

    assert context.manifest.extreme_parallel is False


def test_manifest_with_the_field_loads_through_the_filesystem_path(tmp_path: Path) -> None:
    manifest_path = tmp_path / ".asgs.yaml"
    manifest_path.write_text(
        yaml.safe_dump({**_MANIFEST, "extreme_parallel": True}), encoding="utf-8"
    )

    context = load_project_context(tmp_path)

    assert context.manifest.extreme_parallel is True
