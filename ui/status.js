/**
 * Unified state model for the read-only workbench.
 *
 * Every record type owns its own lifecycle dimension. A flat status map hides
 * that TODO `active`, task `active`, plan `active` and module `active` are
 * different dimensions, so this module routes labels and filter semantics by
 * record type. Data-read state is a separate axis from any record status.
 */

/* ---------- Record lifecycle dimensions ---------- */

/** Plan lifecycle.  ``not_started`` is the core Plan execution_status default. */
export const PLAN_STATUSES = Object.freeze({
  not_started: { label: "未开始", tone: "muted" },
  draft: { label: "草稿", tone: "muted" },
  active: { label: "活跃", tone: "ok" },
  paused: { label: "暂停", tone: "warn" },
  completed: { label: "已完成", tone: "ok" },
  cancelled: { label: "已取消", tone: "muted" },
});

/** Work-item lifecycle, union of the TODO and task enumerations. */
export const WORK_STATUSES = Object.freeze({
  pending: { label: "待处理", tone: "warn" },
  planned: { label: "已计划", tone: "info" },
  active: { label: "活跃", tone: "info" },
  in_progress: { label: "进行中", tone: "info" },
  blocked: { label: "阻塞", tone: "danger" },
  done: { label: "已完成", tone: "ok" },
  completed: { label: "已完成", tone: "ok" },
  cancelled: { label: "已取消", tone: "muted" },
  skipped: { label: "已跳过", tone: "muted" },
  /* Core Task (Phase 1C CoreRecordStatus) additions so core work items never
     render a raw English token. */
  retired: { label: "已退役", tone: "muted" },
  provisional: { label: "临时", tone: "warn" },
  rework_required: { label: "需返工", tone: "warn" },
});

/** Which lifecycle statuses a given work-item type may declare. */
export const WORK_TYPE_STATUSES = Object.freeze({
  todo: Object.freeze(["pending", "active", "in_progress", "blocked", "done", "cancelled"]),
  task: Object.freeze([
    "planned",
    "active",
    "in_progress",
    "blocked",
    "completed",
    "cancelled",
    "skipped",
  ]),
});

/** The union of statuses that mean "in flight, not finished, not cancelled". */
export const OPEN_WORK_STATUSES = Object.freeze({
  todo: Object.freeze(["pending", "active", "in_progress", "blocked"]),
  task: Object.freeze(["planned", "active", "in_progress", "blocked"]),
});

export const BLOCKED_WORK_STATUSES = Object.freeze(["blocked"]);

export const DONE_WORK_STATUSES = Object.freeze({
  todo: Object.freeze(["done"]),
  task: Object.freeze(["completed"]),
});

/** Test-definition lifecycle (the asset itself, not its executions). */
export const TEST_DEFINITION_STATUSES = Object.freeze({
  draft: { label: "草稿", tone: "muted" },
  active: { label: "活跃", tone: "ok" },
  deprecated: { label: "已弃用", tone: "muted" },
});

/**
 * Execution-result axis. The committed read model carries no test runs, so the
 * only real value today is `no_record`; the other states exist so a future
 * backend can emit them without the UI blurring them into one label.
 */
export const TEST_RESULT_STATUSES = Object.freeze({
  passed: { label: "通过", tone: "ok" },
  failed: { label: "失败", tone: "danger" },
  skipped: { label: "跳过", tone: "muted" },
  not_run: { label: "尚未执行", tone: "warn" },
  no_record: { label: "当前快照无执行记录", tone: "muted" },
  stale: { label: "结果已过期", tone: "warn" },
  not_applicable: { label: "结果不适用于当前 commit", tone: "warn" },
});

/** Module / business-flow lifecycle. */
export const STRUCTURE_STATUSES = Object.freeze({
  active: { label: "活跃", tone: "ok" },
  planned: { label: "已计划", tone: "info" },
  deprecated: { label: "已弃用", tone: "muted" },
});

/* ---------- Data-read state (the snapshot itself) ---------- */

/**
 * read state of one resource relative to the current snapshot identity:
 * - loading: first read in progress, no complete data yet
 * - refreshing: a newer read is in progress; the previous complete snapshot is
 *   still on screen and never replaced until the new one is complete
 * - ready: one complete snapshot
 * - empty: complete snapshot with zero records
 * - stale: the latest read failed; the previous complete snapshot is shown with
 *   a warning instead of being discarded
 * - error: read failed and there is no previous snapshot to fall back on
 */
export const DATA_READ_STATUSES = Object.freeze({
  idle: { label: "未读取", tone: "muted" },
  loading: { label: "读取中", tone: "info" },
  refreshing: { label: "刷新中", tone: "info" },
  ready: { label: "完整", tone: "ok" },
  empty: { label: "空数据", tone: "muted" },
  stale: { label: "过期（保留上次快照）", tone: "warn" },
  error: { label: "读取失败", tone: "danger" },
});

/* ---------- Lookups ---------- */

const ALL_DIMENSIONS = Object.freeze({
  plan: PLAN_STATUSES,
  todo: WORK_STATUSES,
  task: WORK_STATUSES,
  module: STRUCTURE_STATUSES,
  business_flow: STRUCTURE_STATUSES,
  test_case: TEST_DEFINITION_STATUSES,
});

/** Every lifecycle + result dimension, for a fallback when the type is unknown. */
const GLOBAL_STATUSES = Object.freeze({
  ...PLAN_STATUSES,
  ...WORK_STATUSES,
  ...TEST_DEFINITION_STATUSES,
  ...TEST_RESULT_STATUSES,
  ...STRUCTURE_STATUSES,
});

/**
 * Resolve a status label through the record type's own dimension first, then the
 * global union, so a token like `no_record` still renders as a real label when
 * the caller does not carry the record type.
 */
export function statusMeta(status, recordType = null) {
  const key = String(status ?? "");
  const dimension = recordType && ALL_DIMENSIONS[recordType]
    ? ALL_DIMENSIONS[recordType]
    : null;
  const meta = dimension?.[key] ?? GLOBAL_STATUSES[key];
  return meta ?? { label: key || "未知", tone: "neutral" };
}

export function statusLabel(status, recordType = null) {
  return statusMeta(status, recordType).label;
}

export function statusTone(status, recordType = null) {
  return statusMeta(status, recordType).tone;
}

/** A record type's full lifecycle enumeration. */
export function statusesForType(recordType) {
  const explicit = WORK_TYPE_STATUSES[recordType];
  if (explicit) return explicit;
  const dimension = ALL_DIMENSIONS[recordType];
  return dimension ? Object.keys(dimension) : [];
}

/* ---------- Work-item filter semantics ---------- */

/** A short label for the "open" (in-flight) group; details live in tooltips. */
export function workStatusOpenLabel() {
  return "未完成";
}

/**
 * The membership text for the "open" group, used as a tooltip / screen-reader
 * explanation instead of a permanent toolbar label.
 */
export function workStatusDescription(type) {
  const openStatuses = OPEN_WORK_STATUSES[type] ?? [];
  return type === "all"
    ? "未完成：待处理、进行中、阻塞（TODO）/ 已计划、活跃、进行中、阻塞（任务）"
    : `未完成：${openStatuses.map((value) => statusLabel(value, type)).join("、")}`;
}

/** The union of every work status across TODO and task, for the merged view. */
function workStatusUnion() {
  const seen = [];
  for (const type of ["todo", "task"]) {
    for (const value of WORK_TYPE_STATUSES[type]) {
      if (!seen.includes(value)) seen.push(value);
    }
  }
  return seen;
}

/**
 * The status dropdown is type-aware. Group options carry short labels; the long
 * membership text is available through `workStatusDescription` for tooltips.
 * The merged view lists every exact status so deep links like `status=planned`
 * still match a real option.
 */
export function workStatusOptions(type) {
  const GROUP_VALUES = new Set(["open", "done", "closed", "all"]);
  const exact = type === "all" ? workStatusUnion() : statusesForType(type);
  const exactLabels = exact
    .map((value) => [value, statusLabel(value, type)])
    .filter(([value]) => value !== "all" && !GROUP_VALUES.has(value));
  return [
    ["open", workStatusOpenLabel()],
    ["done", "已完成"],
    ["closed", "已关闭"],
    ["all", "全部"],
    ...exactLabels,
  ];
}

/**
 * Interpret a raw filter value against a merged todo+task list. `"open"` is an
 * explicit, documented status set per type — never a single status masquerading
 * as another.
 */
export function isOpenWorkStatus(item) {
  const open = OPEN_WORK_STATUSES[item.type] ?? [];
  return open.includes(item.status);
}

/** True when a work item is considered finished / cancelled / skipped. */
export function isFinishedWorkStatus(status, type = null) {
  if (type) {
    const done = DONE_WORK_STATUSES[type] ?? [];
    if (done.includes(status)) return true;
  }
  return status === "done" || status === "completed" || status === "cancelled"
    || status === "skipped";
}

/** Data-read label lookup. */
export function dataReadLabel(status) {
  return (DATA_READ_STATUSES[status] ?? DATA_READ_STATUSES.idle).label;
}

export function dataReadTone(status) {
  return (DATA_READ_STATUSES[status] ?? DATA_READ_STATUSES.idle).tone;
}
