import {
  BLOCKED_WORK_STATUSES,
  DONE_WORK_STATUSES,
  OPEN_WORK_STATUSES,
  isOpenWorkStatus,
} from "./status.js";
import {
  COVERAGE_RELATION,
  EXECUTION_EVIDENCE,
  buildCriterionToWorkItemMap,
  coverageForWorkItem,
  executionEvidenceFor,
} from "./coverage.js";

const OPEN_TODO_STATUSES = new Set(OPEN_WORK_STATUSES.todo);
const OPEN_TASK_STATUSES = new Set(OPEN_WORK_STATUSES.task);
const BLOCKED_STATUSES = new Set(BLOCKED_WORK_STATUSES);
const DONE_TODO_STATUSES = new Set(DONE_WORK_STATUSES.todo);
const DONE_TASK_STATUSES = new Set(DONE_WORK_STATUSES.task);


function records(items) {
  return Array.isArray(items) ? items.slice() : [];
}


function compareModules(left, right) {
  const leftName = String(left.name ?? "");
  const rightName = String(right.name ?? "");
  if (leftName < rightName) return -1;
  if (leftName > rightName) return 1;
  const leftId = String(left.id ?? "");
  const rightId = String(right.id ?? "");
  if (leftId < rightId) return -1;
  if (leftId > rightId) return 1;
  return 0;
}


export function buildModuleForest(items) {
  const nodesById = new Map(
    records(items).map((module) => [
      String(module.id),
      { ...module, children: [] },
    ]),
  );
  const roots = [];
  for (const node of nodesById.values()) {
    const parentId = node.parent_module_id === null ? null : String(node.parent_module_id ?? "");
    const parent = parentId ? nodesById.get(parentId) : null;
    if (parent && parent !== node) parent.children.push(node);
    else roots.push(node);
  }
  const sortBranch = (branch) => {
    branch.sort(compareModules);
    branch.forEach((node) => sortBranch(node.children));
  };
  sortBranch(roots);
  return roots;
}


export function selectAdjacentFlows(flows, selectedModuleId) {
  if (!selectedModuleId) return [];
  return records(flows).filter(
    (flow) =>
      flow.source_module_id === selectedModuleId || flow.target_module_id === selectedModuleId,
  );
}


function filterStatus(items, selectedStatus) {
  const source = records(items);
  if (selectedStatus === "all") return source;
  return source.filter((item) => item.status === selectedStatus);
}


export function filterPlans(items, selectedStatus = "all") {
  return filterStatus(items, selectedStatus);
}


export function filterTodos(items, selectedStatus = "open") {
  const source = records(items);
  if (selectedStatus === "all") return source;
  if (selectedStatus === "open") {
    return source.filter((item) => OPEN_TODO_STATUSES.has(item.status));
  }
  return source.filter((item) => item.status === selectedStatus);
}


export function filterTasks(items, selectedStatus = "open") {
  const source = records(items);
  if (selectedStatus === "all") return source;
  if (selectedStatus === "open") {
    return source.filter((item) => OPEN_TASK_STATUSES.has(item.status));
  }
  return source.filter((item) => item.status === selectedStatus);
}


export function filterTestCases(
  items,
  { level = "all", status = "all", moduleId = "all" } = {},
) {
  return records(items).filter((item) => {
    if (level !== "all" && item.level !== level) return false;
    if (status !== "all" && item.status !== status) return false;
    if (moduleId === "unassigned" && item.module_id !== null) return false;
    if (moduleId !== "all" && moduleId !== "unassigned" && item.module_id !== moduleId) {
      return false;
    }
    return true;
  });
}


/* ---------- Unified work items ---------- */

/**
 * Merge TODOs, legacy tasks and core Tasks into one collection, tagging each
 * with its source type.  Only fields the committed read model actually carries
 * are projected; anything a record type lacks stays `null` rather than being
 * invented.
 *
 * Core Tasks declare ``stage_id`` instead of ``plan_id``; their owning Plan is
 * resolved through the PlanStage list (``stages``), so core work items group
 * under the same Plan the plans page shows.  Legacy tasks keep their declared
 * ``plan_id``.
 */
export function buildWorkItems({ todos, tasks, stages = [], core_stages = [] } = {}) {
  const stageByPlan = new Map(
    [...records(stages), ...records(core_stages)].map((stage) => [stage.id, stage.plan_id]),
  );
  const planIdFor = (task) => {
    if (task.plan_id !== null && task.plan_id !== undefined) return task.plan_id;
    return stageByPlan.get(task.stage_id) ?? null;
  };
  const asTask = (task) => ({
    type: "task",
    core: Boolean(task.stage_id),
    id: task.id,
    summary: task.summary,
    status: task.status,
    priority: null,
    plan_id: planIdFor(task),
    stage_id: task.stage_id ?? null,
    module_id: task.module_id ?? null,
    acceptance_criterion_ids: task.acceptance_criterion_ids ?? task.acceptanceCriterionIds ?? [],
    source: task,
  });
  const merged = [
    ...records(todos).map((todo) => ({
      type: "todo",
      id: todo.id,
      summary: todo.summary,
      status: todo.status,
      priority: todo.priority ?? null,
      plan_id: null,
      module_id: todo.module_id ?? null,
      acceptance_criterion_ids: todo.acceptance_criterion_ids ?? todo.acceptanceCriterionIds ?? [],
      source: todo,
    })),
    ...records(tasks).map(asTask),
  ];
  return merged;
}


export function filterWorkItems(
  items,
  {
    type = "all",
    status = "all",
    priority = "all",
    coverage = "all",
    planId = "all",
    moduleId = "all",
    search = "",
  } = {},
) {
  const needle = String(search ?? "").trim().toLowerCase();
  return records(items).filter((item) => {
    if (type !== "all" && item.type !== type) return false;
    if (status === "open") {
      if (!isOpenWorkStatus(item)) return false;
    } else if (status === "done") {
      if (item.status !== "done" && item.status !== "completed") return false;
    } else if (status === "closed") {
      if (item.status !== "cancelled" && item.status !== "skipped") return false;
    } else if (status === "blocked") {
      if (!BLOCKED_STATUSES.has(item.status)) return false;
    } else if (status !== "all" && item.status !== status) return false;
    if (priority === "high-critical") {
      if (item.priority !== "critical" && item.priority !== "high") return false;
    } else if (priority !== "all" && item.priority !== priority) return false;
    if (coverage === "covered" && !item.covered) return false;
    if (coverage === "uncovered" && item.covered) return false;
    if (coverage === "direct" && item.relation !== COVERAGE_RELATION.direct) return false;
    if (coverage === "inferred" && item.relation !== COVERAGE_RELATION.inferred_by_module) return false;
    if (coverage === "none" && item.relation !== COVERAGE_RELATION.none) return false;
    if (coverage === "not_applicable" && item.relation !== COVERAGE_RELATION.not_applicable) {
      return false;
    }
    if (planId === "unassigned" && item.plan_id !== null) return false;
    if (planId !== "all" && planId !== "unassigned" && item.plan_id !== planId) return false;
    if (moduleId === "unassigned" && item.module_id !== null) return false;
    if (moduleId !== "all" && moduleId !== "unassigned" && item.module_id !== moduleId) return false;
    if (needle) {
      const haystack = `${item.id} ${item.summary}`.toLowerCase();
      if (!haystack.includes(needle)) return false;
    }
    return true;
  });
}


/** Derive per-plan progress from tasks that declare `plan_id`. */
export function planProgress(plans, tasks) {
  const byPlan = new Map(records(plans).map((plan) => [plan.id, { total: 0, done: 0, blocked: 0 }]));
  for (const task of records(tasks)) {
    if (task.plan_id === null || task.plan_id === undefined) continue;
    const entry = byPlan.get(task.plan_id);
    if (!entry) continue;
    entry.total += 1;
    if (task.status === "completed") entry.done += 1;
    if (BLOCKED_STATUSES.has(task.status)) entry.blocked += 1;
  }
  return byPlan;
}


/**
 * Collect only the exception categories the committed snapshot can prove.
 * There is no run history or timestamp in the read model, so staleness and
 * failed executions are deliberately absent instead of being fabricated.
 */
export function selectAttention({ todos, tasks } = {}) {
  const blockedTodos = records(todos).filter((todo) => BLOCKED_STATUSES.has(todo.status));
  const blockedTasks = records(tasks).filter((task) => BLOCKED_STATUSES.has(task.status));
  const unassignedTodos = records(todos).filter(
    (todo) => todo.module_id === null || todo.module_id === undefined,
  );
  const orphanTasks = records(tasks).filter(
    (task) => task.plan_id === null || task.plan_id === undefined,
  );
  const criticalTodos = records(todos).filter(
    (todo) => todo.priority === "critical" && OPEN_TODO_STATUSES.has(todo.status),
  );
  return { blockedTodos, blockedTasks, unassignedTodos, orphanTasks, criticalTodos };
}


export function selectInProgress({ plans, tasks } = {}) {
  return {
    activePlans: records(plans).filter((plan) => plan.status === "active"),
    activeTasks: records(tasks).filter((task) => OPEN_TASK_STATUSES.has(task.status)),
  };
}


export function collectModuleIds(items) {
  const seen = [];
  let hasUnassigned = false;
  for (const item of records(items)) {
    const moduleId = item.module_id ?? null;
    if (moduleId === null) hasUnassigned = true;
    else if (!seen.includes(moduleId)) seen.push(moduleId);
  }
  seen.sort();
  return { moduleIds: seen, hasUnassigned };
}


export function filterModuleForest(forest, { search = "", kind = "all", status = "all" } = {}) {
  const needle = String(search ?? "").trim().toLowerCase();
  if (!needle && kind === "all" && status === "all") return forest;
  const matches = (node) => {
    if (kind !== "all" && (node.kind ?? "") !== kind) return false;
    if (status !== "all" && node.status !== status) return false;
    if (!needle) return true;
    return `${node.id} ${node.name ?? ""} ${node.summary ?? ""}`.toLowerCase().includes(needle);
  };
  const prune = (branch) =>
    branch
      .map((node) => {
        const children = prune(node.children ?? []);
        if (matches(node) || children.length) return { ...node, children };
        return null;
      })
      .filter(Boolean);
  return prune(forest);
}


export function collectModuleKinds(modules) {
  const kinds = [];
  for (const module of records(modules)) {
    const kind = module.kind ?? null;
    if (kind !== null && !kinds.includes(kind)) kinds.push(kind);
  }
  kinds.sort();
  return kinds;
}


/* ---------- Validation coverage (derived from the committed read model) ---------- */

/**
 * Compatibility view grouped by module, resolving through the unified
 * `selectValidationCoverage` so no page recomputes coverage itself. `covered`
 * means "at least one candidate definition exists for the module's work" —
 * direct or module-inferred — never an execution claim.
 */
export function moduleCoverage({ modules = [], todos = [], tasks = [], testCases = [] } = {}) {
  const validation = selectValidationCoverage({ modules, todos, tasks, test_cases: testCases });
  return {
    modules: validation.modules.map((entry) => ({
      module: entry.module,
      testCases: entry.testCases,
      workItems: entry.workItems.map((itemEntry) => itemEntry.item),
      covered: entry.relation === COVERAGE_RELATION.direct
        || entry.relation === COVERAGE_RELATION.inferred_by_module,
    })),
    coveredModuleCount: validation.coveredModuleCount,
    uncoveredModuleCount: validation.noneModuleCount,
    testCaseCount: validation.testCaseCount,
    unassignedTestCaseCount: validation.unassignedTestCaseCount,
    orphanTestCases: records(testCases).filter(
      (testCase) => testCase.module_id === null || testCase.module_id === undefined,
    ),
  };
}

/** Data-quality issues the committed read model can actually prove. */
export function workItemFlags(item) {
  const flags = [];
  if (item.type === "task" && (item.plan_id === null || item.plan_id === undefined)) {
    flags.push({ key: "unassigned_plan", label: "未关联计划" });
  }
  if (item.module_id === null || item.module_id === undefined) {
    flags.push({ key: "unassigned_module", label: "未关联模块" });
  }
  return flags;
}


/* ---------- Plan detail derivation ---------- */

/** Per-plan work-item status distribution from the tasks that declare it. */
export function planStatusDistribution(plans, tasks) {
  const byPlan = new Map(records(plans).map((plan) => [plan.id, { total: 0, statuses: {} }]));
  for (const task of records(tasks)) {
    if (task.plan_id === null || task.plan_id === undefined) continue;
    const entry = byPlan.get(task.plan_id);
    if (!entry) continue;
    entry.total += 1;
    entry.statuses[task.status] = (entry.statuses[task.status] ?? 0) + 1;
  }
  return byPlan;
}

/**
 * Per-plan "work done" and "validation coverage" progress. `validation` is the
 * unified `selectValidationCoverage` result so the plan never recomputes
 * coverage itself: direct and inferred coverage are reported separately, and
 * `verified` requires current-commit passing evidence (never inferred).
 */
export function planProgressDetail(plans, tasks, validation) {
  const distribution = planStatusDistribution(plans, tasks);
  const relationByWorkItem = new Map(
    (validation.workItems ?? []).map((entry) => [entry.item.id, entry]),
  );
  const byPlan = new Map(records(plans).map((plan) => [plan.id, {
    total: 0,
    done: 0,
    blocked: 0,
    verified: 0,
    uncovered: 0,
    directCovered: 0,
    inferredCovered: 0,
  }]));
  for (const task of records(tasks)) {
    if (task.plan_id === null || task.plan_id === undefined) continue;
    const entry = byPlan.get(task.plan_id);
    if (!entry) continue;
    entry.total += 1;
    if (task.status === "completed" || task.status === "done") entry.done += 1;
    if (BLOCKED_STATUSES.has(task.status)) entry.blocked += 1;
    const coverage = relationByWorkItem.get(task.id);
    const relation = coverage?.relation ?? COVERAGE_RELATION.none;
    if (relation === COVERAGE_RELATION.direct) entry.directCovered += 1;
    else if (relation === COVERAGE_RELATION.inferred_by_module) entry.inferredCovered += 1;
    else if (relation === COVERAGE_RELATION.none) entry.uncovered += 1;
    if (coverage?.verified) entry.verified += 1;
  }
  for (const [planId, entry] of byPlan) {
    entry.distribution = distribution.get(planId)?.statuses ?? {};
  }
  return byPlan;
}


/* ---------- Snapshot statistics ---------- */

/**
 * Single source of truth for every entity count. Reads the normalized overview
 * payload exactly as the committed stream builds it (snake_case keys), so the
 * sidebar, overview, validation and snapshot pages all derive from one snapshot
 * identity instead of each counting independently.
 */
export function selectSnapshotEntityCounts(payload = {}) {
  const plans = records(payload.plans);
  const corePlans = records(payload.core_plans ?? payload.corePlans);
  const todos = records(payload.todos);
  const tasks = records(payload.tasks);
  const modules = records(payload.modules);
  const flows = records(payload.flows);
  const testCases = records(payload.test_cases ?? payload.testCases);
  const coreTestCases = records(payload.core_test_cases ?? payload.coreTestCases);
  return {
    planCount: plans.length + corePlans.length,
    todoCount: todos.length,
    taskCount: tasks.length,
    workItemCount: todos.length + tasks.length,
    moduleCount: modules.length,
    flowCount: flows.length,
    testCaseCount: testCases.length + coreTestCases.length,
    relationCount: flows.length
      + modules.filter((module) => module.parent_module_id).length,
  };
}

/* ---------- Unified work status distribution ---------- */

/**
 * Stable order for the overview status distribution. The first six buckets are
 * the required dashboard categories; a trailing 已关闭 bucket keeps the buckets
 * summing to the work-item total so no record silently disappears.
 */
export const WORK_DISTRIBUTION_BUCKETS = Object.freeze([
  { status: "completed", label: "已完成", filter: "done", members: ["done", "completed"] },
  { status: "in_progress", label: "进行中", filter: "in_progress", members: ["in_progress"] },
  { status: "active", label: "活跃", filter: "active", members: ["active"] },
  { status: "pending", label: "待处理", filter: "pending", members: ["pending"] },
  { status: "planned", label: "已计划", filter: "planned", members: ["planned"] },
  { status: "blocked", label: "阻塞", filter: "blocked", members: ["blocked"] },
  { status: "closed", label: "已关闭", filter: "closed", members: ["cancelled", "skipped"] },
]);

/** Ordered buckets with count and ratio for one overview snapshot. */
export function selectWorkStatusDistribution(payload = {}) {
  const work = buildWorkItems(payload);
  const total = work.length;
  const buckets = WORK_DISTRIBUTION_BUCKETS.map((bucket) => {
    const count = work.filter((item) => bucket.members.includes(item.status)).length;
    return {
      status: bucket.status,
      label: bucket.label,
      filter: bucket.filter,
      count,
      ratio: total > 0 ? count / total : 0,
    };
  });
  return { total, buckets };
}


/* ---------- Unified validation coverage ---------- */

/** Module-level coverage relation from its work items and test assets. */
function moduleRelation(moduleEntries, tests) {
  if (!moduleEntries.length) return COVERAGE_RELATION.not_applicable;
  if (moduleEntries.some((entry) => entry.relation === COVERAGE_RELATION.direct)) {
    return COVERAGE_RELATION.direct;
  }
  if (tests.length > 0) return COVERAGE_RELATION.inferred_by_module;
  return COVERAGE_RELATION.none;
}

/**
 * One coverage read for the whole workbench: per-work-item relation and
 * execution evidence, per-module status and every count the pages share.
 * Every page derives from this so no page recomputes "has validation" from a
 * module_id. Direct coverage is the primary metric; module inference is
 * reported separately and never folded into it. Execution is a separate axis:
 * the committed read model carries no run records, so evidence is `no_record`
 * and nothing is ever labelled "已验证" without current-commit passing evidence.
 */
export function selectValidationCoverage(payload = {}) {
  const modules = records(payload.modules);
  const todos = records(payload.todos);
  const tasks = records(payload.tasks);
  const testCases = records(payload.test_cases ?? payload.testCases);
  /* Stages are consulted only when a core Task still carries a raw stage_id
     (the plans payload); overview core Tasks already arrive with plan_id. */
  const workItems = buildWorkItems({
    todos,
    tasks,
    stages: payload.stages,
    core_stages: payload.core_stages,
  });

  const testsByModule = new Map();
  for (const testCase of testCases) {
    if (testCase.module_id === null || testCase.module_id === undefined) continue;
    const list = testsByModule.get(testCase.module_id) ?? [];
    list.push(testCase);
    testsByModule.set(testCase.module_id, list);
  }
  const workItemsByModule = new Map();
  for (const item of workItems) {
    if (item.module_id === null || item.module_id === undefined) continue;
    const list = workItemsByModule.get(item.module_id) ?? [];
    list.push(item);
    workItemsByModule.set(item.module_id, list);
  }

  const criterionToWorkItem = buildCriterionToWorkItemMap(payload, workItems);
  const executionRecords = records(payload.execution_records ?? payload.executionRecords ?? []);
  const currentCommitId = payload.meta?.commit_id ?? payload.commit_id ?? null;

  const itemEntries = workItems.map((item) => {
    /* A record can opt out of validation explicitly; a module with no work
       items resolves to not_applicable at the module level, never per item. */
    const explicitlyNotNeeding =
      item.requires_validation === false || item.validation === "none";
    const coverage = coverageForWorkItem(
      item,
      testCases,
      testsByModule,
      criterionToWorkItem,
      { notApplicable: explicitlyNotNeeding },
    );
    const evidence = executionEvidenceFor(item, coverage, executionRecords, currentCommitId);
    return {
      item,
      relation: coverage.relation,
      source: coverage.source,
      directTestCases: coverage.directTestCases,
      inferredTestCases: coverage.inferredTestCases,
      evidence,
      verified: evidence === EXECUTION_EVIDENCE.passed_current_commit,
    };
  });

  const moduleEntries = modules.map((module) => {
    const moduleItems = itemEntries.filter((entry) => entry.item.module_id === module.id);
    const tests = testsByModule.get(module.id) ?? [];
    return {
      module,
      testCases: tests,
      workItems: moduleItems,
      relation: moduleRelation(moduleItems, tests),
    };
  });

  const byRelation = (relation) => itemEntries.filter((entry) => entry.relation === relation);
  const directItems = byRelation(COVERAGE_RELATION.direct);
  const inferredItems = byRelation(COVERAGE_RELATION.inferred_by_module);
  const noneItems = byRelation(COVERAGE_RELATION.none);
  const notApplicableItems = byRelation(COVERAGE_RELATION.not_applicable);

  const coverageMap = new Map(itemEntries.map((entry) => [entry.item.id, entry.relation]));
  const hasDefinitionMap = new Map(itemEntries.map((entry) => [
    entry.item.id,
    entry.relation === COVERAGE_RELATION.direct
      || entry.relation === COVERAGE_RELATION.inferred_by_module,
  ]));

  return {
    modules: moduleEntries,
    workItems: itemEntries,
    coverageMap,
    hasDefinitionMap,
    /* Primary coverage metric is direct only; inference is reported separately. */
    coveredWorkCount: directItems.length,
    uncoveredWorkCount: noneItems.length,
    totalWorkCount: workItems.length,
    directCoveredWorkCount: directItems.length,
    inferredCoveredWorkCount: inferredItems.length,
    noneWorkCount: noneItems.length,
    notApplicableWorkCount: notApplicableItems.length,
    verifiedWorkCount: itemEntries.filter((entry) => entry.verified).length,
    coveredModuleCount: moduleEntries.filter(
      (entry) => entry.relation === COVERAGE_RELATION.direct
        || entry.relation === COVERAGE_RELATION.inferred_by_module,
    ).length,
    uncoveredModuleCount: moduleEntries.filter(
      (entry) => entry.relation === COVERAGE_RELATION.none,
    ).length,
    notApplicableModuleCount: moduleEntries.filter(
      (entry) => entry.relation === COVERAGE_RELATION.not_applicable,
    ).length,
    totalModuleCount: modules.length,
    testCaseCount: testCases.length,
    unassignedTestCaseCount: testCases.filter(
      (testCase) => testCase.module_id === null || testCase.module_id === undefined,
    ).length,
    executionStatus: itemEntries.every((entry) => entry.evidence === EXECUTION_EVIDENCE.no_record)
      ? EXECUTION_EVIDENCE.no_record
      : itemEntries.some((entry) => entry.verified)
        ? "has_evidence"
        : "mixed",
    executionRecordCount: executionRecords.length,
  };
}


/* ---------- Unified risk queue ---------- */

const PRIORITY_WEIGHT = Object.freeze({ critical: 0, high: 1, medium: 2, low: 3 });

/**
 * One category per work item: the first matching rule sets the row's ordering
 * rank, while every applicable rule still contributes a tag, so a single row
 * can carry "高优先级""待处理""无验证覆盖" without the entity appearing more
 * than once. Ordering follows the fixed rank below.
 */
const RISK_RULES = Object.freeze([
  {
    key: "blocked",
    label: "阻塞",
    rank: 1,
    test: (item) => item.status === "blocked",
    filter: (link) => link("work-items", { status: "blocked" }),
  },
  {
    key: "high_not_started",
    label: "高优先级尚未开始",
    rank: 2,
    test: (item) =>
      (item.priority === "critical" || item.priority === "high")
      && (item.status === "pending" || item.status === "planned"),
    filter: (link) => link("work-items", { status: "open", priority: "high-critical" }),
  },
  {
    key: "done_unverified",
    label: "已完成但无验证",
    rank: 3,
    test: (item, rel) =>
      (item.status === "done" || item.status === "completed") && !rel.verified,
    filter: (link) => link("validation", { view: "coverage" }),
  },
  {
    key: "uncovered",
    label: "无验证覆盖",
    rank: 4,
    test: (item, rel) => rel.relation === COVERAGE_RELATION.none,
    filter: (link) => link("validation", { view: "coverage", relation: "none" }),
  },
  {
    key: "unassigned_plan",
    label: "未关联计划",
    rank: 5,
    test: (item) =>
      item.type === "task" && (item.plan_id === null || item.plan_id === undefined),
    filter: (link) => link("work-items", { type: "task", plan: "unassigned" }),
  },
  {
    key: "unassigned_module",
    label: "未关联模块",
    rank: 5,
    test: (item) => item.module_id === null || item.module_id === undefined,
    filter: (link) => link("work-items", { module: "unassigned" }),
  },
]);

/**
 * Deduplicated, priority-ordered risk queue; each work item appears once with
 * every applicable rule as a tag. `rel` carries the unified coverage entry, so
 * "无验证覆盖" means a true `none` relation — module-inferred candidates do not
 * make a work item "uncovered", and `done_unverified` requires the absence of
 * current-commit passing evidence rather than a module inference.
 */
export function selectRiskQueue(payload = {}, validation = null) {
  const val = validation ?? selectValidationCoverage(payload);
  const relByWorkItem = new Map(
    (val.workItems ?? []).map((entry) => [entry.item.id, entry]),
  );
  const relFor = (item) => relByWorkItem.get(item.id)
    ?? { relation: COVERAGE_RELATION.none, verified: false };
  const rows = [];
  for (const item of buildWorkItems(payload)) {
    const matches = RISK_RULES.filter((rule) => rule.test(item, relFor(item)));
    if (!matches.length) continue;
    const primary = matches[0];
    rows.push({
      item,
      rank: primary.rank,
      key: primary.key,
      issues: matches.map((rule) => ({
        key: rule.key,
        label: rule.label,
        filter: rule.filter,
      })),
    });
  }
  rows.sort((left, right) => {
    if (left.rank !== right.rank) return left.rank - right.rank;
    const lp = PRIORITY_WEIGHT[left.item.priority] ?? 9;
    const rp = PRIORITY_WEIGHT[right.item.priority] ?? 9;
    if (lp !== rp) return lp - rp;
    return left.item.id < right.item.id ? -1 : left.item.id > right.item.id ? 1 : 0;
  });
  return { rows, total: rows.length };
}

/**
 * KPI headline for "风险工作项": deduplicated entity count plus the distinct
 * risk-finding count. A work item with multiple risks is one entity but several
 * findings, so both numbers are always available and the sub-metrics explain
 * the headline without ambiguity.
 */
export function selectAttentionSummary(payload = {}, validation = null) {
  const risk = selectRiskQueue(payload, validation);
  const work = buildWorkItems(payload);
  const blocked = work.filter((item) => item.status === "blocked").length;
  const highPriorityNotStarted = work.filter(
    (item) =>
      (item.priority === "critical" || item.priority === "high")
      && (item.status === "pending" || item.status === "planned"),
  ).length;
  const findings = risk.rows.reduce((sum, row) => sum + row.issues.length, 0);
  return { riskCount: risk.total, findings, blocked, highPriorityNotStarted };
}


/* ---------- Unified current-work summary ---------- */

/**
 * The KPI headline for "当前工作" and the sub-buckets that explain it. Buckets
 * are normalised across TODO and task first, and every contributing status
 * appears in the sub-text so the headline is always explained by its parts.
 * The "进行中" bucket merges `active` into `in_progress`; the KPI tooltip makes
 * that explicit.
 */
export function selectCurrentWorkSummary(payload = {}) {
  const distribution = selectWorkStatusDistribution(payload);
  const byStatus = new Map(distribution.buckets.map((bucket) => [bucket.status, bucket.count]));
  const inProgress = (byStatus.get("in_progress") ?? 0) + (byStatus.get("active") ?? 0);
  const notStarted = (byStatus.get("pending") ?? 0) + (byStatus.get("planned") ?? 0);
  const blocked = byStatus.get("blocked") ?? 0;
  const total = inProgress + notStarted + blocked;
  return {
    total,
    inProgress,
    notStarted,
    blocked,
    parts: [
      { label: "进行中", count: inProgress, filter: "open" },
      { label: "尚未开始", count: notStarted, filter: "open" },
      { label: "阻塞", count: blocked, filter: "blocked" },
    ],
  };
}


/* ---------- Unified plan progress ---------- */

/** Work completion across every work item that declares a plan (all plans). */
export function selectPlanProgress(payload = {}) {
  const tasks = buildWorkItems(payload);
  let done = 0;
  let total = 0;
  let blocked = 0;
  for (const task of tasks) {
    if (task.plan_id === null || task.plan_id === undefined) continue;
    total += 1;
    if (task.status === "completed" || task.status === "done") done += 1;
    if (BLOCKED_STATUSES.has(task.status)) blocked += 1;
  }
  return { done, total, blocked, ratio: total > 0 ? done / total : 0 };
}

/**
 * The single active plan with the most work items, plus its work-done and
 * validation-coverage ratios so the dashboard can state the gap between them.
 * Returns null when no plan is active.
 *
 * Core Plans declare ``execution_status`` instead of ``status``; both are
 * normalized here so the dashboard picks the same active plans as the plans
 * page, and core Tasks (resolved to their owning Plan) feed the progress
 * numbers.
 */
export function selectActivePlan(payload = {}, validation = null) {
  const plans = [
    ...records(payload.plans),
    ...records(payload.core_plans ?? payload.corePlans)
      .map((plan) => ({ ...plan, status: plan.execution_status })),
  ];
  const tasks = buildWorkItems(payload);
  const activePlans = plans.filter((plan) => plan.status === "active");
  if (!activePlans.length) return null;
  const val = validation ?? selectValidationCoverage(payload);
  const detail = planProgressDetail(activePlans, tasks, val);
  const byWork = new Map(activePlans.map((plan) => [plan.id, 0]));
  for (const task of tasks) {
    if (task.plan_id !== null && byWork.has(task.plan_id)) {
      byWork.set(task.plan_id, byWork.get(task.plan_id) + 1);
    }
  }
  const plan = [...activePlans].sort(
    (a, b) => (byWork.get(b.id) ?? 0) - (byWork.get(a.id) ?? 0),
  )[0];
  const entry = detail.get(plan.id)
    ?? { total: 0, done: 0, blocked: 0, verified: 0, directCovered: 0, inferredCovered: 0 };
  const workRatio = entry.total > 0 ? entry.done / entry.total : 0;
  /* The work-vs-validation gap compares completion against *direct* coverage;
     module inference is reported separately and never folded into the gap. */
  const coverageRatio = entry.total > 0 ? entry.directCovered / entry.total : 0;
  return {
    plan,
    total: entry.total,
    done: entry.done,
    blocked: entry.blocked,
    verified: entry.verified,
    directCovered: entry.directCovered,
    inferredCovered: entry.inferredCovered,
    workRatio,
    coverageRatio,
    gapPoints: Math.round((workRatio - coverageRatio) * 100),
  };
}
