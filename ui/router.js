const ROUTE_PAGE_SET = new Set([
  "overview",
  "work-items",
  "plans",
  "architecture",
  "validation",
  "snapshot",
  "editor",
  /* Legacy routes stay parseable so existing links keep working. */
  "project-structure",
  "todos",
  "tasks",
  "tests",
  "activity",
]);

/**
 * Legacy entrypoints keep resolving, but they no longer occupy their own
 * navigation slot: "tests" → 验证, "activity" → 快照, and TODO/task both land
 * on the merged work-items page.
 */
export const LEGACY_PAGE_ALIASES = Object.freeze({
  "project-structure": { page: "architecture" },
  todos: { page: "work-items", filters: { type: "todo" } },
  tasks: { page: "work-items", filters: { type: "task" } },
  tests: { page: "validation" },
  activity: { page: "snapshot" },
});

/** Filter keys carried in the hash so a refresh restores the exact view. */
const FILTER_KEYS = Object.freeze([
  "type",
  "status",
  "priority",
  "coverage",
  "plan",
  "module",
  "level",
  "result",
  "q",
  "view",
  "mode",
  "sort",
  "sortDir",
  "selected",
  "focus",
  "relation",
  "evidence",
  "view2",
]);

const CONTEXT_KEYS = Object.freeze(["project", "workspace"]);


function contextValue(params, name) {
  const value = params.get(name);
  return value ? value : null;
}


export function parseRoute(hash) {
  const source = typeof hash === "string" ? hash : "";
  const route = source.startsWith("#") ? source.slice(1) : source;
  const queryStart = route.indexOf("?");
  const rawPath = queryStart === -1 ? route : route.slice(0, queryStart);
  const rawQuery = queryStart === -1 ? "" : route.slice(queryStart + 1);
  const candidate = rawPath.replace(/^\/+|\/+$/g, "");
  const params = new URLSearchParams(rawQuery);

  const filters = {};
  for (const key of FILTER_KEYS) {
    const value = params.get(key);
    if (value) filters[key] = value;
  }

  return {
    page: ROUTE_PAGE_SET.has(candidate) ? candidate : "overview",
    projectId: contextValue(params, "project"),
    workspaceId: contextValue(params, "workspace"),
    filters,
  };
}


/** Resolve a legacy route to its canonical page and seeded filters. */
export function canonicalRoute(route) {
  const alias = LEGACY_PAGE_ALIASES[route?.page];
  if (!alias) return route;
  return {
    ...route,
    page: alias.page,
    filters: { ...(alias.filters ?? {}), ...(route.filters ?? {}) },
  };
}


export function formatRoute(route) {
  const page = ROUTE_PAGE_SET.has(route?.page) ? route.page : "overview";
  const query = [];
  const append = (key, value) => {
    if (value === null || value === undefined || value === "") return;
    query.push(`${key}=${encodeURIComponent(String(value))}`);
  };
  append(CONTEXT_KEYS[0], route?.projectId);
  append(CONTEXT_KEYS[1], route?.workspaceId);
  for (const key of FILTER_KEYS) append(key, route?.filters?.[key]);
  return `#/${page}${query.length ? `?${query.join("&")}` : ""}`;
}
