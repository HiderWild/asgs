/**
 * Constrained local editor for static core records.
 *
 * This module is the write half of the editor: it renders structured field
 * controls (never free-form YAML, paths, or raw mutation patches) and builds
 * the closed /core-actions tagged-union payloads. Every write carries a
 * request_id and an expected_revision; a conflict surfaces the current
 * revision so the draft can be retried instead of silently overwritten.
 */

import { element } from "./components.js";

/** Closed core static record types the local editor may write. */
export const EDITABLE_RECORD_TYPES = Object.freeze([
  "Requirement",
  "Task",
  "AgentBootstrapProfile",
  "ModuleTestCase",
  "UserJourneyTestCase",
]);

/** Contract types are read-only in this phase; bindings too. */
export const READONLY_RECORD_TYPES = Object.freeze([
  "HttpContract",
  "CliContract",
  "EventContract",
  "FileContract",
  "CallableContract",
  "TestBinding",
]);

const REQUEST_TYPES = Object.freeze([
  "new_feature",
  "behavior_change",
  "bug_fix",
  "performance_target",
  "stability_problem",
  "security_problem",
  "platform_support",
  "data_migration",
]);

const LIFECYCLE_STATUSES = Object.freeze(["active", "retired"]);

/* The generic CRUD create path requires these lifecycle/status fields to be
   present with a server-valid value (see the mutation policy's _CREATE_INITIAL).
   Task.create requires status="planned"; AgentBootstrapProfile.create requires
   status="active"; Requirement/TestCases require the active lifecycle status.
   The first option is the server-valid default so a plain create succeeds. */
const TASK_STATUSES = Object.freeze([
  "planned",
  "active",
  "blocked",
  "completed",
  "rework_required",
  "cancelled",
]);
const PROFILE_STATUSES = Object.freeze([
  "active",
  "planned",
  "blocked",
  "completed",
  "rework_required",
  "cancelled",
]);

/* Lifecycle/status fields are required on CREATE (the server 422s a create that
   omits them) but they are lifecycle-owned and cannot be changed through the
   generic update path (the mutation policy forbids them).  They therefore render
   (and are emitted) only on a create form, never on an edit form. */
const LIFECYCLE_FIELDS = Object.freeze(new Set(["lifecycle_status", "status", "definition_status"]));

const REQUEST_DETAILS_FIELDS = Object.freeze({
  new_feature: [
    ["desired_behavior", "text"],
    ["affected_users", "text-list"],
  ],
  behavior_change: [
    ["current_behavior", "text"],
    ["expected_behavior", "text"],
  ],
  bug_fix: [
    ["reproduction_steps", "text-list"],
    ["actual_result", "text"],
    ["expected_result", "text"],
    ["affected_environments", "text-list"],
  ],
  performance_target: [
    ["metric", "text"],
    ["current_value", "text"],
    ["target_value", "text"],
    ["unit", "text"],
    ["measurement_environment", "text"],
  ],
  stability_problem: [
    ["failure_pattern", "text"],
    ["triggering_conditions", "text-list"],
    ["expected_reliability", "text"],
  ],
  security_problem: [
    ["affected_boundary", "text"],
    ["observable_risk", "text"],
    ["protected_detail_refs", "text-list"],
  ],
  platform_support: [
    ["target_platforms", "text-list"],
    ["current_support", "text"],
    ["expected_support", "text"],
  ],
  data_migration: [
    ["source_data", "text"],
    ["target_format", "text"],
    ["compatibility_period", "text"],
    ["recovery_method", "text"],
  ],
});

const USER_STORY_FIELDS = Object.freeze([
  ["story_id", "text"],
  ["actor", "text"],
  ["situation", "textarea"],
  ["action", "textarea"],
  ["expected_result", "textarea"],
]);

const ACCEPTANCE_CRITERION_FIELDS = Object.freeze([
  ["criterion_id", "text"],
  ["description", "textarea"],
  ["verification_method", "text"],
  ["required_evidence_kinds", "text-list"],
]);

const CHANGE_RESTRICTION_FIELDS = Object.freeze([
  ["rule_id", "text"],
  ["kind", "select", ["path", "behavior", "interface", "data"]],
  ["description", "textarea"],
  ["path_rule", "text"],
  ["reason", "textarea"],
]);

const PLANNED_CHANGE_FIELDS = Object.freeze([
  ["operation", "select", ["create", "modify", "delete", "rename", "migrate"]],
  ["target_paths", "text-list"],
  ["expected_after", "textarea"],
  ["expected_absence", "textarea"],
  ["from_path", "text"],
  ["to_path", "text"],
]);

const JOURNEY_STEP_FIELDS = Object.freeze([
  ["step_id", "text"],
  ["action", "textarea"],
  ["execution_method", "text"],
  ["required_evidence_kinds", "text-list"],
  ["expected_ui_change", "textarea"],
  ["expected_backend_effect", "textarea"],
]);

/**
 * Editable field layout per record type. `id`/`type`/`_meta` and lifecycle
 * fields that use dedicated actions are intentionally absent. Each entry is
 * [field, control, ...options]. Controls: text, textarea, integer, boolean,
 * select(enum), text-list, object-list(fields), tagged-union(request details).
 */
const RECORD_FIELD_LAYOUTS = Object.freeze({
  Requirement: Object.freeze([
    ["summary", "text"],
    ["description", "textarea"],
    ["request_type", "select", REQUEST_TYPES],
    ["request_details", "tagged-union", "request_type", REQUEST_DETAILS_FIELDS],
    ["user_stories", "object-list", "User Story", USER_STORY_FIELDS],
    ["acceptance_criteria", "object-list", "验收标准", ACCEPTANCE_CRITERION_FIELDS],
    ["must_not_happen", "text-list"],
    ["must_not_change", "object-list", "变更限制", CHANGE_RESTRICTION_FIELDS],
    ["lifecycle_status", "select", LIFECYCLE_STATUSES],
  ]),
  Task: Object.freeze([
    ["stage_id", "text"],
    ["summary", "text"],
    ["description", "textarea"],
    ["completion_requirement", "textarea"],
    ["planned_changes", "object-list", "计划变更", PLANNED_CHANGE_FIELDS],
    ["completion_conditions", "text-list"],
    ["depends_on_task_ids", "text-list"],
    ["status", "select", TASK_STATUSES],
  ]),
  AgentBootstrapProfile: Object.freeze([
    ["name", "text"],
    ["purpose", "textarea"],
    ["bootstrap_instructions", "textarea"],
    ["status", "select", PROFILE_STATUSES],
    ["focus", "textarea"],
    ["working_method", "textarea"],
    ["personality", "textarea"],
    ["communication_style", "textarea"],
    ["context_paths", "text-list"],
    ["preferred_tools", "text-list"],
    ["default_checks", "text-list"],
    ["common_failure_warnings", "text-list"],
    ["lifecycle_guidance", "textarea"],
  ]),
  ModuleTestCase: Object.freeze([
    ["summary", "text"],
    ["purpose", "textarea"],
    ["verifies_criterion_ids", "text-list"],
    ["required_platforms", "text-list"],
    ["required_evidence_kinds", "text-list"],
    ["target_module_id", "text"],
    ["inputs", "text-list"],
    ["expected_outputs", "text-list"],
    ["setup", "text-list"],
    ["fixtures", "text-list"],
    ["assertions", "text-list"],
    ["cleanup", "text-list"],
    ["definition_status", "select", LIFECYCLE_STATUSES],
  ]),
  UserJourneyTestCase: Object.freeze([
    ["summary", "text"],
    ["purpose", "textarea"],
    ["definition_status", "select", LIFECYCLE_STATUSES],
    ["verifies_criterion_ids", "text-list"],
    ["required_platforms", "text-list"],
    ["required_evidence_kinds", "text-list"],
    ["actor", "text"],
    ["starting_state", "textarea"],
    ["steps", "object-list", "旅程步骤", JOURNEY_STEP_FIELDS],
    ["cleanup", "text-list"],
  ]),
});


function array(value) {
  return Array.isArray(value) ? value : [];
}


function textToList(value) {
  if (Array.isArray(value)) return value.filter(Boolean);
  return String(value ?? "")
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}


function listToText(value) {
  return array(value).join("\n");
}


function normalizeJsonValue(control, raw) {
  if (control === "integer") {
    if (raw === null || raw === undefined || raw === "") return null;
    const parsed = Number(raw);
    return Number.isFinite(parsed) ? parsed : null;
  }
  if (control === "boolean") return raw === true || raw === "true" || raw === "on";
  if (control === "text-list") return textToList(raw ?? "");
  if (control === "object-list") return raw ?? [];
  if (control === "tagged-union") return raw ?? null;
  return raw === null || raw === undefined ? "" : String(raw);
}


function fieldDefault(control, options) {
  if (control === "boolean") return false;
  if (control === "integer") return 0;
  if (control === "text-list") return [];
  if (control === "object-list") return [];
  if (control === "select") return options?.[0] ?? "";
  if (control === "tagged-union") return null;
  return "";
}


function textInput(document, { value, onInput, placeholder = "", type = "text" }) {
  const input = element(document, "input", "editor__input");
  input.type = type;
  input.value = value === null || value === undefined ? "" : String(value);
  if (placeholder) input.placeholder = placeholder;
  input.addEventListener("input", () => onInput(input.value));
  input.addEventListener("change", () => onInput(input.value));
  return input;
}


function textareaInput(document, { value, onInput, rows = 3 }) {
  const area = element(document, "textarea", "editor__input editor__input--multiline");
  area.rows = rows;
  area.value = value === null || value === undefined ? "" : String(value);
  area.addEventListener("input", () => onInput(area.value));
  area.addEventListener("change", () => onInput(area.value));
  return area;
}


function selectInput(document, { options, value, onInput }) {
  const select = element(document, "select", "editor__input");
  for (const option of options) {
    const optionNode = element(document, "option", null, option);
    optionNode.value = option;
    if (option === value) optionNode.selected = true;
    select.append(optionNode);
  }
  select.addEventListener("change", () => onInput(select.value));
  return select;
}


function checkboxInput(document, { value, onInput }) {
  const label = element(document, "label", "editor__check");
  const box = element(document, "input", null);
  box.type = "checkbox";
  box.checked = value === true;
  box.addEventListener("change", () => onInput(box.checked));
  label.append(box, element(document, "span", null, "允许"));
  return label;
}


function listInput(document, { value, onInput, placeholder = "每行一项" }) {
  const area = textareaInput(document, {
    value: listToText(value),
    onInput: (text) => onInput(textToList(text)),
    rows: 3,
  });
  area.setAttribute("aria-label", placeholder);
  area.placeholder = placeholder;
  return area;
}


function objectRowInputs(document, fields, initial, onChange, rowTestId) {
  const values = new Map();
  for (const [name, control, ...options] of fields) {
    if (control !== "object-list") {
      values.set(name, initial?.[name] ?? fieldDefault(control, options[0]));
    }
  }
  const nodes = {};
  for (const [name, control, ...options] of fields) {
    if (control === "object-list") continue;
    const update = (next) => {
      values.set(name, next);
      /* The server rejects empty business text (planned-change variants only
         carry the fields they declare), so drop empty-string fields here too. */
      const patched = {};
      for (const [key, value] of values) {
        if (typeof value === "string" && value === "") continue;
        patched[key] = value;
      }
      onChange(patched);
    };
    const label = element(document, "label", "editor__row-field");
    label.append(element(document, "span", "editor__row-label", name));
    let controlNode;
    if (control === "textarea") {
      controlNode = textareaInput(document, { value: values.get(name), onInput: update, rows: 2 });
    } else if (control === "select") {
      controlNode = selectInput(document, { options: options[0] ?? [], value: values.get(name), onInput: update });
    } else if (control === "boolean") {
      controlNode = checkboxInput(document, { value: values.get(name), onInput: update });
    } else if (control === "integer") {
      controlNode = textInput(document, { value: values.get(name), onInput: update, type: "number" });
    } else if (control === "text-list") {
      controlNode = listInput(document, { value: values.get(name), onInput: update, placeholder: `${name}（每行一项）` });
    } else {
      controlNode = textInput(document, { value: values.get(name), onInput: update });
    }
    /* Expose a stable test id per object row + field so a real browser can drive
       the object-list editor (e.g. editor-user_stories-row-0-story_id). */
    const target = controlNode.matches?.("input, textarea, select")
      ? controlNode
      : controlNode.querySelector?.("input, textarea, select");
    if (rowTestId && target) target.dataset.testid = `${rowTestId}-${name}`;
    label.append(controlNode);
    nodes[name] = label;
  }
  return nodes;
}


function objectListEditor(document, { label, fields, value, onChange, testId }) {
  const wrap = element(document, "div", "editor__object-list");
  wrap.dataset.testid = testId;
  const items = array(value).map((item) => ({ ...item }));
  const rows = element(document, "div", "editor__object-rows");

  const render = () => {
    rows.replaceChildren();
    items.forEach((item, index) => {
      const row = element(document, "div", "editor__object-row");
      const rowTestId = `${testId}-row-${index}`;
      row.dataset.testid = rowTestId;
      const inputs = objectRowInputs(document, fields, item, (patched) => {
        items[index] = patched;
        onChange(items.map((entry) => ({ ...entry })));
      }, rowTestId);
      const remove = element(document, "button", "button button--quiet", "删除");
      remove.type = "button";
      remove.addEventListener("click", () => {
        items.splice(index, 1);
        onChange(items.map((entry) => ({ ...entry })));
        render();
      });
      row.append(...Object.values(inputs), remove);
      rows.append(row);
    });
  };
  render();

  const add = element(document, "button", "button button--quiet", `添加${label}`);
  add.type = "button";
  add.addEventListener("click", () => {
    const blank = {};
    for (const [name, control, ...options] of fields) {
      if (control !== "object-list") blank[name] = fieldDefault(control, options[0]);
    }
    items.push(blank);
    onChange(items.map((entry) => ({ ...entry })));
    render();
  });
  wrap.append(rows, add);
  return wrap;
}


/**
 * Render one editable field control. `value` is the current JSON value;
 * `onChange` receives the normalized next value.
 */
export function renderFieldEditor(document, field, control, value, onChange, options = {}) {
  if (control === "textarea") {
    return textareaInput(document, { value, onInput: onChange });
  }
  if (control === "integer") {
    return textInput(document, { value, onInput: onChange, type: "number" });
  }
  if (control === "boolean") {
    return checkboxInput(document, { value, onInput: onChange });
  }
  if (control === "select") {
    return selectInput(document, { options: options.options ?? [], value, onInput: onChange });
  }
  if (control === "text-list") {
    return listInput(document, { value, onInput: onChange, placeholder: `${field}（每行一项）` });
  }
  if (control === "object-list") {
    return objectListEditor(document, {
      label: options.label ?? field,
      fields: options.fields ?? [],
      value,
      onChange,
      testId: options.testId ?? `editor-${field}`,
    });
  }
  if (control === "tagged-union") {
    const discriminator = options.discriminator ?? "request_type";
    const discriminatorValue = options.discriminatorValue ?? "";
    const fieldMap = options.fieldMap ?? {};
    const variantFields = fieldMap[discriminatorValue] ?? [];
    const unionWrap = element(document, "div", "editor__union");
    const current = value && typeof value === "object" ? value : {};
    const objectRows = objectListEditor(document, {
      label: "项",
      fields: variantFields,
      value: variantFields.length ? [current] : [],
      onChange(next) {
        /* Re-emit the discriminator so the emitted tagged union carries the
           request_type its variant requires (the variant fields never render the
           discriminator itself). */
        const row = next[0] ?? null;
        onChange(row === null ? null : { ...row, [discriminator]: discriminatorValue });
      },
      testId: `editor-${field}-details`,
    });
    unionWrap.append(element(document, "p", "editor__hint", `字段随 ${discriminator} 变化`));
    unionWrap.append(objectRows);
    return unionWrap;
  }
  return textInput(document, { value, onInput: onChange });
}


/**
 * Build a structured form for one record. `record` is the current working-tree
 * card ({record_id, record_type, revision, fields}) or null for a new record.
 * Returns the form container and a `readValues()` getter producing a normalized
 * fields object.
 */
export function buildRecordForm(document, { recordType, record = null, onChanged = () => {} }) {
  const layout = RECORD_FIELD_LAYOUTS[recordType];
  if (!layout) return null;
  /* Lifecycle/status fields are needed on create but are lifecycle-owned and
     cannot be updated through the generic path; drop them on an edit form so the
     update never tries to write them (which the mutation policy would reject). */
  const isEdit = record !== null;
  const activeLayout = isEdit ? layout.filter(([field]) => !LIFECYCLE_FIELDS.has(field)) : layout;
  const source = record?.fields ?? {};
  const values = new Map();
  for (const [field, control, ...options] of activeLayout) {
    const existing = source[field];
    values.set(field, existing === undefined ? fieldDefault(control, options[0]) : existing);
  }

  const form = element(document, "div", "editor__form");
  form.dataset.testid = "core-record-editor-form";
  const entries = new Map(); // field -> { wrap, label, control, options }

  function renderControl(field, control, options) {
    /* The layout tuple is [field, control, ...options] and the meaning of the
       trailing options depends on the control type:
         - select:        options[0] = enum values
         - object-list:   options[0] = display label, options[1] = sub-field defs
         - tagged-union:  discriminator + field map (passed explicitly below)
       The object-list branch must therefore forward label + fields from the
       correct indices, otherwise rows render with no inputs and the "add" button
       shows the raw sub-field array as its label. */
    let fieldOptions;
    if (control === "object-list") {
      fieldOptions = { label: options[0], fields: options[1] };
    } else if (control === "tagged-union") {
      fieldOptions = {
        options: options[0],
        label: options[1],
        fields: options[2],
        discriminator: "request_type",
        discriminatorValue: values.get("request_type"),
        fieldMap: REQUEST_DETAILS_FIELDS,
      };
    } else {
      fieldOptions = { options: options[0], label: options[1], fields: options[2] };
    }
    const controlNode = renderFieldEditor(document, field, control, values.get(field), (next) => {
      setField(field, next);
    }, fieldOptions);
    if (controlNode && controlNode.dataset) controlNode.dataset.testid = `editor-${field}`;
    return controlNode;
  }

  function setField(field, next) {
    values.set(field, next);
    const entry = entries.get(field);
    /* An object-list manages its own rows in place (its internal `items` array is
       the source of truth for its DOM and is flushed to `values` through
       onChange), so re-creating it on every keystroke/add would reset its row
       state and race with the browser.  Only re-render the non-object-list
       controls. */
    if (entry && entry.control !== "object-list") {
      const fresh = renderControl(field, entry.control, entry.options);
      entry.wrap.replaceChildren(entry.label, fresh);
      entry.control = fresh;
    }
    /* A changed request_type must re-render the request_details variant so the
       emitted tagged union matches the chosen discriminator. */
    if (field === "request_type") {
      const details = entries.get("request_details");
      if (details) {
        const fresh = renderControl("request_details", details.control, details.options);
        details.wrap.replaceChildren(details.label, fresh);
        details.control = fresh;
      }
    }
    onChanged();
  }

  for (const [field, control, ...options] of activeLayout) {
    const wrap = element(document, "label", "editor__field");
    const label = element(document, "span", "editor__label", field);
    const controlNode = renderControl(field, control, options);
    entries.set(field, { wrap, label, control, options });
    wrap.append(label, controlNode);
    form.append(wrap);
  }

  return {
    form,
    readValues() {
      const fields = {};
      for (const [field, control] of activeLayout) {
        const current = values.get(field);
        if (current === null || current === undefined) continue;
        if (control === "object-list" || control === "tagged-union") {
          if (Array.isArray(current) && current.length) fields[field] = current;
          else if (current && typeof current === "object") fields[field] = current;
        } else if (control === "text" || control === "textarea") {
          /* The server rejects empty business text (e.g. an unfilled optional
             communication_style), so only emit non-empty strings.  Empty
             text-lists / object-lists / selects are emitted as-is. */
          if (current !== "") fields[field] = current;
        } else {
          fields[field] = current;
        }
      }
      return fields;
    },
  };
}


/* ---------- closed /core-actions payload builders ---------- */

function requestId() {
  /* A short unique id per write; the server treats it as idempotency scope. */
  return `ui-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}


export function createRecordAction({ workspaceId, recordType, recordId, fields }) {
  return {
    action: "create_record",
    workspace_id: workspaceId,
    request_id: requestId(),
    record_type: recordType,
    record_id: recordId,
    expected_revision: 0,
    fields,
  };
}


export function updateRecordAction({ workspaceId, recordType, recordId, expectedRevision, fields }) {
  const operations = Object.entries(fields)
    .filter(([, value]) => value !== undefined)
    .map(([field, value]) => ({ op: "set", field, value }));
  return {
    action: "update_record",
    workspace_id: workspaceId,
    request_id: requestId(),
    record_type: recordType,
    record_id: recordId,
    expected_revision: expectedRevision,
    operations,
  };
}


export function deleteRecordAction({ workspaceId, recordType, recordId, expectedRevision }) {
  return {
    action: "delete_record",
    workspace_id: workspaceId,
    request_id: requestId(),
    record_type: recordType,
    record_id: recordId,
    expected_revision: expectedRevision,
  };
}


export function retireAction(action, { workspaceId, recordId, expectedRevision }) {
  return {
    action,
    workspace_id: workspaceId,
    request_id: requestId(),
    record_id: recordId,
    expected_revision: expectedRevision,
  };
}


/** Detect a revision conflict from a core-action error so the UI can retry. */
export function isRevisionConflict(error) {
  const code = String(error?.code ?? "").toUpperCase();
  return code === "REVISION_CONFLICT" || /revision.*(conflict|mismatch)|期望修订/i.test(
    String(error?.message ?? ""),
  );
}


export function currentRevision(record) {
  return record?.revision ?? 0;
}