/**
 * 模态对话框 / 选择器的键盘焦点约束。
 *
 * 只处理 Tab / Shift+Tab 在容器内的循环；Escape 等关闭键仍由各弹窗自己处理。
 */
const FOCUSABLE = [
  'a[href]',
  "button:not([disabled])",
  'input:not([disabled]):not([type="hidden"])',
  "select:not([disabled])",
  "textarea:not([disabled])",
  '[tabindex]:not([tabindex="-1"])',
].join(",");

export function focusableIn(container) {
  if (!container) return [];
  return [...container.querySelectorAll(FOCUSABLE)].filter((el) => {
    if (el.hasAttribute("hidden") || el.closest("[hidden]")) return false;
    if (el.getAttribute("aria-hidden") === "true") return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden") return false;
    return el.getClientRects().length > 0;
  });
}

/**
 * 把 Tab 焦点限制在 container 内；处理了返回 true（调用方无需再处理）。
 */
export function trapTabKey(event, container) {
  if (event.key !== "Tab" || !container) return false;
  const items = focusableIn(container);
  if (!items.length) {
    event.preventDefault();
    return true;
  }
  const first = items[0];
  const last = items[items.length - 1];
  const active = document.activeElement;
  const inside = container.contains(active);
  if (event.shiftKey) {
    if (!inside || active === first) {
      event.preventDefault();
      last.focus();
      return true;
    }
  } else if (!inside || active === last) {
    event.preventDefault();
    first.focus();
    return true;
  }
  return false;
}
