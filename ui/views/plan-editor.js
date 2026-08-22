import { element } from "../components.js";
import { isRevisionConflict, currentRevision } from "../core-record-editor.js";


function array(value) {
  return Array.isArray(value) ? value : [];
}


function textToLines(value) {
  if (Array.isArray(value)) return value.filter(Boolean);
  return String(value ?? "").split("\n").map((line) => line.trim()).filter(Boolean);
}


function feedbackNode(document, testId) {
  const node = element(document, "p", "editor__feedback", "");
  node.dataset.testid = testId;
  node.setAttribute("aria-live", "polite");
  return node;
}


function planDraftFromForm(values) {
  return {
    plan_id: values.plan_id,
    summary: values.summary,
    description: values.description ?? "",
    requirement_ids: textToLines(values.requirement_ids),
    included_components: textToLines(values.included_components),
    included_paths: textToLines(values.included_paths),
    included_behaviors: textToLines(values.included_behaviors),
    excluded_components: textToLines(values.excluded_components),
    excluded_paths: textToLines(values.excluded_paths),
    excluded_behaviors: textToLines(values.excluded_behaviors),
  };
}


function stageDraftFromForm(values) {
  const draft = {
    stage_id: values.stage_id,
    ordinal: Number(values.ordinal) || 1,
    summary: values.summary,
    description: values.description ?? "",
    depends_on_stage_ids: textToLines(values.depends_on_stage_ids),
    entry_conditions: textToLines(values.entry_conditions),
    expected_results: textToLines(values.expected_results),
    completion_conditions: textToLines(values.completion_conditions),
  };
  if (values.speculative_start_forbidden === true || values.speculative_start_forbidden === "true") {
    draft.speculative_start_forbidden = true;
  }
  return draft;
}


/**
 * Build one field row and return { name, input } so values can be read back
 * without DOM queries (works for both real and Fake DOMs).
 */
function fieldRow(document, name, control, value, placeholder, testId) {
  const wrap = element(document, "label", "editor__field");
  wrap.append(element(document, "span", "editor__label", name));
  let input;
  if (control === "textarea") {
    input = element(document, "textarea", "editor__input editor__input--multiline");
    input.rows = 2;
    input.value = Array.isArray(value) ? value.join("\n") : String(value ?? "");
  } else {
    input = element(document, "input", "editor__input");
    input.type = control;
    input.value = String(value ?? "");
  }
  if (placeholder) input.placeholder = placeholder;
  input.dataset.testid = `${testId}-${name}`;
  wrap.append(input);
  return { name, control, input, wrap };
}


const PLAN_FIELD_DEFS = Object.freeze([
  ["plan_id", "text", "plan_id"],
  ["summary", "text", "summary"],
  ["description", "textarea", "description"],
  ["requirement_ids", "textarea", "需求（每行一项）"],
  ["included_components", "textarea", "纳入组件（每行一项）"],
  ["included_paths", "textarea", "纳入路径（每行一项）"],
  ["included_behaviors", "textarea", "纳入行为（每行一项）"],
  ["excluded_components", "textarea", "排除组件（每行一项）"],
  ["excluded_paths", "textarea", "排除路径（每行一项）"],
  ["excluded_behaviors", "textarea", "排除行为（每行一项）"],
]);

const STAGE_FIELD_DEFS = Object.freeze([
  ["stage_id", "text", "stage_id"],
  ["ordinal", "text", "序号"],
  ["summary", "text", "summary"],
  ["description", "textarea", "description"],
  ["depends_on_stage_ids", "textarea", "依赖阶段（每行一项）"],
  ["entry_conditions", "textarea", "进入条件（每行一项）"],
  ["expected_results", "textarea", "预期结果（每行一项）"],
  ["completion_conditions", "textarea", "完成条件（每行一项）"],
]);

/* update_plan_structure only reorders ordinal + dependencies; content fields
   (summary/description/conditions) are edited through the Plan bundle create
   or a delete+re-add, never silently discarded here. */
const STAGE_STRUCTURE_FIELD_DEFS = Object.freeze([
  ["ordinal", "text", "序号"],
  ["depends_on_stage_ids", "textarea", "依赖阶段（每行一项）"],
]);


function buildRows(document, defs, source, testId) {
  return defs.map(([name, control, placeholder]) =>
    fieldRow(document, name, control, source?.[name], placeholder, testId));
}


function readRows(rows) {
  const values = {};
  for (const entry of rows) {
    values[entry.name] = entry.input.value;
  }
  return values;
}


export function renderPlanEditor({
  document,
  coreRecords = null,
  committedPlans = [],
  committedStages = [],
  selectedId = null,
  onSelect = () => {},
  onClearSelection = () => {},
  write = async () => ({ error: new Error("写入不可用") }),
}) {
  const plans = array(coreRecords?.plans);
  const stages = array(coreRecords?.stages);

  const list = element(document, "section", "panel");
  list.dataset.testid = "editor-plan-list";
  list.append(element(document, "h3", "panel__title", "计划与阶段（工作树）"));
  const rows = element(document, "ul", "rowlist");
  for (const plan of plans) {
    const li = element(document, "li");
    const button = element(document, "button", "rowlist__item", `${plan.id} · ${plan.summary}`);
    button.type = "button";
    button.dataset.testid = "editor-plan-row";
    button.addEventListener("click", () => onSelect(plan.id));
    li.append(button);
    rows.append(li);
  }
  list.append(rows);
  if (!plans.length) {
    list.append(element(document, "p", "panel__note", "工作树中没有 Plan 记录。"));
  }

  /* ---- create plan + stages ---- */
  const createSection = element(document, "section", "editor__panel");
  createSection.dataset.testid = "editor-create-plan-panel";
  createSection.append(element(document, "h3", "editor__panel-title", "新建 Plan bundle"));
  const planRows = buildRows(document, PLAN_FIELD_DEFS, {}, "editor-create-plan");
  createSection.append(...planRows.map((entry) => entry.wrap));

  const stageRowsContainer = element(document, "div", "editor__object-rows");
  const draftStageRowSets = [];
  const renderStages = () => {
    stageRowsContainer.replaceChildren();
    draftStageRowSets.forEach((entry, index) => {
      const row = element(document, "div", "editor__object-row");
      row.dataset.testid = "editor-create-stage-row";
      row.append(...entry.map((field) => field.wrap));
      const remove = element(document, "button", "button button--quiet", "删除");
      remove.type = "button";
      remove.addEventListener("click", () => {
        draftStageRowSets.splice(index, 1);
        renderStages();
      });
      row.append(remove);
      stageRowsContainer.append(row);
    });
  };
  const addStageButton = element(document, "button", "button button--quiet", "添加阶段");
  addStageButton.type = "button";
  addStageButton.dataset.testid = "editor-add-stage";
  addStageButton.addEventListener("click", () => {
    draftStageRowSets.push(buildRows(document, STAGE_FIELD_DEFS, { ordinal: String(draftStageRowSets.length + 1) }, "editor-create-stage"));
    renderStages();
  });
  const planCreateFeedback = feedbackNode(document, "editor-plan-write-feedback");
  const createButton = element(document, "button", "button button--primary", "创建工作树 Plan bundle");
  createButton.type = "button";
  createButton.dataset.testid = "editor-create-plan-submit";
  createButton.addEventListener("click", async () => {
    const plan = planDraftFromForm(readRows(planRows));
    if (!plan.plan_id || !plan.summary) {
      planCreateFeedback.textContent = "请填写 plan_id 与 summary。";
      return;
    }
    if (!plan.description || !plan.requirement_ids.length || !plan.included_paths.length) {
      planCreateFeedback.textContent = "Plan 需要 description、至少一个 requirement_ids 与至少一个 included_paths。";
      return;
    }
    const stagesPayload = draftStageRowSets.map((rows) => stageDraftFromForm(readRows(rows)));
    if (!stagesPayload.length) {
      planCreateFeedback.textContent = "请至少添加一个阶段。";
      return;
    }
    for (const stage of stagesPayload) {
      if (!stage.description || !stage.completion_conditions.length) {
        planCreateFeedback.textContent = "每个阶段都需要 description 与至少一个 completion_conditions。";
        return;
      }
    }
    planCreateFeedback.textContent = "正在写入工作树…";
    try {
      const result = await write({
        action: "create_plan_with_stages",
        workspace_id: "workspace",
        request_id: `ui-${Date.now().toString(36)}`,
        plan,
        stages: stagesPayload,
      });
      if (result?.error) throw result.error;
      planCreateFeedback.textContent = "已写入工作树，提交后进入已提交视图。";
      onSelect(plan.plan_id);
    } catch (error) {
      planCreateFeedback.textContent = isRevisionConflict(error)
        ? "修订冲突，请刷新后重试。"
        : `写入失败：${error?.message ?? "未知错误"}`;
    }
  });
  createSection.append(stageRowsContainer, addStageButton, createButton, planCreateFeedback);

  /* ---- edit selected plan structure ---- */
  const editPanel = element(document, "section", "editor__panel");
  editPanel.dataset.testid = "editor-edit-plan-panel";
  const selectedPlan = plans.find((plan) => plan.id === selectedId) ?? null;
  if (selectedPlan) {
    const planStages = stages.filter((stage) => stage.plan_id === selectedPlan.id);
    editPanel.dataset.totalStages = String(stages.length);
    editPanel.dataset.planStageCount = String(planStages.length);
    editPanel.append(element(document, "h3", "editor__panel-title", `${selectedPlan.id}（修订 ${currentRevision(selectedPlan)}）`));
    const updateRows = element(document, "div", "editor__object-rows");
    const structureEditors = planStages.map((stage) => {
      const row = element(document, "div", "editor__object-row");
      row.dataset.testid = "editor-stage-structure-row";
      const rows = buildRows(document, STAGE_STRUCTURE_FIELD_DEFS, stage, "editor-struct-stage");
      const remove = element(document, "button", "button button--quiet", "删除阶段");
      remove.type = "button";
      remove.addEventListener("click", async () => {
        const feedback = feedbackNode(document, "editor-plan-write-feedback");
        row.append(feedback);
        feedback.textContent = "正在写入工作树…";
        try {
          const result = await write({
            action: "delete_plan_stage",
            workspace_id: "workspace",
            request_id: `ui-${Date.now().toString(36)}`,
            plan_id: selectedPlan.id,
            stage_id: stage.id,
            expected_revision: currentRevision(stage),
          });
          if (result?.error) throw result.error;
          feedback.textContent = "已写入工作树。";
        } catch (error) {
          feedback.textContent = error?.message ?? "写入失败。";
        }
      });
      row.append(...rows.map((field) => field.wrap), remove);
      return { row, rows };
    });
    updateRows.append(...structureEditors.map((entry) => entry.row));
    if (!planStages.length) {
      const note = element(document, "p", "editor__notice");
      note.dataset.testid = "editor-plan-no-stages";
      note.textContent = "该计划没有阶段。";
      updateRows.append(note);
    }
    const structureFeedback = feedbackNode(document, "editor-plan-write-feedback");
    const updateButton = element(document, "button", "button button--primary", "更新阶段结构（ordinal/依赖）");
    updateButton.type = "button";
    updateButton.dataset.testid = "editor-update-structure-submit";
    updateButton.addEventListener("click", async () => {
      const stageUpdates = structureEditors.map(({ rows }, index) => {
        const values = readRows(rows);
        const stage = planStages[index];
        return {
          stage_id: stage.id,
          expected_revision: currentRevision(stage),
          ordinal: Number(values.ordinal) || stage.ordinal,
          depends_on_stage_ids: textToLines(values.depends_on_stage_ids),
        };
      });
      structureFeedback.textContent = "正在写入工作树…";
      try {
        const result = await write({
          action: "update_plan_structure",
          workspace_id: "workspace",
          request_id: `ui-${Date.now().toString(36)}`,
          plan_id: selectedPlan.id,
          stage_updates: stageUpdates,
        });
        if (result?.error) throw result.error;
        structureFeedback.textContent = "已写入工作树，提交后进入已提交视图。";
      } catch (error) {
        structureFeedback.textContent = isRevisionConflict(error)
          ? "修订冲突，请刷新工作树后重试。"
          : `写入失败：${error?.message ?? "未知错误"}`;
      }
    });
    const closeButton = element(document, "button", "button button--quiet", "关闭详情");
    closeButton.type = "button";
    closeButton.addEventListener("click", () => onClearSelection());
    editPanel.append(updateRows, updateButton, structureFeedback, closeButton);
  } else {
    editPanel.append(element(document, "p", "editor__notice", "从列表选择一个计划以调整其阶段结构。"));
  }

  return [list, createSection, editPanel];
}