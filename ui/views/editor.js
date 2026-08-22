import { element, fieldList, pageHead, segmented } from "../components.js";
import { renderCoreCrud } from "./core-crud.js";
import { renderRequirements } from "./requirements.js";
import { renderAgentProfiles } from "./agent-profiles.js";
import { renderTestCases } from "./test-cases.js";
import { renderContracts } from "./contracts.js";
import { renderPlanEditor } from "./plan-editor.js";


const EDITOR_TYPES = Object.freeze([
  ["requirements", "需求", "Requirement"],
  ["plans", "计划", "Plan + Stage"],
  ["tasks", "任务", "Task"],
  ["profiles", "配置", "AgentBootstrapProfile"],
  ["test-cases", "测试", "TestCase"],
  ["contracts", "契约", "Contract / Binding"],
]);


function array(value) {
  return Array.isArray(value) ? value : [];
}


function recordById(definitions, recordType, id) {
  return array(definitions).find(
    (definition) => definition.record_type === recordType && definition.record_id === id,
  ) ?? null;
}


function typeLabel(type) {
  const entry = EDITOR_TYPES.find(([, , recordType]) => recordType === type);
  return entry ? entry[1] : type;
}


function editorNotice(document, message, testId) {
  const note = element(document, "p", "editor__notice", message);
  note.dataset.testid = testId;
  return note;
}


function writeFeedback(document, { pending, message, tone = "neutral" }) {
  const wrap = element(document, "div", `editor__feedback${tone === "danger" ? " editor__feedback--danger" : ""}`);
  wrap.dataset.testid = "editor-write-feedback";
  wrap.setAttribute("aria-live", "polite");
  wrap.textContent = pending ? "正在写入工作树…" : message;
  return wrap;
}


/**
 * The top-level editor page. It renders one committed/canary notice, a
 * working-tree status line, the sub-view tabs, and the active sub-view.
 * Every write goes through `write` (app-owned token retrieval + dispatch).
 */
export function renderEditor(
  container,
  {
    document = container.ownerDocument,
    coreRecords = null,
    definitions = null,
    plans = null,
    committedStatus = "ready",
    filters = {},
    onFiltersChange = () => {},
    write = async () => ({ error: new Error("写入不可用") }),
    formatLink,
    desktop = true,
  } = {},
) {
  const committedNotice = committedStatus === "snapshot_conflict"
    ? editorNotice(
        document,
        "已提交计划与定义读取到了不同提交；为避免混合快照，本次不显示已提交定义。你的工作树编辑不受影响。",
        "editor-committed-conflict",
      )
    : null;
  const type = EDITOR_TYPES.some(([key]) => key === filters.type)
    ? filters.type
    : "requirements";
  const selectedId = filters.selected ?? null;

  const nav = segmented(document, {
    id: "editor-type-switch",
    options: EDITOR_TYPES.map(([key, label]) => [key, label]),
    value: type,
    label: "编辑类型",
    onChange: (key) => onFiltersChange({ type: key, selected: null }),
    optionTestId: (key) => `editor-type-${key}`,
  });

  const committedCount = {
    requirements: array(definitions?.requirements).length,
    agent_profiles: array(definitions?.agent_profiles).length,
    contracts: array(definitions?.contracts).length,
    test_cases: array(definitions?.test_cases).length,
    test_bindings: array(definitions?.test_bindings).length,
  };

  const children = [
    pageHead(document, "编辑工作树", {
      meta: "写入未提交核心记录；提交后进入已提交视图",
    }),
    editorNotice(
      document,
      "此处编辑工作树中的静态核心记录。每个写入都会携带修订号；冲突时保留你的输入并显示当前修订。表单不提供任意 YAML、路径或原始变更。",
      "editor-intro",
    ),
    nav,
  ];
  if (committedNotice) children.push(committedNotice);

  const coreDefinitions = array(coreRecords?.definitions);
  const workingCount = coreDefinitions.length;

  if (type === "requirements") {
    children.push(...renderRequirements({
      document,
      definitions: coreDefinitions.filter((item) => item.record_type === "Requirement"),
      committedCount: committedCount.requirements,
      selectedId,
      onSelect: (id) => onFiltersChange({ type, selected: id }),
      onClearSelection: () => onFiltersChange({ type, selected: null }),
      write,
      feedback: writeFeedback,
      recordById,
    }));
  } else if (type === "plans") {
    children.push(...renderPlanEditor({
      document,
      coreRecords,
      committedPlans: array(plans?.plans),
      committedStages: array(plans?.stages),
      selectedId,
      onSelect: (id) => onFiltersChange({ type, selected: id }),
      onClearSelection: () => onFiltersChange({ type, selected: null }),
      write,
      feedback: writeFeedback,
    }));
  } else if (type === "tasks") {
    children.push(...renderTasks({
      document,
      definitions: coreDefinitions.filter((item) => item.record_type === "Task"),
      selectedId,
      onSelect: (id) => onFiltersChange({ type, selected: id }),
      onClearSelection: () => onFiltersChange({ type, selected: null }),
      write,
      feedback: writeFeedback,
      recordById,
      typeLabel,
    }));
  } else if (type === "profiles") {
    children.push(...renderAgentProfiles({
      document,
      definitions: coreDefinitions.filter(
        (item) => item.record_type === "AgentBootstrapProfile",
      ),
      committedCount: committedCount.agent_profiles,
      selectedId,
      onSelect: (id) => onFiltersChange({ type, selected: id }),
      onClearSelection: () => onFiltersChange({ type, selected: null }),
      write,
      feedback: writeFeedback,
      recordById,
    }));
  } else if (type === "test-cases") {
    children.push(...renderTestCases({
      document,
      definitions: coreDefinitions.filter(
        (item) => item.record_type === "ModuleTestCase" || item.record_type === "UserJourneyTestCase",
      ),
      committedCount: committedCount.test_cases,
      selectedId,
      onSelect: (id) => onFiltersChange({ type, selected: id }),
      onClearSelection: () => onFiltersChange({ type, selected: null }),
      write,
      feedback: writeFeedback,
      recordById,
    }));
  } else if (type === "contracts") {
    children.push(...renderContracts({
      document,
      definitions,
      testBindings: array(definitions?.test_bindings),
      selectedId,
      onSelect: (id) => onFiltersChange({ type, selected: id }),
      onClearSelection: () => onFiltersChange({ type, selected: null }),
    }));
  }

  children.push(
    fieldList(document, [
      ["工作树记录", `${workingCount} 条`],
      ["来源", "working_tree（未提交，未进入已提交视图）"],
    ]),
  );

  container.replaceChildren(...children);
}


/** Task sub-view delegates to the shared structured CRUD renderer. */
function renderTasks({ document, definitions, selectedId, onSelect, onClearSelection, write }) {
  return renderCoreCrud({
    document,
    recordType: "Task",
    title: "任务",
    definitions,
    selectedId,
    onSelect,
    onClearSelection,
    write,
    retiredAction: null,
    idHint: "task",
  });
}
