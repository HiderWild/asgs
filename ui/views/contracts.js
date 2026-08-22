import { element } from "../components.js";


function array(value) {
  return Array.isArray(value) ? value : [];
}


/**
 * Committed read-only Contract + TestBinding list/detail. In this phase these
 * are modified through the MCP/local API, not the browser editor; the page
 * still renders the exact committed wiring a business test would see.
 */
export function renderContracts({
  document,
  definitions = null,
  testBindings = [],
  selectedId = null,
  onSelect = () => {},
  onClearSelection = () => {},
}) {
  const contracts = array(definitions?.contracts);
  const bindings = array(testBindings);

  const list = element(document, "section", "panel");
  list.dataset.testid = "contracts-readonly";
  list.append(element(document, "h3", "panel__title", "已提交契约"));
  const rows = element(document, "ul", "rowlist");
  for (const contract of contracts) {
    const li = element(document, "li");
    const button = element(document, "button", "rowlist__item", `${contract.id} · ${contract.type}`);
    button.type = "button";
    button.dataset.testid = "contract-row";
    button.addEventListener("click", () => onSelect(contract.id));
    li.append(button);
    rows.append(li);
  }
  list.append(rows);
  if (!contracts.length) {
    list.append(element(document, "p", "panel__note", "当前提交没有契约记录。"));
  }

  const selected = contracts.find((contract) => contract.id === selectedId) ?? null;
  const detail = element(document, "section", "editor__panel");
  detail.dataset.testid = "contract-detail";
  if (selected) {
    detail.append(
      element(document, "h3", "editor__panel-title", selected.id),
      element(document, "p", "editor__notice", `类型 ${selected.type} · 版本 ${selected.version}`),
      element(document, "p", "editor__notice", `所属组件 ${selected.owner_component_id} · 状态 ${selected.status}`),
    );
    detail.append(element(document, "button", "button button--quiet", "关闭详情"))
      .addEventListener("click", () => onClearSelection());
  } else {
    detail.append(element(document, "p", "editor__notice", "从列表选择一条契约以查看其已提交定义。"));
  }

  const bindingPanel = element(document, "section", "panel");
  bindingPanel.dataset.testid = "bindings-readonly";
  bindingPanel.append(element(document, "h3", "panel__title", "已提交接线（TestBinding）"));
  const bindingRows = element(document, "ul", "rowlist");
  for (const binding of bindings) {
    bindingRows.append(
      element(
        document,
        "li",
        null,
        `${binding.id} · ${binding.test_case_id} · ${binding.test_method} · ${binding.binding_state}`,
      ),
    );
  }
  bindingPanel.append(bindingRows);
  if (!bindings.length) {
    bindingPanel.append(element(document, "p", "panel__note", "当前提交没有 TestBinding 接线。"));
  }

  return [list, detail, bindingPanel];
}