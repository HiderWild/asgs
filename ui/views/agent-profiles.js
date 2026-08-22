import { renderCoreCrud } from "./core-crud.js";


export function renderAgentProfiles({ document, definitions, selectedId, onSelect, onClearSelection, write }) {
  return renderCoreCrud({
    document,
    recordType: "AgentBootstrapProfile",
    title: "Agent 配置",
    definitions,
    selectedId,
    onSelect,
    onClearSelection,
    write,
    retiredAction: "retire_agent_profile",
    idHint: "profile",
  });
}