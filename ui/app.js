import { ReadOnlyApi, fetchCommittedPlanPair } from "./api.js";
import { element, errorState, loadingState, missingWorktreeState } from "./components.js";
import {
  LINK_STATE,
  LINK_STATE_LABELS,
  customDropdown,
  repositoryLinkState,
  repositorySummary,
  worktreeIsBrowsable,
  worktreeLinkState,
  worktreeSummary,
} from "./components/dropdown.js";
import { setArchitectureContext } from "./architecture-materials.js";
import { formatClock, formatDateTime } from "./format.js";
import { canonicalRoute, formatRoute, parseRoute } from "./router.js";
import { selectSnapshotEntityCounts } from "./selectors.js";
import { createWorkspaceStore } from "./store.js";
import { renderEditor } from "./views/editor.js";
import { renderOverview } from "./views/overview.js";
import { renderPlans } from "./views/plans.js";
import { renderArchitectureGuide } from "./views/project-structure.js";
import { renderSnapshot } from "./views/snapshot.js";
import { renderValidation } from "./views/validation.js";
import { renderWorkItems } from "./views/work-items.js";


/**
 * The overview stream carries every record type in one commit, so overview,
 * work-items, validation and snapshot all read from it: every count and list
 * on those pages shares one snapshotVersion. Plans is intentionally separate:
 * its committed /plans + /definitions pair is never combined with overview.
 */
const PAGE_RESOURCES = Object.freeze({
  "overview": "overview",
  "work-items": "overview",
  "plans": "committedPlanPair",
  /* The architecture page reads the committed ArchitectureGuide assets, never
     the overview stream's old module/business_flow records. */
  "architecture": "architecture",
  "validation": "overview",
  "snapshot": "overview",
  "editor": "coreRecords",
  /* Legacy routes keep their original resource mapping. */
  "project-structure": "overview",
  "todos": "overview",
  "tasks": "overview",
});

const PAGE_LABELS = Object.freeze({
  "overview": "概览",
  "work-items": "工作项",
  "plans": "计划",
  "architecture": "架构",
  "validation": "验证",
  "snapshot": "快照",
  "editor": "编辑",
  "project-structure": "架构",
  "todos": "工作项",
  "tasks": "工作项",
});

/**
 * No page composes a second stream; single-version pages need no companions.
 * Plans declares definitions as a companion because its committed /plans +
 * /definitions pair is read as one atom — the pair resource already bundles
 * the definitions, so this companion carries no separate store load. The
 * editor reads the working tree (coreRecords) plus that committed pair.
 * Plans, work-items and the editor also read the committed architecture
 * assets so detail drawers can show soft attachments — the join only renders
 * when the architecture snapshot commit equals the subject's commit, and a
 * failed architecture read never blocks the core page.
 */
const PAGE_COMPANIONS = Object.freeze({
  "plans": ["definitions", "architecture"],
  "work-items": ["architecture"],
  "editor": ["committedPlanPair", "architecture"],
});

const HAS_DATA_STATUSES = Object.freeze(["ready", "empty", "stale", "refreshing"]);

/**
 * One layout container per page type, stamped as `data-layout` on `.page-body`
 * so no page decides its own reading width (see layout.css page containers).
 */
const PAGE_LAYOUTS = Object.freeze({
  "overview": "dashboard",
  "work-items": "table",
  "plans": "table",
  "architecture": "canvas",
  "validation": "table",
  "snapshot": "form",
  "editor": "form",
  "project-structure": "canvas",
  "todos": "table",
  "tasks": "table",
  "tests": "table",
});


export function resourceForPage(page) {
  return PAGE_RESOURCES[page] ?? PAGE_RESOURCES.overview;
}


export { fetchCommittedPlanPair };


export function streamHasContent(resource, data) {
  if (!data) return false;
  if (resource === "overview") return true; // dashboard renders as soon as the header arrives
  if (resource === "projectStructure") {
    return (
      (Array.isArray(data.modules) && data.modules.length > 0) ||
      (Array.isArray(data.flows) && data.flows.length > 0)
    );
  }
  if (resource === "committedPlanPair") {
    return data?.plans?.plans?.length ?? 0;
  }
  const field = resource === "testCases" ? "test_cases" : resource;
  return Array.isArray(data[field]) && data[field].length > 0;
}


export function streamItemCount(resource, data) {
  if (!data) return 0;
  if (resource === "projectStructure") {
    return (data.modules?.length ?? 0) + (data.flows?.length ?? 0);
  }
  if (resource === "overview") {
    return (
      (data.active_plans?.items?.length ?? 0) +
      (data.active_core_plans?.items?.length ?? 0) +
      (data.open_todos?.items?.length ?? 0) +
      (data.current_tasks?.items?.length ?? 0)
    );
  }
  const field = resource === "testCases" ? "test_cases" : resource;
  return Array.isArray(data[field]) ? data[field].length : 0;
}


export function companionResourcesForPage(page) {
  return PAGE_COMPANIONS[page] ?? [];
}


/**
 * Only companions backed by a real store resource take part in loading and
 * status aggregation. The committed Plan pair already bundles its definitions,
 * so that companion is covered by the primary and never loads a second stream.
 */
function trackedCompanions(resources, page) {
  return companionResourcesForPage(page).filter((resource) => resources[resource] != null);
}


export function chooseAvailableContext(repositories, route = {}) {
  const catalog = Array.isArray(repositories) ? repositories : [];
  const requestedRepository = catalog.find(
    (repository) => String(repository.project_id) === String(route.projectId),
  );
  if (requestedRepository) {
    const requestedWorktree = requestedRepository.worktrees?.find(
      (worktree) =>
        worktree.available && String(worktree.workspace_id) === String(route.workspaceId),
    );
    const availableWorktree =
      requestedWorktree ?? requestedRepository.worktrees?.find((worktree) => worktree.available);
    if (availableWorktree) {
      return {
        projectId: String(requestedRepository.project_id),
        workspaceId: String(availableWorktree.workspace_id),
      };
    }
  }
  for (const repository of catalog) {
    const availableWorktree = repository.worktrees?.find((worktree) => worktree.available);
    if (availableWorktree) {
      return {
        projectId: String(repository.project_id),
        workspaceId: String(availableWorktree.workspace_id),
      };
    }
  }
  return null;
}


export function messageForError(error) {
  const code = String(error?.code ?? "").toUpperCase();
  if (code === "GIT_HEAD_UNAVAILABLE") {
    return "当前工作树没有可读取的 Git HEAD。请确认仓库状态后重试。";
  }
  if (code === "COMMITTED_ASGS_STATE_NOT_FOUND") {
    return "当前提交中未找到 ASGS 状态。请先提交 ASGS 状态文件，再重试。";
  }
  const detail = typeof error?.message === "string" && error.message
    ? error.message
    : "发生未知错误。";
  return `无法加载只读数据：${detail}`;
}


function selectedRepository(repositories, projectId) {
  return repositories.find((repository) => String(repository.project_id) === projectId) ?? null;
}


function selectedWorktree(repositories, context) {
  return selectedRepository(repositories, context.projectId)?.worktrees?.find(
    (worktree) => String(worktree.workspace_id) === context.workspaceId,
  ) ?? null;
}


function hasExplicitLinkState(worktree) {
  const state = worktree?.link_state;
  return state === "connected" || state === "disconnected" || state === "missing";
}


/**
 * Resolve the context for a route. An explicitly requested worktree is honoured
 * even when it is missing (so its page can explain the gap); otherwise fall
 * back to the first browsable worktree through chooseAvailableContext.
 */
function resolveContext(repositories, route) {
  const requestedRepository = selectedRepository(repositories, route.projectId);
  const requestedWorktree = requestedRepository?.worktrees?.find(
    (worktree) => String(worktree.workspace_id) === String(route.workspaceId),
  );
  if (requestedRepository && requestedWorktree && hasExplicitLinkState(requestedWorktree)) {
    return {
      projectId: String(requestedRepository.project_id),
      workspaceId: String(requestedWorktree.workspace_id),
    };
  }
  return chooseAvailableContext(repositories, route);
}




/**
 * Coalesce repeated calls into a single run of the latest request, at most once
 * per tick. Defaults to a microtask so a synchronous SSE burst collapses into
 * one render; the app overrides `schedule` with requestAnimationFrame in a browser.
 */
export function createFrameCoalescer(schedule = (cb) => queueMicrotask(cb)) {
  let pending = false;
  let latest = null;
  return Object.freeze({
    request(run) {
      latest = run;
      if (pending) return;
      pending = true;
      schedule(() => {
        pending = false;
        const next = latest;
        latest = null;
        next();
      });
    },
  });
}


export function createWorkbenchApp({
  document: documentRef = globalThis.document,
  window: windowRef = globalThis.window,
  navigator: navigatorRef = globalThis.navigator,
  api = new ReadOnlyApi(),
} = {}) {
  const document = documentRef;
  const window = windowRef;
  const navigator = navigatorRef;
  const app = document.getElementById("app");
  const repositoryDropdown = customDropdown(document, {
    container: document.getElementById("repository-select"),
    ariaLabel: "仓库",
    onChange: handleRepositoryChange,
  });
  const worktreeDropdown = customDropdown(document, {
    container: document.getElementById("worktree-select"),
    ariaLabel: "工作树或分支",
    onChange: handleWorktreeChange,
  });
  const refreshButton = document.getElementById("refresh-button");
  const copyLinkButton = document.getElementById("copy-link-button");
  const copyCommitButton = document.getElementById("copy-commit-button");
  const moreButton = document.getElementById("more-button");
  const moreMenu = document.getElementById("more-menu");
  const sidebarToggle = document.getElementById("sidebar-toggle");
  const status = document.getElementById("app-status");
  const snapshotState = document.getElementById("snapshot-state");
  const version = document.getElementById("asgs-version");
  const commitShortId = document.getElementById("commit-short-id");
  const commitSubject = document.getElementById("commit-subject");
  const readTime = document.getElementById("read-time");
  const pageContent = document.getElementById("page-content");

  /* The scanning strip is app-owned and lives OUTSIDE the re-rendered page body,
     so its spinner element is never recreated when streamed items re-render. */
  const stripSpinner = element(document, "span", "scanning__spinner");
  stripSpinner.setAttribute("aria-hidden", "true");
  const stripMessage = element(document, "span");
  stripMessage.dataset.testid = "app-scanning-message";
  const scanningStrip = element(document, "div", "scanning");
  scanningStrip.dataset.testid = "app-scanning";
  scanningStrip.hidden = true;
  scanningStrip.append(stripSpinner, stripMessage);
  pageContent.append(scanningStrip);

  let currentBodyNode = null;
  function renderBody(node) {
    if (currentBodyNode && currentBodyNode.parentElement === pageContent) {
      currentBodyNode.replaceWith(node);
    } else {
      pageContent.append(node);
    }
    currentBodyNode = node;
  }

  /*
   * Streamed items publish one partial state each; coalesce those store-driven
   * renders to a single run of the latest state per tick (a frame in browsers,
   * a microtask in tests). Filter/route-driven renders stay synchronous.
   */
  const renderCoalescer = createFrameCoalescer(
    (cb) => (typeof window.requestAnimationFrame === "function"
      ? window.requestAnimationFrame(cb)
      : queueMicrotask(cb)),
  );

  const navigationLinks = Array.from(document.querySelectorAll("nav [data-page]"));
  const store = createWorkspaceStore(api);
  let writeToken = null;

  /* The editor writes through the constrained /core-actions surface. The token
     is per-server-process; a stale token is re-fetched once before failing. */
  async function ensureWriteToken() {
    if (writeToken) return writeToken;
    const payload = await api.writeToken();
    writeToken = typeof payload?.write_token === "string" && payload.write_token
      ? payload.write_token
      : null;
    if (!writeToken) throw new Error("无法获取本地写入令牌。");
    return writeToken;
  }

  async function localWrite(action) {
    const context = store.getState().context;
    const payload = { ...action, workspace_id: context.workspaceId };
    let result;
    try {
      const token = await ensureWriteToken();
      result = await api.coreAction(context.projectId, context.workspaceId, payload, token);
    } catch (error) {
      if (String(error?.code ?? "").toUpperCase() === "WRITE_TOKEN_INVALID") {
        writeToken = null;
        const token = await ensureWriteToken();
        result = await api.coreAction(context.projectId, context.workspaceId, payload, token);
      } else {
        return { error };
      }
    }
    /* A successful write changed the working tree; reload so the editor sees
       fresh rows and revisions rather than a stale list that would reject the
       very next edit with a spurious REVISION_CONFLICT. */
    if (result && !result.error) {
      store.load("coreRecords");
    }
    return result;
  }

  let repositories = [];
  let serviceMeta = null;
  let currentRoute = canonicalRoute(parseRoute(window.location.hash));
  let bootstrapGeneration = 0;
  let projectStructureView = null;
  let loadedAt = null;
  let forceNextLoad = false;
  let lastRenderedPage = null;
  /* Non-null only while the page body holds a normal-path render (see the
     renderFingerprint skip in renderResourceState). Every other content swap —
     error/loading states, navigation, refresh — resets it so the next render
     is never skipped against a DOM it did not produce. */
  let lastBodyFingerprint = null;

  function setStatus(message) {
    if (status) status.textContent = message;
  }

  function setSnapshotState(label, tone = "neutral") {
    if (!snapshotState) return;
    snapshotState.className = `badge${tone === "neutral" ? "" : ` badge--${tone}`}`;
    snapshotState.textContent = label;
  }

  function linkFor(page, filters = {}) {
    return formatRoute({
      page,
      projectId: currentRoute.projectId,
      workspaceId: currentRoute.workspaceId,
      filters,
    });
  }

  /**
   * Detail panels dock when the list beside the inspector still keeps ~620px of
   * usable width (the panel itself is 520–600px); below that they become an
   * overlay drawer. The Architecture page keeps a module browser, so it only
   * docks at ultra-wide.
   */
  function inspectorMode(page = currentRoute.page) {
    const width = window?.innerWidth ?? 1280;
    const sidebar = 168;
    const gutter = width >= 1440 ? 48 : width >= 1100 ? 40 : 32;
    const inspector = 544;
    const listAfter = width - sidebar - gutter - inspector;
    const roomy = listAfter >= 620;
    if (page === "architecture") return width >= 1600 && roomy;
    return width >= 1280 && roomy;
  }

  function updateNavigation() {
    for (const link of navigationLinks) {
      const page = link.dataset.page;
      link.setAttribute("href", formatRoute({
        page,
        projectId: currentRoute.projectId,
        workspaceId: currentRoute.workspaceId,
        filters: {},
      }));
      if (page === currentRoute.page) {
        link.setAttribute("aria-current", "page");
      } else {
        link.removeAttribute("aria-current");
      }
    }
  }

  function updateNavigationCounts(state) {
    const overview = state.resources.overview;
    const data = HAS_DATA_STATUSES.includes(overview.status) ? overview.data : null;
    const counts = data ? selectSnapshotEntityCounts(data) : null;
    const values = {
      "work-items": counts ? counts.workItemCount : 0,
      plans: counts ? counts.planCount : 0,
      validation: counts ? counts.testCaseCount : 0,
    };
    for (const [page, value] of Object.entries(values)) {
      const node = document.querySelector(`[data-nav-count="${page}"]`);
      if (node) node.textContent = value > 0 ? String(value) : "";
    }
  }

  function updateSnapshotIdentity(meta = null) {
    const context = store.getState().context;
    const worktree = selectedWorktree(repositories, context);
    if (version) version.textContent = meta?.asgs_version ?? serviceMeta?.asgs_version ?? "—";
    if (commitShortId) {
      commitShortId.textContent =
        meta?.commit_short_id ?? worktree?.head_commit_id?.slice(0, 12) ?? "—";
    }
    if (commitSubject) {
      commitSubject.textContent = meta?.commit_subject ?? "—";
      if (meta?.commit_subject) commitSubject.setAttribute("title", meta.commit_subject);
    }
  }

  function updateReadTime() {
    if (readTime) readTime.textContent = formatDateTime(new Date());
  }

  function renderContextControls(context) {
    const repositoryEntries = repositories.map((repository) => ({
      value: String(repository.project_id),
      label: repository.project_name,
      badge: repositoryLinkState(repository),
      summary: repositorySummary(repository),
      disabled: !repository.worktrees?.some((worktree) => worktreeIsBrowsable(worktree)),
    }));
    repositoryDropdown.setEntries(repositoryEntries);
    repositoryDropdown.setDisabled(repositories.length === 0);
    if (context?.projectId) repositoryDropdown.setValue(context.projectId);

    const repository = selectedRepository(repositories, context?.projectId ?? "");
    const worktreeEntries = (repository?.worktrees ?? []).map((worktree) => ({
      value: String(worktree.workspace_id),
      /* A missing entry has no live branch (the API returns branch=null), so
         its label falls back to the readable link-state label instead of the
         bare workspace UUID. */
      label: worktree.branch
        ?? (worktreeLinkState(worktree) === LINK_STATE.missing
          ? LINK_STATE_LABELS.missing
          : worktree.workspace_id),
      badge: worktreeLinkState(worktree),
      summary: worktreeSummary(worktree),
      /* Missing entries stay selectable so the page can explain the gap. */
      disabled: false,
    }));
    worktreeDropdown.setEntries(worktreeEntries);
    worktreeDropdown.setDisabled(
      !repository?.worktrees?.some((worktree) => worktreeIsBrowsable(worktree)),
    );
    if (context?.workspaceId) worktreeDropdown.setValue(context.workspaceId);
  }

  function updateFilters(nextFilters, { replace = true } = {}) {
    const filters = {};
    for (const [key, value] of Object.entries(nextFilters ?? {})) {
      if (value === null || value === undefined || value === "" || value === "all") continue;
      filters[key] = value;
    }
    currentRoute = { ...currentRoute, filters };
    const hash = formatRoute(currentRoute);
    if (window.location.hash !== hash) {
      if (replace) window.history.replaceState(null, "", hash);
      else window.location.hash = hash;
    }
    updateNavigation();
    renderResourceState(store.getState());
  }

  /** Work-item and plan filter keys differ, so each page maps its own shape. */
  function workItemFilters() {
    const filters = currentRoute.filters ?? {};
    return {
      type: filters.type ?? "all",
      status: filters.status ?? "open",
      priority: filters.priority ?? "all",
      coverage: filters.coverage ?? "all",
      plan: filters.plan ?? "all",
      module: filters.module ?? "all",
      q: filters.q ?? "",
      sort: filters.sort ?? "",
      selected: filters.selected ?? null,
    };
  }

  function renderPageBody(state, target) {
    const page = currentRoute.page;
    const filters = currentRoute.filters ?? {};
    const resources = state.resources;

    if (page === "overview" || page === "snapshot" || page === "validation") {
      const overview = resources.overview;
      const readStatus = overview.status;
      const readAt = HAS_DATA_STATUSES.includes(readStatus) && !isLoadingStatus(readStatus)
        ? loadedAt
        : null;
      if (page === "overview") {
        renderOverview(target, overview.data, {
          document,
          formatLink: linkFor,
          readStatus,
          readAt,
          meta: overview.meta,
          filters,
        });
        return;
      }
      if (page === "snapshot") {
        renderSnapshot(target, {
          document,
          navigator,
          meta: overview.meta,
          readStatus,
          readAt,
          payload: overview.data,
          formatLink: linkFor,
          onRetry: () => store.load("overview"),
        });
        return;
      }
      renderValidation(target, {
        document,
        navigator,
        payload: overview.data,
        readStatus,
        readAt,
        meta: overview.meta,
        filters,
        onFiltersChange: updateFilters,
        formatLink: linkFor,
        desktop: inspectorMode(),
      });
      return;
    }

    if (page === "work-items") {
      renderWorkItems(target, {
        document,
        navigator,
        payload: resources.overview.data,
        loading: isLoadingStatus(resources.overview.status),
        readStatus: resources.overview.status,
        meta: resources.overview.meta,
        filters: workItemFilters(),
        onFiltersChange: updateFilters,
        formatLink: linkFor,
        desktop: inspectorMode(),
        architecture: resources.architecture.data ?? null,
      });
      return;
    }

    if (page === "plans") {
      const committedPair = resources.committedPlanPair;
      renderPlans(target, {
        document,
        navigator,
        payload: committedPair.data?.plans ?? null,
        definitions: committedPair.data?.definitions ?? null,
        loading: isLoadingStatus(committedPair.status),
        readStatus: committedPair.status,
        meta: committedPair.meta,
        filters,
        onFiltersChange: updateFilters,
        formatLink: linkFor,
        desktop: inspectorMode(),
        architecture: resources.architecture.data ?? null,
      });
      return;
    }

    if (page === "editor") {
      const committedPair = resources.committedPlanPair;
      renderEditor(target, {
        document,
        coreRecords: resources.coreRecords.data,
        definitions: committedPair.data?.definitions ?? null,
        plans: committedPair.data?.plans ?? null,
        committedStatus: committedPair.status,
        filters,
        onFiltersChange: updateFilters,
        write: localWrite,
        formatLink: linkFor,
        desktop: inspectorMode(),
      });
      return;
    }

    if (page === "architecture") {
      projectStructureView = renderArchitectureGuide(target, resources.architecture.data, {
        document,
        navigator,
        loading: isLoadingStatus(resources.architecture.status),
        filters,
        onFiltersChange: updateFilters,
        desktop: inspectorMode(),
        onSelect(nextGuideId, nextSectionId, source) {
          updateFilters({ selected: nextGuideId, focus: nextSectionId });
          if (nextSectionId && source !== "drawer") {
            projectStructureView?.focusSection?.(nextSectionId, { source });
          }
        },
      });
      return;
    }

    renderWorkItems(target, {
      document,
      navigator,
      payload: resources.overview.data,
      loading: true,
      filters: workItemFilters(),
      onFiltersChange: updateFilters,
      formatLink: linkFor,
      desktop: inspectorMode(),
    });
  }

  function isLoadingStatus(status) {
    return status === "loading" || status === "refreshing" || status === "idle";
  }

  function updateScanningStrip(state, pageLabel) {
    const primary = resourceForPage(currentRoute.page);
    const resource = state.resources[primary];
    const scanning = resource?.status === "loading" || resource?.status === "refreshing";
    if (scanning) {
      stripMessage.textContent = `正在扫描${pageLabel}… · 已发现 ${resource.partialCount ?? 0} 条`;
      scanningStrip.hidden = false;
    } else {
      scanningStrip.hidden = true;
    }
  }

  /**
   * Everything the current page body renders: the page identity, its filters
   * (sub-view tab, selected record), the window width (inspector docking), and
   * the status + data of every resource that feeds the rendered DOM. The
   * architecture companion is excluded: it only feeds detail-drawer materials
   * through the shared context, so its late arrival (or failure) must not
   * rebuild the page and wipe an in-progress editor form.
   */
  function renderFingerprint(state, primary, companions) {
    const parts = [
      currentRoute.page,
      JSON.stringify(currentRoute.filters ?? {}),
      String(window?.innerWidth ?? 1280),
    ];
    /* Only the companion read is excluded — on the architecture page itself
       the resource IS the primary and must keep driving re-renders. */
    for (const resource of [primary, ...companions.filter((resource) => resource !== "architecture")]) {
      const current = state.resources[resource];
      parts.push(`${resource}:${current.status}:${JSON.stringify(current.data ?? null)}`);
    }
    return parts.join("|");
  }

  function renderResourceState(state) {
    /*
     * An empty context has no stream to render: any synchronous or coalesced
     * render must show the no-context error, never the idle loading skeleton.
     */
    if (state.context.projectId === null || state.context.workspaceId === null) {
      scanningStrip.hidden = true;
      lastBodyFingerprint = null;
      renderBody(
        errorState(document, "没有可读取的工作树。不可用工作树不会发起数据请求。"),
      );
      setSnapshotState("无可用工作树", "warn");
      setStatus("没有可用工作树。");
      return;
    }

    /* The selected worktree's branch no longer resolves: every page shows the
       gap explanation and no resource load is issued for it. */
    const contextWorktree = selectedWorktree(repositories, state.context);
    if (contextWorktree && worktreeLinkState(contextWorktree) === "missing") {
      scanningStrip.hidden = true;
      lastBodyFingerprint = null;
      renderBody(missingWorktreeState(document));
      setSnapshotState("工作树已移动或删除", "warn");
      setStatus("您选择的工作树分支已被移动或删除。");
      return;
    }

    const primary = resourceForPage(currentRoute.page);
    const companions = trackedCompanions(state.resources, currentRoute.page);
    const involved = [primary, ...companions];
    const pageLabel = PAGE_LABELS[currentRoute.page];
    updateScanningStrip(state, pageLabel);
    projectStructureView = null;

    /* The architecture asset read is optional everywhere except its own page:
       a failed /architecture request must never take down plans, work-items or
       the editor. Its own page still fails hard through the primary check. */
    const failed = involved.find(
      (resource) =>
        resource !== "architecture" && state.resources[resource].status === "error",
    );
    const anyLoading = involved.some((resource) => isLoadingStatus(state.resources[resource].status));

    updateSnapshotIdentity(state.resources[primary].meta);
    updateNavigationCounts(state);
    updateReadTime();

    if (primary === "committedPlanPair" && state.resources[primary].status === "snapshot_conflict") {
      const observed = state.resources[primary].data?.observed_commit_ids ?? [];
      setSnapshotState("快照冲突", "warn");
      lastBodyFingerprint = null;
      renderBody(
        errorState(
          document,
          "计划与定义读取到了不同提交；为避免混合快照，本次未显示任何计划内容。",
          () => store.load(primary),
          observed.filter(Boolean).join(" / "),
        ),
      );
      setStatus("计划快照冲突；请重新读取。" );
      return;
    }

    if (failed) {
      setSnapshotState("加载失败", "danger");
      lastBodyFingerprint = null;
      renderBody(
        errorState(document, messageForError(state.resources[failed].error), () => {
          for (const resource of involved) store.load(resource);
        }, String(state.resources[failed].error?.message ?? "")),
      );
      setStatus(`${pageLabel}加载失败。`);
      return;
    }

    /*
     * A first read (no data yet) shows a skeleton. A refresh keeps the previous
     * complete snapshot on screen and only swaps it once the new one is done.
     */
    const primaryStatus = state.resources[primary].status;
    if (primaryStatus === "idle") {
      setSnapshotState("读取中", "info");
      lastBodyFingerprint = null;
      renderBody(loadingState(document, `正在读取${pageLabel}…`));
      setStatus(`正在读取${pageLabel}…`);
      return;
    }

    if (primaryStatus === "error") {
      setSnapshotState("加载失败", "danger");
      lastBodyFingerprint = null;
      renderBody(
        errorState(document, messageForError(state.resources[primary].error), () => {
          for (const resource of involved) store.load(resource);
        }, String(state.resources[primary].error?.message ?? "")),
      );
      setStatus(`${pageLabel}加载失败。`);
      return;
    }

    if (primaryStatus === "loading") {
      setSnapshotState("读取中", "info");
      const count = streamItemCount(primary, state.resources[primary].data);
      setStatus(
        count > 0 ? `正在读取${pageLabel}:已发现 ${count} 条…` : `正在读取${pageLabel}…`,
      );
    } else if (primaryStatus === "refreshing") {
      setSnapshotState("刷新中", "info");
      setStatus(`${pageLabel}正在刷新…`);
    } else if (primaryStatus === "stale") {
      setSnapshotState("上次读取失败", "warn");
      setStatus(`${pageLabel}读取失败，显示已收到的数据。`);
    } else if (!anyLoading) {
      loadedAt = formatClock(new Date());
      setSnapshotState(
        primaryStatus === "empty"
          ? `空快照 · 读取于 ${loadedAt}`
          : `快照完整 · 读取于 ${loadedAt}`,
        "ok",
      );
      setStatus(`${pageLabel}已就绪。`);
    } else {
      setSnapshotState("读取中", "info");
      setStatus(`${pageLabel}加载中…`);
    }

    /*
     * The editor's Requirement/TestCase sub-views cannot receive props through
     * their wrapper, so the shared attachment context carries the committed
     * architecture read and the snapshot identity the detail drawers join on.
     * It updates on every render — including renders that skip the page-body
     * rebuild — so a late companion landing never leaves it stale.
     */
    setArchitectureContext({
      architecture: state.resources.architecture?.data ?? null,
      subjectCommitId: state.resources.committedPlanPair?.meta?.commit_id ?? null,
    });

    /*
     * Rebuild the page body only when something it actually renders changed:
     * the route (page + filters), the window width (inspector docking), or the
     * status/data of a body-rendering resource. The architecture companion is
     * context-only (detail-drawer materials), so its arrival or failure must
     * not replace the DOM — on the editor page that would erase the in-progress
     * create/edit form the user is typing into.
     */
    const bodyFingerprint = renderFingerprint(state, primary, companions);
    if (lastRenderedPage === currentRoute.page && bodyFingerprint === lastBodyFingerprint) {
      return;
    }
    lastBodyFingerprint = bodyFingerprint;

    /*
     * Any leftover docked-inspector state from a previous page would otherwise
     * keep squeezing .main (body.has-inspector adds a large right padding).
     * Clearing it here lets the view re-apply it only while it owns an open
     * inspector; overview and snapshot never re-apply it, so they stay full width.
     */
    document.body?.classList?.remove?.("has-inspector");
    document.body?.style?.removeProperty?.("--inspector-width");
    /*
     * Closing an inspector re-renders the same page; keep the list's scroll
     * position so the user does not lose their place. Page switches reset it.
     */
    const preserveScroll = lastRenderedPage === currentRoute.page;
    const oldScrollTop = preserveScroll
      ? document.querySelector(".page-body .table-wrap")?.scrollTop ?? 0
      : 0;
    const pageNode = element(document, "div", "page-body");
    pageNode.dataset.layout = PAGE_LAYOUTS[currentRoute.page] ?? "table";
    renderPageBody(state, pageNode);
    renderBody(pageNode);
    if (preserveScroll) {
      const wrap = document.querySelector(".page-body .table-wrap");
      if (wrap) wrap.scrollTop = oldScrollTop;
    }
    lastRenderedPage = currentRoute.page;
  }

  function applyRoute(route, { replace = true } = {}) {
    /* A navigation invalidates the body fingerprint: the next render must
       rebuild the page even when its resources are unchanged. */
    lastBodyFingerprint = null;
    const resolved = canonicalRoute(route);
    const context = resolveContext(repositories, resolved);
    currentRoute = {
      page: resolved.page,
      projectId: context?.projectId ?? null,
      workspaceId: context?.workspaceId ?? null,
      filters: resolved.filters ?? {},
    };
    const canonicalHash = formatRoute(currentRoute);
    if (window.location.hash !== canonicalHash) {
      if (replace) window.history.replaceState(null, "", canonicalHash);
      else {
        window.location.hash = canonicalHash;
        return;
      }
    }
    updateNavigation();
    renderContextControls(context);
    store.setContext(currentRoute.projectId, currentRoute.workspaceId);
    updateSnapshotIdentity();
    if (!context) {
      scanningStrip.hidden = true;
      renderBody(
        errorState(document, "没有可读取的工作树。不可用工作树不会发起数据请求。"),
      );
      setSnapshotState("无可用工作树", "warn");
      setStatus("没有可用工作树。");
      return;
    }
    /* A selected-but-missing worktree renders the gap explanation and never
       issues snapshot/stream requests for a branch that no longer resolves. */
    const contextWorktree = selectedWorktree(repositories, currentRoute);
    if (contextWorktree && worktreeLinkState(contextWorktree) === "missing") {
      scanningStrip.hidden = true;
      renderBody(missingWorktreeState(document));
      setSnapshotState("工作树已移动或删除", "warn");
      setStatus("您选择的工作树分支已被移动或删除。");
      return;
    }
    let triggeredLoad = false;
    for (const resource of [resourceForPage(currentRoute.page), ...trackedCompanions(store.getState().resources, currentRoute.page)]) {
      const status = store.getState().resources[resource].status;
      const cachedComplete = status === "ready" || status === "empty";
      if (forceNextLoad || !cachedComplete) {
        triggeredLoad = true;
        store.load(resource);
      }
    }
    forceNextLoad = false;
    /*
     * A cached page navigation triggers no store publish, so render explicitly;
     * an async load will re-render through the store subscription when it lands.
     */
    if (!triggeredLoad) renderResourceState(store.getState());
    if (typeof pageContent.focus === "function") pageContent.focus({ preventScroll: true });
  }

  function handleHashChange() {
    const next = canonicalRoute(parseRoute(window.location.hash));
    const context = store.getState().context;
    if (
      next.page === currentRoute.page &&
      next.projectId === currentRoute.projectId &&
      next.workspaceId === currentRoute.workspaceId &&
      context.projectId === currentRoute.projectId &&
      context.workspaceId === currentRoute.workspaceId
    ) {
      currentRoute = { ...currentRoute, filters: next.filters ?? {} };
      updateNavigation();
      renderResourceState(store.getState());
      return;
    }
    applyRoute(parseRoute(window.location.hash), { replace: true });
  }

  async function bootstrap() {
    bootstrapGeneration += 1;
    const requestedGeneration = bootstrapGeneration;
    const preferredRoute = currentRoute;
    setStatus("正在连接只读 API…");
    setSnapshotState("连接中", "info");
    renderBody(
      loadingState(document, `正在读取${PAGE_LABELS[preferredRoute.page]}…`),
    );
    try {
      const [healthPayload, repositoriesPayload] = await Promise.all([
        api.health(),
        api.repositories(),
      ]);
      if (requestedGeneration !== bootstrapGeneration) return;
      serviceMeta = healthPayload?.meta ?? repositoriesPayload?.meta ?? null;
      repositories = Array.isArray(repositoriesPayload?.repositories)
        ? repositoriesPayload.repositories
        : [];
      applyRoute(parseRoute(window.location.hash), { replace: true });
    } catch (error) {
      if (requestedGeneration !== bootstrapGeneration) return;
      repositories = [];
      renderContextControls(null);
      updateSnapshotIdentity();
      setSnapshotState("连接失败", "danger");
      renderBody(errorState(document, messageForError(error), bootstrap));
      setStatus("只读 API 连接失败。");
    }
  }

  function handleRepositoryChange(nextProjectId) {
    const repository = selectedRepository(repositories, nextProjectId);
    const worktree = repository?.worktrees?.find((candidate) => worktreeIsBrowsable(candidate));
    if (!repository || !worktree) return;
    applyRoute(
      {
        page: currentRoute.page,
        projectId: String(repository.project_id),
        workspaceId: String(worktree.workspace_id),
        filters: {},
      },
      { replace: false },
    );
  }

  function handleWorktreeChange(nextWorkspaceId) {
    const repository = selectedRepository(repositories, repositoryDropdown.getValue());
    const worktree = repository?.worktrees?.find(
      (candidate) => String(candidate.workspace_id) === nextWorkspaceId,
    );
    if (!repository || !worktree) return;
    applyRoute(
      {
        page: currentRoute.page,
        projectId: String(repository.project_id),
        workspaceId: String(worktree.workspace_id),
        filters: {},
      },
      { replace: false },
    );
  }

  refreshButton.addEventListener("click", () => {
    forceNextLoad = true;
    bootstrap();
  });

  function closeMenu() {
    if (moreMenu) moreMenu.hidden = true;
    moreButton?.setAttribute("aria-expanded", "false");
  }

  moreButton?.addEventListener("click", () => {
    if (!moreMenu) return;
    const open = moreMenu.hidden;
    moreMenu.hidden = !open;
    moreButton.setAttribute("aria-expanded", String(open));
  });

  copyLinkButton.addEventListener("click", async () => {
    closeMenu();
    try {
      if (!navigator.clipboard?.writeText) throw new Error("clipboard unavailable");
      await navigator.clipboard.writeText(window.location.href);
      setStatus("当前只读链接已复制。");
      setSnapshotState("链接已复制", "ok");
    } catch {
      setStatus("无法复制链接，请从地址栏手动复制。");
    }
  });

  copyCommitButton?.addEventListener("click", async () => {
    closeMenu();
    const commit = store.getState().resources[resourceForPage(currentRoute.page)].meta?.commit_id;
    try {
      if (!commit) throw new Error("no commit");
      if (!navigator.clipboard?.writeText) throw new Error("clipboard unavailable");
      await navigator.clipboard.writeText(commit);
      setStatus("提交哈希已复制。");
    } catch {
      setStatus("无法复制提交哈希。");
    }
  });

  /* The user's rail preference persists across sessions. */
  function applySidebarState(collapsed) {
    if (!app) return;
    app.dataset.sidebar = collapsed ? "collapsed" : "expanded";
    sidebarToggle.textContent = collapsed ? "»" : "«";
    sidebarToggle.setAttribute("aria-label", collapsed ? "展开侧边导航" : "折叠侧边导航");
    sidebarToggle.setAttribute("title", collapsed ? "展开侧边导航" : "折叠侧边导航");
    try {
      windowRef?.localStorage?.setItem?.("asgs.sidebar", collapsed ? "collapsed" : "expanded");
    } catch {
      /* localStorage unavailable (privacy mode): the preference just won't persist. */
    }
  }
  applySidebarState((windowRef?.localStorage?.getItem?.("asgs.sidebar")) === "collapsed");

  sidebarToggle?.addEventListener("click", () => {
    if (!app) return;
    applySidebarState(app.dataset.sidebar !== "collapsed");
  });

  /* Re-render only when a table-density / layout breakpoint is actually
     crossed, so resizing within a band never disturbs the open page. */
  let resizeTimer = null;
  let lastDensity = null;
  window.addEventListener("resize", () => {
    const width = window?.innerWidth ?? 0;
    const density = width >= 1600 ? "wide" : width >= 1200 ? "mid" : "compact";
    if (density === lastDensity) return;
    lastDensity = density;
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => renderResourceState(store.getState()), 150);
  });

  window.addEventListener("hashchange", handleHashChange);
  const unsubscribe = store.subscribe(() =>
    renderCoalescer.request(() => renderResourceState(store.getState())),
  );
  bootstrap();

  return Object.freeze({
    bootstrap,
    store,
    repositoryDropdown,
    worktreeDropdown,
    dispose() {
      unsubscribe();
      window.removeEventListener("hashchange", handleHashChange);
    },
  });
}


if (typeof document !== "undefined" && typeof window !== "undefined") {
  createWorkbenchApp();
}
