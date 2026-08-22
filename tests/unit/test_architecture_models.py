"""Frozen DTO contracts for the isolated ArchitectureGuide static assets."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from asgs.architecture.models import (
    GUIDE_SCHEMA,
    LINKS_SCHEMA,
    ArchitectureGuide,
    ArchitectureLinkSet,
)


_COMMIT_40 = "a" * 40
_COMMIT_64 = "b" * 64


def _section_document(**overrides: object) -> dict[str, object]:
    section: dict[str, object] = {
        "id": "module.planning",
        "kind": "module",
        "title": "规划核心",
        "summary": "管理 Requirement、Plan、Stage 与 Task",
        "code_locations": [{"kind": "directory", "path": "src/asgs/plans/"}],
    }
    section.update(overrides)
    return section


def _guide_document(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "schema": GUIDE_SCHEMA,
        "id": "architecture.main",
        "asset_revision": 1,
        "source_commit": _COMMIT_40,
        "title": "ASGS 架构说明",
        "summary": "业务含义与代码位置的快速参考",
        "coverage": {
            "include_paths": ["src/", "ui/"],
            "exclude_paths": ["src/generated/"],
        },
        "sections": [
            {
                "id": "module.planning",
                "kind": "module",
                "title": "规划核心",
                "summary": "管理 Requirement、Plan、Stage 与 Task",
                "responsibilities": ["检查计划结构"],
                "code_locations": [
                    {"kind": "directory", "path": "src/asgs/plans/"},
                    {
                        "kind": "symbol_hint",
                        "path": "src/asgs/plans/dependency_graph.py",
                        "symbol": "build_plan_stage_dependency_graph",
                    },
                ],
                "relations": [
                    {
                        "target_section_id": "module.transactions",
                        "kind": "uses",
                        "summary": "通过多记录事务写入",
                    }
                ],
                "attributes": {},
            }
        ],
        "attributes": {},
    }
    document.update(overrides)
    return document


def _material_document(**overrides: object) -> dict[str, object]:
    material: dict[str, object] = {
        "kind": "architecture_guide",
        "guide_id": "architecture.main",
        "section_ids": ["module.planning"],
        "note": "实施前快速了解规划模块",
    }
    material.update(overrides)
    return material


def _links_document(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "schema": LINKS_SCHEMA,
        "asset_revision": 1,
        "subject": {"kind": "Plan", "id": "plan.example"},
        "materials": [_material_document()],
    }
    document.update(overrides)
    return document


def test_guide_accepts_the_fixed_wire_shape() -> None:
    guide = ArchitectureGuide.model_validate(_guide_document())

    assert guide.guide_schema == GUIDE_SCHEMA
    assert guide.id == "architecture.main"
    assert guide.asset_revision == 1
    assert guide.source_commit == _COMMIT_40
    assert guide.title == "ASGS 架构说明"
    assert guide.coverage is not None
    assert guide.coverage.include_paths == ("src/", "ui/")
    assert guide.coverage.exclude_paths == ("src/generated/",)
    assert guide.sections[0].id == "module.planning"
    assert guide.sections[0].code_locations[1].symbol == "build_plan_stage_dependency_graph"


def test_frozen_models_reject_outer_container_mutation() -> None:
    guide = ArchitectureGuide.model_validate(_guide_document())

    with pytest.raises(AttributeError):
        guide.sections[0].responsibilities.append("更多职责")
    with pytest.raises(TypeError):
        guide.attributes["new"] = 1
    with pytest.raises(TypeError):
        guide.sections[0].attributes["new"] = 1
    with pytest.raises(AttributeError):
        guide.sections.append(guide.sections[0])


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "a/b",
        "a\\b",
        "CON",
        "con",
        "aux",
        "nul",
        "prn",
        "com1",
        "lpt9",
        "CONIN$",
        "conout$",
        "trailing.",
        "trailing ",
        "a:b",
        "a<b",
        "a\x00b",
        "e\u0301",  # e + combining acute is not NFC
        "C:",
    ],
)
def test_guide_id_rejects_unportable_identifiers(invalid: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(id=invalid))


@pytest.mark.parametrize(
    "valid",
    ["architecture.main", "module_planning", "x-1", "A.B.c", "\u00e9", "generated"],
)
def test_guide_id_accepts_portable_identifiers(valid: str) -> None:
    ArchitectureGuide.model_validate(_guide_document(id=valid))


@pytest.mark.parametrize("invalid", ["", "a/b", "a\\b"])
def test_section_id_rejects_empty_and_separators(invalid: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=[_section_document(id=invalid)]))


def test_section_id_is_not_a_path_segment() -> None:
    # Section IDs never become path segments, so Windows reserved names stay legal.
    guide = ArchitectureGuide.model_validate(
        _guide_document(sections=[_section_document(id="CON", kind="note")])
    )

    assert guide.sections[0].id == "CON"


def test_duplicate_section_ids_are_rejected() -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(
                sections=[
                    _section_document(id="module.planning"),
                    _section_document(id="module.planning", kind="note"),
                ]
            )
        )


@pytest.mark.parametrize(
    "kind", ["system", "layer", "module", "business_flow", "note", "x-custom", "x-"]
)
def test_section_kind_accepts_builtin_and_extension_values(kind: str) -> None:
    ArchitectureGuide.model_validate(_guide_document(sections=[_section_document(kind=kind)]))


@pytest.mark.parametrize("kind", ["", "custom", "X-custom", "x", "module "])
def test_section_kind_rejects_unknown_values(kind: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=[_section_document(kind=kind)]))


@pytest.mark.parametrize("commit", [_COMMIT_40, _COMMIT_64, "0" * 40, "f" * 64])
def test_source_commit_accepts_full_lowercase_hex(commit: str) -> None:
    ArchitectureGuide.model_validate(_guide_document(source_commit=commit))


@pytest.mark.parametrize(
    "commit",
    [
        "A" * 40,
        "a" * 39,
        "a" * 41,
        "a" * 63,
        "a" * 65,
        "g" + "a" * 39,
        "",
        _COMMIT_40 + " ",
    ],
)
def test_source_commit_rejects_other_shapes(commit: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(source_commit=commit))


def test_coverage_requires_non_empty_include_paths() -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(coverage={"include_paths": [], "exclude_paths": ["src/generated/"]})
        )
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(coverage={}))

    guide = ArchitectureGuide.model_validate(_guide_document(coverage={"include_paths": ["src/"]}))
    assert guide.coverage is not None
    assert guide.coverage.exclude_paths == ()


@pytest.mark.parametrize(
    "path",
    [
        "/src",
        "C:/src",
        "c:\\src",
        "a\\b",
        "a/./b",
        "./a",
        "a/../b",
        "../a",
        "a//",
        "a//b",
        "//a",
        "a/b.",
        "a/b ",
        "con/x",
        "a<b",
        "a\x00b",
        "",
    ],
)
def test_coverage_paths_reject_non_portable_forms(path: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(coverage={"include_paths": [path]}))


@pytest.mark.parametrize(
    "path", ["src/", "src/asgs/plans/", "ui", "a/b.txt", "src/generated/", "ui/styles/app.css"]
)
def test_coverage_paths_accept_portable_repo_relative_forms(path: str) -> None:
    ArchitectureGuide.model_validate(_guide_document(coverage={"include_paths": [path]}))


@pytest.mark.parametrize("kind", ["directory", "file", "symbol_hint"])
def test_code_location_accepts_builtin_kinds(kind: str) -> None:
    location = (
        {"kind": kind, "path": "src/asgs/plans/dependency_graph.py", "symbol": "build"}
        if kind == "symbol_hint"
        else {"kind": kind, "path": "src/asgs/plans/"}
    )
    ArchitectureGuide.model_validate(
        _guide_document(sections=[_section_document(code_locations=[location])])
    )


@pytest.mark.parametrize("kind", ["module", "", "x-custom", "file "])
def test_code_location_rejects_unknown_kinds(kind: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(
                sections=[_section_document(code_locations=[{"kind": kind, "path": "src/asgs/"}])]
            )
        )


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_symbol_is_rejected_outside_symbol_hint(kind: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(
                sections=[
                    _section_document(
                        code_locations=[{"kind": kind, "path": "src/asgs/", "symbol": "build"}]
                    )
                ]
            )
        )


def test_symbol_hint_requires_a_symbol() -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(
                sections=[
                    _section_document(
                        code_locations=[{"kind": "symbol_hint", "path": "src/asgs/loader.py"}]
                    )
                ]
            )
        )


@pytest.mark.parametrize("path", ["/src", "a\\b", "a/../b", "../a", "a//", ""])
def test_code_location_paths_reject_non_portable_forms(path: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(
                sections=[_section_document(code_locations=[{"kind": "directory", "path": path}])]
            )
        )


@pytest.mark.parametrize("missing", ["id", "kind", "title", "summary"])
def test_section_requires_all_fixed_fields(missing: str) -> None:
    section = _section_document()
    del section[missing]
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=[section]))


def test_note_section_may_omit_code_locations() -> None:
    section = _section_document(kind="note")
    del section["code_locations"]
    guide = ArchitectureGuide.model_validate(_guide_document(sections=[section]))

    assert guide.sections[0].code_locations == ()


def test_non_note_section_requires_code_locations() -> None:
    section = _section_document(kind="module")
    del section["code_locations"]
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=[section]))


def test_section_rejects_empty_title_and_summary() -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=[_section_document(title="")]))
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=[_section_document(summary=" ")]))


def test_section_rejects_empty_responsibilities_entries() -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(sections=[_section_document(responsibilities=[""])])
        )


@pytest.mark.parametrize(
    "missing", ["schema", "id", "asset_revision", "source_commit", "title", "sections"]
)
def test_guide_requires_all_fixed_fields(missing: str) -> None:
    document = _guide_document()
    del document[missing]
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(document)


def test_guide_requires_at_least_one_section() -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=[]))


def test_guide_accepts_up_to_256_sections() -> None:
    sections = [_section_document(id=f"section.{index}") for index in range(256)]
    ArchitectureGuide.model_validate(_guide_document(sections=sections))


def test_guide_rejects_more_than_256_sections() -> None:
    sections = [_section_document(id=f"section.{index}") for index in range(257)]
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=sections))


def test_section_lists_accept_up_to_256_items() -> None:
    section = _section_document(
        responsibilities=[f"责任 {index}" for index in range(256)],
        relations=[{"target_section_id": f"other.{index}", "kind": "uses"} for index in range(256)],
    )
    ArchitectureGuide.model_validate(_guide_document(sections=[section]))


def test_section_lists_reject_more_than_256_items() -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(
                sections=[
                    _section_document(responsibilities=[f"责任 {index}" for index in range(257)])
                ]
            )
        )


@pytest.mark.parametrize("target", ["", "a/b", "a\\b"])
def test_relation_target_must_be_a_legal_section_id(target: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(
                sections=[
                    _section_document(relations=[{"target_section_id": target, "kind": "uses"}])
                ]
            )
        )


def test_relation_may_target_a_section_that_does_not_exist_yet() -> None:
    guide = ArchitectureGuide.model_validate(
        _guide_document(
            sections=[
                _section_document(
                    relations=[
                        {
                            "target_section_id": "module.future",
                            "kind": "uses",
                            "summary": "稍后建立",
                        }
                    ]
                )
            ]
        )
    )

    assert guide.sections[0].relations[0].target_section_id == "module.future"


@pytest.mark.parametrize("revision", [0, -1])
def test_asset_revision_starts_at_one(revision: int) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(asset_revision=revision))
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(_links_document(asset_revision=revision))


@pytest.mark.parametrize(
    "value",
    [b"bytes", object(), {"nested": {1: "x"}}, {"": 1}, 1, "x", [1, 2]],
)
def test_attributes_reject_non_json_shapes(value: object) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(attributes=value))


def test_attributes_reject_cyclic_structures() -> None:
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(attributes=cyclic))


def test_attributes_accept_six_levels_of_nesting() -> None:
    nested: dict[str, object] = {}
    current: dict[str, object] = nested
    for _ in range(5):
        child: dict[str, object] = {}
        current["child"] = child
        current = child
    current["leaf"] = 1
    ArchitectureGuide.model_validate(_guide_document(attributes=nested))


def test_attributes_reject_seven_levels_of_nesting() -> None:
    nested: dict[str, object] = {}
    current: dict[str, object] = nested
    for _ in range(6):
        child: dict[str, object] = {}
        current["child"] = child
        current = child
    current["leaf"] = 1
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(attributes=nested))


def test_attributes_depth_limit_applies_to_lists_too() -> None:
    inner: dict[str, object] = {"leaf": 1}
    value: object = inner
    for _ in range(4):
        value = [value]
    # attributes(1) + four lists(2..5) + the inner dict(6) → six levels, accepted
    ArchitectureGuide.model_validate(_guide_document(attributes={"wrapped": value}))

    value = [value]
    # the inner dict now sits at depth 7 → rejected
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(attributes={"wrapped": value}))


def test_guide_attributes_must_fit_the_canonical_json_budget() -> None:
    oversized = "x" * (64 * 1024 + 16)
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(attributes={"payload": oversized}))
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(sections=[_section_document(attributes={"payload": oversized})])
        )

    ArchitectureGuide.model_validate(_guide_document(attributes={"payload": "x" * 1024}))


def test_attributes_accept_arbitrary_unknown_keys() -> None:
    guide = ArchitectureGuide.model_validate(
        _guide_document(
            attributes={
                "future": {"nested": [1, "x"], "flag": True},
                "count": 3,
                "nothing": None,
                "text": "任意扩展",
            }
        )
    )

    assert guide.attributes["future"]["nested"] == (1, "x")
    assert guide.attributes["count"] == 3
    assert guide.attributes["nothing"] is None


@pytest.mark.parametrize("field", ["summary", "coverage", "attributes"])
def test_guide_rejects_explicit_null_for_optional_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(**{field: None}))


@pytest.mark.parametrize("field", ["responsibilities", "code_locations", "relations", "attributes"])
def test_section_rejects_explicit_null_for_optional_fields(field: str) -> None:
    section = _section_document()
    section[field] = None
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=[section]))


def test_code_location_rejects_explicit_null_symbol() -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(
                sections=[
                    _section_document(
                        code_locations=[{"kind": "symbol_hint", "path": "src/a.py", "symbol": None}]
                    )
                ]
            )
        )


@pytest.mark.parametrize(
    "extra",
    [{"unknown": 1}, {"schema": GUIDE_SCHEMA, "typo_field": "x"}],
)
def test_guide_rejects_unknown_top_level_fields(extra: dict[str, object]) -> None:
    document = _guide_document()
    document.update(extra)
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(document)


def test_section_rejects_unknown_fields() -> None:
    section = _section_document()
    section["unknown"] = 1
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(_guide_document(sections=[section]))


def test_code_location_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ArchitectureGuide.model_validate(
            _guide_document(
                sections=[
                    _section_document(
                        code_locations=[{"kind": "directory", "path": "src/", "unexpected": 1}]
                    )
                ]
            )
        )


def test_links_accept_the_fixed_wire_shape() -> None:
    links = ArchitectureLinkSet.model_validate(_links_document())

    assert links.link_schema == LINKS_SCHEMA
    assert links.asset_revision == 1
    assert links.subject.kind == "Plan"
    assert links.subject.id == "plan.example"
    assert links.materials[0].kind == "architecture_guide"
    assert links.materials[0].guide_id == "architecture.main"
    assert links.materials[0].section_ids == ("module.planning",)
    assert links.materials[0].note == "实施前快速了解规划模块"


@pytest.mark.parametrize(
    "kind",
    ["Requirement", "Plan", "PlanStage", "Task", "ModuleTestCase", "UserJourneyTestCase", "Todo"],
)
def test_subject_kind_accepts_git_and_local_kinds(kind: str) -> None:
    ArchitectureLinkSet.model_validate(
        _links_document(subject={"kind": kind, "id": "plan.example"})
    )


@pytest.mark.parametrize("kind", ["", "TodoItem", "Approval", "Result", "plan"])
def test_subject_kind_rejects_unknown_kinds(kind: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(
            _links_document(subject={"kind": kind, "id": "plan.example"})
        )


@pytest.mark.parametrize("subject_id", ["", "a/b", "a\\b", "CON", "trailing.", "e\u0301"])
def test_subject_id_follows_guide_id_rules(subject_id: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(
            _links_document(subject={"kind": "Plan", "id": subject_id})
        )


def test_links_require_at_least_one_material() -> None:
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(_links_document(materials=[]))


def test_material_kind_is_fixed() -> None:
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(
            _links_document(materials=[_material_document(kind="code_graph_query")])
        )


def test_material_note_is_optional() -> None:
    material = _material_document()
    del material["note"]
    links = ArchitectureLinkSet.model_validate(_links_document(materials=[material]))

    assert links.materials[0].note is None


def test_material_rejects_explicit_null_note() -> None:
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(
            _links_document(materials=[_material_document(note=None)])
        )


def test_material_guide_id_follows_guide_id_rules() -> None:
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(
            _links_document(
                materials=[_material_document(guide_id="a/b", section_ids=["module.planning"])]
            )
        )


@pytest.mark.parametrize("section_id", ["", "a/b"])
def test_material_section_ids_are_legal_section_ids(section_id: str) -> None:
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(
            _links_document(
                materials=[
                    _material_document(guide_id="architecture.main", section_ids=[section_id])
                ]
            )
        )


def test_links_reject_unknown_top_level_fields() -> None:
    document = _links_document()
    document["unknown"] = 1
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(document)


def test_subject_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ArchitectureLinkSet.model_validate(
            _links_document(subject={"kind": "Plan", "id": "plan.example", "extra": 1})
        )
