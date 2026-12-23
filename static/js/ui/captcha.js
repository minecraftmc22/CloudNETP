/**
 * 人机验证前端控制器：内置图形验证码 / Google reCAPTCHA v2、v3 / Cloudflare Turnstile。
 *
 * 后端 `/api/auth/captcha` 根据后台选择返回：
 * - `provider: "builtin"`：沿用原有图形验证码 DOM（input + 图片 + 刷新按钮），
 *   已有测试与样式依赖这些 data 属性，所以内置模式保持原标记不变；
 * - 外部服务商：把容器内容替换成对应小组件，提交时统一返回 `captchaToken`。
 *
 * 三个调用方（登录注册 / 改密弹窗 / 设置页改密与两步验证）共用同一套控制器，
 * 只需要传入原有 `.captcha` 容器和当前场景 action（reCAPTCHA v3 会校验 action）。
 */
import { api } from "../api.js";
import { getLang, t } from "../i18n.js";

const EMPTY = Object.freeze({ captchaId: "", captcha: "", captchaToken: "" });
const scriptPromises = new Map();

function loadScript(src) {
  if (scriptPromises.has(src)) return scriptPromises.get(src);
  const promise = new Promise((resolve, reject) => {
    const existing = [...document.scripts].find((script) => script.src === src);
    if (existing && existing.dataset.loaded === "1") {
      resolve();
      return;
    }
    const script = document.createElement("script");
    script.src = src;
    script.async = true;
    script.defer = true;
    script.onload = () => {
      script.dataset.loaded = "1";
      resolve();
    };
    script.onerror = () => {
      scriptPromises.delete(src);
      script.remove();
      reject(new Error("script-load-failed"));
    };
    document.head.appendChild(script);
  });
  scriptPromises.set(src, promise);
  return promise;
}

async function waitFor(check, timeout = 12000) {
  const started = Date.now();
  while (!check()) {
    if (Date.now() - started > timeout) throw new Error("script-timeout");
    await new Promise((resolve) => window.setTimeout(resolve, 50));
  }
}

function captchaScriptLang() {
  return getLang() === "en-US" ? "en" : "zh-CN";
}

async function ensureRecaptcha({ version, siteKey }) {
  const hl = captchaScriptLang();
  const url =
    version === "v3"
      ? `https://www.google.com/recaptcha/api.js?render=${encodeURIComponent(siteKey)}&hl=${encodeURIComponent(hl)}`
      : `https://www.google.com/recaptcha/api.js?render=explicit&hl=${encodeURIComponent(hl)}`;
  await loadScript(url);
  const api = window.grecaptcha;
  if (!api) throw new Error("recaptcha-missing");
  await waitFor(() => typeof (version === "v3" ? api.execute : api.render) === "function");
  if (typeof api.ready === "function") {
    await new Promise((resolve, reject) => {
      const timer = window.setTimeout(() => reject(new Error("recaptcha-timeout")), 12000);
      api.ready(() => {
        window.clearTimeout(timer);
        resolve();
      });
    });
  }
  return api;
}

async function ensureTurnstile() {
  await loadScript("https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit");
  await waitFor(() => Boolean(window.turnstile && typeof window.turnstile.render === "function"));
  return window.turnstile;
}

const EXTERNAL_HTML = `
  <div class="captcha-external">
    <div class="captcha-external__widget" data-captcha-render></div>
    <div class="captcha-external__note" data-captcha-note></div>
  </div>`;

/**
 * 绑定一个验证码容器。
 * @param {HTMLElement} container 原有 `.captcha` 容器（内含 input / img / refresh）
 * @param {string} action 默认场景名：login / register / password / twofactor
 * @param {(message: string) => void} onError 加载或验证服务异常时的提示回调
 */
export function bindCaptcha({ container, action = "cloudnetp", onError = () => {} } = {}) {
  if (!container) {
    return {
      refresh: async () => {},
      reset: async () => {},
      clear: () => {},
      getPayload: async () => EMPTY,
      missingMessage: () => "",
      isExternal: () => false,
    };
  }

  const builtinTemplate = container.innerHTML;
  const field = container.closest(".field");
  const labelEl = field?.querySelector(".field__label");
  const originalLabel = labelEl ? labelEl.textContent : "";

  const state = {
    provider: "builtin",
    siteKey: "",
    action,
    captchaId: "",
    token: "",
    widgetId: null,
    error: "",
    seq: 0,
  };
  let readyPromise = Promise.resolve();

  container.addEventListener("click", (event) => {
    const trigger = event.target.closest("[data-captcha-refresh], [data-captcha-reload]");
    if (!trigger) return;
    event.preventDefault();
    void refresh();
  });

  function setLabelExternal() {
    if (labelEl && state.provider !== "builtin") labelEl.textContent = t("人机验证");
  }

  function restoreBuiltinLabel() {
    if (labelEl && originalLabel) labelEl.textContent = originalLabel;
  }

  function paintNote(text) {
    const note = container.querySelector("[data-captcha-note]");
    if (note) note.textContent = text || "";
  }

  function renderBuiltin(data) {
    state.provider = "builtin";
    state.captchaId = data?.captchaId || "";
    state.token = "";
    state.error = "";
    state.widgetId = null;
    container.classList.remove("is-external");
    if (!container.querySelector("input")) container.innerHTML = builtinTemplate;
    restoreBuiltinLabel();
    const img = container.querySelector("[data-captcha-img], img");
    if (img && data?.image) img.src = data.image;
  }

  function externalShell() {
    container.classList.add("is-external");
    if (!container.querySelector("[data-captcha-render]")) container.innerHTML = EXTERNAL_HTML;
    return {
      render: container.querySelector("[data-captcha-render]"),
      note: container.querySelector("[data-captcha-note]"),
    };
  }

  async function renderExternal(data) {
    state.provider = data.provider;
    state.siteKey = data.siteKey || "";
    state.captchaId = "";
    state.token = "";
    state.error = "";
    state.widgetId = null;
    const { render, note } = externalShell();
    render.innerHTML = "";
    if (note) note.textContent = "";
    setLabelExternal();

    if (data.provider === "recaptcha_v2") {
      const grecaptcha = await ensureRecaptcha({ version: "v2", siteKey: state.siteKey });
      state.widgetId = grecaptcha.render(render, {
        sitekey: state.siteKey,
        callback: (token) => {
          state.token = token || "";
          paintNote("");
        },
        "expired-callback": () => {
          state.token = "";
          paintNote(t("人机验证已过期，请重新完成"));
        },
        "error-callback": () => {
          state.token = "";
          paintNote(t("人机验证加载失败，请检查网络或刷新页面"));
        },
      });
      return;
    }

    if (data.provider === "recaptcha_v3") {
      // v3 没有可见的勾选框：提交时调用 grecaptcha.execute 取一次性 token
      await ensureRecaptcha({ version: "v3", siteKey: state.siteKey });
      if (note) note.textContent = t("由 Google reCAPTCHA v3 保护，提交时自动验证");
      return;
    }

    if (data.provider === "turnstile") {
      const turnstile = await ensureTurnstile();
      state.widgetId = turnstile.render(render, {
        sitekey: state.siteKey,
        language: getLang() === "en-US" ? "en" : "zh-cn",
        callback: (token) => {
          state.token = token || "";
          paintNote("");
        },
        "expired-callback": () => {
          state.token = "";
          paintNote(t("人机验证已过期，请重新完成"));
        },
        "error-callback": () => {
          state.token = "";
          paintNote(t("人机验证加载失败，请检查网络或刷新页面"));
        },
      });
      return;
    }
  }

  async function doRefresh() {
    state.seq += 1;
    const seq = state.seq;
    let data;
    try {
      data = await api.get("/api/auth/captcha");
    } catch (err) {
      if (seq === state.seq) {
        state.error = err?.message || t("验证码加载失败");
        onError(state.error);
      }
      return;
    }
    if (seq !== state.seq) return;
    if (!data || !data.provider || data.provider === "builtin") {
      renderBuiltin(data || {});
      return;
    }
    try {
      await renderExternal(data);
      if (seq !== state.seq) return;
    } catch {
      if (seq !== state.seq) return;
      state.error = t("人机验证加载失败，请检查网络或刷新页面");
      setLabelExternal();
      const { note } = externalShell();
      if (note) note.textContent = state.error;
      onError(state.error);
    }
  }

  function refresh() {
    const pending = doRefresh();
    readyPromise = pending.catch(() => {});
    return pending;
  }

  async function reset() {
    if (state.provider === "builtin") {
      clear();
      await refresh();
      return;
    }
    state.token = "";
    state.error = "";
    if (state.provider === "recaptcha_v2" && state.widgetId !== null) {
      try {
        window.grecaptcha?.reset?.(state.widgetId);
        return;
      } catch {
        /* 重置失败就重载组件 */
      }
    }
    if (state.provider === "turnstile" && state.widgetId !== null) {
      try {
        window.turnstile?.reset?.(state.widgetId);
        return;
      } catch {
        /* 重置失败就重载组件 */
      }
    }
    if (state.provider !== "recaptcha_v3") await refresh();
  }

  function clear() {
    const input = container.querySelector("input");
    if (input) input.value = "";
    state.token = "";
  }

  async function getPayload(actionOverride) {
    await readyPromise;
    if (state.provider === "builtin") {
      const input = container.querySelector("input");
      return {
        captchaId: state.captchaId,
        captcha: input?.value.trim() || "",
        captchaToken: "",
      };
    }
    if (state.provider === "recaptcha_v3") {
      if (state.error) return { captchaId: "", captcha: "", captchaToken: "" };
      try {
        const grecaptcha = window.grecaptcha;
        if (!grecaptcha || typeof grecaptcha.execute !== "function") {
          state.error = t("人机验证加载失败，请检查网络或刷新页面");
          return { captchaId: "", captcha: "", captchaToken: "" };
        }
        const token = await grecaptcha.execute(state.siteKey, {
          action: actionOverride || state.action,
        });
        state.token = token || "";
      } catch {
        state.token = "";
      }
      return { captchaId: "", captcha: "", captchaToken: state.token || "" };
    }
    return { captchaId: "", captcha: "", captchaToken: state.token || "" };
  }

  function missingMessage(payload) {
    if (state.error) return state.error;
    if (state.provider === "builtin") {
      return payload?.captcha ? "" : t("请输入图形验证码");
    }
    return payload?.captchaToken ? "" : t("请完成人机验证");
  }

  function isExternal() {
    return state.provider !== "builtin";
  }

  return { refresh, reset, clear, getPayload, missingMessage, isExternal };
}
