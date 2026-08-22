/**
 * Deterministic presentation layout for a server-owned PlanStage graph.
 *
 * This module does not decide whether an edge is legal or a plan executable.
 * Its sole input is the committed graph projection, including the backend's
 * diagnostics. The coordinates merely make that projection navigable.
 */

const X_GAP = 248;
const Y_GAP = 136;
const X_ORIGIN = 32;
const Y_ORIGIN = 28;


function array(value) {
  return Array.isArray(value) ? value : [];
}


function nodeLayers(nodes) {
  const layerById = new Map(nodes.map((node) => [node.stage_id, 0]));

  /*
   * A bounded relaxation is a coordinate heuristic, not a graph validator.
   * Server diagnostics remain authoritative. With ordinary DAG input it gives
   * dependency → dependent a left-to-right reading order; malformed legacy
   * input still receives finite coordinates rather than a browser diagnosis.
   */
  for (let pass = 0; pass < nodes.length; pass += 1) {
    let changed = false;
    for (const node of nodes) {
      const dependencies = array(node?.dependency_ids).filter((id) => layerById.has(id));
      const nextLayer = dependencies.length
        ? Math.max(...dependencies.map((id) => (layerById.get(id) ?? 0) + 1))
        : 0;
      if (nextLayer > (layerById.get(node.stage_id) ?? 0)) {
        layerById.set(node.stage_id, nextLayer);
        changed = true;
      }
    }
    if (!changed) break;
  }
  return layerById;
}


/** Return stable coordinates while retaining every server supplied graph fact. */
export function layoutPlanStageGraph(graph) {
  const nodes = array(graph?.nodes);
  const layerById = nodeLayers(nodes);
  const orderByLayer = new Map();
  const positionedNodes = nodes.map((node) => {
    const stageId = String(node?.stage_id ?? "");
    const layer = layerById.get(stageId) ?? 0;
    const order = orderByLayer.get(layer) ?? 0;
    orderByLayer.set(layer, order + 1);
    return Object.freeze({
      stageId,
      layer,
      order,
      x: X_ORIGIN + layer * X_GAP,
      y: Y_ORIGIN + order * Y_GAP,
    });
  });
  const maxLayer = positionedNodes.reduce((maximum, node) => Math.max(maximum, node.layer), 0);
  const maxOrder = positionedNodes.reduce((maximum, node) => Math.max(maximum, node.order), 0);

  return Object.freeze({
    planId: graph?.plan_id ?? null,
    nodes: Object.freeze(positionedNodes),
    edges: Object.freeze(array(graph?.edges).slice()),
    components: Object.freeze(array(graph?.components).slice()),
    isolatedStageIds: Object.freeze(array(graph?.isolated_stage_ids).slice()),
    diagnostics: Object.freeze(array(graph?.diagnostics).slice()),
    width: X_ORIGIN * 2 + (maxLayer + 1) * X_GAP,
    height: Y_ORIGIN * 2 + (maxOrder + 1) * Y_GAP,
  });
}
