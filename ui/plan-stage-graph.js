import { layoutPlanStageGraph } from "./dag-layout.js";


const DIAGNOSTIC_LABELS = Object.freeze({
  dependency_cycle: "计划依赖有环，无法执行",
  dependency_self: "存在自依赖",
  dependency_cross_plan: "存在跨 Plan 依赖",
  invalid_record: "阶段记录无效",
  invalid_reference: "阶段依赖引用无效",
});


function element(document, tagName, className, text = null) {
  const node = document.createElement(tagName);
  if (className) node.className = className;
  if (text !== null) node.textContent = String(text);
  return node;
}


function array(value) {
  return Array.isArray(value) ? value : [];
}


function diagnosticLabel(diagnostic) {
  return DIAGNOSTIC_LABELS[diagnostic?.code] ?? String(diagnostic?.code ?? "后端诊断");
}


function affectedStageIds(diagnostics) {
  const ids = new Set();
  for (const diagnostic of diagnostics) {
    for (const id of array(diagnostic?.stage_ids)) ids.add(id);
    if (diagnostic?.edge?.dependency_stage_id) ids.add(diagnostic.edge.dependency_stage_id);
    if (diagnostic?.edge?.dependent_stage_id) ids.add(diagnostic.edge.dependent_stage_id);
  }
  return ids;
}


function stageFlagText(stage) {
  return stage?.speculative_start_forbidden === true ? "禁止提前开始" : "允许提前开始";
}


const FRONTIER_LABELS = Object.freeze({
  ready: "可启动",
  dependency_ready: "等待开工条件",
  blocked: "等待依赖",
});

const EXTREME_NOTE = "仅极限并行生效";
const EXTREME_EDGE_LABEL = "mock";
const EXTREME_MODE_OPTIONS = Object.freeze([
  ["normal", "普通模式"],
  ["extreme", "极限并行"],
]);

/* The mock connector spans between two positioned nodes; these constants
   mirror the stylesheet's fixed node box (13rem × 6.4rem). */
const NODE_WIDTH_PX = 208;
const NODE_HALF_HEIGHT_PX = 51;


function frontierNodes(root) {
  const nodes = [];
  const visit = (node) => {
    for (const child of Array.from(node?.children ?? [])) {
      if (child?.dataset?.testid === "plan-stage-node") nodes.push(child);
      visit(child);
    }
  };
  visit(root);
  return nodes;
}


function edgeNodesOf(root) {
  const edges = [];
  const visit = (node) => {
    for (const child of Array.from(node?.children ?? [])) {
      if (child?.dataset?.testid === "plan-stage-edge") edges.push(child);
      visit(child);
    }
  };
  visit(root);
  return edges;
}


function edgeNodeFor(root, dependencyStageId, dependentStageId) {
  return edgeNodesOf(root).find(
    (edge) => edge.dataset.dependencyStageId === dependencyStageId
      && edge.dataset.dependentStageId === dependentStageId,
  );
}


function clearFrontierMarks(graphContainer) {
  for (const node of frontierNodes(graphContainer)) {
    for (const child of Array.from(node.children)) {
      if (child?.dataset?.frontierLabel !== undefined) child.remove();
    }
    delete node.dataset.frontierStatus;
  }
}


function applyFrontierStatusMarks(graphContainer, frontier) {
  const readyIds = new Set(array(frontier.ready_stage_ids));
  const dependencyReadyIds = new Set(array(frontier.dependency_ready_stage_ids));
  const reasonById = new Map();
  for (const stage of array(frontier.stages)) reasonById.set(stage?.stage_id, stage?.reason);

  for (const node of frontierNodes(graphContainer)) {
    const status = readyIds.has(node.dataset.stageId)
      ? "ready"
      : dependencyReadyIds.has(node.dataset.stageId)
        ? "dependency_ready"
        : reasonById.get(node.dataset.stageId) === "blocked_by_results"
          ? "blocked"
          : null;
    if (!status) continue;
    node.dataset.frontierStatus = status;
    const label = element(
      node.ownerDocument,
      "span",
      `plan-stage-graph__node-frontier plan-stage-graph__node-frontier--${status}`,
      FRONTIER_LABELS[status],
    );
    label.dataset.frontierLabel = status;
    node.append(label);
  }
}


/**
 * Mark the runnable frontier from one asgs_plan_ready_frontier reply.
 * A stage in `ready_stage_ids` is immediately runnable ("可启动"); a stage
 * only in `dependency_ready_stage_ids` waits on machine-unverifiable entry
 * conditions ("等待开工条件"); a `blocked_by_results` stage waits on missing
 * dependency results ("等待依赖").  Invalid graphs keep the diagnostic
 * rendering and never receive frontier marks.  Re-applying replaces any
 * previous labels in place.
 */
export function applyFrontierMarks(graphContainer, frontier) {
  if (!frontier || typeof frontier !== "object" || frontier.graph_valid === false) return;
  clearFrontierMarks(graphContainer);
  applyFrontierStatusMarks(graphContainer, frontier);
}


function clearExtremeMarks(graphContainer) {
  for (const edge of edgeNodesOf(graphContainer)) {
    edge.classList.remove("plan-stage-graph__edge--mock");
    delete edge.style.left;
    delete edge.style.top;
    delete edge.style.width;
    for (const child of Array.from(edge.children)) {
      if (child?.dataset?.mockEdgeLabel !== undefined) child.remove();
    }
  }
  for (const node of frontierNodes(graphContainer)) {
    for (const child of Array.from(node.children)) {
      if (child?.dataset?.extremeNote !== undefined || child?.dataset?.extremeHint !== undefined) {
        child.remove();
      }
    }
  }
}


function positionMockEdge(edge, dependencyNode, consumerNode) {
  const x1 = parseFloat(dependencyNode.style.left) + NODE_WIDTH_PX;
  const y1 = parseFloat(dependencyNode.style.top) + NODE_HALF_HEIGHT_PX;
  const x2 = parseFloat(consumerNode.style.left);
  const y2 = parseFloat(consumerNode.style.top) + NODE_HALF_HEIGHT_PX;
  if (![x1, y1, x2, y2].every(Number.isFinite)) return;
  edge.style.left = `${Math.min(x1, x2)}px`;
  edge.style.top = `${Math.min(y1, y2)}px`;
  edge.style.width = `${Math.max(1, Math.abs(x2 - x1))}px`;
}


/**
 * Overlay the extreme-parallel view on top of the ordinary frontier marks:
 * every asgs_extreme_inspect mock binding becomes a dashed "mock" connector
 * on its exact edge, each speculative_start_forbidden Stage gains the
 * "仅极限并行生效" explanation beside its existing flag, and repairable gaps
 * show the inspect hint (missing mock guidance / "等待直接依赖").  The
 * overlay stays inert while `extreme_parallel_enabled` is false and invalid
 * graphs never receive marks.  Re-applying replaces stale extreme marks in
 * place.
 */
export function applyExtremeMarks(graphContainer, options = {}) {
  const { frontier, inspect } = options ?? {};
  if (!frontier || typeof frontier !== "object" || frontier.graph_valid === false) return;
  clearFrontierMarks(graphContainer);
  clearExtremeMarks(graphContainer);
  applyFrontierStatusMarks(graphContainer, frontier);
  if (!inspect || typeof inspect !== "object" || inspect.extreme_parallel_enabled !== true) return;

  const nodeByStageId = new Map(
    frontierNodes(graphContainer).map((node) => [node.dataset.stageId, node]),
  );

  for (const binding of array(inspect.mock_bindings)) {
    const edge = edgeNodeFor(graphContainer, binding?.dependency_stage_id, binding?.consumer_stage_id);
    if (!edge) continue;
    edge.classList.add("plan-stage-graph__edge--mock");
    const dependencyNode = nodeByStageId.get(binding.dependency_stage_id);
    const consumerNode = nodeByStageId.get(binding.consumer_stage_id);
    if (dependencyNode && consumerNode) positionMockEdge(edge, dependencyNode, consumerNode);
    const label = element(edge.ownerDocument, "span", "plan-stage-graph__edge-label", EXTREME_EDGE_LABEL);
    label.dataset.mockEdgeLabel = "true";
    edge.append(label);
  }

  for (const node of frontierNodes(graphContainer)) {
    if (node.dataset.speculativeForbidden === "true") {
      const note = element(node.ownerDocument, "span", "plan-stage-graph__node-extreme-note", EXTREME_NOTE);
      note.dataset.extremeNote = "true";
      node.append(note);
    }
  }

  for (const issue of array(inspect.issues)) {
    if (issue?.kind !== "mock_needed" && issue?.kind !== "waiting_for_dependency") continue;
    const node = nodeByStageId.get(issue.consumer_stage_id);
    if (!node) continue;
    const hint = element(
      node.ownerDocument,
      "span",
      "plan-stage-graph__node-extreme-hint",
      issue.note ?? "",
    );
    hint.dataset.extremeHint = issue.kind;
    node.append(hint);
  }
}


/**
 * One segmented 普通模式 / 极限并行 switch for a plans section.  A manifest
 * without the extreme_parallel capability exposes no extreme entry point
 * (returns null); otherwise the active mode is `aria-pressed` and clicks
 * report the chosen mode through `onChange`.
 */
export function extremeModeToggle(
  document,
  { enabled = false, mode = "normal", onChange = () => {} } = {},
) {
  if (!enabled) return null;
  const control = element(document, "div", "segmented plan-stage-graph__extreme-toggle");
  control.dataset.testid = "extreme-mode-toggle";
  control.setAttribute("role", "group");
  control.setAttribute("aria-label", "并行模式");
  for (const [value, label] of EXTREME_MODE_OPTIONS) {
    const option = element(document, "button", "segmented__option", label);
    option.type = "button";
    option.dataset.value = value;
    option.setAttribute("aria-pressed", String(mode === value));
    option.addEventListener("click", () => onChange(value));
    control.append(option);
  }
  return control;
}


/**
 * Render a committed PlanStage graph without re-validating its dependencies.
 * The graph's edge/component/diagnostic lists are all server-owned facts.
 */
export function renderPlanStageGraph(
  container,
  {
    graph,
    stages = [],
    document = container.ownerDocument,
    onSelectStage = () => {},
  } = {},
) {
  const layout = layoutPlanStageGraph(graph);
  const stageById = new Map(array(stages).map((stage) => [stage.id, stage]));
  const diagnostics = layout.diagnostics;
  const invalidIds = affectedStageIds(diagnostics);
  let selectedStageId = null;
  let viewport = { zoom: 1, centered: false };
  let selectedNode = null;

  const root = element(document, "section", "plan-stage-graph");
  root.dataset.testid = "plan-stage-graph";
  root.setAttribute("role", "region");
  root.setAttribute("aria-label", `Plan ${layout.planId ?? "—"} 的阶段依赖图`);

  const toolbar = element(document, "div", "plan-stage-graph__toolbar");
  const centerButton = element(document, "button", "button button--quiet", "居中");
  centerButton.type = "button";
  centerButton.dataset.testid = "plan-stage-graph-center";
  centerButton.setAttribute("aria-label", "将阶段图居中");
  const zoomOutButton = element(document, "button", "button button--quiet", "−");
  zoomOutButton.type = "button";
  zoomOutButton.dataset.testid = "plan-stage-graph-zoom-out";
  zoomOutButton.setAttribute("aria-label", "缩小阶段图");
  const zoomInButton = element(document, "button", "button button--quiet", "+");
  zoomInButton.type = "button";
  zoomInButton.dataset.testid = "plan-stage-graph-zoom-in";
  zoomInButton.setAttribute("aria-label", "放大阶段图");
  toolbar.append(centerButton, zoomOutButton, zoomInButton);
  root.append(toolbar);

  const summary = element(
    document,
    "p",
    "plan-stage-graph__summary",
    `${layout.nodes.length} 个阶段 · ${layout.edges.length} 条依赖边 · ${layout.components.length} 个连通分量`,
  );
  summary.dataset.testid = "plan-stage-graph-summary";
  root.append(summary);

  if (diagnostics.length) {
    const error = element(document, "div", "plan-stage-graph__error");
    error.dataset.testid = "plan-stage-graph-error";
    error.setAttribute("role", "alert");
    const labels = diagnostics.map(diagnosticLabel);
    error.append(element(document, "strong", null, labels.includes("计划依赖有环，无法执行")
      ? "计划依赖有环，无法执行"
      : "计划依赖诊断"));
    const details = element(document, "ul", "plan-stage-graph__diagnostics");
    for (const diagnostic of diagnostics) {
      const reason = typeof diagnostic?.reason === "string" ? `：${diagnostic.reason}` : "";
      details.append(element(document, "li", null, `${diagnosticLabel(diagnostic)}${reason}`));
    }
    error.append(details);
    root.append(error);
  }

  const viewportNode = element(document, "div", "plan-stage-graph__viewport");
  viewportNode.dataset.testid = "plan-stage-graph-viewport";
  viewportNode.setAttribute("aria-label", "Plan 阶段图画布");
  const canvas = element(document, "div", "plan-stage-graph__canvas");
  canvas.style.width = `${layout.width}px`;
  canvas.style.minHeight = `${layout.height}px`;

  for (const edge of layout.edges) {
    const edgeNode = element(document, "div", "plan-stage-graph__edge");
    edgeNode.dataset.testid = "plan-stage-edge";
    edgeNode.dataset.dependencyStageId = edge?.dependency_stage_id ?? "";
    edgeNode.dataset.dependentStageId = edge?.dependent_stage_id ?? "";
    if (
      invalidIds.has(edge?.dependency_stage_id)
      || invalidIds.has(edge?.dependent_stage_id)
    ) edgeNode.classList.add("plan-stage-graph__edge--error");
    edgeNode.setAttribute("aria-hidden", "true");
    canvas.append(edgeNode);
  }

  const nodeById = new Map();
  const select = (stageId, node) => {
    selectedStageId = stageId;
    selectedNode = node;
    for (const candidate of nodeById.values()) {
      candidate.setAttribute("aria-pressed", String(candidate.dataset.stageId === stageId));
    }
    onSelectStage(stageId);
  };

  for (const positioned of layout.nodes) {
    const stage = stageById.get(positioned.stageId) ?? { id: positioned.stageId };
    const node = element(document, "button", "plan-stage-graph__node");
    node.type = "button";
    node.dataset.testid = "plan-stage-node";
    node.dataset.stageId = positioned.stageId;
    if (stage.speculative_start_forbidden === true) node.dataset.speculativeForbidden = "true";
    node.setAttribute("aria-pressed", "false");
    node.setAttribute(
      "aria-label",
      `${stage.summary ?? positioned.stageId}，序号 ${stage.ordinal ?? "—"}，状态 ${stage.status ?? "—"}，${stageFlagText(stage)}`,
    );
    node.style.left = `${positioned.x}px`;
    node.style.top = `${positioned.y}px`;
    if (invalidIds.has(positioned.stageId)) node.classList.add("plan-stage-graph__node--error");
    if (layout.isolatedStageIds.includes(positioned.stageId)) node.classList.add("plan-stage-graph__node--isolated");
    node.append(
      element(document, "span", "plan-stage-graph__node-id mono", positioned.stageId),
      element(document, "strong", "plan-stage-graph__node-summary", stage.summary ?? positioned.stageId),
      element(document, "span", "plan-stage-graph__node-meta", `序号 ${stage.ordinal ?? "—"} · ${stage.status ?? "—"}`),
      element(document, "span", "plan-stage-graph__node-flag", stageFlagText(stage)),
      ...(layout.isolatedStageIds.includes(positioned.stageId)
        ? [element(document, "span", "plan-stage-graph__node-isolated", "孤立阶段")]
        : []),
    );
    node.addEventListener("click", () => select(positioned.stageId, node));
    node.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault?.();
        select(positioned.stageId, node);
      }
    });
    nodeById.set(positioned.stageId, node);
    canvas.append(node);
  }

  viewportNode.append(canvas);
  root.append(viewportNode);
  container.replaceChildren(root);

  const syncViewport = () => {
    root.dataset.zoom = String(viewport.zoom);
    root.dataset.centered = String(viewport.centered);
    canvas.style.transform = `scale(${viewport.zoom})`;
  };
  const clampZoom = (value) => Math.min(2, Math.max(0.5, Math.round(value * 100) / 100));
  const api = Object.freeze({
    center() {
      viewport = { ...viewport, centered: true };
      syncViewport();
      (selectedNode ?? nodeById.get(selectedStageId) ?? nodeById.values().next().value)?.focus?.();
    },
    zoomIn() {
      viewport = { ...viewport, zoom: clampZoom(viewport.zoom + 0.25) };
      syncViewport();
    },
    zoomOut() {
      viewport = { ...viewport, zoom: clampZoom(viewport.zoom - 0.25) };
      syncViewport();
    },
    getViewport() {
      return Object.freeze({ ...viewport });
    },
  });
  centerButton.addEventListener("click", api.center);
  zoomInButton.addEventListener("click", api.zoomIn);
  zoomOutButton.addEventListener("click", api.zoomOut);
  syncViewport();
  return api;
}
