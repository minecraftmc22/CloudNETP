import { trapTabKey } from "./focus-trap.js";
import { H, t } from "../i18n.js";
/**
 * 全站唯一的模态对话框实现（禁止使用原生 alert / confirm / prompt）
 */

const ICONS = { info: "i-info", warn: "i-alert", danger: "i-alert", success: "i-check" };
const host = () => document.getElementById("dialog-host");
const icon = (name) => H`<svg class="icon"><use href="#${name}"/></svg>`;
const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

let active = null;
/**
 * 关闭动画序号：closeDialog 的延时清空只对「自己那一轮」有效。
 * 不加这个的话，连着开第二个对话框（表单提交 → 立刻弹提示）会被前一个
 * 的 180ms 定时器清空内容，只剩下一个全屏的透明遮罩挡住所有点击。
 */
let closeToken = 0;

function closeDialog(result) {
  if (!active) return;
  const { el, resolve, keyHandler, restoreFocus } = active;
  active = null;
  document.removeEventListener("keydown", keyHandler);
  const dialog = el.querySelector(".dialog");
  if (dialog) {
    dialog.style.transform = "scale(0.96) translateY(8px)";
    dialog.style.opacity = "0";
  }
  el.classList.remove("is-open");
  const token = ++closeToken;
  window.setTimeout(() => {
    if (token !== closeToken) return; // 期间又开了新对话框，别动它
    el.innerHTML = "";
    el.classList.remove("is-open");
    if (restoreFocus && document.contains(restoreFocus)) restoreFocus.focus();
  }, 180);
  resolve(result);
}

function buildMarkup({ title, message, tone, fields, confirmText, cancelText, showCancel }) {
  // 入口统一过一遍 t()：调用方写的都是中文原文，字典里有就翻、没有就原样返回，
  // 所以这里不需要每个调用点自己包一层
  const T = t(title || "");
  const cancel = t(cancelText || "");
  // 正文可能是调用方用 H 拼好的 HTML（已经翻过，查不到 key 就原样返回），
  // 也可能是一句纯中文，这里统一过一遍 t()
  const body = message ? t(message) : "";
  return H`
    <div class="dialog-backdrop"></div>
    <div class="dialog" role="dialog" aria-modal="true" aria-label="${T || "对话框"}">
      <div class="dialog__title ${tone === "danger" ? "is-danger" : ""}">
        ${icon(ICONS[tone] || ICONS.info)}
        <span>${T}</span>
      </div>
      ${body ? `<div class="dialog__body">${body}</div>` : ""}
      ${fields
        .map((f) =>
          f.type === "textarea"
            ? `
        <label class="field" data-field="${f.name}">
          ${f.label ? `<span class="field__label">${t(f.label)}</span>` : ""}
          <span class="textarea">
            <textarea name="${f.name}" rows="${f.rows || 4}" maxlength="${f.maxlength || 1000}"
                      placeholder="${esc(t(f.placeholder || ""))}">${esc(f.value || "")}</textarea>
          </span>
          <span class="field__error" data-error hidden></span>
        </label>`
            : f.type === "select"
            ? `
        <label class="field" data-field="${f.name}">
          ${f.label ? `<span class="field__label">${t(f.label)}</span>` : ""}
          <span class="selectbox">
            <select name="${f.name}">
              ${(f.options || [])
                .map(
                  (o) =>
                    H`<option value="${esc(o.value)}"${String(o.value) === String(f.value ?? "") ? " selected" : ""}>${esc(
                      t(o.label)
                    )}</option>`
                )
                .join("")}
            </select>
            <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
          </span>
          <span class="field__error" data-error hidden></span>
        </label>`
            : f.type === "checkbox"
            ? `
        <label class="field field--check" data-field="${f.name}">
          <span class="dialog-check">
            <input type="checkbox" name="${f.name}" ${f.value ? "checked" : ""}>
            <span>${t(f.label || "")}</span>
          </span>
          <span class="field__error" data-error hidden></span>
        </label>`
            : `
        <label class="field" data-field="${f.name}">
          ${f.label ? `<span class="field__label">${t(f.label)}</span>` : ""}
          <span class="textbox">
            <input type="${f.type || "text"}" name="${f.name}" value="${esc(f.value)}"
                   placeholder="${esc(t(f.placeholder || ""))}" autocomplete="off" spellcheck="false">
          </span>
          <span class="field__error" data-error hidden></span>
        </label>`
        )
        .join("")}
      <div class="dialog__actions">
        ${showCancel ? `<button class="btn btn--subtle" data-act="cancel" type="button">${cancel}</button>` : ""}
        <button class="btn ${tone === "danger" ? "btn--danger" : "btn--accent"}" data-act="ok" type="button">${t(
          confirmText
        )}</button>
      </div>
    </div>`;
}

function open(options) {
  return new Promise((resolve) => {
    if (active) closeDialog(false);

    const el = host();
    el.innerHTML = buildMarkup(options);
    el.classList.add("is-open");
    // 必须在写入新内容之后作废上一个关闭动画的清空定时器
    closeToken += 1;

    const inputs = [...el.querySelectorAll("input, select, textarea")];
    const restoreFocus = document.activeElement;

    const submit = async () => {
      if (options.onSubmit) {
        const okBtn = el.querySelector('[data-act="ok"]');
        if (okBtn) okBtn.disabled = true;
        try {
          const result = await options.onSubmit(el);
          if (result === false) {
            if (okBtn) okBtn.disabled = false;
            return;
          }
          closeDialog(result === undefined ? true : result);
        } catch (err) {
          // 自定义表单自己负责提示错误；异常时保持对话框打开
          console.error(err);
          if (okBtn) okBtn.disabled = false;
        }
        return;
      }
      const values = {};
      let firstInvalid = null;
      for (const input of inputs) {
        const wrap = input.closest("[data-field]");
        const errEl = wrap?.querySelector("[data-error]");
        const field = options.fields.find((f) => f.name === input.name);
        const value = input.type === "checkbox" ? input.checked : input.value;
        const problem = field?.validate ? field.validate(value) : null;
        if (problem) {
          if (errEl) {
            errEl.textContent = t(problem);
            errEl.hidden = false;
          }
          firstInvalid = firstInvalid || input;
        } else if (errEl) {
          errEl.hidden = true;
        }
        values[input.name] = value;
      }
      if (firstInvalid) {
        firstInvalid.focus();
        return;
      }
      closeDialog(inputs.length ? values : true);
    };

    el.querySelector('[data-act="ok"]').addEventListener("click", () => void submit());
    el.querySelector('[data-act="cancel"]')?.addEventListener("click", () => closeDialog(false));
    el.querySelector(".dialog-backdrop").addEventListener("click", () => closeDialog(false));

    inputs.forEach((input) => {
      input.addEventListener("keydown", (e) => {
        // textarea 里回车是换行，不能当提交
        if (e.key === "Enter" && input.tagName !== "TEXTAREA") {
          e.preventDefault();
          void submit();
        }
      });
      input.addEventListener("input", () => {
        const errEl = input.closest("[data-field]")?.querySelector("[data-error]");
        if (errEl) errEl.hidden = true;
      });
    });

    const keyHandler = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        closeDialog(false);
        return;
      }
      const box = el.querySelector(".dialog");
      if (box) trapTabKey(e, box);
    };
    document.addEventListener("keydown", keyHandler);

    active = { el, resolve, keyHandler, restoreFocus };
    options.onMount?.(el);
    window.requestAnimationFrame(() => (inputs[0] || el.querySelector('[data-act="ok"]')).focus());
  });
}

export const Dialog = {
  /** 确认框 → Promise<boolean> */
  confirm({
    title = "确认操作",
    message = "",
    confirmText = "确定",
    cancelText = "取消",
    danger = false,
  } = {}) {
    return open({
      title,
      message,
      tone: danger ? "danger" : "info",
      confirmText,
      cancelText,
      showCancel: true,
      fields: [],
    });
  },

  /** 提示框 → Promise<void> */
  async alert({ title = "提示", message = "", confirmText = "好的", tone = "info" } = {}) {
    await open({ title, message, tone, confirmText, cancelText: "", showCancel: false, fields: [] });
  },

  /** 自定义 HTML 表单 → Promise<unknown>
   *  onMount(el) 绑定自定义按钮；onSubmit(el) 返回 false 保持打开，
   *  返回其它值则以该值关闭（默认 true）。
   */
  custom({
    title = "",
    html = "",
    confirmText = "保存",
    cancelText = "取消",
    tone = "info",
    showCancel = true,
    onMount,
    onSubmit,
  } = {}) {
    return open({
      title,
      message: html,
      tone,
      confirmText,
      cancelText,
      showCancel,
      fields: [],
      onMount,
      onSubmit,
    });
  },

  /** 多字段表单 → Promise<Record<string, string> | null> */
  async form({
    title = "",
    message = "",
    fields = [],
    confirmText = "保存",
    cancelText = "取消",
    danger = false,
  } = {}) {
    const result = await open({
      title,
      message,
      tone: danger ? "danger" : "info",
      confirmText,
      cancelText,
      showCancel: true,
      fields,
    });
    if (!result) return null;
    return result;
  },

  /** 输入框 → Promise<string|null>
   *  ``type`` 可以传 "password"（绑定第三方账号这类需要再输一次密码的场景）。
   */
  async prompt({
    title = "输入",
    message = "",
    label = "",
    value = "",
    placeholder = "",
    confirmText = "确定",
    validate,
    type = "text",
  } = {}) {
    const result = await open({
      title,
      message,
      tone: "info",
      confirmText,
      cancelText: "取消",
      showCancel: true,
      fields: [{ name: "value", label, value, placeholder, validate, type }],
    });
    if (!result) return null;
    return result.value;
  },
};
