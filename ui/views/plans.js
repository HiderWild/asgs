import {
  badge,
  clearFiltersButton,
  copyable,
  dataCompleteness,
  dataTable,
  drawer,
  drawerSection,
  element,
  fieldList,
  filterBar,
  inspector,
  linkable,
  pageHead,
  progressBar,
  scrim,
  searchField,
  selectField,
  staleBanner,
  statusBadge,
  syncInspectorLayout,
} from "../components.js";
import {
  COVERAGE_RELATION,
  EXECUTION_EVIDENCE,
  coverageVerdict,
} from "../coverage.js";
import { notProvided } from "../format.js";
import { planProgressDetail, selectValidationCoverage } from "../selectors.js";
import { isFinishedWorkStatus } from "../status.js";
import {
  applyExtremeMarks,
  applyFrontierMarks,
  extremeModeToggle,
  renderPlanStageGraph,
} from "../plan-stage-graph.js";
import { renderArchitectureMaterials } from "../architecture-materials.js";


const STATUS_OPTIONS = Object.freeze([
  ["all", "全部"],
  ["not_started", "未开始"],
  ["active", "活跃"],
  ["draft", "草稿"],
  ["paused", "暂停"],
  ["completed", "已完成"],
  ["cancelled", "已取消"],
]);


function effectivePlanStatus(plan) {
  return plan?.status ?? plan?.execution_status ?? "not_started";
}


/**
 * One asgs_plan_ready_frontier reply per Plan id, supplied by the data layer
 * (read like the architecture companion — the view never fetches).  Without
 * it the graphs render unmarked; frontier marking is a progressive overlay.
 * `extremeByPlan` / `extremeInspectByPlan` carry the extreme-mode frontier
 * and asgs_extreme_inspect replies for the 极限并行 switch: the toggle only
 * appears when a reply reports `extreme_parallel_enabled`, and the extreme
 * view draws the inspect's mock bindings as dashed "mock" edges on top of
 * the ordinary frontier marks.
 */
function committedGraphSection(document, payload, definitions, frontierByPlan = null, {
  extremeByPlan = null,
  extremeInspectByPlan = null,
  extremeMode = "normal",
  onExtremeModeChange = () => {},
} = {}) {
  const graphs = Array.isArray(payload?.graphs) ? payload.graphs : [];
  if (!graphs.length) return null;
  const stages = Array.isArray(payload?.stages) ? payload.stages : [];
  const section = element(document, "section", "plan-stage-graphs");
  section.dataset.testid = "committed-plan-stage-graphs";
  section.append(element(document, "h2", "plan-stage-graphs__title", "阶段依赖图（已提交）"));
  const requirementCount = Array.isArray(definitions?.requirements)
    ? definitions.requirements.length
    : 0;
  section.append(element(
    document,
    "p",
    "plan-stage-graphs__source",
    `图与 ${requirementCount} 条定义来自同一已提交快照；依赖诊断以服务端为准。`,
  ));
  const extremeEnabled = [
    ...Object.values(frontierByPlan ?? {}),
    ...Object.values(extremeByPlan ?? {}),
  ].some((reply) => reply?.extreme_parallel_enabled === true);
  if (extremeEnabled) {
    const row = element(document, "div", "plan-stage-graph__extreme-row");
    row.append(element(document, "span", "plan-stage-graph__extreme-label", "并行模式"));
    row.append(extremeModeToggle(document, {
      enabled: true,
      mode: extremeMode === "extreme" ? "extreme" : "normal",
      onChange: onExtremeModeChange,
    }));
    section.append(row);
  }
  for (const graph of graphs) {
    const plan = (Array.isArray(payload?.plans) ? payload.plans : [])
      .find((candidate) => candidate.id === graph.plan_id);
    const card = element(document, "div", "plan-stage-graphs__item");
    card.append(element(document, "h3", "plan-stage-graphs__plan", plan?.summary ?? graph.plan_id));
    renderPlanStageGraph(card, {
      graph,
      stages: stages.filter((stage) => stage.plan_id === graph.plan_id),
      document,
    });
    if (extremeMode === "extreme") {
      applyExtremeMarks(card, {
        frontier: extremeByPlan?.[graph.plan_id] ?? frontierByPlan?.[graph.plan_id] ?? null,
        inspect: extremeInspectByPlan?.[graph.plan_id] ?? null,
      });
    } else {
      applyFrontierMarks(card, frontierByPlan?.[graph.plan_id] ?? null);
    }
    section.append(card);
  }
  return section;
}


/** The default href builder keeps every plan view usable without an app. */
function defaultLink(page, seed) {
  const query = Object.entries(seed ?? {}).filter(([, value]) => value)
    .map(([key, value]) => `${key}=${encodeURIComponent(String(value))}`).join("&");
  return `#/${page}${query ? `?${query}` : ""}`;
}


/**
 * Work-domain tabs shared with the work-items page; 计划 is the active one.
 */
function planTabs(document, { counts, formatLink }) {
  const linkFor = formatLink ?? defaultLink;
  const entries = [
    ["待办", "work-items", { type: "all", status: "open" }, counts.openCount],
    ["全部", "work-items", { type: "all", status: "all" }, counts.allCount],
    ["任务", "work-items", { type: "task", status: "all" }, counts.taskCount],
    ["TODO", "work-items", { type: "todo", status: "all" }, counts.todoCount],
    ["计划", "plans", {}, counts.planCount],
  ];
  const tabs = element(document, "nav", "work-tabs");
  tabs.setAttribute("aria-label", "工作域");
  for (const [label, page, seed, count] of entries) {
    const link = element(document, "a", "work-tab", label);
    link.href = linkFor(page, seed);
    if (page === "plans") link.setAttribute("aria-current", "page");
    if (count !== undefined) {
      link.append(element(document, "span", "work-tab__count", String(count)));
    }
    tabs.append(link);
  }
  return tabs;
}


/** Plan cell: name primary, plan ID as a quiet mono secondary line. */
function planCell(document, plan) {
  const wrap = element(document, "div", "work-summary");
  wrap.append(element(document, "span", null, plan.summary ?? "—"));
  wrap.append(element(document, "span", "work-summary__id mono", plan.id));
  return wrap;
}


/** Work-progress cell: bar + percent, with 剩余 N as a drill-down link. */
function progressCell(document, plan, entry, link) {
  const remaining = Math.max(0, entry.total - entry.done);
  const wrap = element(document, "div", "plan-progress-cell");
  wrap.append(progressBar(document, {
    done: entry.done,
    total: entry.total,
    label: "工作完成",
    showPercent: true,
  }));
  const sub = element(document, "div", "plan-progress-cell__sub");
  sub.append(element(document, "span", null, "剩余 "));
  sub.append(linkable(document, {
    label: String(remaining),
    href: link("work-items", { plan: plan.id, status: "open" }),
    className: "mono",
  }));
  wrap.append(sub);
  return wrap;
}


/**
 * Coverage cell: 直接覆盖 primary, 模块推断 secondary. Both drill into the
 * coverage page with this plan's context preserved — never a bare number.
 */
function coverageCell(document, plan, entry, link) {
  const wrap = element(document, "div", "plan-coverage-cell");
  wrap.append(linkable(document, {
    label: `直接覆盖 ${entry.directCovered} / ${entry.total}`,
    href: link("validation", { view: "coverage", view2: "work-items", plan: plan.id, relation: "direct" }),
    className: "plan-coverage-cell__primary",
  }));
  wrap.append(linkable(document, {
    label: `模块推断 ${entry.inferredCovered} / ${entry.total}`,
    href: link("validation", { view: "coverage", view2: "work-items", plan: plan.id, relation: "inferred" }),
    className: "plan-coverage-cell__secondary mono",
  }));
  return wrap;
}


/**
 * Plan list columns: ID merges into the 计划 secondary line, and the total
 * work-item count lives inside the 5/7 denominator. Only five columns survive,
 * so no cell is forced to truncate to keep a redundant metric visible.
 */
function columns(progress, formatLink) {
  const link = formatLink ?? defaultLink;
  return [
    {
      label: "计划",
      width: "30%",
      className: "table__cell-summary",
      render: (plan, doc) => planCell(doc, plan),
    },
    {
      label: "状态",
      width: "10%",
      render: (plan, doc) => statusBadge(doc, plan.status, "plan"),
    },
    {
      label: "工作进度",
      width: "26%",
      hint: "已完成 / 计划内总数；次级为剩余任务数",
      render: (plan, doc) => {
        const entry = progress.get(plan.id) ?? { total: 0, done: 0 };
        return progressCell(doc, plan, entry, link);
      },
    },
    {
      label: "验证覆盖",
      width: "24%",
      hint: "直接覆盖 / 模块推断，均可下钻到验证覆盖页",
      render: (plan, doc) => {
        const entry = progress.get(plan.id) ?? { total: 0, directCovered: 0, inferredCovered: 0 };
        return coverageCell(doc, plan, entry, link);
      },
    },
    {
      label: "阻塞",
      width: "10%",
      className: "table__cell-num",
      render: (plan, doc) => {
        const blocked = (progress.get(plan.id) ?? { blocked: 0 }).blocked;
        if (!blocked) return element(doc, "span", "table__cell-muted", "0");
        return badge(doc, String(blocked), "danger", `${blocked} 个阻塞任务`);
      },
    },
  ];
}


/**
 * Action-oriented plan health conclusion. The headline says what to do about
 * the coverage gap in concrete counts; the percentage-point gap moves to a
 * tooltip so it never reads as the primary takeaway.
 */
function planHealthConclusion(entry) {
  const total = entry.total;
  if (!total) return { text: "计划内没有任务。", tooltip: "" };
  const direct = entry.directCovered;
  const inferred = entry.inferredCovered;
  const uncovered = entry.uncovered;
  const verified = entry.verified;
  const done = entry.done;
  const blocked = entry.blocked;
  const clauses = [];
  if (direct === 0) {
    if (inferred === 0) {
      clauses.push(`${total} 个工作项均无直接验证覆盖，全部完全无覆盖。`);
    } else if (uncovered === 0) {
      clauses.push(`全部 ${total} 个工作项仅有模块推断，无直接验证覆盖。`);
    } else {
      clauses.push(`${total} 个工作项均无直接验证覆盖，其中 ${inferred} 个仅有模块推断、${uncovered} 个完全无覆盖。`);
    }
  } else if (uncovered > 0) {
    clauses.push(`${total} 个工作项中 ${uncovered} 个完全无覆盖、${direct} 个有直接覆盖。`);
  } else if (direct === total) {
    clauses.push(`全部 ${total} 个工作项都有直接验证覆盖。`);
  } else {
    clauses.push(`${total} 个工作项中 ${direct} 个有直接验证覆盖。`);
  }
  if (verified === 0 && done > 0) {
    clauses.push("当前已完成工作缺少直接验证证据。");
  } else if (verified > 0) {
    clauses.push(`其中 ${verified} 项有当前 commit 的通过证据。`);
  }
  if (blocked > 0) {
    clauses.push(`另有 ${blocked} 个工作项处于阻塞。`);
  }
  const gap = Math.round((done / total - direct / total) * 100);
  let tooltip = "";
  if (gap > 0) tooltip = `工作完成度比直接验证覆盖高 ${gap} 个百分点。`;
  else if (gap < 0) tooltip = `直接验证覆盖领先工作完成度 ${-gap} 个百分点。`;
  return { text: clauses.join(""), tooltip };
}


/* ---------- 需要处理：deduplicated, priority-ordered risk list ---------- */

/** One rule per rank; the first matching rule decides a row's position. */
const NEEDS_RULES = Object.freeze([
  { key: "blocked", rank: 1, test: (task) => task.status === "blocked" },
  {
    key: "done_unverified",
    rank: 2,
    test: (task, rel) => isFinishedWorkStatus(task.status, "task")
      && rel.relation !== COVERAGE_RELATION.direct
      && rel.relation !== COVERAGE_RELATION.not_applicable,
  },
  {
    key: "high_unfinished",
    rank: 3,
    test: (task) => (task.priority === "critical" || task.priority === "high")
      && !isFinishedWorkStatus(task.status, "task"),
  },
  {
    key: "unfinished_uncovered",
    rank: 4,
    test: (task, rel) => !isFinishedWorkStatus(task.status, "task")
      && rel.relation === COVERAGE_RELATION.none,
  },
  {
    key: "inferred_only",
    rank: 5,
    test: (task, rel) => rel.relation === COVERAGE_RELATION.inferred_by_module,
  },
]);


/** Aggregated tags for one work item; status, coverage and evidence each contribute. */
function needsTags(task, rel) {
  const tags = [];
  if (task.status === "pending" || task.status === "planned") tags.push({ text: "已计划", tone: "neutral" });
  if (task.status === "blocked") tags.push({ text: "阻塞", tone: "danger" });
  else if (isFinishedWorkStatus(task.status, "task")) tags.push({ text: "已完成", tone: "ok" });
  else tags.push({ text: "未完成", tone: "neutral" });
  if (task.priority === "critical" || task.priority === "high") tags.push({ text: "高优先级", tone: "warn" });
  if (rel.relation === COVERAGE_RELATION.none) tags.push({ text: "无直接覆盖", tone: "warn" });
  else if (rel.relation === COVERAGE_RELATION.inferred_by_module) tags.push({ text: "仅模块推断", tone: "slate" });
  if (rel.evidence === EXECUTION_EVIDENCE.no_record) tags.push({ text: "无执行证据", tone: "muted" });
  return tags;
}


function needsAttentionRows(planTasks, relationById) {
  const relFor = (task) => relationById.get(task.id)
    ?? { relation: COVERAGE_RELATION.none, evidence: EXECUTION_EVIDENCE.no_record, verified: false };
  const rows = [];
  for (const task of planTasks) {
    const rel = relFor(task);
    const rule = NEEDS_RULES.find((candidate) => candidate.test(task, rel));
    if (!rule) continue;
    rows.push({ task, rank: rule.rank, rel, tags: needsTags(task, rel) });
  }
  rows.sort(
    (left, right) => left.rank - right.rank || String(left.task.id).localeCompare(String(right.task.id)),
  );
  return rows;
}


/** A work item appears at most once, with every applicable risk as a tag. */
function needsAttentionSection(document, planTasks, relationById, formatLink) {
  const rows = needsAttentionRows(planTasks, relationById);
  if (!rows.length) return element(document, "p", "drawer__note", "没有需要处理的工作项。");
  const wrap = element(document, "div");
  const list = element(document, "ul", "risk-list");
  const VISIBLE = 5;
  for (const [index, row] of rows.entries()) {
    const li = element(document, "li", "risk-row");
    if (index >= VISIBLE) li.hidden = true;
    li.dataset.testid = "needs-attention-row";
    const main = element(document, "a", "risk-row__main");
    main.href = formatLink("work-items", { selected: row.task.id });
    const text = element(document, "span", "risk-row__text");
    const summary = element(document, "span", "risk-row__summary", row.task.summary ?? "—");
    if (row.task.summary) summary.setAttribute("title", row.task.summary);
    text.append(summary, element(document, "span", "risk-row__id mono", row.task.id));
    main.append(text);
    li.append(main);
    const tags = element(document, "span", "risk-row__tags");
    for (const tag of row.tags) tags.append(badge(document, tag.text, tag.tone));
    li.append(tags);
    list.append(li);
  }
  wrap.append(list);
  if (rows.length > VISIBLE) {
    const more = element(document, "button", "button button--quiet needs-attention__more",
      `查看全部（${rows.length}）`);
    more.type = "button";
    more.dataset.testid = "needs-attention-more";
    more.addEventListener("click", () => {
      for (const li of list.children) li.hidden = false;
      more.hidden = true;
    });
    wrap.append(more);
  }
  return wrap;
}


/* ---------- 子工作项：complete list with quick filters ---------- */

const SUBTASK_FILTERS = Object.freeze([
  ["all", "全部"],
  ["unfinished", "未完成"],
  ["finished", "已完成"],
  ["no_direct", "无直接覆盖"],
  ["inferred", "模块推断"],
  ["blocked", "阻塞"],
]);


/**
 * The full plan work list — not a risk subset. Rows carry data attributes so
 * the quick filter toggles visibility in place, keeping URL and render state
 * untouched while the user scans the complete清单.
 */
function subTaskSection(document, planTasks, relationById, formatLink, emptyMessage) {
  if (!planTasks.length) {
    return element(
      document,
      "p",
      "drawer__note",
      emptyMessage ?? "没有任务声明属于该计划。",
    );
  }
  const control = element(document, "div", "segmented subtask-filter");
  control.dataset.testid = "subtask-filter";
  control.setAttribute("role", "group");
  control.setAttribute("aria-label", "子工作项筛选");
  const list = element(document, "ul", "rowlist");
  const rows = [];
  for (const task of planTasks) {
    const rel = relationById.get(task.id)
      ?? { relation: COVERAGE_RELATION.none, evidence: EXECUTION_EVIDENCE.no_record };
    const li = element(document, "li");
    const anchor = element(document, "a", "rowlist__item");
    anchor.href = formatLink("work-items", { selected: task.id });
    anchor.append(
      element(document, "span", "rowlist__id mono", task.id),
      element(document, "span", "rowlist__summary", task.summary ?? "—"),
    );
    const trail = element(document, "span", "rowlist__trail");
    trail.append(statusBadge(document, task.status, "task"));
    const verdict = coverageVerdict(rel.relation, rel.evidence);
    trail.append(badge(document, verdict.label, verdict.tone));
    anchor.append(trail);
    li.append(anchor);
    rows.push({ li, task, rel });
    list.append(li);
  }
  const empty = element(document, "p", "drawer__note", "没有符合该筛选的工作项。");
  empty.hidden = true;
  const applyFilter = (value) => {
    let visible = 0;
    for (const { li, task, rel } of rows) {
      let match = true;
      if (value === "unfinished") match = !isFinishedWorkStatus(task.status, "task");
      else if (value === "finished") match = isFinishedWorkStatus(task.status, "task");
      else if (value === "no_direct") {
        match = rel.relation === COVERAGE_RELATION.none
          || rel.relation === COVERAGE_RELATION.inferred_by_module;
      } else if (value === "inferred") {
        match = rel.relation === COVERAGE_RELATION.inferred_by_module;
      } else if (value === "blocked") {
        match = task.status === "blocked";
      }
      li.hidden = !match;
      if (match) visible += 1;
    }
    empty.hidden = visible > 0;
  };
  for (const [value, label] of SUBTASK_FILTERS) {
    const button = element(document, "button", "segmented__option", label);
    button.type = "button";
    button.dataset.value = value;
    button.setAttribute("aria-pressed", String(value === "all"));
    button.addEventListener("click", () => {
      for (const option of control.querySelectorAll(".segmented__option")) {
        option.setAttribute("aria-pressed", String(option.dataset.value === value));
      }
      applyFilter(value);
    });
    control.append(button);
  }
  const wrap = element(document, "div");
  wrap.append(control, list, empty);
  return wrap;
}


/* ---------- Plan summary blocks ---------- */

function progressSummary(document, plan, entry, link) {
  const remaining = Math.max(0, entry.total - entry.done);
  const wrap = element(document, "div", "plan-summary__progress");
  wrap.append(progressBar(document, {
    done: entry.done,
    total: entry.total,
    label: "工作完成",
    showPercent: true,
  }));
  const sub = element(document, "div", "plan-summary__line");
  sub.append(element(document, "span", null, "剩余 "));
  sub.append(linkable(document, {
    label: String(remaining),
    href: link("work-items", { plan: plan.id, status: "open" }),
    className: "mono",
  }));
  wrap.append(sub);
  return wrap;
}


function coverageSummary(document, plan, entry, link) {
  const rows = [
    ["直接覆盖", `${entry.directCovered} / ${entry.total}`,
      link("validation", { view: "coverage", view2: "work-items", plan: plan.id, relation: "direct" })],
    ["模块推断", `${entry.inferredCovered} / ${entry.total}`,
      link("validation", { view: "coverage", view2: "work-items", plan: plan.id, relation: "inferred" })],
    ["完全无覆盖", `${entry.uncovered} / ${entry.total}`,
      link("validation", { view: "coverage", view2: "work-items", plan: plan.id, relation: "none" })],
    ["执行证据", entry.verified > 0 ? `${entry.verified} 项通过当前 commit` : "无记录", null],
  ];
  const wrap = element(document, "div", "plan-summary__coverage");
  for (const [label, value, href] of rows) {
    const row = element(document, "div", "plan-summary__row");
    row.append(element(document, "span", "plan-summary__row-label", label));
    if (href) row.append(linkable(document, { label: value, href, className: "mono" }));
    else row.append(element(document, "span", "plan-summary__row-value mono", value));
    wrap.append(row);
  }
  return wrap;
}


function blockedSummary(document, plan, entry, link) {
  if (!entry.blocked) return element(document, "span", "table__cell-muted", "0");
  return linkable(document, {
    label: String(entry.blocked),
    href: link("work-items", { plan: plan.id, status: "blocked" }),
    className: "mono",
  });
}


/**
 * The 数据可用性 block is read-model honest: legacy plans carry only
 * summary + status, while core Plans (CorePlanV2) add description and
 * requirement_ids, and their PlanStage cards carry depends_on_stage_ids.
 */
function dataAvailabilitySection(document, plan, stages) {
  const core = plan.execution_status !== undefined;
  if (!core) {
    return drawerSection(document, "数据可用性", dataCompleteness(document, [
      ["计划目标", { status: "快照不提供", detail: "读模型仅携带摘要与状态。" }],
      ["完成定义", { status: "快照不提供", detail: "读模型仅携带摘要与状态。" }],
      ["依赖关系", { status: "快照不提供", detail: "计划记录不携带依赖字段。" }],
    ]));
  }
  const planStages = (Array.isArray(stages) ? stages : [])
    .filter((stage) => stage.plan_id === plan.id);
  const rows = [
    ["计划目标", plan.description
      ? { status: "可用", tone: "ok", detail: "CorePlanV2 读模型携带 description。" }
      : { status: "未声明", tone: "warn", detail: "该核心计划未声明 description。" }],
    ["关联需求", Array.isArray(plan.requirement_ids) && plan.requirement_ids.length
      ? { status: `${plan.requirement_ids.length} 条`, tone: "ok", detail: "Requirement 定义经同一快照的 requirements 读取。" }
      : { status: "未声明", tone: "warn", detail: "该核心计划未声明 requirement_ids。" }],
    ["阶段依赖", planStages.length
      ? { status: `${planStages.length} 个阶段`, tone: "ok", detail: "PlanStage 经 depends_on_stage_ids 携带阶段依赖。" }
      : { status: "无阶段", tone: "muted", detail: "该计划暂无已提交 PlanStage 记录。" }],
  ];
  return drawerSection(document, "数据可用性", dataCompleteness(document, rows));
}


function detailPanel(document, plan, planTasks, entry, relationById, { onClose, navigator, formatLink, meta, desktop, architecture, stages }) {
  const link = formatLink ?? defaultLink;
  const conclusion = planHealthConclusion(entry);
  const conclusionNode = element(document, "p", "drawer__note plan-summary__conclusion", conclusion.text);
  if (conclusion.tooltip) conclusionNode.setAttribute("title", conclusion.tooltip);

  const materials = renderArchitectureMaterials(document, {
    kind: "Plan",
    id: plan.id,
    architecture,
    subjectCommitId: meta?.commit_id ?? null,
    formatLink: link,
  });

  /* Honest empty state: a plan with committed stages but no Task cards has a
     real DAG graph — it is not a plan without children to show. */
  const planStageCount = (Array.isArray(stages) ? stages : [])
    .filter((stage) => stage.plan_id === plan.id).length;
  const emptyTaskMessage = planStageCount > 0
    ? "该计划已定义阶段，但尚无子工作项（Task）。"
    : "该计划尚无已提交的阶段或子工作项。";

  const sections = [
    drawerSection(document, "计划摘要", fieldList(document, [
      ["生命周期", statusBadge(document, plan.status, "plan")],
      ["工作进度", progressSummary(document, plan, entry, link)],
      ["验证覆盖", coverageSummary(document, plan, entry, link)],
      ["阻塞", blockedSummary(document, plan, entry, link)],
      ["健康结论", conclusionNode],
    ])),
    dataAvailabilitySection(document, plan, stages),
    drawerSection(document, "需要处理", needsAttentionSection(document, planTasks, relationById, link)),
    drawerSection(document, `子工作项 ${planTasks.length}`, subTaskSection(document, planTasks, relationById, link, emptyTaskMessage)),
    ...(materials ? [drawerSection(document, "参考资料", materials)] : []),
    drawerSection(document, "数据来源", fieldList(document, [
      ["读模型", "已提交快照 (committed snapshot)"],
      ["当前 commit", meta?.commit_short_id ? copyable(document, meta.commit_short_id, { navigator }) : notProvided()],
    ])),
  ];

  if (desktop) {
    return [inspector(document, {
      title: plan.summary ?? plan.id,
      subtitle: plan.id,
      onClose,
      sourceHref: link("snapshot"),
      sections,
    })];
  }
  return [
    scrim(document, { onClick: onClose }),
    drawer(document, {
      title: plan.summary ?? plan.id,
      subtitle: plan.id,
      onClose,
      sections,
    }),
  ];
}


export function renderPlans(
  container,
  {
    document = container.ownerDocument,
    payload = null,
    definitions = null,
    filters = {},
    onFiltersChange = () => {},
    navigator,
    loading = false,
    formatLink,
    meta = null,
    readStatus = "ready",
    desktop = true,
    architecture = null,
    frontierByPlan = null,
    extremeByPlan = null,
    extremeInspectByPlan = null,
    extremeMode = "normal",
    onExtremeModeChange = () => {},
  } = {},
) {
  const plans = (Array.isArray(payload?.plans) ? payload.plans : []).map((plan) => ({
    ...plan,
    status: effectivePlanStatus(plan),
  }));
  const stages = Array.isArray(payload?.stages) ? payload.stages : [];
  /* Core Tasks declare stage_id, not plan_id; resolve each one's owning Plan
     through its PlanStage so progress / sub-work-items / coverage group under
     the core Plan instead of zeroing out. */
  const stageByPlan = new Map(stages.map((stage) => [stage.id, stage.plan_id]));
  const tasks = (Array.isArray(payload?.tasks) ? payload.tasks : []).map((task) => {
    if (task.plan_id !== null && task.plan_id !== undefined) return task;
    return { ...task, plan_id: stageByPlan.get(task.stage_id) ?? null };
  });
  const todos = Array.isArray(payload?.todos) ? payload.todos : [];
  const modules = Array.isArray(payload?.modules) ? payload.modules : [];
  const testCases = Array.isArray(payload?.test_cases) ? payload.test_cases : [];
  const validation = selectValidationCoverage({ plans, todos, tasks, stages, modules, test_cases: testCases });
  const progress = planProgressDetail(plans, tasks, validation);
  const relationById = new Map(
    validation.workItems.map((entry) => [entry.item.id, entry]),
  );

  const counts = {
    openCount: [...todos, ...tasks].filter((item) => {
      const open = item.type === "todo"
        ? ["pending", "active", "in_progress", "blocked"]
        : ["planned", "active", "in_progress", "blocked"];
      return open.includes(item.status);
    }).length,
    allCount: todos.length + tasks.length,
    taskCount: tasks.length,
    todoCount: todos.length,
    planCount: plans.length,
  };

  const selected = {
    status: filters.status ?? "all",
    q: filters.q ?? "",
    selected: filters.selected ?? null,
  };
  const needle = selected.q.trim().toLowerCase();
  const rows = plans.filter((plan) => {
    if (selected.status !== "all" && plan.status !== selected.status) return false;
    if (needle && !`${plan.id} ${plan.summary ?? ""}`.toLowerCase().includes(needle)) return false;
    return true;
  });

  const link = formatLink ?? defaultLink;
  const update = (patch) => onFiltersChange({ ...selected, ...patch });
  const hasActiveFilters = selected.status !== "all" || selected.q !== "";

  const bar = filterBar(
    document,
    [
      selectField(document, {
        id: "plan-status-filter",
        label: "状态",
        options: STATUS_OPTIONS,
        value: selected.status,
        onChange: (value) => update({ status: value, selected: null }),
      }),
    ],
    {
      right: [
        searchField(document, {
          id: "plan-search",
          value: selected.q,
          placeholder: "搜索计划",
          onInput: (value) => update({ q: value }),
        }),
      ],
      clearAll: hasActiveFilters
        ? clearFiltersButton(document, {
            onClick: () => update({ status: "all", q: "", selected: null }),
          })
        : null,
      result: `${rows.length} / ${plans.length} 条`,
    },
  );

  const children = [
    pageHead(document, "计划", {
      meta: meta?.commit_short_id ? `已提交快照 · ${meta.commit_short_id}` : "已提交快照",
    }),
    planTabs(document, { counts, formatLink: link }),
    ...(readStatus === "stale" ? [staleBanner(document, "读取失败，显示已收到的数据。")] : []),
    bar,
    dataTable(document, {
      columns: columns(progress, link),
      rows,
      rowKey: (plan) => plan.id,
      selectedKey: selected.selected,
      testId: "plans-table",
      emptyMessage: loading
        ? "正在扫描计划…"
        : plans.length
          ? "当前筛选下没有计划"
          : "当前提交没有计划记录",
      onSelect: (key) => update({ selected: key }),
    }),
  ];
  const graphs = committedGraphSection(document, payload, definitions, frontierByPlan, {
    extremeByPlan,
    extremeInspectByPlan,
    extremeMode,
    onExtremeModeChange,
  });
  if (graphs) children.push(graphs);
  const activeIndex = rows.findIndex((plan) => plan.id === selected.selected);
  const active = activeIndex === -1 ? null : rows[activeIndex];
  if (active) {
    const entry = progress.get(active.id)
      ?? { total: 0, done: 0, blocked: 0, verified: 0, directCovered: 0, inferredCovered: 0, uncovered: 0 };
    const planTasks = tasks.filter((task) => task.plan_id === active.id);
    children.push(...detailPanel(document, active, planTasks, entry, relationById, {
      navigator,
      meta,
      formatLink: link,
      onClose: () => update({ selected: null }),
      desktop,
      architecture,
      stages,
    }));
  }
  syncInspectorLayout(document, Boolean(active), desktop);
  container.replaceChildren(...children);
}
