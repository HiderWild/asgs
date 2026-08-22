/**
 * Shared workbench primitives.
 *
 * Every page composes these, so density, truncation, status labelling and the
 * detail-drawer behaviour stay identical everywhere. Status labels resolve
 * through the unified state model in `./status.js` — never through a flat map.
 */

import {
  statusLabel as resolveStatusLabel,
  statusMeta,
  statusTone as resolveStatusTone,
  dataReadLabel,
  dataReadTone,
} from "./status.js";

export function element(document, tagName, className, text) {
  const node = document.createElement(tagName);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

/** A dash placeholder keeps empty machine values visually quiet. */
export function displayValue(value, fallback = "—") {
  if (value === null || value === undefined || value === "") return fallback;
  return String(value);
}

const PRIORITY_LABELS = Object.freeze({
  critical: "紧急",
  high: "高",
  medium: "中",
  low: "低",
});

const PRIORITY_TONES = Object.freeze({
  critical: "danger",
  high: "warn",
  medium: "info",
  low: "muted",
});

/**
 * Label a status through its record-type lifecycle. `recordType` is optional
 * for callers that already know it; without it the work-item union is used.
 */
export function statusLabel(status, recordType = null) {
  return resolveStatusLabel(status, recordType);
}

export function statusTone(status, recordType = null) {
  return resolveStatusTone(status, recordType);
}

export function priorityLabel(priority) {
  const key = String(priority ?? "");
  return PRIORITY_LABELS[key] ?? (key || "—");
}

/**
 * Status is always rendered as a text label; the tone only reinforces it, so the
 * badge never depends on colour alone.
 */
export function badge(document, text, tone = "neutral", title) {
  const node = element(document, "span", `badge${tone === "neutral" ? "" : ` badge--${tone}`}`, text);
  if (title) node.setAttribute("title", title);
  return node;
}

export function statusBadge(document, status, recordType = null) {
  const key = String(status ?? "");
  const meta = statusMeta(key, recordType);
  return badge(document, meta.label, meta.tone, key || undefined);
}

export function priorityBadge(document, priority) {
  const key = String(priority ?? "");
  if (!key) return element(document, "span", "table__cell-muted", "—");
  return badge(document, priorityLabel(key), PRIORITY_TONES[key] ?? "neutral", key);
}

/** A badge for the data-read state of a snapshot/resource. */
export function dataReadBadge(document, readStatus) {
  return badge(document, dataReadLabel(readStatus), dataReadTone(readStatus), readStatus || undefined);
}

/** A small inline chip for a data-quality issue (missing relation, etc.). */
export function qualityFlag(document, { label, tone = "warn", title }) {
  const node = badge(document, label, tone, title);
  node.classList.add("quality-flag");
  return node;
}

/** A mono value with a hover-revealed copy button. */
export function copyable(document, value, { mono = true, navigator: nav, onCopy } = {}) {
  const wrap = element(document, "span", "copyable");
  const text = element(document, "span", `copyable__text${mono ? " mono" : ""}`, displayValue(value));
  if (value) text.setAttribute("title", String(value));
  wrap.append(text);
  if (!value) return wrap;
  const button = element(document, "button", "copyable__button", "⧉");
  button.type = "button";
  button.setAttribute("aria-label", `复制 ${value}`);
  button.setAttribute("title", "复制");
  button.addEventListener("click", async (event) => {
    event.stopPropagation();
    const clipboard = (nav ?? globalThis.navigator)?.clipboard;
    try {
      if (!clipboard?.writeText) throw new Error("clipboard unavailable");
      await clipboard.writeText(String(value));
      onCopy?.(`已复制 ${value}`);
    } catch {
      onCopy?.("无法复制，请手动选择内容。");
    }
  });
  wrap.append(button);
  return wrap;
}

/** An in-page link that keeps the current project/workspace context. */
export function linkable(document, { label, href, title, tone = "accent", className = "" }) {
  const anchor = element(document, "a", `linkable${tone === "accent" ? "" : ` linkable--${tone}`}${className ? ` ${className}` : ""}`, label);
  if (href) anchor.href = href;
  if (title) anchor.setAttribute("title", title);
  return anchor;
}

export function pageHead(document, title, { meta, actions = [] } = {}) {
  const head = element(document, "div", "page__head");
  head.append(element(document, "h1", "page__title", title));
  if (meta) {
    /* meta may be a string or a composed node (e.g. text + status badge). */
    if (typeof meta === "string") head.append(element(document, "p", "page__meta", meta));
    else head.append(meta);
  }
  if (actions.length) {
    const group = element(document, "div", "page__head-actions");
    group.append(...actions);
    head.append(group);
  }
  return head;
}

/**
 * One compact filter row. `fields` are the primary filters (left); `right`
 * holds secondary controls that sit flush against the result count after the
 * spacer, so filters, type controls and search/sort never share visual weight.
 */
export function filterBar(document, fields, {
  result,
  extra = [],
  right = [],
  hint = null,
  clearAll = null,
} = {}) {
  const bar = element(document, "div", "filterbar");
  for (const field of fields) {
    if (!field) continue;
    bar.append(field);
  }
  bar.append(...extra);
  if (hint) bar.append(element(document, "span", "filterbar__hint", hint));
  if (clearAll) bar.append(clearAll);
  bar.append(element(document, "span", "filterbar__spacer"));
  for (const field of right) {
    if (!field) continue;
    bar.append(field);
  }
  if (result) bar.append(element(document, "span", "filterbar__result", result));
  return bar;
}

/**
 * A compact row of active-filter chips, each removable individually. Never
 * renders when no filter is active, so an empty toolbar stays empty.
 */
export function filterChips(document, { chips, onClearAll, clearAllLabel = "清除全部" }) {
  const active = chips.filter((chip) => chip.active);
  if (!active.length) return null;
  const row = element(document, "div", "filterbar__chips");
  row.setAttribute("aria-label", "激活的筛选条件");
  for (const chip of active) {
    const tag = element(document, "span", "filter-chip");
    tag.dataset.testid = chip.testId ?? "filter-chip";
    tag.append(element(document, "span", "filter-chip__label", chip.label));
    if (chip.value !== null && chip.value !== undefined) {
      tag.append(element(document, "span", "filter-chip__value", String(chip.value)));
    }
    if (chip.onClear) {
      const clear = element(document, "button", "filter-chip__clear", "✕");
      clear.type = "button";
      clear.setAttribute("aria-label", `清除筛选：${chip.label}`);
      clear.setAttribute("title", `清除筛选：${chip.label}`);
      clear.addEventListener("click", chip.onClear);
      tag.append(clear);
    }
    row.append(tag);
  }
  if (onClearAll) {
    const clearAll = element(document, "button", "button button--quiet filter-chip__clear-all", clearAllLabel);
    clearAll.type = "button";
    clearAll.addEventListener("click", onClearAll);
    row.append(clearAll);
  }
  return row;
}

/** A single button that clears every active filter on the page. */
export function clearFiltersButton(document, { label = "清除筛选", onClick, disabled = false }) {
  const button = element(document, "button", "button button--quiet", label);
  button.type = "button";
  button.dataset.testid = "clear-filters";
  button.disabled = disabled;
  button.addEventListener("click", onClick);
  return button;
}

export function selectField(document, { id, label, options, value, onChange, disabled = false, disabledReason = null, width = null }) {
  const wrap = element(document, "div", "filterbar__field");
  const labelNode = element(document, "label", null, label);
  labelNode.setAttribute("for", id);
  const select = element(document, "select");
  select.id = id;
  select.dataset.testid = id;
  select.disabled = disabled;
  /* Fixed-width filters never stretch to fill the toolbar row. */
  if (width) select.style.width = `${width}px`;
  if (disabled && disabledReason) {
    select.setAttribute("title", disabledReason);
    wrap.setAttribute("title", disabledReason);
  }
  for (const [optionValue, optionLabel] of options) {
    const option = element(document, "option", null, optionLabel);
    option.value = optionValue;
    select.append(option);
  }
  select.value = value;
  if (!disabled) select.addEventListener("change", () => onChange(select.value));
  wrap.append(labelNode, select);
  return wrap;
}

export function searchField(document, { id, value, placeholder = "搜索…", onInput }) {
  const wrap = element(document, "div", "filterbar__field filterbar__search");
  const input = element(document, "input");
  input.id = id;
  input.dataset.testid = id;
  input.type = "search";
  input.value = value ?? "";
  input.placeholder = placeholder;
  input.setAttribute("aria-label", placeholder);
  input.addEventListener("input", () => onInput(input.value));
  wrap.append(input);
  return wrap;
}

export function segmented(document, {
  id,
  options,
  value,
  onChange,
  label,
  disabledTitle = "当前快照未声明该关系",
  optionTestId = null,
}) {
  const group = element(document, "div", "segmented");
  group.id = id;
  group.dataset.testid = id;
  group.setAttribute("role", "group");
  if (label) group.setAttribute("aria-label", label);
  for (const [optionValue, optionLabel, disabled = false] of options) {
    const button = element(document, "button", "segmented__option", optionLabel);
    button.type = "button";
    button.dataset.value = optionValue;
    if (typeof optionTestId === "function") button.dataset.testid = optionTestId(optionValue);
    button.setAttribute("aria-pressed", String(optionValue === value));
    if (disabled) {
      button.disabled = true;
      button.setAttribute("title", disabledTitle);
    } else {
      button.addEventListener("click", () => {
        if (optionValue !== value) onChange(optionValue);
      });
    }
    group.append(button);
  }
  return group;
}

/**
 * Second-level tabs for the "工作" domain. Links carry their own hrefs so deep
 * links and refresh-restore work without JavaScript state.
 */
export function workTabBar(document, { tabs, active, contextProject, contextWorkspace, formatRoute }) {
  const bar = element(document, "nav", "work-tabs");
  bar.setAttribute("aria-label", "工作域");
  for (const [page, label, count] of tabs) {
    const link = element(document, "a", "work-tab", label);
    link.href = formatRoute
      ? formatRoute({ page, projectId: contextProject, workspaceId: contextWorkspace })
      : `#/${page}`;
    link.dataset.page = page;
    if (page === active) link.setAttribute("aria-current", "page");
    if (count !== undefined) link.append(element(document, "span", "work-tab__count", String(count)));
    bar.append(link);
  }
  return bar;
}

/**
 * A compact table. Cells truncate to a single line and expose the full value as
 * a hover title; the detail drawer carries anything longer. The header is sticky.
 */
export function dataTable(document, {
  columns,
  rows,
  rowKey,
  selectedKey = null,
  onSelect,
  emptyMessage = "没有符合条件的记录",
  testId,
  sort = null,
  onSort = null,
}) {
  const wrap = element(document, "div", "table-wrap");
  if (testId) wrap.dataset.testid = testId;
  if (!rows.length) {
    wrap.append(emptyState(document, emptyMessage));
    return wrap;
  }
  const table = element(document, "table", "table");
  const head = element(document, "thead");
  const headRow = element(document, "tr");
  for (const column of columns) {
    const cell = element(document, "th", null, column.label);
    cell.setAttribute("scope", "col");
    if (column.width) cell.style.width = column.width;
    if (column.hint) cell.setAttribute("title", column.hint);
    if (column.sortable && sort && onSort) {
      const active = sort.key === column.sortKey;
      cell.setAttribute("aria-sort", active
        ? (sort.dir === "asc" ? "ascending" : "descending")
        : "none");
      cell.classList.add("table__th-sortable");
      const sortButton = element(document, "button", "table__th-sort", active
        ? (sort.dir === "asc" ? "▲" : "▼")
        : "⇅");
      sortButton.type = "button";
      sortButton.setAttribute("aria-label", `按${column.label}排序`);
      sortButton.addEventListener("click", () => onSort(column.sortKey));
      cell.replaceChildren();
      cell.append(column.label, sortButton);
    }
    headRow.append(cell);
  }
  head.append(headRow);
  const body = element(document, "tbody");
  for (const row of rows) {
    const key = rowKey(row);
    const tr = element(document, "tr");
    tr.dataset.rowKey = key;
    tr.dataset.testid = "data-row";
    tr.setAttribute("tabindex", "0");
    tr.setAttribute("aria-selected", String(key === selectedKey));
    for (const column of columns) {
      const td = element(document, "td", column.className);
      const content = column.render(row, document);
      if (content === null || content === undefined) td.textContent = "—";
      else if (typeof content === "string") {
        td.textContent = content;
        if (content !== "—") td.setAttribute("title", content);
      } else td.append(content);
      tr.append(td);
    }
    const select = () => onSelect?.(key === selectedKey ? null : key);
    tr.addEventListener("click", select);
    tr.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault?.();
        select();
      }
    });
    body.append(tr);
  }
  table.append(head, body);
  wrap.append(table);
  return wrap;
}

export function emptyState(document, message, tone = null) {
  const node = element(document, "div", `state${tone ? ` state--${tone}` : ""}`);
  node.dataset.testid = "state";
  node.append(element(document, "span", null, message));
  return node;
}

/** A skeleton placeholder used while a first read has no data yet. */
export function skeleton(document, { rows = 4, testId = "skeleton" } = {}) {
  const node = element(document, "div", "skeleton");
  node.dataset.testid = testId;
  for (let index = 0; index < rows; index += 1) {
    const rowNode = element(document, "span", "skeleton__row");
    rowNode.style.width = `${88 - index * 9}%`;
    node.append(rowNode);
  }
  node.setAttribute("aria-hidden", "true");
  return node;
}

export function loadingState(document, message = "正在读取…") {
  const node = element(document, "div", "state");
  node.dataset.testid = "state-loading";
  node.append(element(document, "span", null, message));
  return node;
}

/** Marks data as partial while a snapshot is still being assembled. */
export function partialBanner(document, message) {
  const node = element(document, "div", "partial");
  node.dataset.testid = "partial";
  node.append(
    element(document, "span", "partial__dot", "●"),
    element(document, "span", null, message),
  );
  return node;
}

/** Warns that the latest read failed while the previous snapshot is still shown. */
export function staleBanner(document, message, onRetry) {
  const node = element(document, "div", "state state--stale");
  node.dataset.testid = "state-stale";
  node.append(
    element(document, "span", "state__label", "上次读取失败"),
    element(document, "span", null, message),
  );
  if (onRetry) {
    const retry = element(document, "button", "button", "重试");
    retry.type = "button";
    retry.addEventListener("click", onRetry);
    node.append(retry);
  }
  return node;
}

/**
 * Shown when the selected worktree's branch or directory has been moved or
 * deleted. The page renders this instead of issuing any snapshot/stream load.
 */
export function missingWorktreeState(document) {
  const node = element(document, "div", "state state--missing");
  node.dataset.testid = "state-missing-worktree";
  node.append(
    element(document, "span", "state__label", "工作树已移动或删除"),
    element(document, "span", null, "您选择的工作树分支已被移动或删除"),
  );
  return node;
}

export function errorState(document, message, onRetry, detail = null) {
  const node = element(document, "div", "state state--error");
  node.dataset.testid = "state-error";
  node.append(element(document, "span", "state__label", "加载失败"), element(document, "span", null, message));
  if (detail) {
    const detailNode = element(document, "details", "state__detail");
    detailNode.append(element(document, "summary", null, "错误详情"));
    detailNode.append(element(document, "pre", "state__detail-body", detail));
    node.append(detailNode);
  }
  if (onRetry) {
    const retry = element(document, "button", "button", "重试");
    retry.type = "button";
    retry.addEventListener("click", onRetry);
    node.append(retry);
  }
  return node;
}

/** A translucent scrim behind the drawer so the table is never silently hidden. */
export function scrim(document, { onClick, label = "关闭详情" } = {}) {
  const node = element(document, "div", "scrim");
  node.dataset.testid = "drawer-scrim";
  node.setAttribute("aria-hidden", "true");
  node.addEventListener("click", onClick);
  return node;
}

/** A right-side drawer. The list keeps its filters and scroll position behind it. */
export function drawer(document, {
  title,
  subtitle,
  sections,
  onClose,
  testId = "detail-drawer",
  prev = null,
  next = null,
  onPrev = null,
  onNext = null,
  onCopy,
  navigator: nav,
}) {
  const panel = element(document, "aside", "drawer");
  panel.dataset.testid = testId;
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-modal", "false");
  panel.setAttribute("aria-label", title);
  const head = element(document, "div", "drawer__head");
  const titles = element(document, "div", "drawer__titles");
  titles.append(element(document, "h2", "drawer__title", title));
  if (subtitle) titles.append(element(document, "p", "drawer__id mono", subtitle));
  const pager = element(document, "div", "drawer__pager");
  if (prev) {
    const prevButton = element(document, "button", "button button--icon", "↑");
    prevButton.type = "button";
    prevButton.dataset.testid = "drawer-prev";
    prevButton.setAttribute("aria-label", `上一条：${prev}`);
    prevButton.title = `上一条：${prev}`;
    prevButton.addEventListener("click", onPrev);
    pager.append(prevButton);
  }
  if (next) {
    const nextButton = element(document, "button", "button button--icon", "↓");
    nextButton.type = "button";
    nextButton.dataset.testid = "drawer-next";
    nextButton.setAttribute("aria-label", `下一条：${next}`);
    nextButton.title = `下一条：${next}`;
    nextButton.addEventListener("click", onNext);
    pager.append(nextButton);
  }
  const close = element(document, "button", "button button--icon drawer__close", "✕");
  close.type = "button";
  close.dataset.testid = "drawer-close";
  close.setAttribute("aria-label", "关闭详情");
  close.addEventListener("click", onClose);
  head.append(titles, pager, close);
  const body = element(document, "div", "drawer__body");
  for (const section of sections) {
    if (!section) continue;
    body.append(section);
  }
  panel.append(head, body);
  panel.addEventListener("keydown", (event) => {
    if (event.key === "Escape") onClose();
  });
  return panel;
}

/** An icon-only action button with a tooltip and screen-reader label. */
export function iconButton(document, { label, glyph, title, testId, onClick, disabled = false }) {
  const button = element(document, "button", "button button--icon", glyph);
  button.type = "button";
  button.setAttribute("aria-label", label);
  button.setAttribute("title", title ?? label);
  if (testId) button.dataset.testid = testId;
  button.disabled = disabled;
  if (onClick) button.addEventListener("click", onClick);
  return button;
}

/** An icon-only link with a tooltip and screen-reader label. */
export function iconLink(document, { label, glyph, title, href, testId }) {
  const anchor = element(document, "a", "button button--icon inspector__action-link", glyph);
  anchor.href = href;
  anchor.setAttribute("aria-label", label);
  anchor.setAttribute("title", title ?? label);
  if (testId) anchor.dataset.testid = testId;
  return anchor;
}

/**
 * A non-modal detail Inspector for desktop (≥1280px): no scrim, the list stays
 * operable beside it, it resizes, and it exposes copy / source / prev / next /
 * close actions. Keyboard: ArrowUp/ArrowDown step through records, Escape closes.
 * The width is exposed as `--inspector-width` on the owning body so `.main` can
 * make room; `syncBodyLayout` toggles the `has-inspector` class.
 */
export function inspector(document, {
  title,
  subtitle,
  sections,
  onClose,
  testId = "detail-drawer",
  prev = null,
  next = null,
  onPrev = null,
  onNext = null,
  onCopy = null,
  sourceHref = null,
  desktop = true,
  navigator: nav,
}) {
  const panel = element(document, "aside", "inspector");
  panel.dataset.testid = testId;
  panel.setAttribute("role", "complementary");
  panel.setAttribute("aria-label", title);
  panel.setAttribute("tabindex", "-1");

  const grip = element(document, "div", "inspector__grip");
  grip.setAttribute("role", "separator");
  grip.setAttribute("aria-orientation", "vertical");
  grip.setAttribute("aria-label", "拖动调整详情宽度");
  grip.setAttribute("title", "拖动调整详情宽度");
  grip.setAttribute("tabindex", "0");

  const head = element(document, "div", "inspector__head");
  const titles = element(document, "div", "drawer__titles");
  titles.append(element(document, "h2", "drawer__title", title));
  if (subtitle) titles.append(element(document, "p", "drawer__id mono", subtitle));

  const actions = element(document, "div", "inspector__actions");
  if (onCopy) {
    actions.append(iconButton(document, {
      label: "复制 ID",
      glyph: "⧉",
      onClick: () => {
        const clipboard = (nav ?? globalThis.navigator)?.clipboard;
        if (clipboard?.writeText) clipboard.writeText(String(subtitle ?? "")).catch(() => {});
      },
    }));
  }
  if (sourceHref) actions.append(iconLink(document, {
    label: "查看来源",
    glyph: "↗",
    href: sourceHref,
  }));
  if (prev) {
    actions.append(iconButton(document, {
      label: `上一条：${prev}`,
      glyph: "↑",
      testId: "drawer-prev",
      onClick: onPrev,
    }));
  }
  if (next) {
    actions.append(iconButton(document, {
      label: `下一条：${next}`,
      glyph: "↓",
      testId: "drawer-next",
      onClick: onNext,
    }));
  }
  actions.append(iconButton(document, {
    label: "关闭详情",
    glyph: "✕",
    testId: "drawer-close",
    onClick: onClose,
  }));
  head.append(titles, actions);

  const body = element(document, "div", "inspector__body");
  for (const section of sections) {
    if (!section) continue;
    body.append(section);
  }
  panel.append(grip, head, body);

  /* Resize the inspector; width is stored on the owning body so the main
     content area can make room for the panel. */
  const owner = document.body ?? document;
  const applyWidth = (width) => {
    const viewport = (document.defaultView?.innerWidth) ?? 1280;
    const clamped = Math.min(Math.max(width, 480), Math.min(viewport * 0.42, 600));
    owner.style?.setProperty?.("--inspector-width", `${Math.round(clamped)}px`);
  };
  let dragging = false;
  grip.addEventListener("pointerdown", (event) => {
    dragging = true;
    grip.setPointerCapture?.(event.pointerId);
  });
  grip.addEventListener("pointermove", (event) => {
    if (!dragging) return;
    const viewport = (document.defaultView?.innerWidth) ?? 1280;
    applyWidth(viewport - event.clientX);
  });
  const stopDrag = () => { dragging = false; };
  grip.addEventListener("pointerup", stopDrag);
  grip.addEventListener("pointercancel", stopDrag);
  grip.addEventListener("keydown", (event) => {
    const current = Number.parseInt(owner.style?.getPropertyValue?.("--inspector-width") || "560", 10);
    if (event.key === "ArrowLeft") applyWidth(current + 16);
    else if (event.key === "ArrowRight") applyWidth(current - 16);
  });

  panel.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault?.();
      onClose();
    } else if (event.key === "ArrowUp") {
      event.preventDefault?.();
      if (prev && onPrev) onPrev();
    } else if (event.key === "ArrowDown") {
      event.preventDefault?.();
      if (next && onNext) onNext();
    }
  });

  if (typeof panel.focus === "function") panel.focus({ preventScroll: true });
  return panel;
}

/** Toggle the body-level layout state that gives the inspector room. */
export function syncInspectorLayout(document, open, desktop) {
  if (!document?.body?.classList) return;
  document.body.classList.toggle("has-inspector", Boolean(open && desktop));
}

/** Add a clickable prev/next footer to a drawer by re-rendering the body. */
export function drawerFooter(document, { onCopy, navigator: nav }) {
  const footer = element(document, "div", "drawer__footer");
  if (onCopy) {
    const copy = element(document, "button", "button button--quiet", "复制 ID");
    copy.type = "button";
    copy.addEventListener("click", onCopy);
    footer.append(copy);
  }
  return footer;
}

export function drawerSection(document, title, content) {
  const section = element(document, "section", "drawer__section");
  section.append(element(document, "h3", "drawer__section-title", title));
  if (Array.isArray(content)) section.append(...content.filter(Boolean));
  else if (content) section.append(content);
  return section;
}

export function fieldList(document, entries) {
  const list = element(document, "dl", "drawer__fields");
  for (const [label, value] of entries) {
    if (value === undefined) continue;
    list.append(element(document, "dt", null, label));
    const dd = element(document, "dd");
    if (typeof value === "string" || typeof value === "number") dd.textContent = displayValue(value);
    else if (value === null) dd.textContent = "—";
    else dd.append(value);
    list.append(dd);
  }
  return list;
}

/**
 * A compact "数据完整性" summary for Inspectors. Each row distinguishes the
 * three honest states: the record did not declare the field (未声明), the
 * current snapshot's schema does not carry the capability (当前快照不提供), or
 * the relation capability exists but no entity matched (无匹配).
 */
export function dataCompleteness(document, entries) {
  const section = element(document, "div", "drawer__completeness");
  section.setAttribute("aria-label", "数据完整性");
  for (const [label, entry] of entries) {
    const row = element(document, "div", "drawer__completeness-row");
    row.append(element(document, "span", "drawer__completeness-label", label));
    const status = element(
      document,
      "span",
      `badge badge--${entry.tone ?? "muted"}`,
      entry.status ?? "—",
    );
    /* The reason stays in a tooltip; the row never repeats a full sentence. */
    status.setAttribute("title", entry.detail ?? entry.status ?? "");
    row.append(status);
    section.append(row);
  }
  return section;
}

export function bulletList(document, values, emptyMessage = "无") {
  const items = Array.isArray(values) ? values.filter((value) => value !== null && value !== "") : [];
  if (!items.length) return element(document, "p", "drawer__note", emptyMessage);
  const list = element(document, "ul", "drawer__list");
  for (const value of items) list.append(element(document, "li", null, value));
  return list;
}

/** Honest placeholder for facts the committed read model does not carry. */
export function unavailableNote(document, message) {
  return element(document, "p", "drawer__note", message);
}

export function panel(document, { title, count, link, children, emptyMessage, tone = null }) {
  const node = element(document, "section", "panel");
  const head = element(document, "div", "panel__head");
  head.append(element(document, "h2", "panel__title", title));
  if (count !== undefined) head.append(element(document, "span", "panel__count", count));
  if (link) {
    const anchor = element(document, "a", "panel__link", link.label);
    anchor.href = link.href;
    if (link.title) anchor.setAttribute("title", link.title);
    head.append(anchor);
  }
  node.append(head);
  if (!children || (Array.isArray(children) && !children.length)) {
    node.append(emptyState(document, emptyMessage ?? "暂无记录", tone));
    return node;
  }
  if (Array.isArray(children)) node.append(...children);
  else node.append(children);
  return node;
}

export function rowList(document, items) {
  const list = element(document, "ul", "rowlist");
  for (const item of items) list.append(item);
  return list;
}

export function row(document, { id, summary, trail = [], onSelect, href = null }) {
  const item = element(document, "li");
  const inner = element(document, href ? "a" : "button", "rowlist__item");
  if (href) inner.href = href;
  else {
    inner.type = "button";
    inner.addEventListener("click", onSelect);
  }
  inner.dataset.testid = "attention-row";
  if (id) {
    const idNode = element(document, "span", "rowlist__id", id);
    idNode.setAttribute("title", id);
    inner.append(idNode);
  }
  const summaryNode = element(document, "span", "rowlist__summary", displayValue(summary));
  if (summary) summaryNode.setAttribute("title", String(summary));
  inner.append(summaryNode);
  if (trail.length) {
    const trailNode = element(document, "span", "rowlist__trail");
    trailNode.append(...trail);
    inner.append(trailNode);
  }
  item.append(inner);
  return item;
}

export function metrics(document, entries) {
  const list = element(document, "div", "metrics");
  for (const [label, value] of entries) {
    const metric = element(document, "div", "metric");
    metric.append(
      element(document, "span", "metric__label", label),
      element(document, "span", "metric__value", String(value)),
    );
    list.append(metric);
  }
  return list;
}

/**
 * A progress bar. `label` switches the value text from bare "5/7" to an
 * explained phrase like "工作完成：5 / 7"; `showPercent` appends " · 71%".
 */
export function progressBar(document, { done, total, label = null, tone = "accent", showPercent = false }) {
  const wrap = element(document, "span", "progress");
  const ratio = total > 0 ? done / total : 0;
  const track = element(document, "span", "progress__track");
  const fill = element(document, "span", "progress__fill");
  fill.classList.add(`progress__fill--${tone}`);
  fill.style.width = `${Math.round(ratio * 100)}%`;
  track.append(fill);
  const pct = showPercent && total > 0 ? ` · ${Math.round(ratio * 100)}%` : "";
  const valueText = total > 0
    ? (label ? `${label}：${done} / ${total}${pct}` : `${done}/${total}${pct}`)
    : "—";
  wrap.append(track, element(document, "span", "progress__value", valueText));
  wrap.setAttribute("title", total > 0 ? valueText : "没有关联任务");
  return wrap;
}

/**
 * A compact "ⓘ" affordance whose explanation lives in a tooltip, so the
 * toolbar never carries a long prose label.
 */
export function infoHint(document, { title, testId = "filter-info" }) {
  const node = element(document, "span", "filterbar__info", "ⓘ");
  node.setAttribute("role", "img");
  node.setAttribute("aria-label", title);
  node.setAttribute("title", title);
  node.dataset.testid = testId;
  return node;
}
