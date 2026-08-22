/**
 * Custom dropdown and worktree link-state primitives.
 *
 * The topbar repository / worktree selectors and every future business modal
 * avoid browser-native controls: a custom dropdown owns its keyboard
 * navigation, focus management and outside-click closing, and each entry
 * carries a status badge next to its name plus a hover summary.
 *
 * Link states are derived at read time (the backend serves `link_state` per
 * worktree). The helpers here also accept the legacy `available` flag so the
 * component keeps working against older API payloads.
 */

import { badge, element } from "../components.js";

export const LINK_STATE = Object.freeze({
  connected: "connected",
  disconnected: "disconnected",
  missing: "missing",
});

const LINK_STATE_VALUES = Object.freeze(new Set(Object.values(LINK_STATE)));

export const LINK_STATE_LABELS = Object.freeze({
  connected: "已连接",
  disconnected: "git 未连接",
  missing: "已移动或删除",
});

/** Tooltip copy for a single worktree entry (name · branch · state). */
export function linkStateDescription(state) {
  if (state === LINK_STATE.connected) return "git 已连接，可浏览该分支";
  if (state === LINK_STATE.disconnected) return "业务面已登记，分支已提交树可读";
  return "该工作树分支已被移动或删除";
}

/**
 * Resolve a worktree's link state. Prefers the new `link_state` field; legacy
 * payloads fall back to `available` (a false flag maps to missing so it stays
 * non-browsable exactly as before).
 */
export function worktreeLinkState(worktree) {
  const state = worktree?.link_state;
  if (LINK_STATE_VALUES.has(state)) return state;
  return worktree?.available === false ? LINK_STATE.missing : LINK_STATE.connected;
}

/** Only missing worktrees are non-browsable; connected and disconnected load normally. */
export function worktreeIsBrowsable(worktree) {
  return worktreeLinkState(worktree) !== LINK_STATE.missing;
}

/** A repository entry's badge is derived from its worktrees. */
export function repositoryLinkState(repository) {
  const worktrees = Array.isArray(repository?.worktrees) ? repository.worktrees : [];
  if (!worktrees.length) return LINK_STATE.missing;
  if (worktrees.some((worktree) => worktreeLinkState(worktree) === LINK_STATE.connected)) {
    return LINK_STATE.connected;
  }
  if (worktrees.some((worktree) => worktreeLinkState(worktree) === LINK_STATE.disconnected)) {
    return LINK_STATE.disconnected;
  }
  return LINK_STATE.missing;
}

/** Hover summary for a repository entry. */
export function repositorySummary(repository) {
  const count = (repository?.worktrees ?? []).length;
  return `${repository?.project_name ?? "仓库"} · ${count} 个工作树`;
}

/** Hover summary for a worktree entry: name · branch · state description. */
export function worktreeSummary(worktree) {
  const state = worktreeLinkState(worktree);
  /* A missing entry carries no live branch; its summary is just the gap
     explanation rather than a bare workspace UUID. */
  if (state === LINK_STATE.missing && !worktree?.branch) {
    return linkStateDescription(LINK_STATE.missing);
  }
  const branch = worktree?.branch ?? worktree?.workspace_id ?? "—";
  return `${branch} · ${linkStateDescription(state)}`;
}

/**
 * Status badge for a link state:
 * - connected: green dot (title 已连接)
 * - disconnected: a plain "git 未连接" badge
 * - missing: grey dot with the "该工作树分支已被移动或删除" tooltip
 */
export function linkStateBadge(document, state) {
  if (state === LINK_STATE.connected) {
    const node = element(document, "span", "link-state link-state--connected");
    node.setAttribute("role", "img");
    node.setAttribute("aria-label", LINK_STATE_LABELS.connected);
    node.setAttribute("title", LINK_STATE_LABELS.connected);
    node.append(element(document, "span", "link-state__dot"));
    return node;
  }
  if (state === LINK_STATE.missing) {
    const node = element(document, "span", "link-state link-state--missing");
    node.setAttribute("role", "img");
    node.setAttribute("aria-label", LINK_STATE_LABELS.missing);
    node.setAttribute("title", linkStateDescription(LINK_STATE.missing));
    node.append(element(document, "span", "link-state__dot"));
    return node;
  }
  return badge(document, LINK_STATE_LABELS.disconnected, "muted", linkStateDescription(LINK_STATE.disconnected));
}

/**
 * A custom dropdown that renders into an existing container (the topbar divs).
 *
 * Entry shape: `{ value, label, badge, summary, disabled }`. `badge` is a link
 * state name (or null); `summary` becomes the hover tooltip. The trigger shows
 * the selected entry's name + badge; the panel lists every entry.
 *
 * Keyboard: ArrowUp/ArrowDown move focus, Enter/Space select, Escape closes,
 * and focus returns to the trigger after selection / close.
 */
export function customDropdown(document, {
  container,
  ariaLabel = "",
  entries = [],
  value = null,
  disabled = false,
  placeholder = "—",
  onChange = () => {},
} = {}) {
  if (!container) throw new TypeError("customDropdown requires a container element.");
  container.classList.add("dropdown");
  container.replaceChildren();

  const trigger = element(document, "button", "dropdown__trigger");
  trigger.type = "button";
  trigger.dataset.testid = `${container.id}-trigger`;
  trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-expanded", "false");
  if (ariaLabel) trigger.setAttribute("aria-label", ariaLabel);

  const panel = element(document, "div", "dropdown__panel");
  panel.setAttribute("role", "listbox");
  panel.id = `${container.id}-listbox`;
  panel.dataset.testid = `${container.id}-listbox`;
  panel.hidden = true;

  container.append(trigger, panel);

  let currentEntries = Array.isArray(entries) ? entries : [];
  let currentValue = value === null || value === undefined ? null : String(value);
  let currentDisabled = Boolean(disabled);
  let open = false;
  let focusIndex = -1;

  function isInside(target, ancestor) {
    let current = target;
    while (current) {
      if (current === ancestor) return true;
      current = current.parentElement;
    }
    return false;
  }

  function selectedEntry() {
    return currentEntries.find((entry) => String(entry.value) === currentValue) ?? null;
  }

  function renderTrigger() {
    const entry = selectedEntry();
    const content = element(document, "span", "dropdown__trigger-label");
    if (entry) {
      content.append(element(document, "span", "dropdown__name", entry.label));
      if (entry.badge) content.append(linkStateBadge(document, entry.badge));
    } else {
      content.append(
        element(document, "span", "dropdown__name dropdown__name--placeholder", placeholder),
      );
    }
    trigger.replaceChildren(content, element(document, "span", "dropdown__caret", "▾"));
    trigger.disabled = currentDisabled;
    if (currentDisabled) trigger.setAttribute("title", "当前没有可选条目");
    else trigger.removeAttribute("title");
  }

  function renderOptions() {
    panel.replaceChildren();
    currentEntries.forEach((entry, index) => {
      const option = element(document, "button", "dropdown__option");
      option.type = "button";
      option.dataset.value = String(entry.value);
      option.dataset.testid = `${container.id}-option-${index}`;
      option.setAttribute("role", "option");
      option.setAttribute("aria-selected", String(String(entry.value) === currentValue));
      if (entry.disabled) {
        option.disabled = true;
        option.setAttribute("title", entry.summary ?? "不可用");
      } else if (entry.summary) {
        option.setAttribute("title", entry.summary);
      }
      const name = element(document, "span", "dropdown__name", entry.label);
      option.append(name);
      if (entry.badge) option.append(linkStateBadge(document, entry.badge));
      option.addEventListener("click", () => {
        if (entry.disabled) return;
        select(String(entry.value));
      });
      option.addEventListener("mouseenter", () => {
        focusIndex = index;
      });
      panel.append(option);
    });
  }

  function openDropdown() {
    if (currentDisabled) return;
    open = true;
    panel.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    renderOptions();
    focusIndex = currentEntries.findIndex((entry) => String(entry.value) === currentValue);
    if (focusIndex === -1) focusIndex = enabledIndices()[0] ?? -1;
    const target = panel.children[focusIndex];
    if (target && typeof target.focus === "function") target.focus();
  }

  function close() {
    if (!open && panel.hidden) return;
    open = false;
    panel.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    if (typeof trigger.focus === "function") trigger.focus();
  }

  function enabledIndices() {
    return currentEntries
      .map((entry, index) => (entry.disabled ? -1 : index))
      .filter((index) => index >= 0);
  }

  function moveFocus(delta) {
    if (!open) return;
    const enabled = enabledIndices();
    if (!enabled.length) return;
    let position = enabled.indexOf(focusIndex);
    if (position === -1) position = delta > 0 ? -1 : 0;
    position = (position + delta + enabled.length) % enabled.length;
    focusIndex = enabled[position];
    const target = panel.children[focusIndex];
    if (target && typeof target.focus === "function") target.focus();
  }

  function select(nextValue) {
    if (currentValue === nextValue) {
      close();
      return;
    }
    currentValue = nextValue;
    onChange(nextValue);
    close();
  }

  trigger.addEventListener("click", () => {
    if (open) close();
    else openDropdown();
  });

  trigger.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown") {
      event.preventDefault?.();
      if (open) moveFocus(1);
      else openDropdown();
    } else if (event.key === "ArrowUp") {
      event.preventDefault?.();
      if (open) moveFocus(-1);
    } else if (event.key === "Enter" || event.key === " ") {
      event.preventDefault?.();
      if (!open) openDropdown();
    } else if (event.key === "Escape") {
      close();
    }
  });

  panel.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown") {
      event.preventDefault?.();
      moveFocus(1);
    } else if (event.key === "ArrowUp") {
      event.preventDefault?.();
      moveFocus(-1);
    } else if (event.key === "Enter" || event.key === " ") {
      event.preventDefault?.();
      const entry = currentEntries[focusIndex];
      if (entry && !entry.disabled) select(String(entry.value));
    } else if (event.key === "Escape") {
      close();
    }
  });

  /* Outside clicks and focus moves close the panel. Guarded so the component
     still works in minimal test DOMs without document-level events. */
  if (typeof document.addEventListener === "function") {
    document.addEventListener("pointerdown", (event) => {
      if (!open) return;
      if (isInside(event?.target, container)) return;
      close();
    });
    document.addEventListener("focusin", (event) => {
      if (!open) return;
      if (isInside(event?.target, container)) return;
      close();
    });
  }

  renderOptions();
  renderTrigger();

  return Object.freeze({
    node: container,
    setEntries(nextEntries) {
      currentEntries = Array.isArray(nextEntries) ? nextEntries : [];
      if (!currentEntries.some((entry) => String(entry.value) === currentValue)) {
        currentValue = null;
      }
      renderOptions();
      renderTrigger();
    },
    setValue(nextValue) {
      currentValue = nextValue === null || nextValue === undefined ? null : String(nextValue);
      renderOptions();
      renderTrigger();
    },
    getValue() {
      return currentValue;
    },
    setDisabled(nextDisabled) {
      currentDisabled = Boolean(nextDisabled);
      if (currentDisabled) close();
      renderTrigger();
    },
    open: openDropdown,
    close,
  });
}
