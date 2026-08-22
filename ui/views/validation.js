import {
  badge,
  bulletList,
  copyable,
  dataCompleteness,
  dataTable,
  drawer,
  drawerSection,
  element,
  fieldList,
  filterBar,
  infoHint,
  inspector,
  linkable,
  pageHead,
  qualityFlag,
  scrim,
  searchField,
  segmented,
  selectField,
  staleBanner,
  statusBadge,
  syncInspectorLayout,
} from "../components.js";
import { notProvided } from "../format.js";
import {
  COVERAGE_RELATION,
  COVERAGE_RELATION_LABELS,
  COVERAGE_RELATION_TONES,
  COVERAGE_SOURCE_LABELS,
  EXECUTION_EVIDENCE,
  EXECUTION_EVIDENCE_LABELS,
  EXECUTION_EVIDENCE_TONES,
  coverageVerdict,
  testCaseModuleId,
} from "../coverage.js";
import {
  collectModuleIds,
  selectValidationCoverage,
} from "../selectors.js";


const LEVEL_LABELS = Object.freeze({
  module: "模块",
  subsystem: "子系统",
  product: "产品",
});

const LEVEL_OPTIONS = Object.freeze([
  ["all", "全部"],
  ["module", "模块"],
  ["subsystem", "子系统"],
  ["product", "产品"],
]);

const DEFINITION_STATUS_OPTIONS = Object.freeze([
  ["all", "全部"],
  ["draft", "草稿"],
  ["active", "活跃"],
  ["deprecated", "已弃用"],
]);

const VIEW_OPTIONS = Object.freeze([
  ["definitions", "定义"],
  ["coverage", "覆盖"],
]);

const COVERAGE_VIEW_OPTIONS = Object.freeze([
  ["work-items", "按工作项"],
  ["modules", "按模块"],
]);

const RELATION_OPTIONS = Object.freeze([
  ["all", "全部关系"],
  ["direct", "直接覆盖"],
  ["inferred", "模块推断"],
  ["none", "无覆盖"],
  ["not_applicable", "不适用"],
]);

const EVIDENCE_OPTIONS = Object.freeze([
  ["all", "全部证据"],
  ["no_record", "无执行记录"],
  ["verified", "已验证"],
]);

const COVERAGE_NOTE =
  "覆盖关系：直接覆盖仅统计显式关联的测试定义；模块推断按 module_id / target_module_id 判定候选，不计入直接覆盖。当前快照无执行记录，因此不存在已验证。"


function records(items) {
  return Array.isArray(items) ? items.slice() : [];
}


/** Human-readable type label for a test definition. */
function testCaseTypeLabel(testCase) {
  if (testCase.type === "ModuleTestCase") return "模块测试";
  if (testCase.type === "UserJourneyTestCase") return "用户旅程测试";
  return "测试用例";
}


/** Core test types inherit their display level from the type itself. */
function coreTestCaseLevel(testCase) {
  if (testCase.type === "UserJourneyTestCase") return "product";
  if (testCase.type === "ModuleTestCase") return "module";
  return null;
}


/**
 * Normalise a core test definition onto the legacy display shape. Core records
 * carry `definition_status`, `target_module_id` and a `type` discriminator
 * instead of `status` / `module_id` / `level`; mapping them keeps one
 * definitions table for every test asset. The original `type` is preserved so
 * the detail panel can report the real data-source type (m3).
 */
function normalizeTestCase(testCase) {
  if (testCase.type !== "ModuleTestCase" && testCase.type !== "UserJourneyTestCase") {
    return testCase;
  }
  return {
    ...testCase,
    level: coreTestCaseLevel(testCase) ?? testCase.level ?? null,
    module_id: testCaseModuleId(testCase),
    status: testCase.status ?? testCase.definition_status ?? null,
  };
}


function definitionNameCell(document, testCase, { idLine = false } = {}) {
  const wrap = element(document, "div", "work-summary");
  wrap.append(element(document, "span", null, testCase.summary ?? "—"));
  if (testCase.type === "ModuleTestCase" || testCase.type === "UserJourneyTestCase") {
    wrap.append(badge(document, testCaseTypeLabel(testCase), "info", testCase.type));
  }
  if (idLine) wrap.append(element(document, "span", "work-summary__id mono", testCase.id));
  return wrap;
}


function definitionsColumns(document, { hasRecords, formatLink, density }) {
  const columns = [];
  if (density === "compact") {
    /* 名称 + 次级 ID · 层级 · 关联模块 · 定义状态 — execution columns only
       matter when the snapshot actually carries records. */
    columns.push({
      label: "名称",
      width: "40%",
      className: "table__cell-summary",
      render: (testCase, doc) => definitionNameCell(doc, testCase, { idLine: true }),
    });
    columns.push({
      label: "层级",
      width: "15%",
      render: (testCase) => LEVEL_LABELS[testCase.level] ?? testCase.level ?? "—",
    });
    columns.push({
      label: "关联模块",
      width: "25%",
      className: "table__cell-id",
      render: (testCase, doc) => testCase.module_id
        ? linkable(doc, {
            label: testCase.module_id,
            href: formatLink("architecture", { selected: testCase.module_id }),
            className: "mono",
          })
        : "—",
    });
    columns.push({
      label: "定义状态",
      width: "20%",
      hint: "测试资产自身的生命周期状态",
      render: (testCase, doc) => statusBadge(doc, testCase.status, "test_case"),
    });
    return columns;
  }

  columns.push(
    {
      label: "名称",
      width: "28%",
      className: "table__cell-summary",
      render: (testCase) => testCase.summary ?? "—",
    },
    {
      label: "ID",
      width: "16%",
      className: "table__cell-id",
      render: (testCase, doc) => copyable(doc, testCase.id),
    },
    {
      label: "层级",
      width: "10%",
      render: (testCase) => LEVEL_LABELS[testCase.level] ?? testCase.level ?? "—",
    },
    {
      label: "关联模块",
      width: "15%",
      className: "table__cell-id",
      render: (testCase, doc) => testCase.module_id
        ? linkable(doc, {
            label: testCase.module_id,
            href: formatLink("architecture", { selected: testCase.module_id }),
            className: "mono",
          })
        : "—",
    },
    {
      label: "定义状态",
      width: "11%",
      hint: "测试资产自身的生命周期状态",
      render: (testCase, doc) => statusBadge(doc, testCase.status, "test_case"),
    },
  );
  /* The execution column only exists when records do; otherwise the whole
     column is absent instead of repeating "—" on every row. */
  if (hasRecords) {
    columns.push(
      {
        label: "最近执行结果",
        width: "12%",
        hint: "当前 commit 的执行证据",
        render: (testCase, doc) => statusBadge(doc, testCase.execution_status ?? "no_record", "test_result"),
      },
      {
        label: "执行时间 / 证据",
        width: "8%",
        className: "table__cell-muted",
        render: (testCase, doc) => testCase.execution_time ?? testCase.evidence ?? "—",
      },
    );
  }
  return columns;
}


function workItemLinkList(document, items, formatLink) {
  if (!items.length) return element(document, "p", "drawer__note", "无匹配的工作项。");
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
}


/** A labelled sub-block inside a grouped inspector section. */
function subSection(document, title, content) {
  const wrap = element(document, "div", "drawer__sub");
  wrap.append(element(document, "h4", "drawer__sub-title", title));
  wrap.append(content);
  return wrap;
}


/** A sub-block that collapses when its list grows long (必要属性 / 失败条件). */
function collapsibleSection(document, title, content) {
  const details = element(document, "details", "drawer__sub drawer__sub--collapsible");
  details.append(element(document, "summary", "drawer__sub-title", title));
  details.append(content);
  return details;
}


/** Direct and inferred associations are visually distinct, never merged. */
function associationBlock(document, label, count, items, formatLink, { inferred = false } = {}) {
  const wrap = element(document, "div", `drawer__sub${inferred ? " association--inferred" : ""}`);
  const head = element(document, "div", "drawer__sub-title-row");
  head.append(element(document, "h4", "drawer__sub-title", `${label}（${count}）`));
  if (inferred) {
    head.append(badge(document, "模块推断", "slate", "仅共享 module_id，不代表显式验证关系"));
  }
  wrap.append(head);
  wrap.append(
    items.length
      ? workItemLinkList(document, items, formatLink)
      : element(document, "p", "drawer__note",
          inferred ? "没有同模块工作项。" : "没有工作项被该测试定义显式引用。"),
  );
  return wrap;
}


function detailPanel(document, testCase, coverage, { onClose, navigator, formatLink, desktop }) {
  const directWork = coverage.workItems.filter(
    (entry) => entry.directTestCases.some((test) => test.id === testCase.id),
  ).map((entry) => entry.item);
  const inferredWork = coverage.workItems.filter(
    (entry) => entry.inferredTestCases.some((test) => test.id === testCase.id),
  ).map((entry) => entry.item);
  const tech = element(document, "details", "drawer__tech");
  tech.append(element(document, "summary", "drawer__tech-summary", "技术信息"));
  const techBody = element(document, "div", "drawer__tech-body");
  techBody.append(fieldList(document, [
    ["读模型", "已提交快照 (committed snapshot)"],
    ["记录类型", testCase.type ? `${testCaseTypeLabel(testCase)}（${testCase.type}）` : "test_case"],
    ["当前 commit", testCase.commit_short_id
      ? linkable(document, {
          label: testCase.commit_short_id,
          href: formatLink("snapshot"),
          className: "mono",
        })
      : notProvided()],
    ["snapshotVersion", testCase.commit_short_id ? testCase.commit_short_id : notProvided()],
  ]));
  tech.append(techBody);

  const sections = [
    drawerSection(document, "基本信息", fieldList(document, [
      ["层级", LEVEL_LABELS[testCase.level] ?? testCase.level ?? "—"],
      ["定义状态", statusBadge(document, testCase.status, "test_case")],
      ["最近执行结果", statusBadge(document, testCase.execution_status ?? "no_record", "test_result")],
      ["关联模块", testCase.module_id
        ? linkable(document, {
            label: testCase.module_id,
            href: formatLink("architecture", { selected: testCase.module_id }),
            className: "mono",
          })
        : "—"],
    ])),
    drawerSection(document, "适用范围", element(document, "p", null,
      testCase.module_id
        ? `作用于模块 ${testCase.module_id}（层级 ${LEVEL_LABELS[testCase.level] ?? testCase.level}）`
        : `产品级验证，未声明关联模块（层级 ${LEVEL_LABELS[testCase.level] ?? testCase.level}）`)),
    drawerSection(document, "规范", [
      subSection(document, `输入（${(testCase.inputs ?? []).length}）`, bulletList(document, testCase.inputs)),
      subSection(document, `预期输出（${(testCase.expected_outputs ?? []).length}）`, bulletList(document, testCase.expected_outputs)),
    ]),
    drawerSection(document, "约束", [
      collapsibleSection(document, `必要属性（${(testCase.required_properties ?? []).length}）`, bulletList(document, testCase.required_properties)),
      collapsibleSection(document, `失败条件（${(testCase.failure_conditions ?? []).length}）`, bulletList(document, testCase.failure_conditions)),
    ]),
    drawerSection(document, "关联", [
      associationBlock(document, "直接关联", directWork.length, directWork, formatLink),
      associationBlock(document, "推断关联", inferredWork.length, inferredWork, formatLink, { inferred: true }),
    ]),
    drawerSection(document, "数据可用性", dataCompleteness(document, [
      ["验收条件", testCase.verifies_criterion_ids?.length
        ? {
            status: `引用 ${testCase.verifies_criterion_ids.length} 条`,
            detail: "verifies_criterion_ids 指向的验收条件不在读模型内。",
          }
        : { status: "快照不提供", detail: "读模型未携带验收条件字段。" }],
      ["执行记录", { status: "无记录", detail: "不存在当前 commit 的执行证据。" }],
    ])),
    tech,
  ];
  if (desktop) {
    return [inspector(document, {
      title: testCase.summary ?? testCase.id,
      subtitle: testCase.id,
      onClose,
      sourceHref: formatLink("snapshot"),
      sections,
    })];
  }
  return [
    scrim(document, { onClick: onClose }),
    drawer(document, {
      title: testCase.summary ?? testCase.id,
      subtitle: testCase.id,
      onClose,
      sections,
    }),
  ];
}


function renderDefinitions(container, { document, testCases, coverage, selected, update, formatLink, readStatus, desktop, density }) {
  const needle = selected.q.trim().toLowerCase();
  const hasRecords = coverage.executionRecordCount > 0;
  const rows = testCases
    .filter((testCase) => {
      if (selected.level !== "all" && testCase.level !== selected.level) return false;
      if (selected.status !== "all" && testCase.status !== selected.status) return false;
      if (selected.module === "unassigned" && testCase.module_id !== null) return false;
      if (selected.module !== "all" && selected.module !== "unassigned" && testCase.module_id !== selected.module) return false;
      if (selected.result !== "all" && (testCase.execution_status ?? "no_record") !== selected.result) return false;
      if (needle && !`${testCase.id} ${testCase.summary ?? ""}`.toLowerCase().includes(needle)) return false;
      return true;
    });
  const { moduleIds, hasUnassigned } = collectModuleIds(testCases);

  const bar = filterBar(document, [
    selectField(document, {
      id: "test-level-filter",
      label: "层级",
      options: LEVEL_OPTIONS,
      value: selected.level,
      onChange: (value) => update({ level: value, selected: null }),
    }),
    selectField(document, {
      id: "test-status-filter",
      label: "定义状态",
      options: DEFINITION_STATUS_OPTIONS,
      value: selected.status,
      onChange: (value) => update({ status: value, selected: null }),
    }),
    selectField(document, {
      id: "test-result-filter",
      label: "执行结果",
      options: [
        ["all", "全部"],
        ["no_record", "当前快照无执行记录"],
      ],
      value: hasRecords ? selected.result : "all",
      disabled: !hasRecords,
      disabledReason: "当前快照未包含执行记录",
      onChange: (value) => update({ result: value, selected: null }),
    }),
    selectField(document, {
      id: "test-module-filter",
      label: "模块",
      options: [
        ["all", "全部"],
        ...moduleIds.map((moduleId) => [moduleId, moduleId]),
        ...(hasUnassigned ? [["unassigned", "未关联"]] : []),
      ],
      value: selected.module,
      onChange: (value) => update({ module: value, selected: null }),
    }),
  ], {
    right: [
      searchField(document, {
        id: "test-search",
        value: selected.q,
        placeholder: "搜索测试",
        onInput: (value) => update({ q: value }),
      }),
    ],
    result: `${rows.length} / ${testCases.length} 条`,
  });

  const children = [
    bar,
    dataTable(document, {
      columns: definitionsColumns(document, { hasRecords, formatLink, density }),
      rows,
      rowKey: (testCase) => testCase.id,
      selectedKey: selected.selected,
      testId: "validation-table",
      emptyMessage: readStatus === "loading" || readStatus === "refreshing"
        ? "正在扫描测试定义…"
        : testCases.length
          ? "当前筛选下没有测试定义"
          : "当前提交没有测试定义记录",
      onSelect: (key) => update({ selected: key }),
    }),
  ];
  const active = rows.find((testCase) => testCase.id === selected.selected);
  if (active) {
    children.push(...detailPanel(document, active, coverage, {
      navigator: undefined,
      formatLink,
      onClose: () => update({ selected: null }),
      desktop,
    }));
  }
  syncInspectorLayout(document, Boolean(active), desktop);
  container.append(...children);
}


function coverageMetric(document, { label, count, href, title }) {
  const anchor = element(document, "a", "coverage-metric");
  anchor.href = href ?? "#";
  if (title) anchor.setAttribute("title", title);
  anchor.append(
    element(document, "span", "coverage-metric__value", String(count)),
    element(document, "span", "coverage-metric__label", label),
  );
  return anchor;
}


function renderCoverage(container, { document, validation, selected, update, formatLink, density }) {
  const view = selected.view2 === "modules" ? "modules" : "work-items";
  const relationFilter = selected.relation ?? "all";
  /* The dropdown label uses "inferred" but the coverage relation constant is
     "inferred_by_module"; normalise so the filter and deep links both match. */
  const relationToken = relationFilter === "inferred"
    ? COVERAGE_RELATION.inferred_by_module
    : relationFilter;
  const evidenceFilter = selected.evidence ?? "all";
  const planFilter = selected.plan ?? "all";

  const scopedItems = planFilter === "all"
    ? validation.workItems
    : validation.workItems.filter((entry) =>
        planFilter === "unassigned"
          ? entry.item.plan_id === null || entry.item.plan_id === undefined
          : entry.item.plan_id === planFilter);

  const filteredItems = scopedItems.filter((entry) => {
    if (relationToken !== "all" && entry.relation !== relationToken) return false;
    if (evidenceFilter === "verified" && !entry.verified) return false;
    if (evidenceFilter === "no_record" && entry.evidence !== EXECUTION_EVIDENCE.no_record) return false;
    return true;
  });

  const byRelation = (relation) => scopedItems.filter((entry) => entry.relation === relation).length;
  const scopedNoRecord = scopedItems.filter(
    (entry) => entry.evidence === EXECUTION_EVIDENCE.no_record,
  ).length;
  /* Deep links keep the current plan so the user never drops to the global view. */
  const metricHref = (seed) => formatLink("validation", {
    view: "coverage",
    view2: "work-items",
    plan: planFilter === "all" ? undefined : planFilter,
    ...seed,
  });

  const metrics = element(document, "div", "metrics metrics--clickable metrics--coverage");
  metrics.append(
    coverageMetric(document, {
      label: "直接覆盖",
      count: byRelation(COVERAGE_RELATION.direct),
      href: metricHref({ relation: "direct" }),
      title: "显式关联测试定义的工作项",
    }),
    coverageMetric(document, {
      label: "模块推断",
      count: byRelation(COVERAGE_RELATION.inferred_by_module),
      href: metricHref({ relation: "inferred" }),
      title: "仅按 module_id 推断候选定义的工作项",
    }),
    coverageMetric(document, {
      label: "无覆盖",
      count: byRelation(COVERAGE_RELATION.none),
      href: metricHref({ relation: "none" }),
      title: "需要验证但没有可关联定义的工作项",
    }),
    coverageMetric(document, {
      label: "无执行记录",
      count: scopedNoRecord,
      href: metricHref({ evidence: "no_record" }),
      title: "当前快照无执行记录的工作项",
    }),
  );
  /* A definition-level metric has no plan meaning, so it only appears on the
     global coverage view rather than misleading a plan-scoped read. */
  if (planFilter === "all") {
    metrics.append(coverageMetric(document, {
      label: "未关联模块定义",
      count: validation.unassignedTestCaseCount,
      href: formatLink("validation", { view: "definitions", module: "unassigned" }),
      title: "没有声明 module_id 的测试定义",
    }));
  }

  const planIds = [];
  let hasUnplanned = false;
  for (const entry of validation.workItems) {
    if (entry.item.type !== "task") continue;
    if (entry.item.plan_id === null || entry.item.plan_id === undefined) hasUnplanned = true;
    else if (!planIds.includes(entry.item.plan_id)) planIds.push(entry.item.plan_id);
  }
  planIds.sort();

  const controls = filterBar(document, [
    selectField(document, {
      id: "coverage-plan-filter",
      label: "计划",
      options: [
        ["all", "全部"],
        ...planIds.map((planId) => [planId, planId]),
        ...(hasUnplanned ? [["unassigned", "未关联"]] : []),
      ],
      value: planFilter,
      onChange: (value) => update({ plan: value, selected: null }),
    }),
    selectField(document, {
      id: "coverage-relation-filter",
      label: "覆盖关系",
      options: RELATION_OPTIONS,
      value: relationFilter,
      onChange: (value) => update({ relation: value, selected: null }),
    }),
    selectField(document, {
      id: "coverage-evidence-filter",
      label: "执行证据",
      options: EVIDENCE_OPTIONS,
      value: evidenceFilter,
      onChange: (value) => update({ evidence: value, selected: null }),
    }),
  ], {
    hint: null,
    result: `${filteredItems.length} / ${scopedItems.length} 条`,
  });

  const viewSwitch = segmented(document, {
    id: "coverage-view-switch",
    label: "覆盖视图",
    options: COVERAGE_VIEW_OPTIONS,
    value: view,
    onChange: (value) => update({ view2: value, selected: null }),
  });

  const note = element(document, "p", "coverage-note");
  note.append(infoHint(document, { title: COVERAGE_NOTE, testId: "coverage-note-hint" }));
  const children = [
    metrics,
    viewSwitch,
    controls,
    note,
  ];

  if (view === "modules") {
    const scopedByPlan = (workItems) => (planFilter === "all"
      ? workItems
      : workItems.filter((w) =>
          planFilter === "unassigned"
            ? w.item.plan_id === null || w.item.plan_id === undefined
            : w.item.plan_id === planFilter));
    const moduleRows = validation.modules.map((entry) => {
      const scoped = scopedByPlan(entry.workItems);
      if (planFilter !== "all" && scoped.length === 0) return null;
      const byRelation = (relation) => scoped.filter((w) => w.relation === relation).length;
      return {
        module: entry.module,
        workCount: scoped.length,
        direct: byRelation(COVERAGE_RELATION.direct),
        inferred: byRelation(COVERAGE_RELATION.inferred_by_module),
        none: byRelation(COVERAGE_RELATION.none),
        notApplicable: byRelation(COVERAGE_RELATION.not_applicable),
        testCount: entry.testCases.length,
        evidenceCount: scoped.filter((w) => w.evidence !== EXECUTION_EVIDENCE.no_record).length,
      };
    }).filter(Boolean);
    children.push(dataTable(document, {
      columns: [
        {
          label: "模块",
          width: "22%",
          className: "table__cell-summary",
          render: (entry) => entry.module.name ?? entry.module.id,
        },
        {
          label: "工作项数",
          width: "8%",
          className: "table__cell-num",
          render: (entry) => String(entry.workCount),
        },
        {
          label: "直接覆盖",
          width: "9%",
          className: "table__cell-num",
          render: (entry) => String(entry.direct),
        },
        {
          label: "模块推断",
          width: "9%",
          className: "table__cell-num",
          render: (entry) => String(entry.inferred),
        },
        {
          label: "无覆盖",
          width: "9%",
          className: "table__cell-num",
          render: (entry) => String(entry.none),
        },
        {
          label: "不适用",
          width: "9%",
          className: "table__cell-num",
          render: (entry) => String(entry.notApplicable),
        },
        {
          label: "验证定义数",
          width: "12%",
          className: "table__cell-num",
          render: (entry) => String(entry.testCount),
        },
        {
          label: "执行证据数",
          width: "12%",
          className: "table__cell-num",
          render: (entry) => String(entry.evidenceCount),
        },
      ],
      rows: moduleRows,
      rowKey: (entry) => entry.module.id,
      testId: "validation-coverage-module-table",
      emptyMessage: validation.modules.length
        ? "没有可展示的模块"
        : "当前提交没有模块记录",
      onSelect: null,
    }));
  } else {
    const workRows = filteredItems.map((entry) => ({
      entry,
      relation: entry.relation,
      source: entry.source,
    }));
    const coverageColumns = [];
    const nameCol = {
      label: "工作项名称",
      width: density === "compact" ? "24%" : "14%",
      className: "table__cell-summary",
      render: (row) => row.entry.item.summary ?? "—",
    };
    if (density === "compact") {
      /* ID moves into the secondary line under the name. */
      nameCol.render = (row, doc) => {
        const wrap = element(doc, "div", "work-summary");
        wrap.append(element(doc, "span", null, row.entry.item.summary ?? "—"));
        wrap.append(element(doc, "span", "work-summary__id mono", row.entry.item.id));
        return wrap;
      };
    }
    coverageColumns.push(nameCol);
    if (density !== "compact") {
      coverageColumns.push({
        label: "ID",
        width: "10%",
        className: "table__cell-id",
        render: (row, doc) => copyable(doc, row.entry.item.id),
      });
    }
    coverageColumns.push({
      label: "类型",
      width: density === "compact" ? "8%" : "6%",
      render: (row, doc) => row.entry.item.type === "task"
        ? badge(doc, "任务", "neutral")
        : badge(doc, "TODO", "neutral"),
    });
    /* 计划 and 关系来源 are low priority: they live in the Inspector, not as
       columns that would all start truncating at once. */
    if (density !== "compact") {
      coverageColumns.push({
        label: "所属计划",
        width: "12%",
        className: "table__cell-id",
        render: (row, doc) => row.entry.item.plan_id
          ? linkable(doc, {
              label: row.entry.item.plan_id,
              href: formatLink("plans", { selected: row.entry.item.plan_id }),
              className: "mono",
            })
          : "—",
      });
    }
    coverageColumns.push({
      label: "模块",
      width: density === "compact" ? "18%" : "12%",
      className: "table__cell-id",
      render: (row, doc) => row.entry.item.module_id
        ? linkable(doc, {
            label: row.entry.item.module_id,
            href: formatLink("architecture", { selected: row.entry.item.module_id }),
            className: "mono",
          })
        : "—",
    });
    coverageColumns.push({
      label: "覆盖关系",
      width: density === "compact" ? "15%" : "10%",
      render: (row, doc) => badge(
        doc,
        COVERAGE_RELATION_LABELS[row.relation] ?? row.relation,
        COVERAGE_RELATION_TONES[row.relation] ?? "neutral",
        relationTitle(row.relation),
      ),
    });
    if (density !== "compact") {
      coverageColumns.push({
        label: "关系来源",
        width: "12%",
        render: (row) => COVERAGE_SOURCE_LABELS[row.source] ?? row.source ?? "—",
      });
    }
    coverageColumns.push({
      label: "关联验证定义",
      width: density === "compact" ? "13%" : "9%",
      className: "table__cell-num",
      render: (row) => String(
        row.entry.directTestCases.length + row.entry.inferredTestCases.length,
      ),
    });
    coverageColumns.push({
      label: "执行证据",
      width: density === "compact" ? "12%" : "9%",
      render: (row, doc) => badge(
        doc,
        EXECUTION_EVIDENCE_LABELS[row.entry.evidence] ?? row.entry.evidence,
        EXECUTION_EVIDENCE_TONES[row.entry.evidence] ?? "neutral",
      ),
    });
    coverageColumns.push({
      label: "当前状态",
      width: density === "compact" ? "10%" : "6%",
      render: (row, doc) => statusBadge(doc, row.entry.item.status, row.entry.item.type),
    });
    children.push(dataTable(document, {
      columns: coverageColumns,
      rows: workRows,
      rowKey: (row) => row.entry.item.id,
      selectedKey: null,
      testId: "validation-coverage-table",
      emptyMessage: filteredItems.length ? "当前筛选下没有工作项" : "当前提交没有工作项记录",
      onSelect: null,
    }));
  }

  container.append(...children);
}


function relationTitle(relation) {
  switch (relation) {
    case COVERAGE_RELATION.direct: return "测试定义显式关联该工作项";
    case COVERAGE_RELATION.inferred_by_module: return "仅按 module_id 推断，非直接关联";
    case COVERAGE_RELATION.none: return "需要验证但没有可关联定义";
    case COVERAGE_RELATION.not_applicable: return "该工作项不适用验证";
    default: return undefined;
  }
}


export function renderValidation(
  container,
  {
    document = container.ownerDocument,
    payload = null,
    filters = {},
    onFiltersChange = () => {},
    navigator,
    formatLink,
    readStatus = "ready",
    meta = null,
    desktop = true,
    /* Core test definitions are carried by the overview stream (primary) or the
       committed definitions resource; the overview entries win on duplicate id. */
    definitions = null,
  } = {},
) {
  const view = ["definitions", "coverage"].includes(filters.view) ? filters.view : "definitions";
  const seen = new Set();
  const testCases = [
    ...records(payload?.test_cases),
    ...records(payload?.testCaseDefinitions),
    ...records(payload?.definitions?.test_cases),
    ...records(definitions?.test_cases),
  ].filter((testCase) => {
    if (!testCase || seen.has(testCase.id)) return false;
    seen.add(testCase.id);
    return true;
  }).map(normalizeTestCase);
  const modules = Array.isArray(payload?.modules) ? payload.modules : [];
  const todos = Array.isArray(payload?.todos) ? payload.todos : [];
  const tasks = Array.isArray(payload?.tasks) ? payload.tasks : [];
  const coverage = selectValidationCoverage({ modules, todos, tasks, test_cases: testCases });
  const link = formatLink ?? ((page, seed) => {
    const query = Object.entries(seed ?? {}).filter(([, value]) => value)
      .map(([key, value]) => `${key}=${encodeURIComponent(String(value))}`).join("&");
    return `#/${page}${query ? `?${query}` : ""}`;
  });

  const selected = {
    level: filters.level ?? "all",
    status: filters.status ?? "all",
    module: filters.module ?? "all",
    result: filters.result ?? "all",
    q: filters.q ?? "",
    view2: filters.view2 ?? "work-items",
    relation: filters.relation ?? "all",
    evidence: filters.evidence ?? "all",
    plan: filters.plan ?? "all",
    selected: filters.selected ?? null,
  };
  const update = (patch) => onFiltersChange({ ...selected, ...patch, view });

  const hasRecords = coverage.executionRecordCount > 0;
  const density = (document?.defaultView?.innerWidth ?? 1280) >= 1600 ? "wide" : "compact";
  const body = element(document, "div");
  body.append(
    segmented(document, {
      id: "validation-view-switch",
      label: "验证视图",
      options: VIEW_OPTIONS,
      value: view,
      onChange: (value) => onFiltersChange({ ...selected, view: value, selected: null }),
    }),
  );
  if (view === "coverage") {
    renderCoverage(body, { document, validation: coverage, selected, update, formatLink: link, density });
  } else {
    renderDefinitions(body, {
      document,
      testCases,
      coverage,
      selected,
      update,
      formatLink: link,
      readStatus,
      desktop,
      density,
    });
  }

  /* "无执行记录" is a quiet status in the header, never an orange warning
     banner: absence of records is not an error. */
  const headMeta = element(document, "p", "page__meta");
  headMeta.append(element(document, "span", null, `${coverage.testCaseCount} 个定义`));
  if (!hasRecords) {
    headMeta.append(element(document, "span", "badge badge--muted", "无执行记录"));
  }
  const children = [
    pageHead(document, "验证", { meta: headMeta }),
    body,
  ];
  if (readStatus === "stale") {
    children.push(staleBanner(document, "读取失败，显示已收到的数据。"));
  }
  container.replaceChildren(...children);
}
