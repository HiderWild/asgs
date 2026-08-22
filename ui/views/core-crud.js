import { element } from "../components.js";
import {
  buildRecordForm,
  createRecordAction,
  updateRecordAction,
  deleteRecordAction,
  retireAction,
  isRevisionConflict,
  currentRevision,
} from "../core-record-editor.js";


function editorNotice(document, message, testId) {
  const note = element(document, "p", "editor__notice", message);
  note.dataset.testid = testId;
  return note;
}


function array(value) {
  return Array.isArray(value) ? value : [];
}


function recordById(definitions, recordType, id) {
  return array(definitions).find(
    (definition) => definition.record_type === recordType && definition.record_id === id,
  ) ?? null;
}


function prettyId(record) {
  return record.fields?.summary ?? record.fields?.name ?? record.record_id;
}


/**
 * Shared CRUD sub-view for one simple static record type. Renders a working-tree
 * list, a create form, and an edit/retire panel for the selected record. Every
 * write flows through `write` (app-owned token + /core-actions dispatch).
 */
export function renderCoreCrud({
  document,
  recordType,
  title,
  definitions,
  selectedId,
  onSelect,
  onClearSelection,
  write,
  retiredAction,
  idHint = "record",
}) {
  const list = element(document, "section", "panel");
  list.dataset.testid = "editor-crud-list";
  list.append(element(document, "h3", "panel__title", `${title}（工作树）`));
  const rows = element(document, "ul", "rowlist");
  for (const definition of definitions) {
    const li = element(document, "li");
    const button = element(document, "button", "rowlist__item", `${definition.record_id} · ${prettyId(definition)}`);
    button.type = "button";
    button.dataset.testid = "editor-record-row";
    button.addEventListener("click", () => onSelect(definition.record_id));
    li.append(button);
    rows.append(li);
  }
  list.append(rows);
  if (!definitions.length) {
    list.append(editorNotice(document, "工作树中没有该类型记录。", "editor-empty-list"));
  }

  const createSection = element(document, "section", "editor__panel");
  createSection.dataset.testid = "editor-create-panel";
  createSection.append(element(document, "h3", "editor__panel-title", "新建"));
  const createForm = buildRecordForm(document, { recordType, record: null });
  const createButton = element(document, "button", "button button--primary", "创建工作树记录");
  createButton.type = "button";
  createButton.dataset.testid = "editor-create-submit";
  const createFeedback = element(document, "p", "editor__feedback", "");
  createFeedback.dataset.testid = "editor-write-feedback";
  createFeedback.setAttribute("aria-live", "polite");
  createSection.append(createForm.form, createButton, createFeedback);

  createButton.addEventListener("click", async () => {
    const fields = createForm.readValues();
    if (!fields.summary && !fields.name) {
      createFeedback.textContent = "请填写显示字段（summary 或 name）。";
      return;
    }
    const id = `${idHint}.${Date.now().toString(36)}`;
    createFeedback.textContent = "正在写入工作树…";
    try {
      const result = await write(createRecordAction({
        workspaceId: "workspace", recordType, recordId: id, fields,
      }));
      if (result?.error) throw result.error;
      createFeedback.textContent = "已写入工作树，提交后进入已提交视图。";
      onSelect(id);
    } catch (error) {
      createFeedback.textContent = isRevisionConflict(error)
        ? "修订冲突，请刷新后重试。"
        : `写入失败：${error?.message ?? "未知错误"}`;
    }
  });

  const selected = selectedId ? recordById(definitions, recordType, selectedId) : null;
  const editPanel = element(document, "section", "editor__panel");
  editPanel.dataset.testid = "editor-edit-panel";
  if (selected) {
    editPanel.append(
      element(document, "h3", "editor__panel-title", `${selected.record_id}（修订 ${currentRevision(selected)}）`),
    );
    const form = buildRecordForm(document, { recordType, record: selected });
    const saveButton = element(document, "button", "button button--primary", "更新工作树记录");
    saveButton.type = "button";
    saveButton.dataset.testid = "editor-update-submit";
    const feedbackNode = element(document, "p", "editor__feedback", "");
    feedbackNode.dataset.testid = "editor-write-feedback";
    feedbackNode.setAttribute("aria-live", "polite");
    editPanel.append(form.form, saveButton, feedbackNode);

    saveButton.addEventListener("click", async () => {
      const fields = form.readValues();
      feedbackNode.textContent = "正在写入工作树…";
      try {
        const result = await write(updateRecordAction({
          workspaceId: "workspace", recordType, recordId: selected.record_id,
          expectedRevision: currentRevision(selected), fields,
        }));
        if (result?.error) throw result.error;
        feedbackNode.textContent = "已写入工作树，提交后进入已提交视图。";
      } catch (error) {
        feedbackNode.textContent = isRevisionConflict(error)
          ? "修订冲突：记录已被其它写入修改，请刷新工作树后重试。"
          : `写入失败：${error?.message ?? "未知错误"}`;
      }
    });

    if (retiredAction) {
      const retireButton = element(document, "button", "button button--quiet", "停用（retire）");
      retireButton.type = "button";
      retireButton.dataset.testid = "editor-retire-submit";
      retireButton.addEventListener("click", async () => {
        feedbackNode.textContent = "正在写入工作树…";
        try {
          const result = await write(retireAction(retiredAction, {
            workspaceId: "workspace",
            recordId: selected.record_id,
            expectedRevision: currentRevision(selected),
          }));
          if (result?.error) throw result.error;
          feedbackNode.textContent = "已停用并写入工作树。";
          onClearSelection();
        } catch (error) {
          feedbackNode.textContent = isRevisionConflict(error)
            ? "修订冲突，请刷新工作树后重试。"
            : `写入失败：${error?.message ?? "未知错误"}`;
        }
      });
      editPanel.append(retireButton);
    }
    const deleteButton = element(document, "button", "button button--quiet", "安全删除（delete）");
    deleteButton.type = "button";
    deleteButton.dataset.testid = "editor-delete-submit";
    deleteButton.addEventListener("click", async () => {
      feedbackNode.textContent = "正在写入工作树…";
      try {
        const result = await write(deleteRecordAction({
          workspaceId: "workspace",
          recordType,
          recordId: selected.record_id,
          expectedRevision: currentRevision(selected),
        }));
        if (result?.error) throw result.error;
        feedbackNode.textContent = "已安全删除并写入工作树。";
        onClearSelection();
      } catch (error) {
        feedbackNode.textContent = isRevisionConflict(error)
          ? "修订冲突：记录已被其它写入修改，请刷新工作树后重试。"
          : `写入失败：${error?.message ?? "未知错误"}`;
      }
    });
    editPanel.append(deleteButton);
    const closeButton = element(document, "button", "button button--quiet", "关闭详情");
    closeButton.type = "button";
    closeButton.addEventListener("click", () => onClearSelection());
    editPanel.append(closeButton);
  } else {
    editPanel.append(editorNotice(document, "从列表选择一条记录以编辑，或使用上方表单新建。", "editor-select-hint"));
  }

  return [list, createSection, editPanel];
}