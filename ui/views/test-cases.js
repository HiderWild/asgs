import { element } from "../components.js";
import { getArchitectureContext, renderArchitectureMaterials } from "../architecture-materials.js";
import { renderCoreCrud } from "./core-crud.js";


function attachmentsPanel(document, definitions, selectedId) {
  const selected = Array.isArray(definitions)
    ? definitions.find((definition) => definition.record_id === selectedId)
    : null;
  /* The subject kind comes from the record itself: ModuleTestCase and
     UserJourneyTestCase are distinct Git subject kinds. */
  const materials = renderArchitectureMaterials(document, {
    kind: selected?.record_type ?? null,
    id: selectedId,
    ...getArchitectureContext(),
  });
  if (!materials) return null;
  const panel = element(document, "section", "editor__panel");
  panel.dataset.testid = "editor-architecture-materials";
  panel.append(element(document, "h3", "editor__panel-title", "参考资料"), materials);
  return panel;
}


export function renderTestCases({ document, definitions, selectedId, onSelect, onClearSelection, write }) {
  const moduleCases = definitions.filter((item) => item.record_type === "ModuleTestCase");
  const journeyCases = definitions.filter((item) => item.record_type === "UserJourneyTestCase");
  const children = [
    ...renderCoreCrud({
      document,
      recordType: "ModuleTestCase",
      title: "模块测试",
      definitions: moduleCases,
      selectedId,
      onSelect,
      onClearSelection,
      write,
      retiredAction: "retire_test_case",
      idHint: "test",
    }),
    ...renderCoreCrud({
      document,
      recordType: "UserJourneyTestCase",
      title: "用户旅程测试",
      definitions: journeyCases,
      selectedId,
      onSelect,
      onClearSelection,
      write,
      retiredAction: "retire_test_case",
      idHint: "test",
    }),
  ];
  const attachments = attachmentsPanel(document, definitions, selectedId);
  if (attachments) children.push(attachments);
  return children;
}
