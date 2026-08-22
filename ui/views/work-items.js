import {
  badge,
  clearFiltersButton,
  copyable,
  dataCompleteness,
  dataTable,
  drawer,
  drawerSection,
  element,
  emptyState,
  fieldList,
  filterBar,
  filterChips,
  infoHint,
  inspector,
  linkable,
  pageHead,
  priorityBadge,
  qualityFlag,
  scrim,
  searchField,
  selectField,
  staleBanner,
  statusBadge,
  syncInspectorLayout,
} from "../components.js";
import { notProvided } from "../format.js";
import { coverageVerdict } from "../coverage.js";
import {
  buildWorkItems,
  collectModuleIds,
  filterWorkItems,
  selectValidationCoverage,
  workItemFlags,
} from "../selectors.js";
import { workStatusDescription, workStatusOptions } from "../status.js";
import { renderArchitectureMaterials } from "../architecture-materials.js";


const TYPE_LABELS = Object.freeze({ todo: "TODO", task: "任务" });

/* One combined sort control: each option carries both key and direction. */
const SORT_OPTIONS = Object.freeze([
  ["id:asc", "ID ↑"],
  ["id:desc", "ID ↓"],
  ["priority:asc", "优先级"],
  ["status:asc", "状态"],
  ["summary:asc", "名称"],
]);

const PRIORITY_OPTIONS = Object.freeze([
  ["all", "全部"],
  ["high-critical", "高优先级"],
  ["critical", "紧急"],
  ["high", "高"],
  ["medium", "中"],
  ["low", "低"],
]);

const COVERAGE_OPTIONS = Object.freeze([
  ["all", "全部"],
  ["direct", "直接覆盖"],
  ["inferred", "模块推断"],
  ["none", "无覆盖"],
  ["not_applicable", "不适用"],
]);

const PRIORITY_ORDER = Object.freeze({ critical: 0, high: 1, medium: 2, low: 3 });
const STATUS_ORDER = Object.freeze({
  blocked: 0,
  in_progress: 1,
  active: 2,
  pending: 3,
  planned: 4,
  completed: 5,
  done: 5,
  cancelled: 6,
  skipped: 7,
});


function statusOptionList(type) {
  return workStatusOptions(type);
}


/** Table density follows the width bands: wide ≥1600, mid 1200–1599, compact below. */
function widthForDensity(width) {
  return width >= 1600 ? "wide" : width >= 1200 ? "mid" : "compact";
}


function compareItems(left, right, sortKey, dir = "asc") {
  let result = 0;
  if (sortKey === "priority") {
    const lp = PRIORITY_ORDER[left.priority] ?? 99;
    const rp = PRIORITY_ORDER[right.priority] ?? 99;
    result = lp - rp;
  } else if (sortKey === "status") {
    const ls = STATUS_ORDER[left.status] ?? 99;
    const rs = STATUS_ORDER[right.status] ?? 99;
    result = ls - rs;
  } else if (sortKey === "summary") {
    result = String(left.summary ?? "").localeCompare(String(right.summary ?? ""), "zh-CN");
  } else {
    result = left.id < right.id ? -1 : left.id > right.id ? 1 : 0;
  }
  return dir === "desc" ? -result : result;
}


function summaryCell(document, item, { idLine = false } = {}) {
  const wrap = element(document, "div", "work-summary");
  const text = element(document, "span", null, item.summary ?? "—");
  if (item.summary) text.setAttribute("title", item.summary);
  wrap.append(text);
  /* Mid-density tables carry the ID as a quiet secondary line under 摘要 and
     keep rows to two lines; quality flags live in the compact list / inspector. */
  if (idLine) {
    wrap.append(element(document, "span", "work-summary__id mono", item.id));
    return wrap;
  }
  const flags = workItemFlags(item);
  if (flags.length) {
    const trail = element(document, "span", "work-summary__flags");
    for (const flag of flags) {
      trail.append(qualityFlag(document, {
        label: flag.label,
        title: flag.key === "unassigned_plan"
          ? "任务记录未声明 derived_from 计划"
          : "记录未声明 module_id",
      }));
    }
    wrap.append(trail);
  }
  return wrap;
}


function verificationCell(document, item, relationById) {
  const relation = relationById.get(item.id);
  const verdict = coverageVerdict(relation?.relation, relation?.evidence);
  const title = relation?.source === "module_id"
    ? "仅按 module_id 推断的候选定义，非直接关联"
    : relation?.source === "work_item_id" || relation?.source === "acceptance_criterion_id"
      ? "测试定义显式关联该工作项"
      : relation?.relation === "none"
        ? "该工作项需要验证但没有可关联的测试定义"
        : undefined;
  return badge(document, verdict.label, verdict.tone, title);
}


/** 范围 merges module + plan into one column for mid-density tables. */
function scopeCell(document, item, formatLink) {
  const wrap = element(document, "div", "work-scope");
  if (item.module_id) {
    wrap.append(linkable(document, {
      label: item.module_id,
      href: formatLink("architecture", { selected: item.module_id }),
      className: "mono",
    }));
  } else {
    wrap.append(element(document, "span", "work-scope__none", "未关联模块"));
  }
  if (item.plan_id) {
    wrap.append(linkable(document, {
      label: item.plan_id,
      href: formatLink("plans", { selected: item.plan_id }),
      className: "mono work-scope__line",
    }));
  } else if (item.type === "task") {
    wrap.append(element(document, "span", "work-scope__none", "未关联计划"));
  }
  return wrap;
}


/**
 * Column priority by density. Wide tables keep every column; mid tables drop
 * ID/类型/计划/模块 into secondary lines so no four columns truncate at once;
 * compact renders list rows instead of a fixed table.
 */
function columns(relationById, formatLink, density) {
  const statusCol = {
    label: "状态",
    width: "14%",
    render: (item, document) => statusBadge(document, item.status, item.type),
  };
  const priorityCol = {
    label: "优先级",
    width: "12%",
    hint: "仅 TODO 记录声明优先级",
    render: (item, document) =>
      item.type === "todo" ? priorityBadge(document, item.priority) : "—",
  };
  const verificationCol = {
    label: "验证",
    width: "20%",
    hint: "直接覆盖 / 模块推断 / 无覆盖；执行证据另行展示",
    render: (item, document) => verificationCell(document, item, relationById),
  };

  if (density === "wide") {
    return [
      {
        label: "摘要",
        width: "24%",
        className: "table__cell-summary",
        render: (item, document) => summaryCell(document, item),
      },
      {
        label: "ID",
        width: "14%",
        className: "table__cell-id",
        render: (item, document) => copyable(document, item.id),
      },
      {
        label: "类型",
        width: "6%",
        render: (item, document) => badge(document, TYPE_LABELS[item.type] ?? item.type, "neutral"),
      },
      statusCol,
      priorityCol,
      {
        label: "所属计划",
        width: "12%",
        className: "table__cell-id",
        hint: "仅任务记录声明所属计划",
        render: (item, document) => item.plan_id
          ? linkable(document, {
              label: item.plan_id,
              href: formatLink("plans", { selected: item.plan_id }),
              className: "mono",
            })
          : "—",
      },
      {
        label: "影响模块",
        width: "11%",
        className: "table__cell-id",
        render: (item, document) => item.module_id
          ? linkable(document, {
              label: item.module_id,
              href: formatLink("architecture", { selected: item.module_id }),
              className: "mono",
            })
          : "—",
      },
      verificationCol,
    ];
  }

  /* Mid density: 摘要(+ID) · 状态 · 优先级 · 范围 · 验证. */
  return [
    {
      label: "摘要",
      width: "30%",
      className: "table__cell-summary",
      render: (item, document) => summaryCell(document, item, { idLine: true }),
    },
    statusCol,
    priorityCol,
    {
      label: "范围",
      width: "24%",
      render: (item, document) => scopeCell(document, item, formatLink),
    },
    verificationCol,
  ];
}


/**
 * Compact list rows for narrow widths: three lines per record (summary+status,
 * ID·type·priority, module·plan·verification) instead of a truncated table.
 */
function compactWorkList(document, { rows, relationById, selectedKey, onSelect, emptyMessage }) {
  const wrap = element(document, "div", "table-wrap work-rows-wrap");
  if (!rows.length) {
    wrap.append(emptyState(document, emptyMessage));
    return wrap;
  }
  const list = element(document, "ul", "work-rows");
  for (const item of rows) {
    const li = element(document, "li", "work-row");
    li.dataset.rowKey = item.id;
    li.dataset.testid = "data-row";
    li.setAttribute("tabindex", "0");
    li.setAttribute("aria-selected", String(item.id === selectedKey));
    const top = element(document, "div", "work-row__top");
    const summary = element(document, "span", "work-row__summary", item.summary ?? "—");
    if (item.summary) summary.setAttribute("title", item.summary);
    top.append(summary, statusBadge(document, item.status, item.type));

    const meta1 = element(document, "div", "work-row__meta");
    meta1.append(element(document, "span", "mono", item.id));
    meta1.append(element(document, "span", null, TYPE_LABELS[item.type] ?? item.type));
    if (item.type === "todo") meta1.append(priorityBadge(document, item.priority));

    const meta2 = element(document, "div", "work-row__meta");
    meta2.append(element(document, "span", "work-row__meta--muted", item.module_id ?? "未关联模块"));
    meta2.append(element(document, "span", "work-row__meta--muted",
      item.plan_id ?? (item.type === "task" ? "未关联计划" : "—")));
    meta2.append(verificationCell(document, item, relationById));

    li.append(top, meta1, meta2);
    const select = () => onSelect?.(item.id === selectedKey ? null : item.id);
    li.addEventListener("click", select);
    li.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault?.();
        select();
      }
    });
    list.append(li);
  }
  wrap.append(list);
  return wrap;
}


/**
 * Work-domain tabs: one classification per row, shown with live counts. The
 * aggregate "待办" view is gone — 待办 is only a page-title concept — so the
 * type dimension (全部 / 任务 / TODO) carries the classification, and 计划
 * links to the plans page.
 */
function workTabLinks(document, {
  active,
  activeType,
  activeStatus,
  counts,
  formatLink,
}) {
  const linkFor = formatLink ?? ((page, seed) => {
    const query = Object.entries(seed ?? {}).filter(([, value]) => value)
      .map(([key, value]) => `${key}=${encodeURIComponent(String(value))}`).join("&");
    return `#/${page}${query ? `?${query}` : ""}`;
  });
  const entries = [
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
    if (page === "plans") {
      if (active === "plans") link.setAttribute("aria-current", "page");
    } else if (active === "work-items" && (seed.type ?? "all") === activeType) {
      /* The 全部 tab owns the type=all bucket under any status refinement; the
         type tabs stay active under any status once their type is selected. */
      const isActive = seed.type === "all"
        ? activeType === "all"
        : seed.status === "all" || seed.status === activeStatus;
      if (isActive) link.setAttribute("aria-current", "page");
    }
    if (count !== undefined) {
      link.append(element(document, "span", "work-tab__count", String(count)));
    }
    tabs.append(link);
  }
  return tabs;
}


/** Direct and inferred associations are visually distinct. */
function associationBlock(document, label, count, items, formatLink, { inferred = false } = {}) {
  const wrap = element(document, "div", `drawer__sub${inferred ? " association--inferred" : ""}`);
  const head = element(document, "div", "drawer__sub-title-row");
  head.append(element(document, "h4", "drawer__sub-title", `${label}（${count}）`));
  if (inferred) {
    head.append(badge(document, "模块推断", "slate", "仅共享 module_id，不代表显式验证关系"));
  }
  wrap.append(head);
  wrap.append(testList(document, items, formatLink));
  return wrap;
}


function coverageSection(document, item, relation, formatLink) {
  const rows = [];
  if (relation.directTestCases.length) {
    rows.push(associationBlock(document, "直接关联", relation.directTestCases.length, relation.directTestCases, formatLink));
  }
  if (relation.inferredTestCases.length) {
    rows.push(associationBlock(document, "推断关联", relation.inferredTestCases.length, relation.inferredTestCases, formatLink, { inferred: true }));
  }
  if (!rows.length) {
    rows.push(element(document, "p", "drawer__note",
      relation.relation === "none"
        ? "该工作项需要验证，但没有直接或同模块的候选测试定义。"
        : "该工作项不适用验证。" ));
  }
  return drawerSection(document, "关联验证", rows);
}


function testList(document, tests, formatLink) {
  const list = element(document, "ul", "rowlist");
  for (const test of tests) {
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
}


function detailPanel(document, item, relation, { onClose, navigator, formatLink, onPrev, onNext, prev, next, meta, desktop, architecture }) {
  const tech = element(document, "details", "drawer__tech");
  tech.append(element(document, "summary", "drawer__tech-summary", "技术信息"));
  const techBody = element(document, "div", "drawer__tech-body");
  techBody.append(fieldList(document, [
    ["记录类型", item.type === "todo" ? "todo" : "task"],
    ["读模型", "已提交快照 (committed snapshot)"],
    ["snapshotVersion", meta?.commit_short_id ?? notProvided()],
    ["当前 commit", meta?.commit_short_id
      ? linkable(document, {
          label: meta.commit_short_id,
          href: formatLink("snapshot"),
          className: "mono",
        })
      : notProvided()],
  ]));
  tech.append(techBody);

  const materials = renderArchitectureMaterials(document, {
    kind: item.type === "todo" ? "Todo" : "Task",
    id: item.id,
    architecture,
    subjectCommitId: meta?.commit_id ?? null,
    formatLink,
  });

  const sections = [
    /* First screen: identity and the decisive fields. */
    drawerSection(document, "基本信息", fieldList(document, [
      ["类型", TYPE_LABELS[item.type] ?? item.type],
      ["状态", statusBadge(document, item.status, item.type)],
      ["优先级", item.type === "todo" ? priorityBadge(document, item.priority) : "—"],
      ["所属计划", item.plan_id
        ? linkable(document, {
            label: item.plan_id,
            href: formatLink("plans", { selected: item.plan_id }),
            className: "mono",
          })
        : "—"],
      ["影响模块", item.module_id
        ? linkable(document, {
            label: item.module_id,
            href: formatLink("architecture", { selected: item.module_id }),
            className: "mono",
          })
        : "—"],
    ])),
    drawerSection(document, "概要", element(document, "p", null, item.summary ?? "—")),
    coverageSection(document, item, relation, formatLink),
    /* Dependency / acceptance data only when the snapshot actually carries it. */
    ...((item.status === "blocked" || (item.acceptance_criterion_ids?.length ?? 0) > 0)
      ? [drawerSection(document, "依赖 / 阻塞", fieldList(document, [
          ["阻塞", item.status === "blocked" ? "是" : "否"],
          ["验收条件", (item.acceptance_criterion_ids?.length ?? 0) > 0
            ? String(item.acceptance_criterion_ids.length)
            : "未声明"],
        ]))]
      : []),
    drawerSection(document, "数据可用性", dataCompleteness(document, [
      ["验收条件", { status: "快照不提供", detail: "读模型未携带验收条件字段，非判定为缺少。" }],
      ["依赖关系", { status: "快照不提供", detail: "读模型未携带依赖字段。" }],
      ["关联验证", relation.relation === "none"
        ? { status: "无匹配", tone: "warn", detail: "没有直接或同模块的候选定义。" }
        : relation.relation === "not_applicable"
          ? { status: "不适用", tone: "muted", detail: "该工作项不适用验证。" }
          : { status: "存在候选", tone: "ok", detail: "见下方关联验证。" }],
      ["执行记录", relation.evidence === "no_record"
        ? { status: "无记录", detail: "当前快照不包含测试执行记录或证据。" }
        : { status: "已验证", tone: "ok", detail: "存在当前 commit 的通过证据。" }],
      ["状态历史", { status: "快照不提供", detail: "只读快照仅包含当前状态，不包含历史变更记录。" }],
    ])),
    ...(materials ? [drawerSection(document, "参考资料", materials)] : []),
    tech,
  ];

  if (desktop) {
    return [inspector(document, {
      title: item.summary ?? item.id,
      subtitle: item.id,
      onClose,
      prev,
      next,
      onPrev,
      onNext,
      sourceHref: formatLink("snapshot"),
      sections,
    })];
  }
  return [
    scrim(document, { onClick: onClose }),
    drawer(document, {
      title: item.summary ?? item.id,
      subtitle: item.id,
      onClose,
      prev,
      next,
      onPrev,
      onNext,
      sections,
    }),
  ];
}


export function renderWorkItems(
  container,
  {
    document = container.ownerDocument,
    payload = null,
    filters = {},
    onFiltersChange = () => {},
    navigator,
    loading = false,
    formatLink,
    meta = null,
    readStatus = "ready",
    desktop = true,
    architecture = null,
  } = {},
) {
  const plans = Array.isArray(payload?.plans) ? payload.plans : [];
  const todos = Array.isArray(payload?.todos) ? payload.todos : [];
  const tasks = Array.isArray(payload?.tasks) ? payload.tasks : [];
  const modules = Array.isArray(payload?.modules) ? payload.modules : [];
  const testCases = Array.isArray(payload?.test_cases) ? payload.test_cases : [];
  const selected = {
    type: filters.type ?? "all",
    status: filters.status ?? "open",
    priority: filters.priority ?? "all",
    coverage: filters.coverage ?? "all",
    plan: filters.plan ?? "all",
    module: filters.module ?? "all",
    q: filters.q ?? "",
    sort: filters.sort ?? "",
    sortDir: filters.sortDir ?? "asc",
    selected: filters.selected ?? null,
  };

  const validation = selectValidationCoverage({ plans, todos, tasks, modules, test_cases: testCases });
  const workItems = validation.workItems;
  const relationById = new Map(workItems.map((entry) => [entry.item.id, entry]));
  /* `covered` (has candidate definitions) keeps the coverage filter working. */
  const rowsSource = workItems.map((entry) => ({
    ...entry.item,
    covered: entry.relation === "direct" || entry.relation === "inferred_by_module",
    relation: entry.relation,
    evidence: entry.evidence,
  }));

  const rows = filterWorkItems(rowsSource, {
    type: selected.type,
    status: selected.status,
    priority: selected.priority,
    coverage: selected.coverage,
    planId: selected.plan,
    moduleId: selected.module,
    search: selected.q,
  }).sort((left, right) => compareItems(left, right, selected.sort, selected.sortDir));

  const { moduleIds, hasUnassigned } = collectModuleIds(rowsSource);
  const planIds = [];
  let hasUnplanned = false;
  for (const item of rowsSource) {
    if (item.type !== "task") continue;
    if (item.plan_id === null) hasUnplanned = true;
    else if (!planIds.includes(item.plan_id)) planIds.push(item.plan_id);
  }
  planIds.sort();

  const counts = {
    openCount: rowsSource.filter((item) => ["pending", "active", "in_progress", "blocked", "planned"].includes(item.status)).length,
    allCount: rowsSource.length,
    taskCount: rowsSource.filter((item) => item.type === "task").length,
    todoCount: rowsSource.filter((item) => item.type === "todo").length,
    planCount: plans.length,
  };

  const link = formatLink ?? ((page, seed) => {
    const query = Object.entries(seed ?? {}).filter(([, value]) => value)
      .map(([key, value]) => `${key}=${encodeURIComponent(String(value))}`).join("&");
    return `#/${page}${query ? `?${query}` : ""}`;
  });
  const update = (patch) => onFiltersChange({ ...selected, ...patch });
  const density = widthForDensity(document?.defaultView?.innerWidth ?? 1280);

  const activeFilters = {
    type: selected.type !== "all",
    status: selected.status !== "open" && selected.status !== "all",
    priority: selected.priority !== "all",
    coverage: selected.coverage !== "all",
    plan: selected.plan !== "all",
    module: selected.module !== "all",
    q: selected.q !== "",
    sort: selected.sort !== "",
  };
  const hasActiveFilters = Object.values(activeFilters).some(Boolean);

  const chips = [
    { label: "类型", value: selected.type === "task" ? "任务" : selected.type === "todo" ? "TODO" : null, active: activeFilters.type, onClear: () => update({ type: "all", selected: null }) },
    { label: "状态", value: statusOptionList(selected.type).find(([value]) => value === selected.status)?.[1] ?? selected.status, active: activeFilters.status, onClear: () => update({ status: "open", selected: null }) },
    { label: "优先级", value: PRIORITY_OPTIONS.find(([value]) => value === selected.priority)?.[1] ?? selected.priority, active: activeFilters.priority, onClear: () => update({ priority: "all", selected: null }) },
    { label: "覆盖", value: COVERAGE_OPTIONS.find(([value]) => value === selected.coverage)?.[1] ?? selected.coverage, active: activeFilters.coverage, onClear: () => update({ coverage: "all", selected: null }) },
    { label: "计划", value: selected.plan === "unassigned" ? "未关联" : selected.plan, active: activeFilters.plan, onClear: () => update({ plan: "all", selected: null }) },
    { label: "模块", value: selected.module === "unassigned" ? "未关联" : selected.module, active: activeFilters.module, onClear: () => update({ module: "all", selected: null }) },
    { label: "搜索", value: selected.q, active: activeFilters.q, onClear: () => update({ q: "", selected: null }) },
  ];
  const chipsNode = filterChips(document, {
    chips,
    onClearAll: hasActiveFilters ? () => update({
      type: "all",
      status: "open",
      priority: "all",
      coverage: "all",
      plan: "all",
      module: "all",
      q: "",
      sort: "",
      sortDir: "asc",
      selected: null,
    }) : null,
  });

  const statusField = selectField(document, {
    id: "work-status-filter",
    label: "状态",
    options: statusOptionList(selected.type),
    value: selected.status,
    width: 120,
    onChange: (value) => update({ status: value, selected: null }),
  });
  statusField.append(infoHint(document, {
    title: workStatusDescription(selected.type),
    testId: "work-status-info",
  }));

  /* One combined sort control: key + direction live in a single option. */
  const sortField = selectField(document, {
    id: "work-sort-filter",
    label: "排序",
    options: SORT_OPTIONS,
    value: `${selected.sort || "id"}:${selected.sortDir || "asc"}`,
    width: 150,
    onChange: (value) => {
      const [key, dir] = value.split(":");
      update({ sort: key === "id" ? "" : key, sortDir: dir, selected: null });
    },
  });

  const bar = filterBar(
    document,
    [
      statusField,
      selectField(document, {
        id: "work-priority-filter",
        label: "优先级",
        options: PRIORITY_OPTIONS,
        value: selected.priority,
        width: 110,
        onChange: (value) => update({ priority: value, selected: null }),
      }),
      selectField(document, {
        id: "work-coverage-filter",
        label: "验证",
        options: COVERAGE_OPTIONS,
        value: selected.coverage,
        width: 120,
        onChange: (value) => update({ coverage: value, selected: null }),
      }),
      selectField(document, {
        id: "work-plan-filter",
        label: "计划",
        options: [
          ["all", "全部"],
          ...planIds.map((planId) => [planId, planId]),
          ...(hasUnplanned ? [["unassigned", "未关联"]] : []),
        ],
        value: selected.plan,
        width: 160,
        onChange: (value) => update({ plan: value, selected: null }),
      }),
      selectField(document, {
        id: "work-module-filter",
        label: "模块",
        options: [
          ["all", "全部"],
          ...moduleIds.map((moduleId) => [moduleId, moduleId]),
          ...(hasUnassigned ? [["unassigned", "未关联"]] : []),
        ],
        value: selected.module,
        width: 190,
        onChange: (value) => update({ module: value, selected: null }),
      }),
    ],
    {
      right: [
        searchField(document, {
          id: "work-search",
          value: selected.q,
          placeholder: "搜索 ID、摘要或名称",
          onInput: (value) => update({ q: value }),
        }),
        sortField,
      ],
      clearAll: hasActiveFilters
        ? clearFiltersButton(document, {
            onClick: () => update({
              type: "all",
              status: "open",
              priority: "all",
              coverage: "all",
              plan: "all",
              module: "all",
              q: "",
              sort: "",
              sortDir: "asc",
              selected: null,
            }),
          })
        : null,
      result: `${rows.length} / ${rowsSource.length} 条`,
    },
  );

  const emptyMessage = loading
    ? "正在扫描工作项…"
    : rowsSource.length
      ? "当前筛选下没有工作项"
      : "当前提交没有 TODO 或任务记录";
  const table = density === "compact"
    ? compactWorkList(document, {
        rows,
        relationById,
        selectedKey: selected.selected,
        emptyMessage,
        onSelect: (key) => update({ selected: key }),
      })
    : dataTable(document, {
        columns: columns(relationById, link, density),
        rows,
        rowKey: (item) => item.id,
        selectedKey: selected.selected,
        testId: "work-items-table",
        emptyMessage,
        onSelect: (key) => update({ selected: key }),
      });

  const children = [
    pageHead(document, "待办工作"),
    workTabLinks(document, {
      active: "work-items",
      activeType: selected.type,
      activeStatus: selected.status,
      counts,
      formatLink: link,
    }),
    ...(readStatus === "stale" ? [staleBanner(document, "读取失败，显示已收到的数据。")] : []),
    bar,
  ];
  if (chipsNode) children.push(chipsNode);
  children.push(table);

  const activeIndex = rows.findIndex((item) => item.id === selected.selected);
  const active = activeIndex === -1 ? null : rows[activeIndex];
  if (active) {
    const relation = relationById.get(active.id);
    const prev = activeIndex > 0 ? rows[activeIndex - 1] : null;
    const next = activeIndex < rows.length - 1 ? rows[activeIndex + 1] : null;
    children.push(...detailPanel(document, active, relation ?? {
      relation: "none",
      source: "none",
      directTestCases: [],
      inferredTestCases: [],
      evidence: "no_record",
    }, {
      navigator,
      meta,
      formatLink: link,
      prev: prev?.id ?? null,
      next: next?.id ?? null,
      onPrev: prev ? () => update({ selected: prev.id }) : null,
      onNext: next ? () => update({ selected: next.id }) : null,
      onClose: () => update({ selected: null }),
      desktop,
      architecture,
    }));
  }
  syncInspectorLayout(document, Boolean(active), desktop);
  container.replaceChildren(...children);
}
