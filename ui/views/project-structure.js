import {
  badge,
  bulletList,
  drawer,
  drawerSection,
  element,
  emptyState,
  fieldList,
  inspector,
  linkable,
  pageHead,
  scrim,
  segmented,
  statusBadge,
  syncInspectorLayout,
} from "../components.js";
import {
  GRAPH_VIEWS,
  IMPACT_MODES,
  relationKinds,
  renderModuleGraph,
  renderSectionGraph,
  sectionRelations,
  viewHasEdges,
} from "../graph.js";
import { renderProjectTree, renderSectionTree } from "../project-tree.js";
import {
  COVERAGE_RELATION,
  COVERAGE_RELATION_LABELS,
  COVERAGE_SOURCE_LABELS,
  EXECUTION_EVIDENCE,
  EXECUTION_EVIDENCE_LABELS,
} from "../coverage.js";
import {
  buildModuleForest,
  buildWorkItems,
  collectModuleKinds,
  filterModuleForest,
  selectValidationCoverage,
} from "../selectors.js";


const MODULE_STATUS_OPTIONS = Object.freeze([
  ["all", "全部状态"],
  ["active", "活跃"],
  ["planned", "已计划"],
  ["deprecated", "已弃用"],
]);


function ancestorsForModule(forest, moduleId) {
  const visit = (branch, ancestors = []) => {
    for (const node of branch) {
      if (node.id === moduleId) return ancestors;
      const found = visit(node.children ?? [], [...ancestors, node.id]);
      if (found) return found;
    }
    return null;
  };
  return visit(forest) ?? [];
}


function collectDescendantIds(forest) {
  const ids = new Set();
  const visit = (branch) => {
    for (const node of branch) {
      if (node.children?.length) {
        ids.add(node.id);
        visit(node.children);
      }
    }
  };
  visit(forest);
  return ids;
}


function moduleDrawer(document, module, flows, workItemsByModule, testCasesByModule, { onClose, navigator, formatLink, coverageEntry, desktop }) {
  const incoming = flows.filter((flow) => flow.target_module_id === module.id);
  const outgoing = flows.filter((flow) => flow.source_module_id === module.id);
  const moduleWorkItems = workItemsByModule.get(module.id) ?? [];
  const moduleTestCases = testCasesByModule.get(module.id) ?? [];
  const coverage = coverageEntry ?? {
    relation: moduleWorkItems.length ? COVERAGE_RELATION.none : COVERAGE_RELATION.not_applicable,
    workItems: [],
  };
  const coverageBadge = () => {
    if (coverage.relation === COVERAGE_RELATION.not_applicable) {
      return badge(document, "不适用", "muted", "该模块没有需要验证的工作项");
    }
    const evidence = coverage.workItems[0]?.evidence ?? EXECUTION_EVIDENCE.no_record;
    if (evidence === EXECUTION_EVIDENCE.passed_current_commit) {
      return badge(document, "已验证", "ok", "存在当前 commit 的通过证据");
    }
    return badge(
      document,
      COVERAGE_RELATION_LABELS[coverage.relation] ?? coverage.relation,
      coverage.relation === COVERAGE_RELATION.direct ? "ok"
        : coverage.relation === COVERAGE_RELATION.inferred_by_module ? "info"
          : coverage.relation === COVERAGE_RELATION.none ? "warn" : "muted",
      coverage.relation === COVERAGE_RELATION.inferred_by_module
        ? "仅按 module_id 推断，非直接关联"
        : coverage.relation === COVERAGE_RELATION.none
          ? "该模块的工作项需要验证但没有可关联定义"
          : "测试定义显式关联该模块的工作项",
    );
  };
  const flowList = (items, emptyMessage) => {
    if (!items.length) return element(document, "p", "drawer__note", emptyMessage);
    const list = element(document, "ul", "drawer__list");
    for (const flow of items) {
      list.append(element(document, "li", null, `${flow.name ?? flow.id}：${flow.data}`));
    }
    return list;
  };
  const workList = (items) => {
    if (!items.length) return element(document, "p", "drawer__note", "没有关联工作项。");
    const list = element(document, "ul", "rowlist");
    for (const item of items) {
      const li = element(document, "li");
      const anchor = element(document, "a", "rowlist__item");
      anchor.href = formatLink("work-items", { selected: item.id });
      anchor.append(
        element(document, "span", "rowlist__id", item.id),
        element(document, "span", "rowlist__summary", item.summary ?? "—"),
      );
      li.append(anchor);
      list.append(li);
    }
    return list;
  };

  const sections = [
    drawerSection(document, "基本信息", fieldList(document, [
      ["类型", module.kind ?? "—"],
      ["状态", statusBadge(document, module.status, "module")],
      ["验证状态", coverageBadge()],
      ["父模块", module.parent_module_id
        ? linkable(document, {
            label: module.parent_module_id,
            href: formatLink("architecture", { selected: module.parent_module_id }),
            className: "mono",
          })
        : "—"],
    ])),
      drawerSection(document, "摘要", element(document, "p", null, module.summary ?? "—")),
      drawerSection(document, `输入（${(module.inputs ?? []).length}）`, bulletList(document, module.inputs)),
      drawerSection(document, `输出（${(module.outputs ?? []).length}）`, bulletList(document, module.outputs)),
      drawerSection(document, `入向业务流（${incoming.length}）`, flowList(incoming, "没有入向业务流。")),
      drawerSection(document, `出向业务流（${outgoing.length}）`, flowList(outgoing, "没有出向业务流。")),
      drawerSection(document, `关联工作项（${moduleWorkItems.length}）`, workList(moduleWorkItems)),
      drawerSection(document, `关联测试（${moduleTestCases.length}）`,
        moduleTestCases.length
          ? (() => {
              const list = element(document, "ul", "rowlist");
              for (const test of moduleTestCases) {
                const li = element(document, "li");
                const anchor = element(document, "a", "rowlist__item");
                anchor.href = formatLink("validation", { selected: test.id });
                anchor.append(
                  element(document, "span", "rowlist__id", test.id),
                  element(document, "span", "rowlist__summary", test.summary ?? "—"),
                );
                li.append(anchor);
                list.append(li);
              }
              return list;
            })()
          : element(document, "p", "drawer__note", "当前模块没有声明的测试资产。")),
    drawerSection(document, "最近变化",
      element(document, "p", "drawer__note", "当前快照未提供模块级变更历史。")),
    drawerSection(document, "数据来源",
      element(document, "p", "drawer__note", "已提交快照 (committed snapshot)。")),
  ];

  if (desktop) {
    return [inspector(document, {
      title: module.name,
      subtitle: module.id,
      onClose,
      sourceHref: formatLink("snapshot"),
      sections,
    })];
  }
  return [
    scrim(document, { onClick: onClose }),
    drawer(document, {
      title: module.name,
      subtitle: module.id,
      onClose,
      sections,
    }),
  ];
}


/* ================= Architecture Blueprint view ================= */

/**
 * The section tree is structural: roots are the sections no other section
 * points to, and each section's children are its relation targets. Relations
 * are directed, so a cycle can exist; the visited guard renders such a graph
 * as a tree (each section appears once) instead of recursing forever.
 */
export function buildSectionForest(sections, relations) {
  const sectionById = new Map(sections.map((section) => [section.id, section]));
  const incoming = new Map();
  for (const relation of relations) {
    incoming.set(relation.target_section_id, (incoming.get(relation.target_section_id) ?? 0) + 1);
  }
  const childrenOf = new Map();
  for (const relation of relations) {
    const list = childrenOf.get(relation.source_section_id) ?? [];
    if (!list.includes(relation.target_section_id)) list.push(relation.target_section_id);
    childrenOf.set(relation.source_section_id, list);
  }
  const visited = new Set();
  const build = (sectionId) => {
    const section = sectionById.get(sectionId);
    if (!section || visited.has(sectionId)) return null;
    visited.add(sectionId);
    return {
      id: section.id,
      title: section.title ?? section.id,
      children: (childrenOf.get(sectionId) ?? [])
        .map((childId) => build(childId))
        .filter(Boolean),
    };
  };
  const forest = [];
  for (const section of sections) {
    if (incoming.has(section.id)) continue;
    const branch = build(section.id);
    if (branch) forest.push(branch);
  }
  /* A cycle without any root still shows every section exactly once. */
  for (const section of sections) {
    if (!visited.has(section.id)) {
      const branch = build(section.id);
      if (branch) forest.push(branch);
    }
  }
  return forest;
}


function sectionDrawer(document, blueprint, section, relations, { onClose, formatLink, desktop, snapshotCommit }) {
  const incoming = relations.filter((relation) => relation.target_section_id === section.id);
  const outgoing = relations.filter((relation) => relation.source_section_id === section.id);
  const sectionById = new Map(blueprint.sections.map((candidate) => [candidate.id, candidate]));
  const relationList = (items, emptyMessage) => {
    if (!items.length) return element(document, "p", "drawer__note", emptyMessage);
    const list = element(document, "ul", "drawer__list");
    for (const relation of items) {
      const otherId = relation.source_section_id === section.id
        ? relation.target_section_id
        : relation.source_section_id;
      const other = sectionById.get(otherId);
      const arrow = relation.source_section_id === section.id ? "→" : "←";
      list.append(element(
        document,
        "li",
        null,
        `${relation.kind} ${arrow} ${other?.title ?? otherId}：${relation.summary || "—"}`,
      ));
    }
    return list;
  };
  const codeList = (items) => {
    if (!items.length) return element(document, "p", "drawer__note", "当前快照未提供代码位置。");
    const list = element(document, "ul", "drawer__list");
    for (const location of items) {
      const li = element(document, "li");
      li.append(
        badge(document, location.kind ?? "path", "neutral"),
        element(document, "span", "mono", location.path ?? "—"),
      );
      if (location.symbol) {
        li.append(element(document, "span", null, ` · ${location.symbol}`));
      }
      list.append(li);
    }
    return list;
  };
  const shortCommit = (commit) =>
    typeof commit === "string" && commit
      ? element(document, "span", "mono", `${commit.slice(0, 12)}…`)
      : "—";

  const sections = [
    drawerSection(document, "基本信息", fieldList(document, [
      ["类型", section.kind ?? "—"],
      ["所属蓝图", blueprint.title ?? blueprint.id],
    ])),
    drawerSection(document, "摘要", element(document, "p", null, section.summary ?? "—")),
    drawerSection(document, `职责（${(section.responsibilities ?? []).length}）`,
      bulletList(document, section.responsibilities, "没有声明职责。")),
    drawerSection(document, `代码位置（${(section.code_locations ?? []).length}）`,
      codeList(section.code_locations)),
    drawerSection(document, `入向关系（${incoming.length}）`, relationList(incoming, "没有入向关系。")),
    drawerSection(document, `出向关系（${outgoing.length}）`, relationList(outgoing, "没有出向关系。")),
    drawerSection(document, "数据来源", fieldList(document, [
      ["读模型", "已提交快照 (committed snapshot)"],
      ["快照 commit", snapshotCommit ? shortCommit(snapshotCommit) : "—"],
      ["分析基础 commit", blueprint.source_commit ? shortCommit(blueprint.source_commit) : "—"],
      ["资产修订", blueprint.asset_revision !== undefined ? String(blueprint.asset_revision) : "—"],
    ])),
  ];

  if (desktop) {
    return [inspector(document, {
      title: section.title ?? section.id,
      subtitle: section.id,
      onClose,
      sourceHref: formatLink("snapshot"),
      sections,
    })];
  }
  return [
    scrim(document, { onClick: onClose }),
    drawer(document, {
      title: section.title ?? section.id,
      subtitle: section.id,
      onClose,
      sections,
    }),
  ];
}


/**
 * The architecture page renders committed Architecture Blueprint assets with the
 * same two-pane shell as the module view: a blueprint/section browser on the left,
 * a relation graph on the right. Missing assets are an honest "尚未建立" state;
 * a corrupted blueprint shows a local error list while the readable blueprints still
 * render. The old module/business_flow overview is never consulted here.
 */
export function renderArchitectureBlueprint(
  container,
  payload,
  {
    document: documentRef = container.ownerDocument,
    filters = {},
    onFiltersChange = () => {},
    onSelect = () => {},
    navigator,
    loading = false,
    desktop = true,
  } = {},
) {
  const document = documentRef ?? container.ownerDocument;
  if (!document) throw new Error("An architecture container needs an owner document.");
  const blueprints = Array.isArray(payload?.guides) ? payload.guides : [];
  const errors = Array.isArray(payload?.errors) ? payload.errors : [];
  const snapshotCommit = typeof payload?.snapshot_commit === "string"
    ? payload.snapshot_commit
    : null;
  const selectedBlueprintId = filters.selected ?? null;
  const selectedSectionId = filters.focus ?? null;
  const relationKind = filters.relation ?? "all";
  const mode = IMPACT_MODES.some(([value]) => value === filters.mode) ? filters.mode : "all";
  const selectedFilters = {
    selected: selectedBlueprintId,
    focus: selectedSectionId,
    relation: relationKind,
    mode,
  };
  const update = (patch) => onFiltersChange({ ...selectedFilters, ...patch });

  const link = (page, seed) => {
    const query = Object.entries(seed ?? {}).filter(([, value]) => value)
      .map(([key, value]) => `${key}=${encodeURIComponent(String(value))}`).join("&");
    return `#/${page}${query ? `?${query}` : ""}`;
  };

  const activeBlueprint = blueprints.find((blueprint) => blueprint.id === selectedBlueprintId)
    ?? blueprints[0]
    ?? null;
  const scanning = loading && !blueprints.length;

  const errorsBanner = () => {
    if (!errors.length) return null;
    const banner = element(document, "div", "arch__errors");
    banner.dataset.testid = "architecture-errors";
    banner.setAttribute("role", "alert");
    banner.append(element(document, "h2", "arch__errors-title", "部分架构蓝图读取失败"));
    const list = element(document, "ul", "arch__errors-list");
    for (const error of errors) {
      const li = element(document, "li", "arch__errors-item");
      li.append(element(document, "span", "arch__errors-reason", error?.reason ?? "未知错误"));
      if (error?.guide_id) li.append(element(document, "span", "mono", error.guide_id));
      if (error?.repo_path) {
        li.append(element(document, "span", "arch__errors-path mono", error.repo_path));
      }
      list.append(li);
    }
    banner.append(list);
    return banner;
  };

  const pageHeadNode = () => pageHead(document, "架构", {
    meta: blueprints.length
      ? `${blueprints.length} 份架构蓝图${snapshotCommit ? ` · ${snapshotCommit.slice(0, 12)}` : ""}`
      : "尚未建立架构蓝图",
  });

  if (!activeBlueprint) {
    const wrap = element(document, "div", "arch__empty-state");
    wrap.dataset.testid = "architecture-empty";
    wrap.append(emptyState(
      document,
      scanning ? "正在扫描架构蓝图…" : "尚未建立架构蓝图",
    ));
    container.replaceChildren(...[pageHeadNode(), errorsBanner(), wrap].filter(Boolean));
    return Object.freeze({
      focusSection() { return null; },
      fit() {},
    });
  }

  const sections = Array.isArray(activeBlueprint.sections) ? activeBlueprint.sections : [];
  const relations = sectionRelations(sections);
  const kinds = relationKinds(sections);
  const fullForest = buildSectionForest(sections, relations);
  /* Small blueprints (≤20 sections) default fully expanded; larger ones start
     collapsed around the selection. */
  let expandedIds = sections.length <= 20
    ? new Set(collectDescendantIds(fullForest))
    : new Set(ancestorsForModule(fullForest, selectedSectionId));
  let paneCollapsed = false;
  let treeController = null;
  let graphController = null;

  const render = () => {
    const layout = element(document, "div", "arch");
    layout.dataset.pane = paneCollapsed ? "collapsed" : "open";

    /* ---- Left pane: blueprint + section browser ---- */
    const pane = element(document, "section", "arch__pane");
    const paneHead = element(document, "div", "arch__pane-head");
    const blueprintRow = element(document, "div", "arch__pane-row");
    const guideSelect = element(document, "select");
    guideSelect.id = "architecture-guide-select";
    guideSelect.dataset.testid = "architecture-guide-select";
    guideSelect.setAttribute("aria-label", "选择架构蓝图");
    for (const blueprint of blueprints) {
      const option = element(document, "option", null, blueprint.title ?? blueprint.id);
      option.value = blueprint.id;
      guideSelect.append(option);
    }
    guideSelect.value = activeBlueprint.id;
    guideSelect.addEventListener("change", () => update({ selected: guideSelect.value, focus: null }));
    blueprintRow.append(guideSelect, badge(document, `${sections.length} 个章节`, "neutral"));

    const treeActions = element(document, "div", "arch__pane-row arch__pane-row--actions");
    const expandAll = element(document, "button", "button button--quiet", "展开全部");
    expandAll.type = "button";
    expandAll.dataset.testid = "section-tree-expand-all";
    expandAll.addEventListener("click", () => {
      expandedIds = collectDescendantIds(fullForest);
      render();
    });
    const collapseAll = element(document, "button", "button button--quiet", "折叠全部");
    collapseAll.type = "button";
    collapseAll.dataset.testid = "section-tree-collapse-all";
    collapseAll.addEventListener("click", () => {
      expandedIds = new Set();
      render();
    });
    const collapsePane = element(document, "button", "button button--quiet", "«");
    collapsePane.type = "button";
    collapsePane.dataset.testid = "pane-collapse";
    collapsePane.title = "折叠章节浏览器";
    collapsePane.setAttribute("aria-label", "折叠章节浏览器");
    collapsePane.addEventListener("click", () => {
      paneCollapsed = true;
      render();
    });
    treeActions.append(expandAll, collapseAll, collapsePane);
    paneHead.append(blueprintRow, treeActions);

    const paneBody = element(document, "div", "arch__pane-body");
    pane.append(paneHead, paneBody);

    const treeHost = element(document, "div", "arch__tree-host");
    treeHost.append(element(document, "h3", "arch__pane-label", "架构章节"));
    paneBody.append(treeHost);

    const resizer = element(document, "div", "arch__resizer");
    resizer.setAttribute("role", "separator");
    resizer.setAttribute("aria-orientation", "vertical");
    resizer.setAttribute("aria-label", "调整章节树宽度");
    resizer.setAttribute("tabindex", "0");

    /* ---- Right pane: toolbar and relation graph ---- */
    const canvasPanel = element(document, "section", "arch__canvas-panel");
    const toolbar = element(document, "div", "arch__toolbar");
    toolbar.append(
      segmented(document, {
        id: "architecture-relation-filter",
        label: "关系类型",
        options: [["all", "全部关系"], ...kinds.map((kind) => [kind, kind])],
        value: relationKind,
        onChange: (value) => update({ relation: value }),
      }),
      segmented(document, {
        id: "architecture-impact-mode",
        label: "影响分析",
        options: IMPACT_MODES.map(([value, label]) => [
          value,
          label,
          !selectedSectionId && value !== "all",
        ]),
        value: mode,
        disabledTitle: "选择章节后可用",
        onChange: (value) => update({ mode: value }),
      }),
      element(document, "span", "arch__toolbar-spacer"),
    );

    const zoomLabel = element(document, "span", "arch__zoom", "100%");
    const makeButton = (label, title, handler) => {
      const button = element(document, "button", "button button--icon", label);
      button.type = "button";
      button.title = title;
      button.setAttribute("aria-label", title);
      button.addEventListener("click", handler);
      return button;
    };
    toolbar.append(
      makeButton("−", "缩小", () => graphController?.zoomBy(0.9)),
      zoomLabel,
      makeButton("+", "放大", () => graphController?.zoomBy(1.1)),
      makeButton("⤢", "适应画布", () => graphController?.fit()),
      makeButton("◎", "居中", () => graphController?.center()),
      makeButton("⟲", "重置", () => graphController?.relayout()),
    );

    const canvas = element(document, "div", "arch__canvas");
    canvas.dataset.testid = "arch-canvas";
    canvasPanel.append(toolbar, canvas);

    layout.append(pane, resizer, canvasPanel);
    const children = [pageHeadNode(), errorsBanner(), layout];

    const activeSection = sections.find((section) => section.id === selectedSectionId);
    if (activeSection) {
      children.push(...sectionDrawer(document, activeBlueprint, activeSection, relations, {
        navigator,
        formatLink: link,
        snapshotCommit,
        desktop,
        onClose: () => update({ focus: null }),
      }));
    }
    syncInspectorLayout(document, Boolean(activeSection), desktop);
    container.replaceChildren(...children.filter(Boolean));

    if (scanning) {
      treeHost.append(emptyState(document, "正在扫描架构蓝图…"));
      canvas.append(emptyState(document, "正在扫描架构蓝图…"));
      treeController = null;
      graphController = null;
      return;
    }

    treeController = renderSectionTree(treeHost, {
      forest: fullForest,
      selectedSectionId,
      expandedIds,
      guideTitle: activeBlueprint.title,
      onExpandedChange(nextExpanded, focusId) {
        expandedIds = new Set(nextExpanded);
        render();
        if (focusId) treeController.focusSection(focusId);
      },
      onSelect(nextSectionId) {
        onSelect(activeBlueprint.id, nextSectionId, "tree");
      },
    });

    graphController = renderSectionGraph(canvas, {
      sections,
      relations,
      relationKind,
      mode,
      selectedSectionId,
      showLegend: true,
      onSelect(nextSectionId) {
        onSelect(activeBlueprint.id, nextSectionId, "canvas");
      },
      onViewportChange({ scale }) {
        zoomLabel.textContent = `${Math.round(scale * 100)}%`;
      },
    });
    const raf = document?.defaultView?.requestAnimationFrame;
    if (typeof raf === "function") {
      raf(() => graphController?.fit());
    }

    if (paneCollapsed) {
      const reopen = element(document, "button", "button button--quiet arch__reopen", "▤ 章节");
      reopen.type = "button";
      reopen.dataset.testid = "pane-reopen";
      reopen.title = "展开章节浏览器";
      reopen.setAttribute("aria-label", "展开章节浏览器");
      reopen.addEventListener("click", () => {
        paneCollapsed = false;
        render();
      });
      canvas.append(reopen);
    }

    let dragging = false;
    resizer.addEventListener("pointerdown", (event) => {
      dragging = true;
      resizer.setPointerCapture?.(event.pointerId);
    });
    resizer.addEventListener("pointermove", (event) => {
      if (!dragging) return;
      const bounds = layout.getBoundingClientRect?.();
      if (!bounds) return;
      const next = Math.min(480, Math.max(180, event.clientX - bounds.left));
      layout.style.setProperty?.("--arch-pane", `${next}px`);
      graphController?.fit();
    });
    const stop = () => { dragging = false; };
    resizer.addEventListener("pointerup", stop);
    resizer.addEventListener("pointercancel", stop);
    resizer.addEventListener("keydown", (event) => {
      const current = Number.parseInt(layout.style.getPropertyValue?.("--arch-pane") || "264", 10);
      if (event.key === "ArrowLeft") {
        layout.style.setProperty?.("--arch-pane", `${Math.max(180, current - 16)}px`);
        graphController?.fit();
      } else if (event.key === "ArrowRight") {
        layout.style.setProperty?.("--arch-pane", `${Math.min(480, current + 16)}px`);
        graphController?.fit();
      }
    });
  };

  render();
  return Object.freeze({
    focusSection(sectionId, { source = "canvas" } = {}) {
      if (source === "tree") return graphController.focusSection(sectionId);
      return treeController.focusSection(sectionId, { scroll: true });
    },
    fit() {
      graphController?.fit();
    },
  });
}


export function renderProjectStructure(
  container,
  payload,
  {
    document: documentRef = container.ownerDocument,
    selectedModuleId = null,
    onSelect = () => {},
    filters = {},
    onFiltersChange = () => {},
    navigator,
    loading = false,
    desktop = true,
  } = {},
) {
  const document = documentRef ?? container.ownerDocument;
  if (!document) throw new Error("A project structure container needs an owner document.");
  const modules = Array.isArray(payload?.modules) ? payload.modules : [];
  const flows = Array.isArray(payload?.flows) ? payload.flows : [];
  const todos = Array.isArray(payload?.todos) ? payload.todos : [];
  const tasks = Array.isArray(payload?.tasks) ? payload.tasks : [];
  const testCases = Array.isArray(payload?.test_cases) ? payload.test_cases : [];
  const validation = selectValidationCoverage({ modules, todos, tasks, test_cases: testCases });
  const coverageByModule = new Map(
    validation.modules.map((entry) => [entry.module.id, entry]),
  );
  const workItems = buildWorkItems({ todos, tasks });
  const workItemsByModule = new Map();
  for (const item of workItems) {
    if (!item.module_id) continue;
    const list = workItemsByModule.get(item.module_id) ?? [];
    list.push(item);
    workItemsByModule.set(item.module_id, list);
  }
  const testCasesByModule = new Map();
  for (const test of testCases) {
    if (!test.module_id) continue;
    const list = testCasesByModule.get(test.module_id) ?? [];
    list.push(test);
    testCasesByModule.set(test.module_id, list);
  }
  const link = (page, seed) => {
    const query = Object.entries(seed ?? {}).filter(([, value]) => value)
      .map(([key, value]) => `${key}=${encodeURIComponent(String(value))}`).join("&");
    return `#/${page}${query ? `?${query}` : ""}`;
  };

  const view = GRAPH_VIEWS.some(([value]) => value === filters.view) ? filters.view : "flow";
  const mode = IMPACT_MODES.some(([value]) => value === filters.mode) ? filters.mode : "all";
  const selectedFilters = {
    q: filters.q ?? "",
    status: filters.status ?? "all",
    module: filters.module ?? "all",
    view,
    mode,
  };
  const fullForest = buildModuleForest(modules);
  const forest = filterModuleForest(fullForest, {
    search: selectedFilters.q,
    kind: selectedFilters.module,
    status: selectedFilters.status,
  });
  const kinds = collectModuleKinds(modules);
  /* Small trees (≤20 modules) default fully expanded so the structure is
     visible at a glance; larger trees start collapsed around the selection. */
  let expandedIds = modules.length <= 20
    ? new Set(collectDescendantIds(fullForest))
    : new Set(ancestorsForModule(fullForest, selectedModuleId));
  let paneCollapsed = false;
  let treeController = null;
  let graphController = null;

  const update = (patch) => onFiltersChange({ ...selectedFilters, ...patch });

  const render = () => {
    const layout = element(document, "div", "arch");
    layout.dataset.pane = paneCollapsed ? "collapsed" : "open";

    /* ---- Left pane: module browser ---- */
    const pane = element(document, "section", "arch__pane");
    const paneHead = element(document, "div", "arch__pane-head");
    const searchRow = element(document, "div", "arch__pane-row");
    const search = element(document, "input");
    search.type = "search";
    search.id = "module-search";
    search.dataset.testid = "module-search";
    search.placeholder = "搜索模块";
    search.setAttribute("aria-label", "搜索模块");
    search.value = selectedFilters.q;
    search.addEventListener("input", () => update({ q: search.value }));
    searchRow.append(search, badge(document, `${modules.length} 个模块`, "neutral"));

    const filterRow = element(document, "div", "arch__pane-row");
    const kindSelect = element(document, "select");
    kindSelect.id = "module-kind-filter";
    kindSelect.dataset.testid = "module-kind-filter";
    kindSelect.setAttribute("aria-label", "模块类型");
    for (const [value, label] of [["all", "全部类型"], ...kinds.map((kind) => [kind, kind])]) {
      const option = element(document, "option", null, label);
      option.value = value;
      kindSelect.append(option);
    }
    kindSelect.value = selectedFilters.module;
    kindSelect.addEventListener("change", () => update({ module: kindSelect.value }));

    const statusSelect = element(document, "select");
    statusSelect.id = "module-status-filter";
    statusSelect.dataset.testid = "module-status-filter";
    statusSelect.setAttribute("aria-label", "模块状态");
    for (const [value, label] of MODULE_STATUS_OPTIONS) {
      const option = element(document, "option", null, label);
      option.value = value;
      statusSelect.append(option);
    }
    statusSelect.value = selectedFilters.status;
    statusSelect.addEventListener("change", () => update({ status: statusSelect.value }));
    filterRow.append(kindSelect, statusSelect);

    const treeActions = element(document, "div", "arch__pane-row arch__pane-row--actions");
    const expandAll = element(document, "button", "button button--quiet", "展开全部");
    expandAll.type = "button";
    expandAll.dataset.testid = "tree-expand-all";
    expandAll.addEventListener("click", () => {
      expandedIds = collectDescendantIds(fullForest);
      render();
    });
    const collapseAll = element(document, "button", "button button--quiet", "折叠全部");
    collapseAll.type = "button";
    collapseAll.dataset.testid = "tree-collapse-all";
    collapseAll.addEventListener("click", () => {
      expandedIds = new Set();
      render();
    });
    /* Collapse the whole module browser to a rail so the canvas owns the width. */
    const collapsePane = element(document, "button", "button button--quiet", "«");
    collapsePane.type = "button";
    collapsePane.dataset.testid = "pane-collapse";
    collapsePane.title = "折叠模块浏览器";
    collapsePane.setAttribute("aria-label", "折叠模块浏览器");
    collapsePane.addEventListener("click", () => {
      paneCollapsed = true;
      render();
    });
    treeActions.append(expandAll, collapseAll, collapsePane);

    paneHead.append(searchRow, filterRow, treeActions);

    const paneBody = element(document, "div", "arch__pane-body");
    pane.append(paneHead, paneBody);

    const treeHost = element(document, "div", "arch__tree-host");
    treeHost.append(element(document, "h3", "arch__pane-label", "项目结构"));
    paneBody.append(treeHost);

    const resizer = element(document, "div", "arch__resizer");
    resizer.setAttribute("role", "separator");
    resizer.setAttribute("aria-orientation", "vertical");
    resizer.setAttribute("aria-label", "调整模块树宽度");
    resizer.setAttribute("tabindex", "0");

    /* ---- Right pane: canvas toolbar and graph ---- */
    const canvasPanel = element(document, "section", "arch__canvas-panel");
    const toolbar = element(document, "div", "arch__toolbar");
    const viewOptions = GRAPH_VIEWS.map(([value, label]) => [
      value,
      label,
      !viewHasEdges(modules, flows, value),
    ]);
    toolbar.append(
      segmented(document, {
        id: "graph-view-switch",
        label: "关系视图",
        options: viewOptions,
        value: view,
        onChange: (value) => update({ view: value }),
      }),
      segmented(document, {
        id: "graph-impact-mode",
        label: "影响分析",
        options: IMPACT_MODES.map(([value, label]) => [
          value,
          label,
          !selectedModuleId && value !== "all",
        ]),
        value: mode,
        disabledTitle: "选择模块后可用",
        onChange: (value) => update({ mode: value }),
      }),
      element(document, "span", "arch__toolbar-spacer"),
    );

    const zoomLabel = element(document, "span", "arch__zoom", "100%");
    const makeButton = (label, title, handler) => {
      const button = element(document, "button", "button button--icon", label);
      button.type = "button";
      button.title = title;
      button.setAttribute("aria-label", title);
      button.addEventListener("click", handler);
      return button;
    };
    toolbar.append(
      makeButton("−", "缩小", () => graphController?.zoomBy(0.9)),
      zoomLabel,
      makeButton("+", "放大", () => graphController?.zoomBy(1.1)),
      makeButton("⤢", "适应画布", () => graphController?.fit()),
      makeButton("◎", "居中", () => graphController?.center()),
      makeButton("⟲", "重置", () => graphController?.relayout()),
    );

    const canvas = element(document, "div", "arch__canvas");
    canvas.dataset.testid = "arch-canvas";
    canvasPanel.append(toolbar, canvas);

    layout.append(pane, resizer, canvasPanel);

    const children = [
      pageHead(document, "架构", {
        meta: `${modules.length} 个模块 · ${flows.length} 条业务流`,
      }),
      layout,
    ];
    const activeModule = modules.find((module) => module.id === selectedModuleId);
    if (activeModule) {
      children.push(...moduleDrawer(document, activeModule, flows, workItemsByModule, testCasesByModule, {
        navigator,
        formatLink: link,
        coverageEntry: coverageByModule.get(activeModule.id),
        desktop,
        onClose: () => onSelect(null, "drawer"),
      }));
    }
    syncInspectorLayout(document, Boolean(activeModule), desktop);
    container.replaceChildren(...children);

    const scanning = loading && modules.length === 0 && flows.length === 0;
    if (scanning) {
      treeHost.append(emptyState(document, "正在扫描架构…"));
      canvas.append(emptyState(document, "正在扫描架构…"));
      treeController = null;
      graphController = null;
      return;
    }

    treeController = renderProjectTree(treeHost, {
      forest,
      selectedModuleId,
      expandedIds,
      highlight: selectedFilters.q,
      onExpandedChange(nextExpanded, focusId) {
        expandedIds = new Set(nextExpanded);
        render();
        if (focusId) treeController.focusModule(focusId);
      },
      onSelect(nextModuleId) {
        onSelect(nextModuleId, "tree");
      },
    });

    graphController = renderModuleGraph(canvas, {
      modules,
      flows,
      view,
      mode,
      selectedModuleId,
      workItems,
      testCases,
      coverageByModule,
      showLegend: true,
      formatLink: link,
      onSelect(nextModuleId) {
        onSelect(nextModuleId, "canvas");
      },
      onViewportChange({ scale }) {
        zoomLabel.textContent = `${Math.round(scale * 100)}%`;
      },
    });
    /* The first fit runs while the canvas is still detached (clientWidth 0),
       so it clamps to the readability floor. Re-fit on the next frame once the
       canvas has a real size — otherwise a small graph renders at 40%. */
    const raf = document?.defaultView?.requestAnimationFrame;
    if (typeof raf === "function") {
      raf(() => graphController?.fit());
    }

    /* When the module browser is collapsed, a floating button re-opens it. It
       must be appended after renderModuleGraph, which clears the canvas. */
    if (paneCollapsed) {
      const reopen = element(document, "button", "button button--quiet arch__reopen", "▤ 模块");
      reopen.type = "button";
      reopen.dataset.testid = "pane-reopen";
      reopen.title = "展开模块浏览器";
      reopen.setAttribute("aria-label", "展开模块浏览器");
      reopen.addEventListener("click", () => {
        paneCollapsed = false;
        render();
      });
      canvas.append(reopen);
    }

    let dragging = false;
    resizer.addEventListener("pointerdown", (event) => {
      dragging = true;
      resizer.setPointerCapture?.(event.pointerId);
    });
    resizer.addEventListener("pointermove", (event) => {
      if (!dragging) return;
      const bounds = layout.getBoundingClientRect?.();
      if (!bounds) return;
      const next = Math.min(480, Math.max(180, event.clientX - bounds.left));
      layout.style.setProperty("--arch-pane", `${next}px`);
      graphController?.fit();
    });
    const stop = () => { dragging = false; };
    resizer.addEventListener("pointerup", stop);
    resizer.addEventListener("pointercancel", stop);
    resizer.addEventListener("keydown", (event) => {
      const current = Number.parseInt(layout.style.getPropertyValue("--arch-pane") || "264", 10);
      if (event.key === "ArrowLeft") {
        layout.style.setProperty("--arch-pane", `${Math.max(180, current - 16)}px`);
        graphController?.fit();
      } else if (event.key === "ArrowRight") {
        layout.style.setProperty("--arch-pane", `${Math.min(480, current + 16)}px`);
        graphController?.fit();
      }
    });
  };

  render();
  return Object.freeze({
    focusModule(moduleId, { source = "canvas" } = {}) {
      if (source === "tree") return graphController.focusModule(moduleId);
      return treeController.focusModule(moduleId, { scroll: true });
    },
    fit() {
      graphController?.fit();
    },
  });
}


export { renderArchitectureBlueprint as renderArchitectureGuide };
export { renderArchitectureBlueprint as renderArchitecture };
