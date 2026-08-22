/**
 * Custom modal / confirm dialog.
 *
 * Replaces native `alert` / `confirm` for all new business flows: the dialog
 * renders as a scrim + panel with a title, body, optional footer, and an
 * Escape / scrim-click close path. Nothing in the workbench calls the native
 * dialogs anymore.
 */

import { element } from "../components.js";

/**
 * A modal overlay. Returns `{ node, close }`; the caller appends `node` to the
 * page it owns. `footer` may be a single node or an array of buttons. Clicking
 * the scrim or pressing Escape (when `dismissible`) calls `onClose`.
 */
export function modal(document, {
  title = "",
  body = null,
  footer = null,
  onClose = () => {},
  testId = "modal",
  dismissible = true,
  labelledBy = null,
} = {}) {
  const scrimNode = element(document, "div", "modal-scrim");
  scrimNode.dataset.testid = `${testId}-scrim`;

  const panel = element(document, "div", "modal");
  panel.dataset.testid = testId;
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-modal", "true");
  if (labelledBy) panel.setAttribute("aria-labelledby", labelledBy);
  else if (title) panel.setAttribute("aria-label", title);

  const head = element(document, "div", "modal__head");
  head.append(element(document, "h2", "modal__title", title));
  if (dismissible) {
    const close = element(document, "button", "button button--icon modal__close", "✕");
    close.type = "button";
    close.dataset.testid = `${testId}-close`;
    close.setAttribute("aria-label", "关闭");
    close.setAttribute("title", "关闭");
    close.addEventListener("click", onClose);
    head.append(close);
  }
  panel.append(head);

  const bodyNode = element(document, "div", "modal__body");
  if (Array.isArray(body)) bodyNode.append(...body);
  else if (body) bodyNode.append(body);
  panel.append(bodyNode);

  if (footer) {
    const footerNode = element(document, "div", "modal__footer");
    if (Array.isArray(footer)) footerNode.append(...footer);
    else footerNode.append(footer);
    panel.append(footerNode);
  }

  scrimNode.append(panel);
  scrimNode.addEventListener("click", (event) => {
    if (dismissible && event.target === scrimNode) onClose();
  });
  panel.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && dismissible) onClose();
  });
  if (typeof panel.focus === "function") panel.focus();

  return Object.freeze({
    node: scrimNode,
    panel,
    close: onClose,
  });
}

/**
 * A confirm dialog with 确认 / 取消 buttons. `onConfirm` fires on the primary
 * button (and not on scrim/Escape, which only cancel). Returns the same shape
 * as `modal` so callers can close or replace it uniformly.
 */
export function confirmDialog(document, {
  title = "确认操作",
  message = "",
  confirmLabel = "确认",
  cancelLabel = "取消",
  danger = false,
  onConfirm = () => {},
  onCancel = () => {},
  testId = "confirm-dialog",
} = {}) {
  let settled = false;
  const finish = (confirmed) => {
    if (settled) return;
    settled = true;
    if (typeof dialog.node.remove === "function") dialog.node.remove();
    else dialog.node.replaceChildren();
    if (confirmed) onConfirm();
    else onCancel();
  };

  const cancelButton = element(document, "button", "button button--quiet", cancelLabel);
  cancelButton.type = "button";
  cancelButton.dataset.testid = `${testId}-cancel`;
  cancelButton.addEventListener("click", () => finish(false));

  const confirmButton = element(document, "button", `button${danger ? " button--danger" : ""}`, confirmLabel);
  confirmButton.type = "button";
  confirmButton.dataset.testid = `${testId}-confirm`;
  confirmButton.addEventListener("click", () => finish(true));

  const dialog = modal(document, {
    title,
    body: element(document, "p", "modal__message", message),
    footer: [cancelButton, confirmButton],
    testId,
    onClose: () => finish(false),
  });

  return Object.freeze({
    node: dialog.node,
    panel: dialog.panel,
    close: () => finish(false),
  });
}
