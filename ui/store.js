import { ReadOnlyApiError, fetchCommittedPlanPair } from "./api.js";
import { OPEN_WORK_STATUSES } from "./status.js";

const RESOURCE_CONFIG = Object.freeze({
  overview: Object.freeze({
    method: "overview",
    streamResource: "overview",
    empty: () => false,
  }),
  projectStructure: Object.freeze({
    method: "projectStructure",
    streamResource: "project-structure",
    empty: (payload) =>
      Array.isArray(payload?.modules) &&
      payload.modules.length === 0 &&
      Array.isArray(payload?.flows) &&
      payload.flows.length === 0,
  }),
  plans: Object.freeze({
    method: "plans",
    streamResource: "plans",
    empty: (payload) => Array.isArray(payload?.plans) && payload.plans.length === 0,
  }),
  todos: Object.freeze({
    method: "todos",
    streamResource: "todos",
    empty: (payload) => Array.isArray(payload?.todos) && payload.todos.length === 0,
  }),
  tasks: Object.freeze({
    method: "tasks",
    streamResource: "tasks",
    empty: (payload) => Array.isArray(payload?.tasks) && payload.tasks.length === 0,
  }),
  testCases: Object.freeze({
    method: "testCases",
    streamResource: "test-cases",
    empty: (payload) => Array.isArray(payload?.test_cases) && payload.test_cases.length === 0,
  }),
  /* The editor reads the current working-tree core projection, never a Git
     snapshot. It is a single GET, so it uses the legacy loader path. */
  coreRecords: Object.freeze({
    method: "coreRecords",
    streamResource: "core-records",
    legacy: true,
    empty: (payload) =>
      Array.isArray(payload?.definitions) && payload.definitions.length === 0,
  }),
  /* A Plan page cannot publish /plans and /definitions independently: the
     special loader below produces one all-or-nothing committed pair. */
  committedPlanPair: Object.freeze({
    method: null,
    streamResource: null,
    empty: () => false,
  }),
  /* The architecture asset read is one committed GET (guides, links, errors).
     Missing assets are a normal `present:false` state, never a failure; the
     snapshot commit becomes the resource identity so the UI can join it with
     the subject resource it belongs to. */
  architecture: Object.freeze({
    method: "architecture",
    streamResource: null,
    legacy: true,
    empty: (payload) => payload?.present === false,
    metaFrom: (payload) => {
      const commitId = payload?.snapshot_commit;
      return typeof commitId === "string" && commitId
        ? { commit_id: commitId, commit_short_id: commitId.slice(0, 12) }
        : null;
    },
  }),
});

const RESOURCE_NAMES = Object.freeze(Object.keys(RESOURCE_CONFIG));

function byId(a, b) {
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

function byModule(a, b) {
  if (a.name !== b.name) return a.name < b.name ? -1 : 1;
  return byId(a, b);
}

function byFlow(a, b) {
  if (a.source_module_id !== b.source_module_id) {
    return a.source_module_id < b.source_module_id ? -1 : 1;
  }
  if (a.target_module_id !== b.target_module_id) {
    return a.target_module_id < b.target_module_id ? -1 : 1;
  }
  return byId(a, b);
}

/**
 * The overview stream carries every record type, so its payload becomes a
 * single-version dataset: summary counts, previews AND the raw collections all
 * come from one commit. The overview view therefore never mixes resources.
 */
function buildOverviewPayload(items, meta, projectName) {
  const plans = items.filter((e) => e.record_type === "plan").map((e) => e.item).sort(byId);
  const todos = items.filter((e) => e.record_type === "todo").map((e) => e.item).sort(byId);
  const tasks = items.filter((e) => e.record_type === "task").map((e) => e.item).sort(byId);
  const modules = items.filter((e) => e.record_type === "module").map((e) => e.item);
  const flows = items.filter((e) => e.record_type === "business_flow").map((e) => e.item);
  const testCases = items
    .filter((e) => e.record_type === "test_case")
    .map((e) => e.item)
    .sort(byId);
  /* Core (Phase 1C) type families stream beside the legacy v1 cards: the
     overview is the single-version dataset, so every dashboard count shares
     one commit identity. */
  const corePlans = items.filter((e) => e.record_type === "Plan").map((e) => e.item).sort(byId);
  const coreStages = items.filter((e) => e.record_type === "PlanStage").map((e) => e.item).sort(byId);
  const coreTasks = items.filter((e) => e.record_type === "Task").map((e) => e.item).sort(byId);
  const coreRequirements = items
    .filter((e) => e.record_type === "Requirement")
    .map((e) => e.item)
    .sort(byId);
  const coreTestCases = items
    .filter((e) => e.record_type === "ModuleTestCase" || e.record_type === "UserJourneyTestCase")
    .map((e) => e.item)
    .sort(byId);
  const activePlans = plans.filter((plan) => plan.status === "active");
  const activeCorePlans = corePlans.filter((plan) => plan.execution_status === "active");
  const openTodoSet = new Set(OPEN_WORK_STATUSES.todo);
  const openTaskSet = new Set(OPEN_WORK_STATUSES.task);
  const openTodos = todos.filter((todo) => openTodoSet.has(todo.status));
  const currentTasks = tasks.filter((task) => openTaskSet.has(task.status));
  const openCoreTasks = coreTasks.filter((task) => openTaskSet.has(task.status));
  /* Core Tasks carry stage_id, not plan_id; resolve the owning Plan through its
     PlanStage so work-items and plan progress agree with the plans page. */
  const stageByPlan = new Map(coreStages.map((stage) => [stage.id, stage.plan_id]));
  const coreTasksWithPlan = coreTasks.map((task) => ({
    ...task,
    plan_id: task.plan_id ?? stageByPlan.get(task.stage_id) ?? null,
  }));
  return {
    meta,
    project_name: projectName,
    summary: {
      active_plan_count: activePlans.length,
      /* Aggregate "未完成工作项" (open todo + task + core task) — the semantic
         successor of the old open_todo_count. */
      open_work_item_count: openTodos.length + currentTasks.length + openCoreTasks.length,
      current_task_count: currentTasks.length,
      module_count: modules.length,
      flow_count: flows.length,
      active_test_case_count: testCases.filter((item) => item.status === "active").length,
      core_plan_count: corePlans.length,
      core_active_plan_count: activeCorePlans.length,
      core_task_count: coreTasks.length,
      core_open_task_count: openCoreTasks.length,
      core_requirement_count: coreRequirements.length,
      core_test_case_count: coreTestCases.length,
    },
    active_plans: { total_count: activePlans.length, items: activePlans.slice(0, 5) },
    open_todos: { total_count: openTodos.length, items: openTodos.slice(0, 5) },
    current_tasks: { total_count: currentTasks.length, items: currentTasks.slice(0, 5) },
    active_core_plans: {
      total_count: activeCorePlans.length,
      items: activeCorePlans.slice(0, 5),
    },
    /* Raw collections so every overview section shares one snapshot identity.
       Core Tasks join the tasks collection (with their owning Plan resolved)
       so every work-item and plan-progress read is single-version. */
    plans,
    todos,
    tasks: [...tasks, ...coreTasksWithPlan],
    modules,
    flows,
    test_cases: testCases,
    core_plans: corePlans,
    core_stages: coreStages,
    core_tasks: coreTasksWithPlan,
    core_requirements: coreRequirements,
    core_test_cases: coreTestCases,
  };
}

function buildStreamPayload(resource, items, meta, projectName = null) {
  if (resource === "plans") {
    return { meta, plans: items.map((e) => e.item).sort(byId) };
  }
  if (resource === "todos") {
    return { meta, todos: items.map((e) => e.item).sort(byId) };
  }
  if (resource === "tasks") {
    return { meta, tasks: items.map((e) => e.item).sort(byId) };
  }
  if (resource === "testCases") {
    return { meta, test_cases: items.map((e) => e.item).sort(byId) };
  }
  if (resource === "projectStructure") {
    return {
      meta,
      modules: items.filter((e) => e.record_type === "module").map((e) => e.item).sort(byModule),
      flows: items
        .filter((e) => e.record_type === "business_flow")
        .map((e) => e.item)
        .sort(byFlow),
    };
  }
  return buildOverviewPayload(items, meta, projectName);
}

function resourceState(status = "idle", data = null, meta = null, error = null, extra = {}) {
  return Object.freeze({
    status,
    data,
    meta,
    error,
    refreshError: null,
    partialCount: null,
    ...extra,
  });
}

function emptyResources() {
  return Object.freeze(
    Object.fromEntries(RESOURCE_NAMES.map((resource) => [resource, resourceState()])),
  );
}

function storeState(context, resources, structureSelection = null) {
  return Object.freeze({
    context: Object.freeze(context),
    resources,
    structureSelection,
  });
}

function contextId(value) {
  return value === null || value === undefined || value === "" ? null : String(value);
}

export function createWorkspaceStore(api) {
  const listeners = new Set();
  const resourceGenerations = Object.fromEntries(RESOURCE_NAMES.map((resource) => [resource, 0]));
  let contextGeneration = 0;
  let state = storeState(
    { projectId: null, workspaceId: null },
    emptyResources(),
  );

  function publish(nextState) {
    state = nextState;
    for (const listener of listeners) listener(state);
  }

  function updateResource(resource, nextResource) {
    publish(
      storeState(
        state.context,
        Object.freeze({ ...state.resources, [resource]: nextResource }),
        state.structureSelection,
      ),
    );
  }

  function setContext(projectId, workspaceId) {
    const nextContext = {
      projectId: contextId(projectId),
      workspaceId: contextId(workspaceId),
    };
    if (
      nextContext.projectId === state.context.projectId &&
      nextContext.workspaceId === state.context.workspaceId
    ) {
      return;
    }
    contextGeneration += 1;
    publish(storeState(nextContext, emptyResources()));
  }

  function setStructureSelection(moduleId) {
    const nextSelection = contextId(moduleId);
    if (nextSelection === state.structureSelection) return;
    publish(storeState(state.context, state.resources, nextSelection));
  }

  /** A complete snapshot (even an empty one) can be kept on screen during a refresh. */
  function hasCompleteData(resource) {
    const status = state.resources[resource]?.status;
    return status === "ready" || status === "empty";
  }

  async function loadLegacy(resource, config, requestedContext, requestedResource) {
    const { projectId, workspaceId } = state.context;
    const hadData = hasCompleteData(resource);
    const readStatus = hadData ? "refreshing" : "loading";
    const previous = state.resources[resource];
    updateResource(resource, resourceState(readStatus, previous.data, previous.meta));
    let payload;
    try {
      payload = await api[config.method](projectId, workspaceId);
    } catch (error) {
      if (
        requestedContext !== contextGeneration ||
        requestedResource !== resourceGenerations[resource]
      ) {
        return null;
      }
      updateResource(
        resource,
        hadData
          ? resourceState("stale", previous.data, previous.meta, error)
          : resourceState("error", null, null, error),
      );
      return null;
    }
    if (
      requestedContext !== contextGeneration ||
      requestedResource !== resourceGenerations[resource]
    ) {
      return null;
    }
    const meta = payload && typeof payload === "object"
      ? (payload.meta ?? (config.metaFrom ? config.metaFrom(payload) : null))
      : null;
    updateResource(
      resource,
      resourceState(config.empty(payload) ? "empty" : "ready", payload, meta),
    );
    return payload;
  }

  async function loadCommittedPlanPair(requestedContext, requestedResource) {
    const resource = "committedPlanPair";
    const { projectId, workspaceId } = state.context;
    const hadData = hasCompleteData(resource);
    const readStatus = hadData ? "refreshing" : "loading";
    const previous = state.resources[resource];
    updateResource(resource, resourceState(readStatus, previous.data, previous.meta));
    let pair;
    try {
      pair = await fetchCommittedPlanPair(api, projectId, workspaceId);
    } catch (error) {
      if (
        requestedContext !== contextGeneration
        || requestedResource !== resourceGenerations[resource]
      ) return null;
      updateResource(
        resource,
        hadData
          ? resourceState("stale", previous.data, previous.meta, error)
          : resourceState("error", null, null, error),
      );
      return null;
    }
    if (
      requestedContext !== contextGeneration
      || requestedResource !== resourceGenerations[resource]
    ) return null;
    if (pair.status === "snapshot_conflict") {
      /* The conflict carries only the two observed identities, never either
         potentially stale payload. This is the atomic no-mixing boundary. */
      updateResource(resource, resourceState("snapshot_conflict", pair, null));
      return pair;
    }
    updateResource(resource, resourceState("ready", pair, pair.meta));
    return pair;
  }

  async function load(resource) {
    const config = RESOURCE_CONFIG[resource];
    if (!config) throw new TypeError(`Unknown workspace resource: ${resource}`);
    const { projectId, workspaceId } = state.context;
    if (projectId === null || workspaceId === null) return null;

    const requestedContext = contextGeneration;
    resourceGenerations[resource] += 1;
    const requestedResource = resourceGenerations[resource];

    if (resource === "committedPlanPair") {
      return loadCommittedPlanPair(requestedContext, requestedResource);
    }

    if (config.legacy || typeof api.stream !== "function") {
      return loadLegacy(resource, config, requestedContext, requestedResource);
    }

    const hadData = hasCompleteData(resource);
    const readStatus = hadData ? "refreshing" : "loading";
    const previous = state.resources[resource];
    updateResource(
      resource,
      resourceState(readStatus, previous.data, previous.meta),
    );

    const items = [];
    let projectName = null;
    let finalMeta = null;
    let receivedEvent = false;
    try {
      await api.stream(config.streamResource, projectId, workspaceId, (event) => {
        if (
          requestedContext !== contextGeneration ||
          requestedResource !== resourceGenerations[resource]
        ) {
          return;
        }
        receivedEvent = true;
        if (event.type === "header") {
          projectName = event.project_name ?? null;
          finalMeta = event.meta ?? null;
          /* meta is not swapped until `done` so old data and new meta never mix. */
          updateResource(
            resource,
            resourceState(readStatus, state.resources[resource].data, state.resources[resource].meta, null, {
              partialCount: items.length,
            }),
          );
        } else if (event.type === "item") {
          items.push({ record_type: event.record_type, id: event.id, item: event.item });
          /* Publish the records assembled so far so the page fills in live. */
          const partialPayload = buildStreamPayload(resource, items, finalMeta, projectName);
          updateResource(
            resource,
            resourceState(readStatus, partialPayload, state.resources[resource].meta, null, {
              partialCount: items.length,
            }),
          );
        } else if (event.type === "done") {
          finalMeta = event.meta ?? null;
          /* Atomic swap: every entity, relation and count moves together. */
          const nextPayload = resource === "overview"
            ? buildOverviewPayload(items, finalMeta, projectName)
            : event.payload;
          updateResource(
            resource,
            resourceState(config.empty(nextPayload) ? "empty" : "ready", nextPayload, finalMeta),
          );
        } else if (event.type === "error") {
          const streamError = new ReadOnlyApiError(event.error?.message ?? "流式读取失败。", {
            code: event.error?.code ?? "stream_error",
            details: event.error?.details,
          });
          if (items.length > 0) {
            const partialPayload = buildStreamPayload(resource, items, finalMeta, projectName);
            updateResource(
              resource,
              resourceState("stale", partialPayload, state.resources[resource].meta, streamError, {
                partialCount: items.length,
              }),
            );
          } else {
            updateResource(
              resource,
              hadData
                ? resourceState("stale", previous.data, previous.meta, streamError)
                : resourceState("error", null, null, streamError),
            );
          }
        }
      });
    } catch (error) {
      if (
        requestedContext !== contextGeneration ||
        requestedResource !== resourceGenerations[resource]
      ) {
        return null;
      }
      if (!receivedEvent && error?.status === 404) {
        return loadLegacy(resource, config, requestedContext, requestedResource);
      }
      if (items.length > 0) {
        const partialPayload = buildStreamPayload(resource, items, finalMeta, projectName);
        updateResource(
          resource,
          resourceState("stale", partialPayload, state.resources[resource].meta, error, {
            partialCount: items.length,
          }),
        );
      } else {
        updateResource(
          resource,
          hadData
            ? resourceState("stale", previous.data, previous.meta, error)
            : resourceState("error", null, null, error),
        );
      }
      return null;
    }
    if (
      requestedContext !== contextGeneration ||
      requestedResource !== resourceGenerations[resource]
    ) {
      return null;
    }
    return null;
  }

  return Object.freeze({
    getState() {
      return state;
    },
    load,
    setContext,
    setStructureSelection,
    subscribe(listener) {
      if (typeof listener !== "function") throw new TypeError("Store listener must be a function");
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  });
}
