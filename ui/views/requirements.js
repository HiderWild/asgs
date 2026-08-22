import { element } from "../components.js";
import { getArchitectureContext, renderArchitectureMaterials } from "../architecture-materials.js";
import { renderCoreCrud } from "./core-crud.js";


export function renderRequirements({ document, definitions, selectedId, onSelect, onClearSelection, write }) {
  const children = renderCoreCrud({
    document,
    recordType: "Requirement",
    title: "需求",
    definitions,
    selectedId,
    onSelect,
    onClearSelection,
    write,
    retiredAction: "retire_requirement",
    idHint: "req",
  });
  /* Committed architecture attachments for the selected working-tree record.
     The editor page passes no props through, so the shared context carries the
     committed architecture read and its snapshot identity. */
  const materials = renderArchitectureMaterials(document, {
    kind: "Requirement",
    id: selectedId,
    ...getArchitectureContext(),
  });
  if (materials) {
    const panel = element(document, "section", "editor__panel");
    panel.dataset.testid = "editor-architecture-materials";
    panel.append(element(document, "h3", "editor__panel-title", "参考资料"), materials);
    children.push(panel);
  }
  return children;
}
