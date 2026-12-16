/**
 * 邮箱绑定 / 换绑弹窗。
 *
 * 两步走：
 *   1. 先输账户密码（确认是本人）；
 *   2. 再填新邮箱 + 验证码（站点配了邮件服务时才要验证码）。
 *
 * 抽成弹窗而不是设置页里的内联面板：邮箱与注销都属于「账号级危险操作」，
 * 弹窗把注意力锁在这件事上，也省得用户在长页面里滚来滚去找表单。
 *
 * 两步内容一次性渲染好、只切 hidden：Dialog 在 open() 时就绑好了按钮与
 * 回车提交，中途换 innerHTML 会把这些监听一起丢掉。
 */
import { api } from "../api.js";
import { H, t } from "../i18n.js";
import { store } from "../store.js";
import { Dialog } from "./dialog.js";
import { sendCode } from "./email-code.js";
import { Toast } from "./toast.js";

const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]
  );

/** 站点是否真的能发邮件；不能发就只验密码（服务端也是这个口径）。 */
function mailReady() {
  return Boolean(store.get().meta?.mailReady);
}

/**
 * 打开邮箱弹窗。
 * @param {{ verifyOnly?: boolean }} options verifyOnly=true 用于未验证邮箱旁的「去验证」
 * @returns {Promise<boolean>} 是否保存成功
 */
export async function openEmailDialog({ verifyOnly = false } = {}) {
  const user = store.get().user || {};
  const needsCode = mailReady();
  let password = "";

  const html = H`
    <div class="email-dialog">
      <div data-ed-step="password">
        <p class="setting-panel__hint">${t("先验证一次密码，确认是本人操作。")}</p>
        <label class="field">
          <span class="field__label">${t("账户密码")}</span>
          <span class="textbox">
            <input type="password" data-ed-password autocomplete="current-password"
                   maxlength="128" placeholder="${t("当前登录密码")}">
          </span>
        </label>
      </div>
      <div data-ed-step="code" hidden>
        <label class="field">
          <span class="field__label">${t("新邮箱")}</span>
          <span class="textbox">
            <input type="email" data-ed-address autocomplete="email" maxlength="254"
                   placeholder="you@example.com" value="${esc(user.email || "")}">
          </span>
        </label>
        <div class="field" data-ed-code-row>
          <span class="field__label">${t("邮箱验证码")}</span>
          <div class="code-row">
            <span class="textbox">
              <input type="text" inputmode="numeric" autocomplete="one-time-code"
                     maxlength="6" data-ed-code placeholder="${t("6 位数字")}">
            </span>
            <button class="btn btn--subtle" type="button" data-ed-send
                    data-idle-label="${t("发送验证码")}">${t("发送验证码")}</button>
          </div>
        </div>
        <p class="setting-panel__hint" data-ed-hint hidden></p>
      </div>
    </div>`;

  /** 当前步骤：问 hidden 而不是自己记状态，切步骤只改 DOM 一处 */
  const stepOf = (el) => {
    const codeStep = el.querySelector('[data-ed-step="code"]');
    return codeStep && !codeStep.hidden ? "code" : "password";
  };

  const setStep = (el, step) => {
    el.querySelectorAll("[data-ed-step]").forEach((node) => {
      node.hidden = node.dataset.edStep !== step;
    });
    const okBtn = el.querySelector('[data-act="ok"]');
    if (okBtn) okBtn.textContent = step === "password" ? t("下一步") : t("完成绑定");
    (step === "password"
      ? el.querySelector("[data-ed-password]")
      : el.querySelector("[data-ed-address]")
    )?.focus();
  };

  const ok = await Dialog.custom({
    title: t(verifyOnly ? "验证邮箱" : user.email ? "换绑邮箱" : "绑定邮箱"),
    html,
    confirmText: t("下一步"),
    cancelText: t("取消"),
    onMount(el) {
      el.querySelector("[data-ed-send]")?.addEventListener("click", async (event) => {
        const button = event.currentTarget;
        const address = el.querySelector("[data-ed-address]")?.value.trim() || "";
        if (!address) {
          Toast.error(t("请先填写邮箱"));
          return;
        }
        try {
          await sendCode({
            url: "/api/me/email/code",
            scene: "bind",
            body: { target: address, password },
            button,
          });
          const hint = el.querySelector("[data-ed-hint]");
          if (hint) {
            hint.hidden = false;
            hint.textContent = t("验证码已发送到 {email}", { email: address });
          }
          el.querySelector("[data-ed-code]")?.focus();
        } catch (err) {
          Toast.error(err?.message || t("发送失败，请稍后再试"));
        }
      });
      el.querySelector("[data-ed-password]")?.focus();
    },
    async onSubmit(el) {
      if (stepOf(el) === "password") {
        password = el.querySelector("[data-ed-password]")?.value || "";
        if (!password) {
          Toast.error(t("请输入账户密码"));
          return false;
        }
        setStep(el, "code");
        return false;
      }

      const address = el.querySelector("[data-ed-address]")?.value.trim() || "";
      const code = el.querySelector("[data-ed-code]")?.value.trim() || "";
      if (!address) {
        Toast.error(t("请填写邮箱"));
        return false;
      }
      if (needsCode && !code) {
        Toast.error(t("请填写邮箱验证码"));
        return false;
      }
      try {
        const res = await api.patch("/api/me/email", { email: address, code, password });
        if (res?.user) store.set({ user: res.user });
        Toast.success(res?.user?.emailVerified ? t("邮箱已绑定并验证") : t("邮箱已保存（未验证）"));
        return true;
      } catch (err) {
        Toast.error(err?.message || t("保存失败"));
        return false;
      }
    },
  });
  return Boolean(ok);
}
