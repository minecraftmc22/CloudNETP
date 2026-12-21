/**
 * 登录密码：首次补设（第三方自动建号）与修改密码共用的弹窗。
 *
 * 第三方注册时服务端生成的是随机密码，没人知道；这里只要求 password_set=0
 * 的账号补设一次新密码，之后邮箱验证 / 改密 / 找回密码才走得通。
 */
import { api } from "../api.js";
import { H, t } from "../i18n.js";
import { passwordProblem } from "../password.js";
import { store } from "../store.js";
import { Dialog } from "./dialog.js";
import { sendCode } from "./email-code.js";
import { Toast } from "./toast.js";

function field(label, inner) {
  return H`<label class="field">
    <span class="field__label">${label}</span>
    ${inner}
  </label>`;
}

function passwordInput(attr, autocomplete, placeholder = "") {
  return H`<span class="textbox">
    <input type="password" data-pd-${attr} autocomplete="${autocomplete}"
           maxlength="128" placeholder="${placeholder}">
  </span>`;
}

function passwordFields() {
  return H`
    ${field(t("新密码"), passwordInput("new", "new-password", t("至少 8 位，含数字与小写字母")))}
    ${field(t("确认新密码"), passwordInput("confirm", "new-password", t("再输入一次")))}
  `;
}

function emailCodeField() {
  return H`<div class="field" data-pd-email-row>
    <span class="field__label">${t("邮箱验证码")}</span>
    <div class="code-row">
      <span class="textbox">
        <input type="text" inputmode="numeric" autocomplete="one-time-code"
               maxlength="6" data-pd-code placeholder="${t("6 位数字")}">
      </span>
      <button class="btn btn--subtle" type="button" data-pd-send
              data-idle-label="${t("发送验证码")}">${t("发送验证码")}</button>
    </div>
  </div>`;
}

function captchaField() {
  return H`<div class="field">
    <span class="field__label">${t("图形验证码")}</span>
    <div class="captcha">
      <span class="textbox">
        <input type="text" autocomplete="off" spellcheck="false" maxlength="8"
               data-pd-captcha placeholder="${t("输入右侧字符")}">
      </span>
      <button class="captcha__img" type="button" data-pd-captcha-refresh title="${t("点击换一张")}">
        <img data-pd-captcha-img alt="${t("验证码")}">
      </button>
    </div>
  </div>`;
}

function emailFactorOn() {
  const user = store.get().user || {};
  // 有已验证邮箱就必须走邮箱验证码（服务端口径）；邮件服务是否可用由后端发码时提示
  return Boolean(user.emailVerified);
}

function emailHint() {
  const user = store.get().user || {};
  return user.email
    ? t("邮件服务未配置，本次改用图形验证码")
    : t("该账号未绑定邮箱，本次仅校验图形验证码。");
}

export async function openPasswordDialog({ mode = "change" } = {}) {
  const init = mode === "init";
  const withEmail = !init && emailFactorOn();
  let captchaId = "";

  const html = H`
    <div class="password-dialog">
      ${
        init
          ? H`<p class="setting-panel__hint">${t(
              "第三方登录创建的账号还没有登录密码。设置后可以用用户名 / 邮箱 + 密码登录，也能继续验证邮箱。"
            )}</p>`
          : ""
      }
      ${init ? "" : field(t("当前密码"), passwordInput("old", "current-password"))}
      ${passwordFields()}
      ${init ? "" : withEmail ? emailCodeField() : ""}
      ${init ? "" : captchaField()}
      ${
        init || withEmail
          ? ""
          : H`<p class="setting-panel__hint">${emailHint()}</p>`
      }
    </div>`;

  const result = await Dialog.custom({
    title: t(init ? "设置登录密码" : "修改密码"),
    html,
    confirmText: t(init ? "设置密码" : "保存"),
    cancelText: t("稍后"),
    onMount(el) {
      const refresh = async () => {
        if (init) return;
        try {
          const data = await api.get("/api/auth/captcha");
          captchaId = data.captchaId;
          const img = el.querySelector("[data-pd-captcha-img]");
          if (img) img.src = data.image;
        } catch {
          /* 提交时后端会报错，别把弹窗卡住 */
        }
      };
      refresh();
      el.querySelector("[data-pd-captcha-refresh]")?.addEventListener("click", () => {
        const input = el.querySelector("[data-pd-captcha]");
        if (input) input.value = "";
        void refresh();
      });
      el.querySelector("[data-pd-send]")?.addEventListener("click", async (event) => {
        const button = event.currentTarget;
        try {
          await sendCode({ url: "/api/me/email/code", scene: "password", button });
          Toast.success(t("验证码已发送，请查收邮件"));
          el.querySelector("[data-pd-code]")?.focus();
        } catch (err) {
          Toast.error(err?.message || t("发送失败，请稍后再试"));
        }
      });
      el.querySelector(init ? "[data-pd-new]" : "[data-pd-old]")?.focus();
    },
    async onSubmit(el) {
      const oldPassword = init ? "" : el.querySelector("[data-pd-old]")?.value || "";
      const newPassword = el.querySelector("[data-pd-new]")?.value || "";
      const confirm = el.querySelector("[data-pd-confirm]")?.value || "";
      const code = el.querySelector("[data-pd-code]")?.value.trim() || "";
      const captcha = el.querySelector("[data-pd-captcha]")?.value.trim() || "";

      if (!init && !oldPassword) {
        Toast.error(t("请输入当前密码"));
        return false;
      }
      const problem = passwordProblem(newPassword);
      if (problem) {
        Toast.error(problem);
        return false;
      }
      if (newPassword !== confirm) {
        Toast.error(t("两次输入的新密码不一致"));
        return false;
      }
      if (withEmail && !code) {
        Toast.error(t("请填写邮箱验证码"));
        return false;
      }
      if (!init && !captcha) {
        Toast.error(t("请输入图形验证码"));
        return false;
      }

      try {
        if (init) {
          const data = await api.post("/api/me/password/init", { password: newPassword });
          if (data?.user) store.set({ user: data.user });
          Toast.success(t("密码已设置"));
        } else {
          await api.put("/api/me/password", {
            old_password: oldPassword,
            new_password: newPassword,
            emailCode: code,
            captchaId,
            captcha,
          });
          Toast.success(t("密码已更新，其它设备需要重新登录"));
        }
        return true;
      } catch (err) {
        Toast.error(err?.message || t(init ? "设置失败" : "修改失败"));
        const input = el.querySelector("[data-pd-captcha]");
        if (input) input.value = "";
        const img = el.querySelector("[data-pd-captcha-img]");
        if (img) {
          const data = await api.get("/api/auth/captcha").catch(() => null);
          if (data) {
            captchaId = data.captchaId;
            img.src = data.image;
          }
        }
        return false;
      }
    },
  });
  return Boolean(result);
}

/** 登录后检查：第三方自动建号 → 先补密码，避免邮箱验证 / 改密死循环。 */
export async function maybePromptInitialPassword(user) {
  if (!user || user.passwordSet !== false) return false;
  return openPasswordDialog({ mode: "init" });
}