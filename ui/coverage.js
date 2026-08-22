/**
 * Definition-level coverage model and execution evidence.
 *
 * Coverage answers "which test assets relate to which work item, and how" —
 * a *definition* relationship, computed once in `selectors.js` and reused by
 * every page. Execution is a separate axis answering "does the current commit
 * have passing evidence". The committed read model today carries only
 * `module_id` relations and no run records, so real data resolves to
 * `inferred_by_module` / `none` with `no_record` evidence. The model still
 * distinguishes `direct` and passed evidence so a future backend that adds
 * work-item or acceptance-criterion references lights up without the UI ever
 * blurring an inference into a fact.
 */

/** A test asset's relationship to a work item. */
export const COVERAGE_RELATION = Object.freeze({
  direct: "direct",
  inferred_by_module: "inferred_by_module",
  none: "none",
  not_applicable: "not_applicable",
});

export const COVERAGE_RELATION_LABELS = Object.freeze({
  direct: "直接覆盖",
  inferred_by_module: "模块推断",
  none: "无覆盖",
  not_applicable: "不适用",
});

export const COVERAGE_RELATION_TONES = Object.freeze({
  /* Direct coverage is a definition relationship, not a passed execution:
     teal keeps it visually distinct from the success green (verified). */
  direct: "teal",
  inferred_by_module: "slate",
  none: "warn",
  not_applicable: "muted",
});

/** Where a coverage relation comes from (the "关系来源" column). */
export const COVERAGE_SOURCE_LABELS = Object.freeze({
  work_item_id: "显式 work_item_id",
  acceptance_criterion_id: "显式 acceptance_criterion_id",
  module_id: "module_id 推断",
  target_module_id: "target_module_id 推断",
  none: "无关系",
});

/** Execution evidence for the current commit, per work item. */
export const EXECUTION_EVIDENCE = Object.freeze({
  no_record: "no_record",
  passed_current_commit: "passed_current_commit",
  failed_current_commit: "failed_current_commit",
  skipped_current_commit: "skipped_current_commit",
  stale: "stale",
  unknown: "unknown",
});

export const EXECUTION_EVIDENCE_LABELS = Object.freeze({
  no_record: "未执行",
  passed_current_commit: "已验证",
  failed_current_commit: "验证失败",
  skipped_current_commit: "已跳过",
  stale: "结果已过期",
  unknown: "未知",
});

export const EXECUTION_EVIDENCE_TONES = Object.freeze({
  no_record: "muted",
  passed_current_commit: "ok",
  failed_current_commit: "danger",
  skipped_current_commit: "muted",
  stale: "warn",
  unknown: "muted",
});

export const COVERAGE_RELATIONS = Object.freeze(Object.values(COVERAGE_RELATION));
export const EXECUTION_EVIDENCES = Object.freeze(Object.values(EXECUTION_EVIDENCE));


function records(items) {
  return Array.isArray(items) ? items.slice() : [];
}


/**
 * Module identity of a test asset for coverage purposes. A core ModuleTestCase
 * declares `target_module_id` instead of the legacy `module_id`; both are the
 * same axis (the module whose behaviour the definition verifies). Returns a
 * string id or null when neither field is present.
 */
export function testCaseModuleId(testCase) {
  const moduleId = testCase.module_id
    ?? testCase.moduleId
    ?? testCase.target_module_id
    ?? testCase.targetModuleId
    ?? null;
  return moduleId === null || moduleId === undefined ? null : String(moduleId);
}


/**
 * Lazily built index of test assets by their module identity (module_id or the
 * core target_module_id). Keyed by the caller's testCases array so one
 * selectValidationCoverage pass pays O(n) once, never per work item.
 */
const testsByTargetModuleCache = new WeakMap();

function testsByTargetModule(testCases) {
  let byModule = testsByTargetModuleCache.get(testCases);
  if (!byModule) {
    byModule = new Map();
    for (const testCase of records(testCases)) {
      const moduleId = testCaseModuleId(testCase);
      if (moduleId === null) continue;
      const list = byModule.get(moduleId) ?? [];
      list.push(testCase);
      byModule.set(moduleId, list);
    }
    testsByTargetModuleCache.set(testCases, byModule);
  }
  return byModule;
}


/**
 * Optional direct relation links read defensively from a test case, so a future
 * backend that adds work-item or acceptance-criterion references works without
 * UI changes. Returns `{ source, workItemId | criterionId }` entries.
 *
 * Core test types are covered too: a ModuleTestCase / UserJourneyTestCase
 * declares `verifies_criterion_ids` (acceptance-criterion references), which
 * resolve to direct coverage through the criterion → work-item map exactly like
 * a legacy `acceptance_criterion_id`.
 */
export function directLinksForTestCase(testCase) {
  const links = [];
  const workItemId = testCase.work_item_id ?? testCase.workItemId ?? null;
  if (workItemId !== null && workItemId !== undefined) {
    links.push({ source: "work_item_id", workItemId: String(workItemId) });
  }
  const workItemIds = testCase.work_item_ids ?? testCase.workItemIds ?? [];
  for (const id of records(workItemIds)) {
    links.push({ source: "work_item_id", workItemId: String(id) });
  }
  const criterionId = testCase.acceptance_criterion_id ?? testCase.acceptanceCriterionId ?? null;
  if (criterionId !== null && criterionId !== undefined) {
    links.push({ source: "acceptance_criterion_id", criterionId: String(criterionId) });
  }
  const criterionIds = testCase.acceptance_criterion_ids ?? testCase.acceptanceCriterionIds ?? [];
  for (const id of records(criterionIds)) {
    links.push({ source: "acceptance_criterion_id", criterionId: String(id) });
  }
  const verifiedCriterionId = testCase.verifies_criterion_id ?? testCase.verifiesCriterionId ?? null;
  if (verifiedCriterionId !== null && verifiedCriterionId !== undefined) {
    links.push({ source: "acceptance_criterion_id", criterionId: String(verifiedCriterionId) });
  }
  const verifiedCriterionIds = testCase.verifies_criterion_ids
    ?? testCase.verifiesCriterionIds
    ?? [];
  for (const id of records(verifiedCriterionIds)) {
    links.push({ source: "acceptance_criterion_id", criterionId: String(id) });
  }
  return links;
}


/**
 * Build a map of acceptance-criterion id → work item id. The committed read
 * model does not carry criteria; this is fed by optional payload fields
 * (`acceptance_criteria` collection, `acceptance_criterion_ids` on work items,
 * or a core Task's `satisfies_criterion_ids`) so a core test case's
 * `verifies_criterion_ids` resolves to `direct` without code changes.
 */
export function buildCriterionToWorkItemMap(payload = {}, workItems = []) {
  const map = new Map();
  for (const item of workItems) {
    /* A unified work item carries its criteria at the top level once the
       selector merges them; the raw record behind it (`source`) keeps the core
       Task's `satisfies_criterion_ids` until then. Empty lists mean "absent" —
       a merged item always carries `acceptance_criterion_ids`, so skip the
       first non-empty candidate. */
    const raw = item.source ?? {};
    const criteria = [
      item.acceptance_criterion_ids,
      item.acceptanceCriterionIds,
      item.satisfies_criterion_ids,
      item.satisfiesCriterionIds,
      raw.acceptance_criterion_ids,
      raw.acceptanceCriterionIds,
      raw.satisfies_criterion_ids,
      raw.satisfiesCriterionIds,
    ].find((list) => list && list.length) ?? [];
    for (const criterionId of records(criteria)) {
      if (criterionId !== null && criterionId !== undefined) {
        map.set(String(criterionId), item.id);
      }
    }
  }
  for (const criterion of records(payload.acceptance_criteria ?? [])) {
    if (criterion.work_item_id !== null && criterion.work_item_id !== undefined) {
      map.set(String(criterion.id), String(criterion.work_item_id));
    }
  }
  return map;
}


/**
 * Direct definition relation of a work item, or null when none exists.
 * "Direct" means a test case explicitly references the work item by id or by an
 * acceptance criterion that belongs to it — never a shared module_id.
 */
export function directCoverageForWorkItem(item, testCases, criterionToWorkItem) {
  const matched = [];
  let source = null;
  for (const testCase of records(testCases)) {
    for (const link of directLinksForTestCase(testCase)) {
      const resolvedWorkItemId = link.workItemId
        ?? (link.criterionId ? criterionToWorkItem.get(link.criterionId) : null);
      if (resolvedWorkItemId && String(resolvedWorkItemId) === String(item.id)) {
        if (!matched.includes(testCase)) matched.push(testCase);
        if (source === null) source = link.source;
        if (source !== "work_item_id" && link.source === "work_item_id") source = link.source;
      }
    }
  }
  if (!matched.length) return null;
  return {
    relation: COVERAGE_RELATION.direct,
    source: source ?? "work_item_id",
    directTestCases: matched,
  };
}


/**
 * Full coverage relation for one work item, with the candidate definitions that
 * back it. `notApplicable` is passed in by the caller when the module declares
 * no work items needing validation or the record is explicitly marked as not
 * needing validation.
 */
export function coverageForWorkItem(
  item,
  testCases,
  testsByModule,
  criterionToWorkItem,
  { notApplicable = false } = {},
) {
  if (notApplicable) {
    return {
      relation: COVERAGE_RELATION.not_applicable,
      source: "none",
      directTestCases: [],
      inferredTestCases: [],
    };
  }
  const direct = directCoverageForWorkItem(item, testCases, criterionToWorkItem);
  if (direct) return { ...direct, inferredTestCases: [] };
  if (item.module_id !== null && item.module_id !== undefined) {
    const inferred = testsByModule.get(item.module_id) ?? [];
    if (inferred.length) {
      return {
        relation: COVERAGE_RELATION.inferred_by_module,
        source: "module_id",
        directTestCases: [],
        inferredTestCases: inferred,
      };
    }
    /* Core ModuleTestCase records declare `target_module_id` rather than the
       legacy `module_id`, so the caller's module index (keyed by legacy
       module_id) misses them. Fall back to a target-module index built from the
       raw definitions — the same inference axis, never folded into direct. */
    const targetInferred = testsByTargetModule(testCases).get(item.module_id) ?? [];
    if (targetInferred.length) {
      return {
        relation: COVERAGE_RELATION.inferred_by_module,
        source: "target_module_id",
        directTestCases: [],
        inferredTestCases: targetInferred,
      };
    }
  }
  return {
    relation: COVERAGE_RELATION.none,
    source: "none",
    directTestCases: [],
    inferredTestCases: [],
  };
}


/**
 * Execution evidence for a work item from run records, restricted to the
 * current commit. Only `passed_current_commit` is ever labelled "已验证";
 * records from an older commit surface as `stale`, never as current proof.
 */
export function executionEvidenceFor(
  item,
  coverage,
  executionRecords = [],
  currentCommitId = null,
) {
  const recordsList = records(executionRecords);
  if (!recordsList.length) return EXECUTION_EVIDENCE.no_record;
  const relevantTestIds = new Set([
    ...(coverage.directTestCases ?? []).map((testCase) => testCase.id),
    ...(coverage.inferredTestCases ?? []).map((testCase) => testCase.id),
  ]);
  const relevant = recordsList.filter(
    (record) => record.test_case_id !== null
      && record.test_case_id !== undefined
      && relevantTestIds.has(record.test_case_id),
  );
  if (!relevant.length) return EXECUTION_EVIDENCE.no_record;
  const currentStatuses = [];
  let hasStale = false;
  for (const record of relevant) {
    const appliesToCurrentCommit =
      currentCommitId !== null
      && currentCommitId !== undefined
      && record.commit_id === currentCommitId;
    if (appliesToCurrentCommit) currentStatuses.push(record.status);
    else hasStale = true;
  }
  if (currentStatuses.length) {
    if (currentStatuses.some((status) => status === "passed" || status === "pass")) {
      return EXECUTION_EVIDENCE.passed_current_commit;
    }
    if (currentStatuses.some((status) => status === "failed" || status === "fail")) {
      return EXECUTION_EVIDENCE.failed_current_commit;
    }
    if (currentStatuses.some((status) => status === "skipped" || status === "skip")) {
      return EXECUTION_EVIDENCE.skipped_current_commit;
    }
    return EXECUTION_EVIDENCE.unknown;
  }
  return hasStale ? EXECUTION_EVIDENCE.stale : EXECUTION_EVIDENCE.no_record;
}


/** Combine a coverage relation and execution evidence into one UI verdict. */
export function coverageVerdict(relation, evidence) {
  if (relation === COVERAGE_RELATION.none) return { label: "无覆盖", tone: "warn" };
  if (relation === COVERAGE_RELATION.not_applicable) return { label: "不适用", tone: "muted" };
  if (evidence === EXECUTION_EVIDENCE.passed_current_commit) {
    return { label: "已验证", tone: "ok" };
  }
  const relationLabel = COVERAGE_RELATION_LABELS[relation] ?? relation;
  const evidenceLabel = EXECUTION_EVIDENCE_LABELS[evidence] ?? evidence;
  const tone = evidence === EXECUTION_EVIDENCE.no_record
    ? COVERAGE_RELATION_TONES[relation] ?? "neutral"
    : EXECUTION_EVIDENCE_TONES[evidence] ?? "neutral";
  return { label: `${relationLabel} · ${evidenceLabel}`, tone };
}
