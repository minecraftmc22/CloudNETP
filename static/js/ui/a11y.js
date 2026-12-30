/**
 * 无障碍小修补：给只有图形开关、没有可见文字关联的 checkbox/radio 补 aria-label。
 *
 * 页面里的开关大多是 `<label class="switch"><input ...><span class="switch__track">`，
 * 可见的标题是同级 `.setting-row__label` / `.ai-line__text b`，label 包住的只有轨道，
 * 读屏时这些复选框没有可读名称。这里按 DOM 结构找最近的标题文本补上 aria-label。
 */
let observer = null;
let scheduled = false;

function textOf(el) {
  if (!el) return "";
  return String(el.innerText || el.textContent || "")
    .replace(/\s+/g, " ")
    .trim();
}

export function labelSwitches(root = document) {
  if (!root?.querySelectorAll) return;
  root.querySelectorAll('.switch input[type="checkbox"], .switch input[type="radio"]').forEach((input) => {
    if (input.getAttribute("aria-label") || input.getAttribute("aria-labelledby")) return;
    let label = "";
    const row = input.closest(
      ".setting-row, .appeal-attach-settings__row, .admin-row, .field"
    );
    if (row) {
      label = textOf(row.querySelector(".setting-row__label, .field__label, .admin-row__label"));
    }
    if (!label) {
      const wrap = input.closest("label");
      if (wrap) {
        label = textOf(wrap.querySelector(".ai-line__text b, b, strong"));
      }
    }
    if (label) input.setAttribute("aria-label", label);
  });
}

/** 启动一次并监听后续动态渲染（后台页签 / 设置面板都是异步插入的）。 */
export function autoLabelSwitches() {
  labelSwitches(document);
  if (observer || typeof MutationObserver !== "function") return;
  observer = new MutationObserver(() => {
    if (scheduled) return;
    scheduled = true;
    window.requestAnimationFrame(() => {
      scheduled = false;
      labelSwitches(document);
    });
  });
  observer.observe(document.documentElement, { childList: true, subtree: true });
}
