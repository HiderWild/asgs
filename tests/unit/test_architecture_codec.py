"""Byte-level wire contract for the isolated architecture asset codecs."""

from __future__ import annotations

import pytest

from asgs.architecture.codec import (
    ArchitectureAssetError,
    dump_architecture_guide,
    dump_architecture_links,
    load_architecture_guide_bytes,
    load_architecture_links_bytes,
)
from asgs.architecture.models import (
    GUIDE_SCHEMA,
    ArchitectureCodeLocation,
    ArchitectureCoverage,
    ArchitectureGuide,
    ArchitectureSection,
)

_REPO_PATH = ".agent-state/assets/architecture/architecture.main.yaml"
_LINKS_REPO_PATH = ".agent-state/assets/architecture-links/Plan/plan.example.yaml"
_COMMIT_40 = "a" * 40

_GUIDE_YAML = (
    "schema: asgs-architecture-guide/v1\n"
    "id: architecture.main\n"
    "asset_revision: 1\n"
    "source_commit: " + _COMMIT_40 + "\n"
    "title: ASGS architecture guide\n"
    "summary: quick reference of business meaning and code locations\n"
    "coverage:\n"
    "  include_paths:\n"
    "  - src/\n"
    "  - ui/\n"
    "  exclude_paths:\n"
    "  - src/generated/\n"
    "sections:\n"
    "- id: module.planning\n"
    "  kind: module\n"
    "  title: Planning core\n"
    "  summary: manages requirements, plans, stages and tasks\n"
    "  responsibilities:\n"
    "  - checks plan structure\n"
    "  code_locations:\n"
    "  - kind: directory\n"
    "    path: src/asgs/plans/\n"
    "  - kind: symbol_hint\n"
    "    path: src/asgs/plans/dependency_graph.py\n"
    "    symbol: build_plan_stage_dependency_graph\n"
    "  relations:\n"
    "  - target_section_id: module.transactions\n"
    "    kind: uses\n"
    "    summary: writes through multi-record transactions\n"
    "  attributes: {}\n"
    "attributes: {}\n"
).encode("utf-8")

_GUIDE_YAML_UNICODE = (
    "schema: asgs-architecture-guide/v1\n"
    "id: architecture.main\n"
    "asset_revision: 1\n"
    "source_commit: " + _COMMIT_40 + "\n"
    "title: ASGS 架构说明\n"
    "summary: 业务含义与代码位置的快速参考\n"
    "sections:\n"
    "- id: module.planning\n"
    "  kind: module\n"
    "  title: 规划核心\n"
    "  summary: 管理 Requirement、Plan、Stage 与 Task\n"
    "  responsibilities:\n"
    "  - 检查计划结构\n"
    "  code_locations:\n"
    "  - kind: directory\n"
    "    path: src/asgs/plans/\n"
    "attributes: {}\n"
).encode("utf-8")

_LINKS_YAML = (
    "schema: asgs-architecture-links/v1\n"
    "asset_revision: 1\n"
    "subject:\n"
    "  kind: Plan\n"
    "  id: plan.example\n"
    "materials:\n"
    "- kind: architecture_guide\n"
    "  guide_id: architecture.main\n"
    "  section_ids:\n"
    "  - module.planning\n"
    "  note: 实施前快速了解规划模块\n"
).encode("utf-8")


def test_guide_round_trip_is_byte_stable() -> None:
    guide = load_architecture_guide_bytes(_GUIDE_YAML, _REPO_PATH)

    assert dump_architecture_guide(guide) == _GUIDE_YAML


def test_guide_round_trip_is_byte_stable_with_unicode() -> None:
    guide = load_architecture_guide_bytes(_GUIDE_YAML_UNICODE, _REPO_PATH)

    assert dump_architecture_guide(guide) == _GUIDE_YAML_UNICODE


def test_links_round_trip_is_byte_stable() -> None:
    links = load_architecture_links_bytes(_LINKS_YAML, _LINKS_REPO_PATH)

    assert dump_architecture_links(links) == _LINKS_YAML


def test_round_trip_preserves_unknown_attributes_fields() -> None:
    payload = _with_guide_attributes(
        "attributes:\n"
        "  future:\n"
        "    flag: true\n"
        "    nested:\n"
        "    - 1\n"
        "    - 2\n"
        "  nothing: null\n"
        "  label: arbitrary value\n"
    )
    guide = load_architecture_guide_bytes(payload, _REPO_PATH)

    assert guide.attributes["label"] == "arbitrary value"
    assert guide.attributes["nothing"] is None
    assert dump_architecture_guide(guide) == payload


def _with_guide_attributes(block: str) -> bytes:
    prefix, _, _ = _GUIDE_YAML.rpartition(b"attributes: {}\n")
    return prefix + block.encode("utf-8")


def test_dump_uses_utf8_lf_and_one_trailing_newline() -> None:
    guide = load_architecture_guide_bytes(_GUIDE_YAML, _REPO_PATH)
    payload = dump_architecture_guide(guide)

    payload.decode("utf-8")
    assert b"\r" not in payload
    assert payload.endswith(b"\n")
    assert not payload.endswith(b"\n\n")


def test_dump_emits_stable_field_order() -> None:
    guide = load_architecture_guide_bytes(_GUIDE_YAML, _REPO_PATH)
    payload = dump_architecture_guide(guide)

    keys = [
        line.split(b":", 1)[0]
        for line in payload.split(b"\n")
        if line and not line.startswith(b" ") and not line.startswith(b"- ")
    ]
    assert keys == [
        b"schema",
        b"id",
        b"asset_revision",
        b"source_commit",
        b"title",
        b"summary",
        b"coverage",
        b"sections",
        b"attributes",
    ]


def test_loaded_models_are_frozen() -> None:
    guide = load_architecture_guide_bytes(_GUIDE_YAML, _REPO_PATH)

    with pytest.raises(AttributeError):
        guide.sections[0].responsibilities.append("more")
    with pytest.raises(TypeError):
        guide.attributes["k"] = 1


def test_constructed_guide_dumps_to_canonical_bytes() -> None:
    guide = ArchitectureGuide(
        guide_schema=GUIDE_SCHEMA,
        id="architecture.main",
        asset_revision=1,
        source_commit=_COMMIT_40,
        title="ASGS architecture guide",
        summary="quick reference",
        coverage=ArchitectureCoverage(include_paths=["src/", "ui/"]),
        sections=(
            ArchitectureSection(
                id="module.planning",
                kind="module",
                title="Planning core",
                summary="manages plans",
                code_locations=(
                    ArchitectureCodeLocation(kind="directory", path="src/asgs/plans/"),
                ),
            ),
        ),
    )

    payload = dump_architecture_guide(guide)
    assert b"exclude_paths" not in payload
    assert b"attributes:" not in payload
    reloaded = load_architecture_guide_bytes(payload, _REPO_PATH)
    assert dump_architecture_guide(reloaded) == payload


def test_load_rejects_oversized_documents() -> None:
    payload = b"schema: asgs-architecture-guide/v1\n# " + b"x" * (256 * 1024)

    with pytest.raises(ArchitectureAssetError) as caught:
        load_architecture_guide_bytes(payload, _REPO_PATH)
    assert caught.value.reason == "document_too_large"


def test_load_rejects_invalid_utf8() -> None:
    payload = _GUIDE_YAML[:-1] + b"\xff"

    with pytest.raises(ArchitectureAssetError) as caught:
        load_architecture_guide_bytes(payload, _REPO_PATH)
    assert caught.value.reason == "invalid_utf8"


def test_load_rejects_duplicate_yaml_keys() -> None:
    payload = _GUIDE_YAML.replace(
        b"title: ASGS architecture guide\n", b"title: first\ntitle: second\n", 1
    )

    with pytest.raises(ArchitectureAssetError) as caught:
        load_architecture_guide_bytes(payload, _REPO_PATH)
    assert caught.value.reason == "invalid_yaml"


def test_load_rejects_unknown_top_level_fields() -> None:
    payload = b"unknown: 1\n" + _GUIDE_YAML

    with pytest.raises(ArchitectureAssetError) as caught:
        load_architecture_guide_bytes(payload, _REPO_PATH)
    assert caught.value.reason == "invalid_document"


def test_load_rejects_wrong_schema() -> None:
    payload = _GUIDE_YAML.replace(b"asgs-architecture-guide/v1", b"asgs-architecture-guide/v2", 1)

    with pytest.raises(ArchitectureAssetError) as caught:
        load_architecture_guide_bytes(payload, _REPO_PATH)
    assert caught.value.reason == "unsupported_schema"


def test_load_rejects_non_mapping_documents() -> None:
    with pytest.raises(ArchitectureAssetError):
        load_architecture_guide_bytes(b"- one\n- two\n", _REPO_PATH)


def test_load_links_rejects_todo_subjects() -> None:
    payload = _LINKS_YAML.replace(b"kind: Plan", b"kind: Todo", 1)

    with pytest.raises(ArchitectureAssetError) as caught:
        load_architecture_links_bytes(payload, _LINKS_REPO_PATH)
    assert caught.value.reason == "todo_subject_not_git"


def test_load_errors_include_the_repo_path() -> None:
    with pytest.raises(ArchitectureAssetError) as caught:
        load_architecture_guide_bytes(b"title: x\n", _REPO_PATH)

    assert _REPO_PATH in str(caught.value)


@pytest.mark.parametrize(
    "scalar",
    ["a\u0085b", "a\u2028b", "a\u2029b"],
    ids=["nel", "line_separator", "paragraph_separator"],
)
def test_round_trip_is_byte_stable_with_yaml_line_break_scalars(scalar: str) -> None:
    guide = load_architecture_guide_bytes(_GUIDE_YAML, _REPO_PATH).model_copy(
        update={"summary": scalar}
    )

    payload = dump_architecture_guide(guide)
    reloaded = load_architecture_guide_bytes(payload, _REPO_PATH)

    assert reloaded.summary == scalar
    assert dump_architecture_guide(reloaded) == payload


def test_round_trip_preserves_nel_from_escaped_source_bytes() -> None:
    payload = _GUIDE_YAML.replace(
        b"title: ASGS architecture guide\n",
        b'title: "ASGS\\Narchitecture guide"\n',
        1,
    )

    guide = load_architecture_guide_bytes(payload, _REPO_PATH)

    assert guide.title == "ASGS\u0085architecture guide"
    assert dump_architecture_guide(guide) == payload
