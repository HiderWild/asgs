import { element, statusLabel } from "./components.js";
import { selectAdjacentFlows } from "./selectors.js";


const SVG_NS = "http://www.w3.org/2000/svg";
/* Node cards stay in the 140–170px band with 40–70px between columns, so a
   small module graph is readable at default zoom instead of demanding 40%. */
const CARD_WIDTH = 160;
const CARD_HEIGHT = 96;
const COLUMN_GAP = 56;
const ROW_GAP = 24;
const PADDING = 24;
/* ArchitectureGuide section cards carry longer titles, so they are wider. */
const SECTION_CARD_WIDTH = 200;
const SECTION_CARD_HEIGHT = 104;

const MIN_SCALE = 0.25;
const MAX_SCALE = 2;
/* Fit-to-content pads 14% of each axis and zooms small graphs up to 1.0. */
const FIT_PADDING_RATIO = 0.14;
const MAX_FIT_SCALE = 1;
/* Auto-fit never shrinks below the readability floor: a larger graph shows a
   part of itself and lets the user pan, instead of becoming unreadable text. */
const MIN_FIT_SCALE = 0.65;

/** The three relationship views are rendered separately, never mixed in one图. */
export const GRAPH_VIEWS = Object.freeze([
  ["dependency", "模块依赖"],
  ["flow", "业务流程"],
  ["data", "数据流"],
]);

/** Impact-analysis modes for the module graph. */
export const IMPACT_MODES = Object.freeze([
  ["all", "全部"],
  ["upstream", "仅上游"],
  ["downstream", "仅下游"],
]);


function ownerDocument(viewport) {
  if (!viewport?.ownerDocument) throw new Error("A graph viewport needs an owner document.");
  return viewport.ownerDocument;
}


function svgElement(document, name, className) {
  const node = document.createElementNS(SVG_NS, name);
  if (className) node.setAttribute("class", className);
  return node;
}


export function findModuleCard(cards, moduleId) {
  return Array.from(cards).find((card) => card.dataset.moduleId === moduleId) || null;
}


/**
 * Build the edge set for one view only.
 *  - dependency: parent_module_id relationships
 *  - flow / data: declared business flows (data view labels edges by payload)
 */
export function edgesForView(modules, flows, view) {
  const moduleIds = new Set(modules.map((module) => module.id));
  if (view === "dependency") {
    return modules
      .filter((module) => module.parent_module_id && moduleIds.has(module.parent_module_id))
      .map((module) => ({
        source_module_id: module.parent_module_id,
        target_module_id: module.id,
        data: "父子关系",
      }));
  }
  return flows
    .filter(
      (flow) =>
        moduleIds.has(flow.source_module_id) && moduleIds.has(flow.target_module_id),
    )
    .map((flow) => ({
      source_module_id: flow.source_module_id,
      target_module_id: flow.target_module_id,
      data: view === "data" ? flow.data : flow.name ?? flow.data,
    }));
}


/** Whether a view has any real relationships to draw for the current data. */
export function viewHasEdges(modules, flows, view) {
  if (view === "dependency") {
    return modules.some((module) => module.parent_module_id);
  }
  return Array.isArray(flows) && flows.length > 0;
}


/**
 * Compute the visible node set for an impact mode: all nodes, or the upstream /
 * downstream reachable set from the selection. Pure over node ids and
 * normalized edges (`source_id`/`target_id`); returns a Set of ids.
 */
function reachableNodeSet(ids, edges, selectedId, mode, { sourceId, targetId }) {
  const idSet = new Set(ids);
  if (!selectedId || mode === "all") return idSet;
  const outgoing = new Map(ids.map((id) => [id, []]));
  const incoming = new Map(ids.map((id) => [id, []]));
  for (const edge of edges) {
    const source = sourceId(edge);
    const target = targetId(edge);
    if (!incoming.has(target) || !outgoing.has(source)) continue;
    outgoing.get(source).push(edge);
    incoming.get(target).push(edge);
  }
  const visible = new Set([selectedId]);
  const stack = [selectedId];
  while (stack.length) {
    const current = stack.pop();
    const neighbors = mode === "upstream"
      ? incoming.get(current) ?? []
      : mode === "downstream"
        ? outgoing.get(current) ?? []
        : [...(incoming.get(current) ?? []), ...(outgoing.get(current) ?? [])];
    for (const edge of neighbors) {
      const next = sourceId(edge) === current ? targetId(edge) : sourceId(edge);
      if (!visible.has(next)) {
        visible.add(next);
        stack.push(next);
      }
    }
  }
  return visible;
}


/**
 * Compute the visible node set for an impact mode over modules and module
 * edges. Returns a Set of module ids.
 */
export function impactNodeSet(modules, edges, selectedModuleId, mode) {
  return reachableNodeSet(modules.map((module) => module.id), edges, selectedModuleId, mode, {
    sourceId: (edge) => edge.source_module_id,
    targetId: (edge) => edge.target_module_id,
  });
}


/**
 * Longest-path layering so edges flow left to right without overlap. Pure over
 * `nodes` (each with an `id`) and normalized `edges` (`source_id`/`target_id`);
 * the module and section graphs share it with their own card sizes.
 */
function layeredLayout(nodes, edges, {
  nodeWidth = CARD_WIDTH,
  nodeHeight = CARD_HEIGHT,
  columnGap = COLUMN_GAP,
  rowGap = ROW_GAP,
  padding = PADDING,
} = {}) {
  const incoming = new Map(nodes.map((node) => [node.id, 0]));
  const outgoing = new Map(nodes.map((node) => [node.id, []]));
  for (const edge of edges) {
    if (!incoming.has(edge.target_id) || !outgoing.has(edge.source_id)) continue;
    incoming.set(edge.target_id, incoming.get(edge.target_id) + 1);
    outgoing.get(edge.source_id).push(edge);
  }
  const order = new Map(nodes.map((node, index) => [node.id, index]));
  const layers = new Map();
  const queue = nodes.filter((node) => incoming.get(node.id) === 0);
  queue.sort((left, right) => order.get(left.id) - order.get(right.id));
  for (const node of queue) layers.set(node.id, 0);
  while (queue.length) {
    const current = queue.shift();
    const currentLayer = layers.get(current.id) ?? 0;
    for (const edge of outgoing.get(current.id) ?? []) {
      layers.set(
        edge.target_id,
        Math.max(layers.get(edge.target_id) ?? 0, currentLayer + 1),
      );
      incoming.set(edge.target_id, incoming.get(edge.target_id) - 1);
      if (incoming.get(edge.target_id) === 0) {
        const next = nodes.find((node) => node.id === edge.target_id);
        if (next) queue.push(next);
      }
    }
    queue.sort((left, right) => order.get(left.id) - order.get(right.id));
  }
  let fallback = layers.size ? Math.max(...layers.values()) : 0;
  for (const node of nodes) {
    if (!layers.has(node.id)) {
      fallback += 1;
      layers.set(node.id, fallback);
    }
  }
  const rows = new Map();
  const positions = new Map();
  for (const node of nodes) {
    const layer = layers.get(node.id) ?? 0;
    const rowIndex = rows.get(layer) ?? 0;
    rows.set(layer, rowIndex + 1);
    positions.set(node.id, {
      x: padding + layer * (nodeWidth + columnGap),
      y: padding + rowIndex * (nodeHeight + rowGap),
    });
  }
  const maxLayer = Math.max(0, ...layers.values());
  const maxRow = Math.max(0, ...rows.values());
  return {
    positions,
    width: padding * 2 + (maxLayer + 1) * nodeWidth + maxLayer * columnGap,
    height: padding * 2 + maxRow * nodeHeight + Math.max(0, maxRow - 1) * rowGap,
  };
}


function layoutModules(modules, edges) {
  return layeredLayout(
    modules,
    edges.map((edge) => ({
      source_id: edge.source_module_id,
      target_id: edge.target_module_id,
    })),
  );
}


function moduleLink(document, { className, label, title, href }) {
  const anchor = element(document, "a", className, label);
  anchor.href = href;
  anchor.setAttribute("title", title);
  anchor.addEventListener("click", (event) => event.stopPropagation());
  return anchor;
}


function moduleCard(document, module, selectedModuleId, onSelect, enrichment, formatLink) {
  const card = element(document, "div", "module-card");
  card.dataset.testid = "module-card";
  card.dataset.moduleId = module.id;
  card.setAttribute("role", "button");
  card.setAttribute("tabindex", "0");
  card.setAttribute("aria-label", `选择模块 ${module.name}`);
  card.setAttribute("aria-pressed", String(module.id === selectedModuleId));

  const head = element(document, "div", "module-head");
  const name = element(document, "h3", "module-name", module.name);
  name.setAttribute("title", module.name);
  head.append(name);

  const meta = element(document, "div", "module-meta");
  meta.append(
    element(document, "span", "badge badge--info", module.kind || "module"),
    element(document, "span", "badge", statusLabel(module.status)),
  );
  if (enrichment.openWork > 0) {
    meta.append(moduleLink(document, {
      className: "badge badge--warn module-card__link",
      label: `开放 ${enrichment.openWork}`,
      title: "查看该模块下的开放工作项",
      href: formatLink("work-items", { module: module.id }),
    }));
  }
  const coverage = enrichment.coverage;
  if (coverage && coverage.relation !== "not_applicable") {
    let label;
    let tone;
    let title;
    if (coverage.evidence === "passed_current_commit") {
      label = "已验证";
      tone = "ok";
      title = "存在当前 commit 的通过证据";
    } else if (coverage.relation === "direct") {
      label = "直接覆盖";
      tone = "ok";
      title = "测试定义显式关联该模块的工作项";
    } else if (coverage.relation === "inferred_by_module") {
      label = "推断覆盖";
      tone = "info";
      title = "仅按 module_id 推断候选定义，非直接关联";
    } else {
      label = "无覆盖";
      tone = "warn";
      title = "该模块的工作项需要验证但没有可关联定义";
    }
    meta.append(moduleLink(document, {
      className: `badge badge--${tone} module-card__link`,
      label,
      title,
      href: formatLink("validation", { view: "coverage", module: module.id }),
    }));
  }

  const summary = element(document, "p", "module-summary", module.summary || "—");
  if (module.summary) summary.setAttribute("title", module.summary);

  const ports = element(document, "div", "module-ports");
  ports.append(
    element(document, "span", null, `IN ${enrichment.incoming}`),
    element(document, "span", null, `OUT ${enrichment.outgoing}`),
  );

  card.append(head, meta, summary, ports);
  const select = () => onSelect(module.id === selectedModuleId ? null : module.id);
  const onBadgeLink = (event) => Boolean(event.target?.closest?.(".module-card__link"));
  card.addEventListener("click", (event) => {
    if (onBadgeLink(event)) return;
    select();
  });
  card.addEventListener("keydown", (event) => {
    /* Let focused badge links handle their own Enter/Space activation. */
    if (onBadgeLink(event)) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault?.();
      select();
    }
  });
  return card;
}


function updateSelection(stage, selectedModuleId, edges, visibleIds) {
  const cards = stage.querySelectorAll("[data-module-id]");
  const edgeNodes = stage.querySelectorAll("[data-flow-source]");
  const selection = stage.querySelector("[data-graph-selection]");
  const adjacent = selectAdjacentFlows(edges, selectedModuleId);
  const adjacentModules = new Set(
    adjacent.flatMap((edge) => [edge.source_module_id, edge.target_module_id]),
  );
  for (const card of cards) {
    const selected = card.dataset.moduleId === selectedModuleId;
    const inView = visibleIds.has(card.dataset.moduleId);
    const near = !selectedModuleId || selected || (inView && adjacentModules.has(card.dataset.moduleId));
    card.classList.toggle("is-selected", selected);
    card.classList.toggle("is-muted", (Boolean(selectedModuleId) && !near) || !inView);
    card.setAttribute("aria-pressed", String(selected));
  }
  for (const edgeNode of edgeNodes) {
    const edge = edges.find(
      (candidate) =>
        candidate.source_module_id === edgeNode.dataset.flowSource &&
        candidate.target_module_id === edgeNode.dataset.flowTarget,
    );
    const near = Boolean(edge && adjacent.includes(edge));
    edgeNode.classList.toggle("is-adjacent", near);
    edgeNode.classList.toggle(
      "is-muted",
      (Boolean(selectedModuleId) && !near)
        || !visibleIds.has(edgeNode.dataset.flowSource)
        || !visibleIds.has(edgeNode.dataset.flowTarget),
    );
    /* Upstream edges point into the selection; downstream edges leave it. */
    const direction = near && selectedModuleId && edge
      ? (edge.source_module_id === selectedModuleId
          ? "downstream"
          : edge.target_module_id === selectedModuleId ? "upstream" : null)
      : null;
    if (direction) {
      edgeNode.dataset.edgeDirection = direction;
      edgeNode.classList.toggle("is-upstream", direction === "upstream");
      edgeNode.classList.toggle("is-downstream", direction === "downstream");
    } else {
      edgeNode.classList.remove("is-upstream", "is-downstream");
      edgeNode.removeAttribute("data-edge-direction");
    }
  }
  if (selection) {
    const selectedCard = findModuleCard(cards, selectedModuleId);
    const name = selectedCard?.querySelector(".module-name")?.textContent;
    selection.textContent = name
      ? `已选择模块 ${name}，显示 ${adjacent.length} 条相邻关系。`
      : "已清除模块选择，显示全部关系。";
  }
}


function marker(document, defs) {
  const arrow = svgElement(document, "marker");
  arrow.id = "flow-arrow";
  arrow.setAttribute("viewBox", "0 0 10 10");
  arrow.setAttribute("refX", "9");
  arrow.setAttribute("refY", "5");
  arrow.setAttribute("markerWidth", "5");
  arrow.setAttribute("markerHeight", "5");
  arrow.setAttribute("orient", "auto-start-reverse");
  const shape = svgElement(document, "path");
  shape.setAttribute("d", "M 0 0 L 10 5 L 0 10 z");
  shape.setAttribute("fill", "#cbd0cd");
  arrow.append(shape);
  defs.append(arrow);
}


function legendBox(document, entries) {
  const box = element(document, "div", "graph-legend graph-legend--collapsed");
  box.dataset.testid = "graph-legend";
  const toggle = element(document, "button", "graph-legend__toggle", "图例 ▸");
  toggle.type = "button";
  toggle.dataset.testid = "legend-toggle";
  toggle.setAttribute("aria-expanded", "false");
  toggle.setAttribute("aria-controls", "graph-legend-body");
  const body = element(document, "div", "graph-legend__body");
  body.id = "graph-legend-body";
  for (const [term, meaning] of entries) {
    const entry = element(document, "div", "graph-legend__entry");
    entry.append(element(document, "span", "graph-legend__term", term), element(document, "span", null, meaning));
    body.append(entry);
  }
  const applyToggle = () => {
    const collapsed = box.classList.contains("graph-legend--collapsed");
    toggle.setAttribute("aria-expanded", String(!collapsed));
    toggle.textContent = collapsed ? "图例 ▸" : "图例 ▾";
  };
  toggle.addEventListener("click", () => {
    box.classList.toggle("graph-legend--collapsed");
    applyToggle();
  });
  applyToggle();
  box.append(toggle, body);
  return box;
}


function legend(document, view, modules, flows) {
  return legendBox(document, [
    ["节点", "模块 / 子系统（name、kind、状态、开放工作项、验证）"],
    ["边", view === "dependency" ? "父子依赖：父模块 → 子模块" : "业务流：源模块 → 目标模块"],
    ["方向", "箭头指向被依赖 / 数据接收方"],
  ]);
}


function sectionLegend(document) {
  return legendBox(document, [
    ["节点", "架构章节（标题、kind、摘要）"],
    ["边", "section 关系（kind 标识）"],
    ["方向", "箭头指向被依赖方"],
  ]);
}


/** Standalone coverage fallback so the graph works without the unified selector. */
function fallbackCoverage(module, workItems, coveredModules) {
  const hasWork = workItems.some((item) => item.module_id === module.id);
  if (!hasWork) return { relation: "not_applicable", evidence: "no_record" };
  if (coveredModules.has(module.id)) {
    return { relation: "inferred_by_module", evidence: "no_record" };
  }
  return { relation: "none", evidence: "no_record" };
}


export function renderModuleGraph(
  viewport,
  {
    modules = [],
    flows = [],
    view = "flow",
    selectedModuleId = null,
    onSelect = () => {},
    onViewportChange = () => {},
    mode = "all",
    workItems = [],
    testCases = [],
    coverageByModule = null,
    showLegend = true,
    formatLink = null,
  } = {},
) {
  const document = ownerDocument(viewport);
  viewport.replaceChildren();
  if (!modules.length) {
    viewport.append(element(document, "p", "arch__empty", "当前提交没有项目结构模块。"));
    return Object.freeze({
      focusModule() { return null; },
      fit() {},
      zoomBy() {},
      center() {},
      relayout() {},
      getScale() { return 1; },
    });
  }

  const link = formatLink ?? ((page, seed) => {
    const query = Object.entries(seed ?? {}).filter(([, value]) => value)
      .map(([key, value]) => `${key}=${encodeURIComponent(String(value))}`).join("&");
    return `#/${page}${query ? `?${query}` : ""}`;
  });
  const edges = edgesForView(modules, flows, view);
  const { positions, width, height } = layoutModules(modules, edges);
  const visibleIds = impactNodeSet(modules, edges, selectedModuleId, mode);

  /* Per-module enrichment from work items and test assets. */
  const openByModule = new Map(modules.map((module) => [module.id, 0]));
  for (const item of workItems) {
    if (!item.module_id || !openByModule.has(item.module_id)) continue;
    if (item.status === "done" || item.status === "completed" || item.status === "cancelled" || item.status === "skipped") continue;
    openByModule.set(item.module_id, openByModule.get(item.module_id) + 1);
  }
  const coveredModules = new Set(
    testCases
      .filter((testCase) => testCase.module_id)
      .map((testCase) => testCase.module_id),
  );

  const stage = element(document, "div", "graph-stage");
  stage.style.width = `${width}px`;
  stage.style.height = `${height}px`;

  const svg = svgElement(document, "svg", "graph-svg");
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const defs = svgElement(document, "defs");
  marker(document, defs);
  svg.append(defs);

  for (const edge of edges) {
    const source = positions.get(edge.source_module_id);
    const target = positions.get(edge.target_module_id);
    if (!source || !target) continue;
    const sourceX = source.x + CARD_WIDTH;
    const sourceY = source.y + CARD_HEIGHT / 2;
    const targetX = target.x;
    const targetY = target.y + CARD_HEIGHT / 2;
    const bend = Math.max(40, Math.abs(targetX - sourceX) / 2);
    const group = svgElement(document, "g", "flow-edge");
    group.dataset.testid = "flow-edge";
    group.dataset.flowSource = edge.source_module_id;
    group.dataset.flowTarget = edge.target_module_id;
    const path = svgElement(document, "path");
    path.setAttribute(
      "d",
      `M ${sourceX} ${sourceY} C ${sourceX + bend} ${sourceY}, ${targetX - bend} ${targetY}, ${targetX} ${targetY}`,
    );
    path.setAttribute("marker-end", "url(#flow-arrow)");
    const label = svgElement(document, "text");
    label.setAttribute("x", String((sourceX + targetX) / 2));
    label.setAttribute("y", String((sourceY + targetY) / 2 - 6));
    label.setAttribute("text-anchor", "middle");
    label.textContent = edge.data ?? "";
    group.append(path, label);
    svg.append(group);
  }
  stage.append(svg);

  const incomingCount = new Map(modules.map((module) => [module.id, 0]));
  const outgoingCount = new Map(modules.map((module) => [module.id, 0]));
  for (const edge of edges) {
    if (incomingCount.has(edge.target_module_id)) incomingCount.set(edge.target_module_id, incomingCount.get(edge.target_module_id) + 1);
    if (outgoingCount.has(edge.source_module_id)) outgoingCount.set(edge.source_module_id, outgoingCount.get(edge.source_module_id) + 1);
  }

  for (const module of modules) {
    const position = positions.get(module.id);
    const card = moduleCard(document, module, selectedModuleId, onSelect, {
      incoming: incomingCount.get(module.id) ?? 0,
      outgoing: outgoingCount.get(module.id) ?? 0,
      openWork: openByModule.get(module.id) ?? 0,
      coverage: coverageByModule?.get(module.id)
        ?? fallbackCoverage(module, workItems, coveredModules),
    }, link);
    card.style.left = `${position.x}px`;
    card.style.top = `${position.y}px`;
    stage.append(card);
  }

  const summary = element(document, "ul", "sr-only");
  summary.setAttribute("data-graph-flow-summary", "");
  const names = new Map(modules.map((module) => [module.id, module.name]));
  for (const edge of edges) {
    summary.append(
      element(
        document,
        "li",
        null,
        `${names.get(edge.source_module_id)} 通过 ${edge.data} 关联 ${names.get(edge.target_module_id)}`,
      ),
    );
  }
  const selection = element(document, "p", "sr-only");
  selection.setAttribute("data-graph-selection", "");
  selection.setAttribute("aria-live", "polite");
  stage.append(summary, selection);
  viewport.append(stage);

  const minimap = element(document, "div", "minimap");
  minimap.dataset.testid = "graph-minimap";
  viewport.append(minimap);
  if (showLegend) viewport.append(legend(document, view, modules, flows));

  updateSelection(stage, selectedModuleId, edges, visibleIds);

  const viewportController = createGraphViewport(viewport, {
    width,
    height,
    stage,
    minimap,
    minimapNodes: modules,
    selectedId: selectedModuleId,
    nodeWidth: CARD_WIDTH,
    nodeHeight: CARD_HEIGHT,
    positionOf: (moduleId) => positions.get(moduleId),
    findNode: (moduleId) => findModuleCard(stage.querySelectorAll("[data-module-id]"), moduleId),
    onViewportChange,
    pointerExclude: "button, a, input, select, .module-card, .minimap",
  });
  viewportController.fit();

  return Object.freeze({
    focusModule(moduleId) {
      return viewportController.focusNode(moduleId);
    },
    fit: viewportController.fit,
    zoomBy: viewportController.zoomBy,
    center: viewportController.center,
    relayout: viewportController.relayout,
    getScale: viewportController.getScale,
  });
}


/**
 * The shared pan / zoom / fit / minimap controller for every SVG graph in the
 * workbench. It owns the stage transform, the minimap viewport rectangle, the
 * wheel zoom and the empty-canvas drag; each graph supplies its own stage,
 * node positions and card lookup.
 */
function createGraphViewport(viewport, {
  width,
  height,
  stage,
  minimap,
  minimapNodes = [],
  selectedId = null,
  nodeWidth = CARD_WIDTH,
  nodeHeight = CARD_HEIGHT,
  positionOf,
  findNode = () => null,
  onViewportChange = () => {},
  pointerExclude = "button, a, input, select, .module-card, .minimap",
}) {
  const document = ownerDocument(viewport);
  const minimapViewport = element(document, "div", "minimap__viewport");
  minimap.append(minimapViewport);

  let scale = 1;
  let offsetX = 0;
  let offsetY = 0;

  const viewportWidth = () => viewport.clientWidth || 800;
  const viewportHeight = () => viewport.clientHeight || 520;

  const apply = () => {
    stage.style.transform = `translate(${offsetX}px, ${offsetY}px) scale(${scale})`;
    const scaleX = 148 / width;
    const scaleY = 96 / height;
    const minimapScale = Math.min(scaleX, scaleY);
    minimapViewport.style.width = `${Math.min(148, (viewportWidth() / scale) * minimapScale)}px`;
    minimapViewport.style.height = `${Math.min(96, (viewportHeight() / scale) * minimapScale)}px`;
    minimapViewport.style.left = `${Math.max(0, (-offsetX / scale) * minimapScale)}px`;
    minimapViewport.style.top = `${Math.max(0, (-offsetY / scale) * minimapScale)}px`;
    onViewportChange({ scale });
  };

  const renderMinimapNodes = () => {
    const minimapScale = Math.min(148 / width, 96 / height);
    for (const node of minimapNodes) {
      const position = positionOf(node.id);
      if (!position) continue;
      const minimapNode = element(document, "div", "minimap__node");
      if (node.id === selectedId) minimapNode.classList.add("is-selected");
      minimapNode.style.left = `${position.x * minimapScale}px`;
      minimapNode.style.top = `${position.y * minimapScale}px`;
      minimapNode.style.width = `${Math.max(2, nodeWidth * minimapScale)}px`;
      minimapNode.style.height = `${Math.max(2, nodeHeight * minimapScale)}px`;
      minimap.append(minimapNode);
    }
  };
  renderMinimapNodes();

  /**
   * Fit the graph to the viewport with a little padding and zoom small graphs
   * up so a handful of nodes fill the canvas — but never below the readability
   * floor. If the whole graph needs a smaller zoom than that, we show a part of
   * it and let the user pan rather than shrinking the text unreadable.
   */
  const fit = () => {
    const available = viewportWidth() * (1 - FIT_PADDING_RATIO * 2);
    const availableHeight = viewportHeight() * (1 - FIT_PADDING_RATIO * 2);
    const natural = Math.min(available / width, availableHeight / height);
    scale = Math.min(MAX_FIT_SCALE, Math.max(MIN_FIT_SCALE, natural));
    offsetX = Math.max(0, (viewportWidth() - width * scale) / 2);
    offsetY = Math.max(0, (viewportHeight() - height * scale) / 2);
    apply();
  };

  const clampOffsets = () => {
    const scaledWidth = width * scale;
    const scaledHeight = height * scale;
    if (scaledWidth <= viewportWidth()) offsetX = (viewportWidth() - scaledWidth) / 2;
    else offsetX = Math.min(0, Math.max(viewportWidth() - scaledWidth, offsetX));
    if (scaledHeight <= viewportHeight()) offsetY = (viewportHeight() - scaledHeight) / 2;
    else offsetY = Math.min(0, Math.max(viewportHeight() - scaledHeight, offsetY));
  };

  let dragging = false;
  let startX = 0;
  let startY = 0;
  viewport.addEventListener("pointerdown", (event) => {
    /* Controls (buttons, links, cards, minimap) own their pointer; only empty
       canvas starts a pan, or a drag would swallow their clicks via capture. */
    if (event.target?.closest?.(pointerExclude)) return;
    dragging = true;
    startX = event.clientX - offsetX;
    startY = event.clientY - offsetY;
    viewport.setPointerCapture?.(event.pointerId);
  });
  viewport.addEventListener("pointermove", (event) => {
    if (!dragging) return;
    offsetX = event.clientX - startX;
    offsetY = event.clientY - startY;
    clampOffsets();
    apply();
  });
  const endDrag = () => { dragging = false; };
  viewport.addEventListener("pointerup", endDrag);
  viewport.addEventListener("pointercancel", endDrag);

  viewport.addEventListener("wheel", (event) => {
    if (!event.ctrlKey && !event.metaKey) return;
    event.preventDefault?.();
    const next = Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale * (event.deltaY < 0 ? 1.1 : 0.9)));
    scale = next;
    clampOffsets();
    apply();
  });

  return Object.freeze({
    fit,
    zoomBy(factor) {
      scale = Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale * factor));
      clampOffsets();
      apply();
    },
    center() {
      offsetX = Math.max(0, (viewportWidth() - width * scale) / 2);
      offsetY = Math.max(0, (viewportHeight() - height * scale) / 2);
      apply();
    },
    relayout: fit,
    getScale() { return scale; },
    focusNode(id) {
      const position = positionOf(id);
      if (position) {
        offsetX = viewportWidth() / 2 - (position.x + nodeWidth / 2) * scale;
        offsetY = viewportHeight() / 2 - (position.y + nodeHeight / 2) * scale;
        clampOffsets();
        apply();
      }
      const node = findNode(id);
      if (typeof node?.focus === "function") node.focus();
      return node;
    },
  });
}


/* ---------- ArchitectureGuide section graph ---------- */

/**
 * Flatten every section's declared relations into explicit edges. The wire
 * schema keeps relations on the owning section (source is implicit), so the
 * browser never has to guess which section a relation belongs to.
 */
export function sectionRelations(sections) {
  const relations = [];
  for (const section of sections) {
    for (const relation of Array.isArray(section?.relations) ? section.relations : []) {
      if (!relation || typeof relation.target_section_id !== "string") continue;
      relations.push({
        source_section_id: section.id,
        target_section_id: relation.target_section_id,
        kind: relation.kind ?? "related",
        summary: relation.summary ?? "",
      });
    }
  }
  return relations;
}


/** Distinct relation kinds in first-appearance order (drives the filter). */
export function relationKinds(sections) {
  const kinds = [];
  for (const relation of sectionRelations(sections)) {
    if (!kinds.includes(relation.kind)) kinds.push(relation.kind);
  }
  return kinds;
}


function sectionCard(document, section, selectedSectionId, onSelect, { incoming, outgoing }) {
  const card = element(document, "div", "section-card");
  card.dataset.testid = "section-card";
  card.dataset.sectionId = section.id;
  card.setAttribute("role", "button");
  card.setAttribute("tabindex", "0");
  card.setAttribute("aria-label", `选择章节 ${section.title ?? section.id}`);
  card.setAttribute("aria-pressed", String(section.id === selectedSectionId));

  const head = element(document, "div", "module-head");
  const name = element(document, "h3", "section-name", section.title ?? section.id);
  name.setAttribute("title", section.title ?? section.id);
  head.append(name);
  head.append(element(document, "span", "badge badge--info", section.kind || "section"));

  const summary = element(document, "p", "section-summary", section.summary || "—");
  if (section.summary) summary.setAttribute("title", section.summary);

  const ports = element(document, "div", "module-ports");
  ports.append(
    element(document, "span", null, `IN ${incoming}`),
    element(document, "span", null, `OUT ${outgoing}`),
  );

  card.append(head, summary, ports);
  const select = () => onSelect(section.id === selectedSectionId ? null : section.id);
  card.addEventListener("click", select);
  card.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault?.();
      select();
    }
  });
  return card;
}


/** Section selection semantics: adjacent = sharing a relation with the pick. */
function updateSectionSelection(stage, selectedSectionId, edges, visibleIds) {
  const cards = stage.querySelectorAll("[data-section-id]");
  const edgeNodes = stage.querySelectorAll("[data-flow-source]");
  const adjacent = selectedSectionId
    ? edges.filter(
        (edge) =>
          edge.source_section_id === selectedSectionId ||
          edge.target_section_id === selectedSectionId,
      )
    : [];
  const adjacentIds = new Set(
    adjacent.flatMap((edge) => [edge.source_section_id, edge.target_section_id]),
  );
  for (const card of cards) {
    const selected = card.dataset.sectionId === selectedSectionId;
    const inView = visibleIds.has(card.dataset.sectionId);
    const near = !selectedSectionId || selected || (inView && adjacentIds.has(card.dataset.sectionId));
    card.classList.toggle("is-selected", selected);
    card.classList.toggle("is-muted", (Boolean(selectedSectionId) && !near) || !inView);
    card.setAttribute("aria-pressed", String(selected));
  }
  for (const edgeNode of edgeNodes) {
    const edge = edges.find(
      (candidate) =>
        candidate.source_section_id === edgeNode.dataset.flowSource &&
        candidate.target_section_id === edgeNode.dataset.flowTarget,
    );
    const near = Boolean(edge && adjacent.includes(edge));
    edgeNode.classList.toggle("is-adjacent", near);
    edgeNode.classList.toggle(
      "is-muted",
      (Boolean(selectedSectionId) && !near)
        || !visibleIds.has(edgeNode.dataset.flowSource)
        || !visibleIds.has(edgeNode.dataset.flowTarget),
    );
    /* Upstream edges point into the selection; downstream edges leave it. */
    const direction = near && selectedSectionId && edge
      ? (edge.source_section_id === selectedSectionId
          ? "downstream"
          : edge.target_section_id === selectedSectionId ? "upstream" : null)
      : null;
    if (direction) {
      edgeNode.dataset.edgeDirection = direction;
      edgeNode.classList.toggle("is-upstream", direction === "upstream");
      edgeNode.classList.toggle("is-downstream", direction === "downstream");
    } else {
      edgeNode.classList.remove("is-upstream", "is-downstream");
      edgeNode.removeAttribute("data-edge-direction");
    }
  }
  const selection = stage.querySelector("[data-graph-selection]");
  if (selection) {
    const selectedCard = Array.from(cards).find(
      (card) => card.dataset.sectionId === selectedSectionId,
    );
    const name = selectedCard?.querySelector(".section-name")?.textContent;
    selection.textContent = name
      ? `已选择章节 ${name}，显示 ${adjacent.length} 条相邻关系。`
      : "已清除章节选择，显示全部关系。";
  }
}


/**
 * Render one ArchitectureGuide as a section/relation graph. Sections are the
 * cards, declared relations are the edges; `relationKind` filters the edge set
 * and `mode` restricts the visible nodes to the upstream/downstream reach of
 * the selection. Shares the module graph's layout, viewport and legend
 * machinery, but never mixes the two edge semantics.
 */
export function renderSectionGraph(
  viewport,
  {
    sections = [],
    relations = [],
    relationKind = "all",
    selectedSectionId = null,
    onSelect = () => {},
    onViewportChange = () => {},
    mode = "all",
    showLegend = true,
  } = {},
) {
  const document = ownerDocument(viewport);
  viewport.replaceChildren();
  if (!sections.length) {
    viewport.append(element(document, "p", "arch__empty", "当前提交没有架构章节。"));
    return Object.freeze({
      focusSection() { return null; },
      fit() {},
      zoomBy() {},
      center() {},
      relayout() {},
      getScale() { return 1; },
    });
  }

  const edges = relations.filter(
    (relation) => relationKind === "all" || relation.kind === relationKind,
  );
  const { positions, width, height } = layeredLayout(
    sections,
    edges.map((edge) => ({
      source_id: edge.source_section_id,
      target_id: edge.target_section_id,
    })),
    { nodeWidth: SECTION_CARD_WIDTH, nodeHeight: SECTION_CARD_HEIGHT },
  );
  const visibleIds = reachableNodeSet(
    sections.map((section) => section.id),
    edges,
    selectedSectionId,
    mode,
    {
      sourceId: (edge) => edge.source_section_id,
      targetId: (edge) => edge.target_section_id,
    },
  );

  const stage = element(document, "div", "graph-stage");
  stage.style.width = `${width}px`;
  stage.style.height = `${height}px`;

  const svg = svgElement(document, "svg", "graph-svg");
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const defs = svgElement(document, "defs");
  marker(document, defs);
  svg.append(defs);

  for (const edge of edges) {
    const source = positions.get(edge.source_section_id);
    const target = positions.get(edge.target_section_id);
    if (!source || !target) continue;
    const sourceX = source.x + SECTION_CARD_WIDTH;
    const sourceY = source.y + SECTION_CARD_HEIGHT / 2;
    const targetX = target.x;
    const targetY = target.y + SECTION_CARD_HEIGHT / 2;
    const bend = Math.max(40, Math.abs(targetX - sourceX) / 2);
    const group = svgElement(document, "g", "flow-edge");
    group.dataset.testid = "section-edge";
    group.dataset.flowSource = edge.source_section_id;
    group.dataset.flowTarget = edge.target_section_id;
    const path = svgElement(document, "path");
    path.setAttribute(
      "d",
      `M ${sourceX} ${sourceY} C ${sourceX + bend} ${sourceY}, ${targetX - bend} ${targetY}, ${targetX} ${targetY}`,
    );
    path.setAttribute("marker-end", "url(#flow-arrow)");
    const label = svgElement(document, "text");
    label.setAttribute("x", String((sourceX + targetX) / 2));
    label.setAttribute("y", String((sourceY + targetY) / 2 - 6));
    label.setAttribute("text-anchor", "middle");
    label.textContent = edge.kind ?? "";
    group.append(path, label);
    svg.append(group);
  }
  stage.append(svg);

  const incomingCount = new Map(sections.map((section) => [section.id, 0]));
  const outgoingCount = new Map(sections.map((section) => [section.id, 0]));
  for (const edge of edges) {
    if (incomingCount.has(edge.target_section_id)) {
      incomingCount.set(edge.target_section_id, incomingCount.get(edge.target_section_id) + 1);
    }
    if (outgoingCount.has(edge.source_section_id)) {
      outgoingCount.set(edge.source_section_id, outgoingCount.get(edge.source_section_id) + 1);
    }
  }

  for (const section of sections) {
    const position = positions.get(section.id);
    const card = sectionCard(document, section, selectedSectionId, onSelect, {
      incoming: incomingCount.get(section.id) ?? 0,
      outgoing: outgoingCount.get(section.id) ?? 0,
    });
    card.style.left = `${position.x}px`;
    card.style.top = `${position.y}px`;
    stage.append(card);
  }

  const summary = element(document, "ul", "sr-only");
  summary.setAttribute("data-graph-flow-summary", "");
  const names = new Map(sections.map((section) => [section.id, section.title ?? section.id]));
  for (const edge of edges) {
    summary.append(
      element(
        document,
        "li",
        null,
        `${names.get(edge.source_section_id)} 通过 ${edge.kind} 关联 ${names.get(edge.target_section_id)}`,
      ),
    );
  }
  const selection = element(document, "p", "sr-only");
  selection.setAttribute("data-graph-selection", "");
  selection.setAttribute("aria-live", "polite");
  stage.append(summary, selection);
  viewport.append(stage);

  const minimap = element(document, "div", "minimap");
  minimap.dataset.testid = "graph-minimap";
  viewport.append(minimap);
  if (showLegend) viewport.append(sectionLegend(document));

  updateSectionSelection(stage, selectedSectionId, edges, visibleIds);

  const viewportController = createGraphViewport(viewport, {
    width,
    height,
    stage,
    minimap,
    minimapNodes: sections,
    selectedId: selectedSectionId,
    nodeWidth: SECTION_CARD_WIDTH,
    nodeHeight: SECTION_CARD_HEIGHT,
    positionOf: (sectionId) => positions.get(sectionId),
    findNode: (sectionId) =>
      Array.from(stage.querySelectorAll("[data-section-id]")).find(
        (card) => card.dataset.sectionId === sectionId,
      ) ?? null,
    onViewportChange,
    pointerExclude: "button, a, input, select, .section-card, .minimap",
  });
  viewportController.fit();

  return Object.freeze({
    focusSection(sectionId) {
      return viewportController.focusNode(sectionId);
    },
    fit: viewportController.fit,
    zoomBy: viewportController.zoomBy,
    center: viewportController.center,
    relayout: viewportController.relayout,
    getScale: viewportController.getScale,
  });
}
