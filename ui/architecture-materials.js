/**
 * Soft attachments between core records and ArchitectureGuide sections.
 *
 * Attachments are committed assets (`git_links`) or local Todo-only assets
 * (`local_todo_links`, marked `source=local`). The browser never fabricates a
 * Git link for a Todo: Todo attachments only read the local source. For Git
 * subjects the join is atomic — attachments render only when
 * `architecture.snapshot_commit` equals the subject resource's `meta.commit_id`,
 * so a refresh never mixes cross-snapshot data. A repeated mismatch is a
 * visible notice, not an invitation to combine unrelated snapshots.
 *
 * The same component renders attachments inside every detail view (plans,
 * work-items, editor Requirement/TestCase sub-views). The editor page cannot
 * pass props through its sub-view wrapper, so `setArchitectureContext` /
 * `getArchitectureContext` share the committed architecture read with the
 * Requirement and TestCase sub-views only.
 */

import { element, linkable } from "./components.js";


const TODO_KIND = "Todo";


function canonicalSubjectKind(kind) {
  return kind === "todo" ? TODO_KIND : kind;
}


/**
 * Only a Git subject is bound to the snapshot identity: the architecture
 * payload and the subject resource must have been read from the same commit.
 * Todo attachments are local and never go through this gate.
 */
export function joinConsistent(architecture, subjectCommitId) {
  return Boolean(
    architecture &&
    typeof architecture.snapshot_commit === "string" &&
    architecture.snapshot_commit.length > 0 &&
    typeof subjectCommitId === "string" &&
    subjectCommitId === architecture.snapshot_commit,
  );
}


/**
 * Resolve the soft-link materials attached to one subject. Todo subjects read
 * only `local_todo_links`; every other subject kind reads `git_links`. The
 * guide/section contents never reverse-declare their owning subjects.
 */
export function materialsForSubject(architecture, { kind, id }) {
  if (!architecture || !kind || !id) return [];
  const isTodo = canonicalSubjectKind(kind) === TODO_KIND;
  const source = isTodo ? architecture.local_todo_links : architecture.git_links;
  if (!Array.isArray(source)) return [];
  const materials = [];
  for (const link of source) {
    const subject = link?.subject ?? {};
    if (subject.kind !== kind || subject.id !== id) continue;
    for (const material of Array.isArray(link.materials) ? link.materials : []) {
      materials.push(material);
    }
  }
  return materials;
}


/**
 * One honest verdict per render: absent (no architecture data at all),
 * snapshot_mismatch (Git subject read from a different commit), or consistent
 * (materials may still be empty — nothing is attached).
 */
export function resolveArchitectureMaterials(architecture, { kind, id }, subjectCommitId) {
  if (!architecture) return { state: "absent", materials: [] };
  const isTodo = canonicalSubjectKind(kind) === TODO_KIND;
  if (!isTodo && !joinConsistent(architecture, subjectCommitId)) {
    return { state: "snapshot_mismatch", materials: [] };
  }
  return { state: "consistent", materials: materialsForSubject(architecture, { kind, id }) };
}


function materialRow(document, material, architecture, formatLink) {
  const row = element(document, "div", "arch__materials-item");
  row.dataset.testid = "architecture-material";
  const guideId = material?.guide_id;
  const guide = (architecture.guides ?? []).find((candidate) => candidate.id === guideId) ?? null;

  if (!guide) {
    /* The link survived but the guide did not: an honest unavailable state. */
    const missing = element(document, "span", "arch__materials-missing", "参考资料不可用");
    missing.dataset.testid = "architecture-material-unavailable";
    row.append(missing);
    if (guideId) {
      row.append(element(document, "span", "arch__materials-guide-id mono", guideId));
    }
    if (material?.note) row.append(element(document, "p", "arch__materials-note", material.note));
    return row;
  }

  const title = formatLink
    ? linkable(document, {
        label: guide.title ?? guide.id,
        href: formatLink("architecture", { selected: guide.id }),
        className: "arch__materials-guide",
      })
    : element(document, "span", "arch__materials-guide", guide.title ?? guide.id);
  const head = element(document, "div", "arch__materials-head");
  head.append(title);
  row.append(head);

  const sections = element(document, "div", "arch__materials-sections");
  for (const sectionId of Array.isArray(material?.section_ids) ? material.section_ids : []) {
    const section = (guide.sections ?? []).find((candidate) => candidate.id === sectionId) ?? null;
    if (!section) {
      const missing = element(document, "span", "arch__materials-missing", "原参考节已不存在");
      missing.dataset.testid = "architecture-material-section-missing";
      missing.setAttribute("title", sectionId);
      sections.append(missing);
      continue;
    }
    const chip = formatLink
      ? linkable(document, {
          label: section.title ?? section.id,
          href: formatLink("architecture", { selected: guide.id, focus: section.id }),
          className: "arch__materials-section",
        })
      : element(document, "span", "arch__materials-section", section.title ?? section.id);
    sections.append(chip);
  }
  row.append(sections);
  if (material?.note) row.append(element(document, "p", "arch__materials-note", material.note));
  return row;
}


/**
 * Render the reference attachments for one subject detail, or null when there
 * is nothing honest to show (no architecture data, no attachments, or — for a
 * Git subject — a snapshot mismatch that must not be joined).
 */
export function renderArchitectureMaterials(document, {
  kind,
  id,
  architecture,
  subjectCommitId,
  formatLink = null,
}) {
  const resolved = resolveArchitectureMaterials(architecture, { kind, id }, subjectCommitId);
  if (resolved.state === "absent") return null;
  if (resolved.state === "snapshot_mismatch") {
    const notice = element(document, "p", "arch__materials-mismatch", "资料快照不一致，请刷新");
    notice.dataset.testid = "architecture-materials-mismatch";
    return notice;
  }
  if (!resolved.materials.length) return null;
  const wrap = element(document, "div", "arch__materials");
  wrap.dataset.testid = "architecture-materials";
  for (const material of resolved.materials) {
    wrap.append(materialRow(document, material, architecture, formatLink));
  }
  return wrap;
}


/* ---- shared context for the editor sub-views (requirements / test-cases) ---- */

let sharedContext = { architecture: null, subjectCommitId: null };


export function setArchitectureContext(context) {
  sharedContext = {
    architecture: null,
    subjectCommitId: null,
    ...(context ?? {}),
  };
}


export function getArchitectureContext() {
  return sharedContext;
}
