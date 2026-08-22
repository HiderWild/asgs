const DEFAULT_API_BASE = "http://127.0.0.1:9125";

export function apiBaseFromLocation(search = window.location.search) {
  const supplied = new URLSearchParams(search).get("api");
  return (supplied || DEFAULT_API_BASE).replace(/\/+$/, "");
}

export class ReadOnlyApiError extends Error {
  constructor(message, { status = null, code, details = null, cause } = {}) {
    super(message, cause === undefined ? undefined : { cause });
    this.name = "ReadOnlyApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

function selectedResourcePath(projectId, workspaceId, resource) {
  return (
    `/api/v2/repositories/${encodeURIComponent(projectId)}` +
    `/worktrees/${encodeURIComponent(workspaceId)}/${resource}`
  );
}


function committedSnapshotId(payload) {
  const commitId = payload?.meta?.commit_id;
  return typeof commitId === "string" && commitId ? commitId : null;
}


function committedPairResult(plans, definitions, { retryCount }) {
  const planCommitId = committedSnapshotId(plans);
  const definitionCommitId = committedSnapshotId(definitions);
  if (planCommitId !== null && planCommitId === definitionCommitId) {
    return Object.freeze({
      status: "ready",
      retry_count: retryCount,
      meta: plans.meta,
      plans,
      definitions,
      observed_commit_ids: Object.freeze([planCommitId, definitionCommitId]),
    });
  }
  return null;
}


/**
 * Read the two committed Plan resources as one immutable UI snapshot.
 *
 * The HTTP API deliberately serves them as independent resources. A commit can
 * move between those two reads, so the browser may retry one complete pair
 * once. It never returns a hybrid: a repeated mismatch is a visible snapshot
 * conflict rather than an invitation to combine unrelated payloads.
 */
export async function fetchCommittedPlanPair(api, projectId, workspaceId) {
  if (typeof api?.plans !== "function" || typeof api?.definitions !== "function") {
    throw new TypeError("Committed Plan reads require plans() and definitions() API methods.");
  }

  const readPair = () => Promise.all([
    api.plans(projectId, workspaceId),
    api.definitions(projectId, workspaceId),
  ]);
  const [firstPlans, firstDefinitions] = await readPair();
  const initial = committedPairResult(firstPlans, firstDefinitions, { retryCount: 0 });
  if (initial) return initial;

  const [plans, definitions] = await readPair();
  const retried = committedPairResult(plans, definitions, { retryCount: 1 });
  if (retried) return retried;

  return Object.freeze({
    status: "snapshot_conflict",
    retry_count: 1,
    meta: null,
    plans: null,
    definitions: null,
    observed_commit_ids: Object.freeze([committedSnapshotId(plans), committedSnapshotId(definitions)]),
  });
}


async function responseJson(response) {
  try {
    return await response.json();
  } catch (cause) {
    throw new ReadOnlyApiError("只读 API 返回了无法解析的 JSON。", {
      status: response.status,
      code: "invalid_json",
      cause,
    });
  }
}

export class ReadOnlyApi {
  constructor(baseUrl = apiBaseFromLocation(), fetcher = globalThis.fetch) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.fetcher = fetcher;
  }

  async request(path) {
    let response;
    try {
      response = await this.fetcher.call(globalThis, `${this.baseUrl}${path}`, {
        method: "GET",
        headers: { Accept: "application/json" },
      });
    } catch (cause) {
      throw new ReadOnlyApiError("无法连接只读 API。请确认服务正在运行。", {
        status: null,
        code: "network_error",
        cause,
      });
    }
    const payload = await responseJson(response);
    if (!response.ok) {
      const backendError =
        payload && typeof payload === "object" && !Array.isArray(payload)
          ? payload.error
          : null;
      const structured =
        backendError && typeof backendError === "object" && !Array.isArray(backendError);
      throw new ReadOnlyApiError(
        structured && typeof backendError.message === "string" && backendError.message
          ? backendError.message
          : `只读 API 返回 ${response.status}。`,
        {
          status: response.status,
          code:
            structured && typeof backendError.code === "string" && backendError.code
              ? backendError.code
              : "http_error",
          details:
            structured && Object.hasOwn(backendError, "details") ? backendError.details : null,
        },
      );
    }
    return payload;
  }

  health() {
    return this.request("/api/v2/health");
  }

  repositories() {
    return this.request("/api/v2/repositories");
  }

  overview(projectId, workspaceId) {
    return this.request(selectedResourcePath(projectId, workspaceId, "overview"));
  }

  projectStructure(projectId, workspaceId) {
    return this.request(selectedResourcePath(projectId, workspaceId, "project-structure"));
  }

  architecture(projectId, workspaceId) {
    return this.request(selectedResourcePath(projectId, workspaceId, "architecture"));
  }

  plans(projectId, workspaceId) {
    return this.request(selectedResourcePath(projectId, workspaceId, "plans"));
  }

  definitions(projectId, workspaceId) {
    return this.request(selectedResourcePath(projectId, workspaceId, "definitions"));
  }

  todos(projectId, workspaceId) {
    return this.request(selectedResourcePath(projectId, workspaceId, "todos"));
  }

  tasks(projectId, workspaceId) {
    return this.request(selectedResourcePath(projectId, workspaceId, "tasks"));
  }

  testCases(projectId, workspaceId) {
    return this.request(selectedResourcePath(projectId, workspaceId, "test-cases"));
  }

  coreRecords(projectId, workspaceId) {
    return this.request(selectedResourcePath(projectId, workspaceId, "core-records"));
  }

  /* ---- local editor writes: the constrained /core-actions surface ---- */

  writeToken() {
    return this.request("/api/v2/write-token");
  }

  async coreAction(projectId, workspaceId, action, writeToken) {
    let response;
    try {
      response = await this.fetcher.call(
        globalThis,
        `${this.baseUrl}${selectedResourcePath(projectId, workspaceId, "core-actions")}`,
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-ASGS-Write-Token": String(writeToken),
          },
          body: JSON.stringify(action),
        },
      );
    } catch (cause) {
      throw new ReadOnlyApiError("无法连接只读 API。请确认服务正在运行。", {
        status: null,
        code: "network_error",
        cause,
      });
    }
    const payload = await responseJson(response);
    if (!response.ok) {
      const backendError =
        payload && typeof payload === "object" && !Array.isArray(payload)
          ? payload.error
          : null;
      const structured =
        backendError && typeof backendError === "object" && !Array.isArray(backendError);
      throw new ReadOnlyApiError(
        structured && typeof backendError.message === "string" && backendError.message
          ? backendError.message
          : `只读 API 返回 ${response.status}。`,
        {
          status: response.status,
          code:
            structured && typeof backendError.code === "string" && backendError.code
              ? backendError.code
              : "http_error",
          details:
            structured && Object.hasOwn(backendError, "details") ? backendError.details : null,
        },
      );
    }
    return payload;
  }

  async stream(resource, projectId, workspaceId, onEvent) {
    const path = selectedResourcePath(projectId, workspaceId, resource) + "/stream";
    let response;
    try {
      response = await this.fetcher.call(globalThis, `${this.baseUrl}${path}`, {
        method: "GET",
        headers: { Accept: "text/event-stream" },
      });
    } catch (cause) {
      throw new ReadOnlyApiError("无法连接只读 API。请确认服务正在运行。", {
        status: null,
        code: "network_error",
        cause,
      });
    }
    if (!response.ok) {
      throw new ReadOnlyApiError(`只读 API 返回 ${response.status}。`, {
        status: response.status,
        code: "http_error",
      });
    }
    if (!response.body) {
      throw new ReadOnlyApiError("只读 API 没有返回流式响应。", {
        status: response.status,
        code: "invalid_stream",
      });
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) !== -1) {
        const block = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const data = block
          .split("\n")
          .filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).trim())
          .join("\n");
        if (!data) continue;
        let event;
        try {
          event = JSON.parse(data);
        } catch (cause) {
          throw new ReadOnlyApiError("只读 API 返回了无法解析的流事件。", {
            code: "invalid_stream",
            cause,
          });
        }
        onEvent(event);
      }
    }
  }
}
