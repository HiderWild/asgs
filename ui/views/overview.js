import {
  dataReadBadge,
  element,
  infoHint,
  linkable,
  pageHead,
  progressBar,
  staleBanner,
  statusBadge,
} from "../components.js";
import { percentLabel } from "../format.js";
import {
  selectActivePlan,
  selectAttentionSummary,
  selectCurrentWorkSummary,
  selectPlanProgress,
  selectRiskQueue,
  selectSnapshotEntityCounts,
  selectValidationCoverage,
  selectWorkStatusDistribution,
} from "../selectors.js";


/**
 * Overview is a governance dashboard, not a vertical stack of page cards. It
 * aggregates conclusions from one snapshot (the overview payload), exposes risk,
 * and drills down into the work / validation / snapshot pages. Full commit
 * identity lives on the snapshot page; complete work lists live on the
 * work-items page; complete definitions live on the validation page.
 */

const WARNING_NOTE = "0（后端按整快照原子读取，解析失败即整体失败）";

const ISSUE_TONES = Object.freeze({
  blocked: "danger",
  high_not_started: "danger",
  done_unverified: "warn",
  uncovered: "warn",
  unassigned_plan: "muted",
  unassigned_module: "muted",
});


function defaultLink(page, seed = {}) {
  const query = Object.entries(seed)
    .filter(([, value]) => value)
    .map(([key, value]) => `${key}=${encodeURIComponent(String(value))}`)
    .join("&");
  return `#/${page}${query ? `?${query}` : ""}`;
}


function cardHead(document, title, count, linkOpts = null, hint = null) {
  const head = element(document, "div", "card__head");
  head.append(element(document, "h2", "card__title", title));
  /* Rules belong behind a ⓘ, never as a permanent paragraph on the card. */
  if (hint) head.append(infoHint(document, { title: hint, testId: `${title}-info` }));
  if (count !== null && count !== undefined) {
    head.append(element(document, "span", "card__count", String(count)));
  }
  if (linkOpts) {
    head.append(linkable(document, { label: linkOpts.label, href: linkOpts.href }));
  }
  return head;
}


function pair(document, left, right, leftSpan, rightSpan) {
  const row = element(document, "div", "dashboard__row");
  left.classList.add(`dashboard__span-${leftSpan}`);
  right.classList.add(`dashboard__span-${rightSpan}`);
  row.append(left, right);
  return row;
}


/* ---------- A. 快照状态条 ---------- */

function snapshotBar(document, { readStatus, meta, readAt, link }) {
  const bar = element(document, "div", "snapshot-bar");
  bar.dataset.testid = "snapshot-bar";
  bar.append(
    dataReadBadge(document, readStatus),
    element(document, "span", "mono", meta?.commit_short_id ?? "—"),
    element(document, "span", "snapshot-bar__time", readAt ? `${readAt} 读取完成` : "尚未读取"),
  );
  const warnings = element(document, "span", "snapshot-bar__warnings", "0 个解析告警");
  warnings.setAttribute("title", WARNING_NOTE);
  bar.append(warnings);
  bar.append(element(document, "span", "snapshot-bar__spacer"));
  bar.append(linkable(document, { label: "查看快照", href: link("snapshot") }));
  return bar;
}


/* ---------- B. KPI 卡片 ---------- */

function kpi(document, { label, value, sub, title, href, testId }) {
  const card = element(document, "a", "kpi");
  card.href = href;
  card.dataset.testid = testId;
  if (title) card.setAttribute("title", title);
  card.append(
    element(document, "span", "kpi__label", label),
    element(document, "span", "kpi__value", value),
    element(document, "span", "kpi__sub", sub),
  );
  return card;
}


function kpiRow(document, { attention, planProgress, validation, currentWork, link }) {
  const directRatio = validation.totalWorkCount > 0
    ? validation.directCoveredWorkCount / validation.totalWorkCount
    : 0;

  const row = element(document, "div", "dashboard__kpis");
  row.append(
    kpi(document, {
      label: "风险工作项",
      value: String(attention.riskCount),
      sub: `风险发现 ${attention.findings} · 阻塞 ${attention.blocked} · 高优未开始 ${attention.highPriorityNotStarted}`,
      title: "风险工作项按实体去重；同一工作项命中的每个风险规则计为一条风险发现。",
      href: link("overview", { focus: "attention" }),
      testId: "kpi-attention",
    }),
    kpi(document, {
      label: "计划进度",
      value: planProgress.total > 0 ? `${planProgress.done} / ${planProgress.total}` : "—",
      sub: planProgress.total > 0
        ? `${percentLabel(planProgress.ratio)} 已完成 · 计划内任务`
        : "暂无计划内任务",
      href: link("plans"),
      testId: "kpi-plan-progress",
    }),
    kpi(document, {
      label: "验证覆盖",
      value: validation.totalWorkCount > 0
        ? `${validation.directCoveredWorkCount} / ${validation.totalWorkCount}`
        : "—",
      sub: `直接覆盖 ${percentLabel(directRatio)} · 模块推断 ${validation.inferredCoveredWorkCount}`,
      title: "直接覆盖仅统计显式关联测试定义的工作项；模块推断单独列出，不计入直接覆盖率。",
      href: link("validation", { view: "coverage" }),
      testId: "kpi-validation",
    }),
    kpi(document, {
      /* The number is the unfinished set, so it is named by what it is. */
      label: "待办工作",
      value: String(currentWork.total),
      sub: `进行中 ${currentWork.inProgress} · 尚未开始 ${currentWork.notStarted} · 阻塞 ${currentWork.blocked}`,
      title: "进行中合并了活跃状态；总数等于各子项之和。",
      href: link("work-items", { status: "open" }),
      testId: "kpi-current-work",
    }),
  );
  return row;
}


/* ---------- C. 工作项状态分布 ---------- */

function statusDistribution(document, { distribution, link, hasData }) {
  const section = element(document, "section", "card");
  section.dataset.testid = "status-distribution";
  section.append(cardHead(document, "工作项状态", distribution.total, {
    label: "查看工作项",
    href: link("work-items", { status: "open" }),
  }));
  if (!distribution.total && !hasData) {
    section.append(element(document, "p", "card__empty", "正在读取工作项…"));
    return section;
  }

  const summaryText = `共 ${distribution.total} 个工作项：`
    + distribution.buckets
      .filter((bucket) => bucket.count > 0)
      .map((bucket) => `${bucket.label} ${bucket.count}（${Math.round(bucket.ratio * 100)}%）`)
      .join("、");
  const bar = element(document, "div", "statusbar");
  /* role="group" keeps the per-segment links in the accessibility tree. */
  bar.setAttribute("role", "group");
  bar.setAttribute("aria-label", summaryText);
  for (const bucket of distribution.buckets) {
    if (bucket.count === 0) continue;
    const seg = element(document, "a", `statusbar__seg statusbar__seg--${bucket.status}`);
    seg.href = link("work-items", { status: bucket.filter });
    seg.style.width = `${Math.round(bucket.ratio * 100)}%`;
    seg.setAttribute(
      "title",
      `${bucket.label} ${bucket.count}（${Math.round(bucket.ratio * 100)}%）`,
    );
    seg.append(element(document, "span", "sr-only", `${bucket.label} ${bucket.count}`));
    bar.append(seg);
  }
  if (distribution.total === 0) {
    bar.append(element(document, "span", "statusbar__empty", "当前提交没有工作项。"));
  }

  const legend = element(document, "div", "status-legend");
  for (const bucket of distribution.buckets) {
    const row = element(document, "a", "status-legend__row");
    if (bucket.count === 0) row.classList.add("status-legend__row--zero");
    row.href = link("work-items", { status: bucket.filter });
    row.setAttribute("title", `筛选：${bucket.label}`);
    const swatch = element(document, "span", `status-legend__swatch statusbar__seg--${bucket.status}`);
    swatch.setAttribute("aria-hidden", "true");
    row.append(
      swatch,
      element(document, "span", "status-legend__label", bucket.label),
      element(document, "span", "status-legend__count", String(bucket.count)),
      element(document, "span", "status-legend__ratio", percentLabel(bucket.ratio)),
    );
    legend.append(row);
  }

  section.append(bar, legend);
  return section;
}


/* ---------- D. 当前计划双进度 ---------- */

function activePlanCard(document, { activePlan, link }) {
  const section = element(document, "section", "card");
  section.dataset.testid = "active-plan";
  if (!activePlan) {
    section.append(cardHead(document, "当前计划", null, {
      label: "查看计划",
      href: link("plans", { status: "active" }),
    }));
    section.append(element(document, "p", "card__empty", "当前没有活跃计划。"));
    return section;
  }
  const { plan, total, done, blocked, verified, directCovered, gapPoints } = activePlan;
  section.append(cardHead(document, "当前计划", null, {
    label: "计划详情",
    href: link("plans", { selected: plan.id }),
  }));
  const body = element(document, "div", "plan-progress");
  const title = element(document, "div", "plan-progress__title");
  title.append(
    element(document, "span", "plan-progress__name", plan.summary ?? plan.id),
    element(document, "span", "plan-progress__id mono", plan.id),
    statusBadge(document, plan.status, "plan"),
  );
  body.append(title);
  body.append(
    progressBar(document, { done, total, label: "工作完成", tone: "accent", showPercent: true }),
    progressBar(document, { done: directCovered, total, label: "直接覆盖", tone: "info", showPercent: true }),
  );
  const meta = element(document, "div", "plan-progress__meta");
  meta.append(element(document, "span", "plan-progress__blocked", `阻塞 ${blocked}`));
  if (total > 0 && gapPoints > 0) {
    meta.append(
      element(document, "span", "plan-progress__gap", `工作完成领先直接覆盖 ${gapPoints} 个百分点。`),
    );
  } else if (total > 0 && gapPoints === 0) {
    meta.append(element(document, "span", "plan-progress__gap", "工作完成与直接覆盖持平。"));
  }
  body.append(meta);
  section.append(body);
  return section;
}


/* ---------- E. 统一需要关注队列 ---------- */

function riskRow(document, entry, link) {
  const item = entry.item;
  const li = element(document, "li", "risk-row");
  li.dataset.testid = "risk-row";
  const main = element(document, "a", "risk-row__main");
  main.href = link("work-items", { selected: item.id });
  /* The natural-language summary is the first thing the eye reads; the machine
     ID is a quiet secondary line under it, not the leading visual. */
  const text = element(document, "span", "risk-row__text");
  text.append(
    element(document, "span", "risk-row__summary", item.summary ?? "—"),
    element(document, "span", "risk-row__id mono", item.id),
  );
  if (item.summary) main.setAttribute("title", item.summary);
  main.append(text);
  const tags = element(document, "span", "risk-row__tags");
  for (const issue of entry.issues) {
    const tone = ISSUE_TONES[issue.key] ?? "warn";
    const tag = element(document, "a", `badge badge--${tone} risk-row__tag`, issue.label);
    tag.href = issue.filter(link);
    tag.setAttribute("title", `筛选：${issue.label}`);
    tags.append(tag);
  }
  li.append(main, tags);
  return li;
}


function attentionQueue(document, { risk, link, hasData, focus }) {
  const section = element(document, "section", "card attention");
  section.dataset.testid = "attention-queue";
  if (focus === "attention") section.setAttribute("data-attention-queue", "");
  section.append(cardHead(document, "需要关注", risk.total, {
    label: "查看全部",
    href: link("work-items"),
  }));
  if (!risk.rows.length) {
    section.append(
      element(document, "p", "card__empty", hasData ? "没有可判定的风险项。" : "正在读取工作项…"),
    );
    return section;
  }
  const list = element(document, "ul", "risk-list");
  for (const entry of risk.rows.slice(0, 5)) list.append(riskRow(document, entry, link));
  section.append(list);
  if (risk.total > 5) {
    const more = element(document, "div", "card__more");
    more.append(
      linkable(document, { label: `查看全部 ${risk.total} 条风险项`, href: link("work-items") }),
    );
    section.append(more);
  }
  return section;
}


/* ---------- F. 验证健康度 ---------- */

function ring(document, { ratio, center, centerLabel }) {
  const wrap = element(document, "div", "ring");
  const R = 40;
  const CIRCUMFERENCE = 2 * Math.PI * R;
  const offset = CIRCUMFERENCE * (1 - ratio);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 100 100");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", `${center} 个工作项有验证覆盖`);
  const circle = (extra) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    node.setAttribute("cx", "50");
    node.setAttribute("cy", "50");
    node.setAttribute("r", String(R));
    node.setAttribute("fill", "none");
    node.setAttribute("stroke-width", "10");
    for (const [key, value] of Object.entries(extra)) node.setAttribute(key, String(value));
    return node;
  };
  svg.append(
    circle({ stroke: "var(--neutral-wash)" }),
    circle({
      stroke: "var(--accent)",
      "stroke-linecap": "round",
      transform: "rotate(-90 50 50)",
      "stroke-dasharray": String(CIRCUMFERENCE),
      "stroke-dashoffset": String(offset),
    }),
  );
  const label = element(document, "div", "ring__label");
  label.append(
    element(document, "span", "ring__value", center),
    element(document, "span", "ring__caption", centerLabel),
  );
  wrap.append(svg, label);
  return wrap;
}


function healthFact(document, label, value) {
  const line = element(document, "div", "health__fact");
  line.append(
    element(document, "span", "health__fact-label", label),
    element(document, "span", "health__fact-value", value),
  );
  return line;
}


function validationHealth(document, { validation, link }) {
  const section = element(document, "section", "card");
  section.dataset.testid = "validation-health";
  section.append(cardHead(document, "验证健康度", null, {
    label: "查看覆盖",
    href: link("validation", { view: "coverage" }),
  }, "直接覆盖只统计显式关联的测试定义；模块推断不计入直接覆盖率，也不判定通过率。"));
  const total = validation.totalWorkCount;
  const ratio = total > 0 ? validation.directCoveredWorkCount / total : 0;
  const body = element(document, "div", "health");
  body.append(
    ring(document, {
      ratio,
      center: `${validation.directCoveredWorkCount} / ${total}`,
      centerLabel: "工作项有直接覆盖",
    }),
  );
  const facts = element(document, "div", "health__facts");
  facts.append(
    healthFact(document, "直接覆盖", `${validation.directCoveredWorkCount} / ${total}`),
    healthFact(document, "模块推断", `${validation.inferredCoveredWorkCount} / ${total}`),
    healthFact(document, "无覆盖", `${validation.noneWorkCount} / ${total}`),
    healthFact(document, "验证定义", String(validation.testCaseCount)),
    healthFact(document, "执行记录", String(validation.executionRecordCount)),
  );
  body.append(facts);
  section.append(body);
  return section;
}


/* ---------- G. 数据完整性 ---------- */

function completenessLine(document, { counts, link }) {
  const anchor = element(document, "a", "card card--compact completeness");
  anchor.href = link("snapshot");
  anchor.dataset.testid = "completeness";
  anchor.setAttribute("title", "查看快照页面的实体明细");
  anchor.append(
    element(document, "span", "card__title", "数据完整性"),
    element(
      document,
      "p",
      "card__line",
      `${counts.planCount} 个计划 · ${counts.workItemCount} 个工作项 · `
        + `${counts.moduleCount} 个模块 · ${counts.relationCount} 条关系 · `
        + `${counts.testCaseCount} 个验证定义 · 0 个解析告警`,
    ),
  );
  return anchor;
}


/* ---------- 入口 ---------- */

export function renderOverview(
  container,
  payload,
  {
    document = container.ownerDocument,
    formatLink,
    readStatus = "ready",
    readAt = null,
    meta = null,
    filters = {},
  } = {},
) {
  const link = formatLink ?? defaultLink;
  const source = payload ?? {};
  const counts = selectSnapshotEntityCounts(source);
  const validation = selectValidationCoverage(source);
  const risk = selectRiskQueue(source, validation);
  const attention = selectAttentionSummary(source, validation);
  const distribution = selectWorkStatusDistribution(source);
  const currentWork = selectCurrentWorkSummary(source);
  const planProgress = selectPlanProgress(source);
  const activePlan = selectActivePlan(source, validation);
  const hasData = ["ready", "empty", "stale", "refreshing"].includes(readStatus);

  const dashboard = element(document, "div", "dashboard");
  const completeness = completenessLine(document, { counts, link });
  completeness.classList.add("dashboard__span-12");
  dashboard.append(
    snapshotBar(document, { readStatus, meta, readAt, link }),
    kpiRow(document, { attention, planProgress, validation, currentWork, link }),
    /* Desktop spans: 需要关注 7 + 验证健康度 5, then 工作项状态 5 + 当前计划 7.
       No "本次提交变化" card: with no prior snapshot there is nothing to compare,
       and a permanently-empty card would only repeat a state already implied. */
    pair(
      document,
      attentionQueue(document, { risk, link, hasData, focus: filters.focus }),
      validationHealth(document, { validation, link }),
      7,
      5,
    ),
    pair(
      document,
      statusDistribution(document, { distribution, link, hasData }),
      activePlanCard(document, { activePlan, link }),
      5,
      7,
    ),
    completeness,
  );

  container.replaceChildren(
    pageHead(document, "概览", { meta: source.project_name ?? undefined }),
    ...(readStatus === "stale" ? [staleBanner(document, "读取失败，显示已收到的数据。")] : []),
    dashboard,
  );

  if (filters.focus === "attention") {
    queueMicrotask(() => {
      const target = container.querySelector("[data-attention-queue]");
      if (target && typeof target.scrollIntoView === "function") target.scrollIntoView();
    });
  }
}
