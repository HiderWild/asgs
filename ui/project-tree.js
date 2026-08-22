function ownerDocument(container) {
  if (!container?.ownerDocument) throw new Error("A project tree container needs an owner document.");
  return container.ownerDocument;
}


function indexForest(forest) {
  const parents = new Map();
  const nodes = new Map();
  const visit = (branch, parentId = null) => {
    for (const node of branch) {
      nodes.set(node.id, node);
      parents.set(node.id, parentId);
      visit(node.children ?? [], node.id);
    }
  };
  visit(forest);
  return { nodes, parents };
}


function isVisibleInTree(branch, moduleId, expandedIds) {
  for (const node of branch) {
    if (node.id === moduleId) return true;
    if (expandedIds.has(node.id) && isVisibleInTree(node.children ?? [], moduleId, expandedIds)) {
      return true;
    }
  }
  return false;
}


function treeItemFor(container, moduleId) {
  return Array.from(container.querySelectorAll("[data-module-id]")).find(
    (item) => item.dataset.moduleId === moduleId && item.getAttribute("role") === "treeitem",
  ) ?? null;
}


function focusTreeItem(container, moduleId, { scroll = false } = {}) {
  const item = treeItemFor(container, moduleId);
  if (scroll && typeof item?.scrollIntoView === "function") item.scrollIntoView({ block: "nearest" });
  if (typeof item?.focus === "function") item.focus();
  return item;
}


export function renderProjectTree(
  container,
  {
    forest = [],
    selectedModuleId = null,
    expandedIds = new Set(),
    onExpandedChange = null,
    onSelect = () => {},
    highlight = null,
  } = {},
) {
  const document = ownerDocument(container);
  const expanded = new Set(expandedIds);
  const { parents } = indexForest(forest);
  const selectedIsVisible = Boolean(selectedModuleId)
    && isVisibleInTree(forest, selectedModuleId, expanded);
  const highlightNeedle = highlight ? String(highlight).trim().toLowerCase() : "";
  const matchesHighlight = (node) =>
    !highlightNeedle || `${node.id} ${node.name ?? ""} ${node.summary ?? ""}`.toLowerCase().includes(highlightNeedle);
  const visibleIds = [];
  let tabStopAssigned = false;
  const tree = document.createElement("div");
  tree.className = "project-tree";
  tree.setAttribute("data-project-tree", "");
  tree.setAttribute("role", "tree");
  tree.setAttribute("aria-label", "项目结构模块树");

  const publishExpansion = (nextExpanded, focusId = null) => {
    if (onExpandedChange) {
      onExpandedChange(nextExpanded, focusId);
      return;
    }
    renderProjectTree(container, {
      forest,
      selectedModuleId,
      expandedIds: nextExpanded,
      onSelect,
    });
    if (focusId) focusTreeItem(container, focusId);
  };

  const renderBranch = (branch, host) => {
    for (const node of branch) {
      visibleIds.push(node.id);
      const item = document.createElement("div");
      const children = node.children ?? [];
      item.className = "project-tree-item";
      item.dataset.moduleId = node.id;
      item.setAttribute("role", "treeitem");
      if (matchesHighlight(node)) item.classList.add("is-highlighted");
      if (children.length) {
        const count = document.createElement("span");
        count.className = "project-tree-item__count";
        count.textContent = String(children.length);
        count.setAttribute("aria-hidden", "true");
        item.append(count);
      }
      const isTabStop = node.id === selectedModuleId || (!selectedIsVisible && !tabStopAssigned);
      if (isTabStop) tabStopAssigned = true;
      item.setAttribute("tabindex", isTabStop ? "0" : "-1");
      item.setAttribute("aria-selected", String(node.id === selectedModuleId));
      if (children.length) {
        item.setAttribute("aria-expanded", String(expanded.has(node.id)));
        const twisty = document.createElement("span");
        twisty.className = "project-tree-item__twisty";
        twisty.setAttribute("aria-hidden", "true");
        twisty.textContent = expanded.has(node.id) ? "▼" : "▶";
        item.append(twisty);
      } else {
        const spacer = document.createElement("span");
        spacer.className = "project-tree-item__twisty";
        spacer.setAttribute("aria-hidden", "true");
        item.append(spacer);
      }
      const label = document.createElement("span");
      label.className = "project-tree-item__label";
      label.textContent = node.name;
      if (node.name) label.setAttribute("title", node.name);
      item.append(label);
      item.addEventListener("click", (event) => {
        event.stopPropagation();
        onSelect(node.id === selectedModuleId ? null : node.id);
      });
      item.addEventListener("keydown", (event) => {
        event.stopPropagation();
        const currentIndex = visibleIds.indexOf(node.id);
        if (event.key === "ArrowDown" && currentIndex < visibleIds.length - 1) {
          event.preventDefault();
          focusTreeItem(container, visibleIds[currentIndex + 1]);
        } else if (event.key === "ArrowUp" && currentIndex > 0) {
          event.preventDefault();
          focusTreeItem(container, visibleIds[currentIndex - 1]);
        } else if (event.key === "ArrowRight" && children.length) {
          event.preventDefault();
          if (!expanded.has(node.id)) {
            const nextExpanded = new Set(expanded).add(node.id);
            publishExpansion(nextExpanded, node.id);
          } else {
            focusTreeItem(container, children[0].id);
          }
        } else if (event.key === "ArrowLeft") {
          event.preventDefault();
          if (children.length && expanded.has(node.id)) {
            const nextExpanded = new Set(expanded);
            nextExpanded.delete(node.id);
            publishExpansion(nextExpanded, node.id);
          } else if (parents.get(node.id)) {
            focusTreeItem(container, parents.get(node.id));
          }
        } else if (event.key === "Home") {
          event.preventDefault();
          focusTreeItem(container, visibleIds[0]);
        } else if (event.key === "End") {
          event.preventDefault();
          focusTreeItem(container, visibleIds.at(-1));
        } else if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onSelect(node.id === selectedModuleId ? null : node.id);
        }
      });
      host.append(item);
      if (children.length && expanded.has(node.id)) {
        const group = document.createElement("div");
        group.className = "project-tree-group";
        group.setAttribute("role", "group");
        renderBranch(children, group);
        item.append(group);
      }
    }
  };

  if (forest.length) renderBranch(forest, tree);
  else {
    const empty = document.createElement("p");
    empty.textContent = "当前提交没有项目结构模块。";
    tree.append(empty);
  }
  container.replaceChildren(tree);
  return Object.freeze({
    focusModule(moduleId, options) {
      return focusTreeItem(container, moduleId, options);
    },
  });
}


/* ---------- ArchitectureGuide section tree ---------- */

function sectionItemFor(container, sectionId) {
  return Array.from(container.querySelectorAll("[data-section-id]")).find(
    (item) => item.dataset.sectionId === sectionId && item.getAttribute("role") === "treeitem",
  ) ?? null;
}


function focusSectionItem(container, sectionId, { scroll = false } = {}) {
  const item = sectionItemFor(container, sectionId);
  if (scroll && typeof item?.scrollIntoView === "function") item.scrollIntoView({ block: "nearest" });
  if (typeof item?.focus === "function") item.focus();
  return item;
}


/**
 * The section tree is structural: roots are the sections no other section
 * points to, and each section's children are its relation targets. It shares
 * the module tree's keyboard navigation but never the module/parent semantics.
 */
export function renderSectionTree(
  container,
  {
    forest = [],
    selectedSectionId = null,
    expandedIds = new Set(),
    onExpandedChange = null,
    onSelect = () => {},
    guideTitle = null,
  } = {},
) {
  const document = ownerDocument(container);
  const expanded = new Set(expandedIds);
  const { parents } = indexForest(forest);
  const selectedIsVisible = Boolean(selectedSectionId)
    && isVisibleInTree(forest, selectedSectionId, expanded);
  const visibleIds = [];
  let tabStopAssigned = false;
  const tree = document.createElement("div");
  tree.className = "project-tree";
  tree.setAttribute("data-project-tree", "");
  tree.setAttribute("role", "tree");
  tree.setAttribute("aria-label", guideTitle ? `架构章节树 · ${guideTitle}` : "架构章节树");

  const publishExpansion = (nextExpanded, focusId = null) => {
    if (onExpandedChange) {
      onExpandedChange(nextExpanded, focusId);
      return;
    }
    renderSectionTree(container, {
      forest,
      selectedSectionId,
      expandedIds: nextExpanded,
      onSelect,
      guideTitle,
    });
    if (focusId) focusSectionItem(container, focusId);
  };

  const renderBranch = (branch, host) => {
    for (const node of branch) {
      visibleIds.push(node.id);
      const item = document.createElement("div");
      const children = node.children ?? [];
      item.className = "project-tree-item";
      item.dataset.sectionId = node.id;
      item.setAttribute("role", "treeitem");
      if (children.length) {
        const count = document.createElement("span");
        count.className = "project-tree-item__count";
        count.textContent = String(children.length);
        count.setAttribute("aria-hidden", "true");
        item.append(count);
      }
      const isTabStop = node.id === selectedSectionId || (!selectedIsVisible && !tabStopAssigned);
      if (isTabStop) tabStopAssigned = true;
      item.setAttribute("tabindex", isTabStop ? "0" : "-1");
      item.setAttribute("aria-selected", String(node.id === selectedSectionId));
      if (children.length) {
        item.setAttribute("aria-expanded", String(expanded.has(node.id)));
        const twisty = document.createElement("span");
        twisty.className = "project-tree-item__twisty";
        twisty.setAttribute("aria-hidden", "true");
        twisty.textContent = expanded.has(node.id) ? "▼" : "▶";
        item.append(twisty);
      } else {
        const spacer = document.createElement("span");
        spacer.className = "project-tree-item__twisty";
        spacer.setAttribute("aria-hidden", "true");
        item.append(spacer);
      }
      const label = document.createElement("span");
      label.className = "project-tree-item__label";
      label.textContent = node.title;
      if (node.title) label.setAttribute("title", node.title);
      item.append(label);
      item.addEventListener("click", (event) => {
        event.stopPropagation();
        onSelect(node.id === selectedSectionId ? null : node.id);
      });
      item.addEventListener("keydown", (event) => {
        event.stopPropagation();
        const currentIndex = visibleIds.indexOf(node.id);
        if (event.key === "ArrowDown" && currentIndex < visibleIds.length - 1) {
          event.preventDefault();
          focusSectionItem(container, visibleIds[currentIndex + 1]);
        } else if (event.key === "ArrowUp" && currentIndex > 0) {
          event.preventDefault();
          focusSectionItem(container, visibleIds[currentIndex - 1]);
        } else if (event.key === "ArrowRight" && children.length) {
          event.preventDefault();
          if (!expanded.has(node.id)) {
            const nextExpanded = new Set(expanded).add(node.id);
            publishExpansion(nextExpanded, node.id);
          } else {
            focusSectionItem(container, children[0].id);
          }
        } else if (event.key === "ArrowLeft") {
          event.preventDefault();
          if (children.length && expanded.has(node.id)) {
            const nextExpanded = new Set(expanded);
            nextExpanded.delete(node.id);
            publishExpansion(nextExpanded, node.id);
          } else if (parents.get(node.id)) {
            focusSectionItem(container, parents.get(node.id));
          }
        } else if (event.key === "Home") {
          event.preventDefault();
          focusSectionItem(container, visibleIds[0]);
        } else if (event.key === "End") {
          event.preventDefault();
          focusSectionItem(container, visibleIds.at(-1));
        } else if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onSelect(node.id === selectedSectionId ? null : node.id);
        }
      });
      host.append(item);
      if (children.length && expanded.has(node.id)) {
        const group = document.createElement("div");
        group.className = "project-tree-group";
        group.setAttribute("role", "group");
        renderBranch(children, group);
        item.append(group);
      }
    }
  };

  if (forest.length) renderBranch(forest, tree);
  else {
    const empty = document.createElement("p");
    empty.textContent = "当前提交没有架构章节。";
    tree.append(empty);
  }
  container.replaceChildren(tree);
  return Object.freeze({
    focusSection(sectionId, options) {
      return focusSectionItem(container, sectionId, options);
    },
  });
}
