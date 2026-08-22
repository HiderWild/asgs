import {
  badge,
  copyable,
  dataReadBadge,
  element,
  emptyState,
  fieldList,
  infoHint,
  linkable,
  metrics,
  pageHead,
  panel,
  staleBanner,
} from "../components.js";
import { notProvided } from "../format.js";
import { selectSnapshotEntityCounts } from "../selectors.js";


/**
 * The committed read model exposes one snapshot, not a history. This page shows
 * the verifiable facts of the current commit in a two-column layout and states
 * plainly which activity data the API does not provide — it never invents a
 * timeline. Every entity count is a link into the page that owns the entities.
 */
export function renderSnapshot(
  container,
  {
    document = container.ownerDocument,
    meta = null,
    readStatus = "ready",
    readAt = null,
    payload = null,
    navigator,
    formatLink = null,
    onRetry = null,
  } = {},
) {
  const stats = selectSnapshotEntityCounts(payload ?? {});
  const link = formatLink ?? ((page, seed) => {
    const query = Object.entries(seed ?? {}).filter(([, value]) => value)
      .map(([key, value]) => `${key}=${encodeURIComponent(String(value))}`).join("&");
    return `#/${page}${query ? `?${query}` : ""}`;
  });
  const timezone = (() => {
    try {
      return Intl.DateTimeFormat().resolvedOptions().timeZone ?? "";
    } catch {
      return "";
    }
  })();

  const readTimeNode = element(document, "span", "mono", readAt ? String(readAt) : "—");
  if (readAt) readTimeNode.setAttribute("title", `${readAt} ${timezone}`.trim());

  const commitSubjectNode = element(document, "span", null, meta?.commit_subject ?? "—");
  if (meta?.commit_subject) commitSubjectNode.setAttribute("title", meta.commit_subject);

  const identityBody = element(document, "div", "panel__body");
  identityBody.append(fieldList(document, [
    ["仓库", payload?.project_name ?? "—"],
    ["分支", meta?.branch ? copyable(document, meta.branch, { navigator }) : "—"],
    ["短 commit", meta?.commit_short_id ? copyable(document, meta.commit_short_id, { navigator }) : "—"],
    ["完整 commit", meta?.commit_id ? copyable(document, meta.commit_id, { navigator }) : "—"],
    ["commit message", commitSubjectNode],
    ["快照版本 (snapshotVersion)", meta?.commit_id ? copyable(document, meta.commit_id, { navigator }) : notProvided()],
  ]));

  const readBody = element(document, "div", "panel__body");
  /* The atomic-read explanation is a ⓘ tooltip, never a permanent parenthesis. */
  const warnings = element(document, "span", "field-inline");
  warnings.append(element(document, "span", null, "0"));
  warnings.append(infoHint(document, {
    title: "后端按整快照原子读取，解析失败即整体失败",
    testId: "snapshot-warning-info",
  }));
  readBody.append(fieldList(document, [
    ["数据状态", dataReadBadge(document, readStatus)],
    ["读取完成时间", readTimeNode],
    ["解析结果", readStatus === "error" ? "失败" : readStatus === "stale" ? "上次失败，显示已收到的数据" : "完整"],
    ["解析警告", warnings],
    ["ASGS 数据版本", meta?.asgs_version ?? "—"],
  ]));

  const entityLinks = [
    ["计划", stats.planCount, "plans", {}],
    ["工作项", stats.workItemCount, "work-items", { status: "all" }],
    ["TODO", stats.todoCount, "work-items", { type: "todo", status: "all" }],
    ["任务", stats.taskCount, "work-items", { type: "task", status: "all" }],
    ["模块", stats.moduleCount, "architecture", {}],
    ["业务流", stats.flowCount, "architecture", {}],
    ["关系", stats.relationCount, "architecture", {}],
    ["测试定义", stats.testCaseCount, "validation", { view: "definitions" }],
  ];
  const entityMetrics = element(document, "div", "metrics metrics--clickable");
  for (const [label, count, page, seed] of entityLinks) {
    const anchor = element(document, "a", "coverage-metric");
    anchor.href = link(page, seed);
    anchor.setAttribute("title", `查看 ${label}`);
    anchor.append(
      element(document, "span", "coverage-metric__value", String(count)),
      element(document, "span", "coverage-metric__label", label),
    );
    entityMetrics.append(anchor);
  }

  const capabilityBody = element(document, "div", "panel__body");
  /* One compact status row per capability — no repeated prose sentences. */
  capabilityBody.append(fieldList(document, [
    ["历史比较", badge(document, "不可用", "muted", "当前快照没有可比较的前序版本")],
    ["状态历史", badge(document, "不可用", "muted", "当前快照未包含状态历史")],
    ["测试执行记录", badge(document, "无记录", "muted", "当前快照未包含测试执行记录")],
  ]));

  const grid = element(document, "div", "snapshot-grid");
  grid.append(
    panel(document, { title: "快照身份", children: identityBody }),
    panel(document, { title: "读取信息", children: readBody }),
    panel(document, { title: "实体数量", children: entityMetrics }),
    panel(document, { title: "能力状态", children: capabilityBody }),
  );

  container.replaceChildren(
    pageHead(document, "快照", { meta: "当前提交的可验证事实" }),
    ...(readStatus === "stale" ? [staleBanner(document, "读取失败，显示已收到的数据。", onRetry)] : []),
    ...(readStatus === "error" && !payload
      ? [emptyState(document, "当前快照读取失败。", "error")]
      : []),
    grid,
  );
}
