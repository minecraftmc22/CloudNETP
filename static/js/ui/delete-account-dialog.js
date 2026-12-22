/**
 * 注销账号弹窗。
 *
 * 两步：先「后果说明」确认一次（无法撤销、分享失效、别人那份不受影响），
 * 再在同一弹窗里验身份 —— 密码必填；账号绑了已验证邮箱、站点也能发信时，
 * 还要那个邮箱收到的 6 位验证码。
 *
 * 与后端 ``DELETE /api/me/delete`` 一一对应：服务端同样只在
 * ``emailVerified && mail_config.ready()`` 时才要求验证码，前端这里不自己发明规则。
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

/** 注销时要不要邮箱验证码：绑过且验证过邮箱、站点也配了邮件服务 */
export function deleteNeedsEmailCode() {
  const { user, meta } = store.get();
  return Boolean(user?.emailVerified && meta?.mailReady);
}

/**
 * 打开注销弹窗。
 * @returns {Promise<boolean>} 是否真的注销成功（成功后调用方负责跳登录页）
 */
export async function openDeleteAccountDialog() {
  const user = store.get().user || {};
  const needsCode = deleteNeedsEmailCode();

  // 第一层：后果说明（与之前 Dialog.confirm 的措辞保持一致）
  const warning = H`
    <p>${t("这一步会把 {name} 这个账号永久删除，无法撤销：", {
      name: `<b>${esc(user.username || "")}</b>`,
    })}</p>
    <ul class="danger-list">
      <li>${t("登录名会释放，之后任何人都可能注册它，你的旧链接与分享也会失效")}</li>
      <li>${t("网盘里的全部文件、相册、分享链接、快传送出的文件与取件码一起删除")}</li>
      <li>${t("看板娘的历史对话与长期记忆、意见反馈、封禁申诉一并清除")}</li>
      <li>${t("如果同一份文件别人也在用，别人那份不受影响（磁盘上只存一份）")}</li>
    </ul>
    <p>${t("确认要继续的话，下一步需要再验证一次身份。")}</p>`;
  const understood = await Dialog.confirm({
    title: t("注销账号"),
    message: warning,
    confirmText: t("我了解，继续"),
    cancelText: t("再想想"),
    danger: true,
  });
  if (!understood) return false;

  const html = H`
    <div class="delete-account-dialog">
      <p class="setting-panel__hint">${
        needsCode
          ? t("确认要注销的话，请再验证一次身份：输入登录密码，并填写发送到绑定邮箱的验证码。")
          : t("确认要注销的话，请输入登录密码来确认是本人操作。")
      }</p>
      <label class="field">
        <span class="field__label">${t("登录密码")}</span>
        <span class="textbox">
          <input type="password" data-da-password autocomplete="current-password"
                 maxlength="128" placeholder="${t("当前登录密码")}">
        </span>
      </label>
      <div class="field" data-da-code-row ${needsCode ? "" : "hidden"}>
        <span class="field__label">${t("邮箱验证码")}</span>
        <div class="code-row">
          <span class="textbox">
            <input type="text" inputmode="numeric" autocomplete="one-time-code"
                   maxlength="6" data-da-code placeholder="${t("6 位数字")}">
          </span>
          <button class="btn btn--subtle" type="button" data-da-send
                  data-idle-label="${t("发送验证码")}">${t("发送验证码")}</button>
        </div>
      </div>
      <p class="setting-panel__hint">${
        needsCode
          ? ""
          : t("这个账号没有已验证的邮箱，或站点未配置邮件服务，输入密码即可确认是本人操作。")
      }</p>
    </div>`;

  const done = await Dialog.custom({
    title: t("注销账号"),
    html,
    confirmText: t("永久删除"),
    cancelText: t("取消"),
    tone: "danger",
    onMount(el) {
      el.querySelector("[data-da-send]")?.addEventListener("click", async (event) => {
        const button = event.currentTarget;
        const password = el.querySelector("[data-da-password]")?.value || "";
        if (!password) {
          Toast.error(t("请先填写登录密码，再发送验证码"));
          el.querySelector("[data-da-password]")?.focus();
          return;
        }
        try {
          await sendCode({
            url: "/api/me/email/code",
            scene: "delete",
            body: { password },
            button,
          });
          Toast.success(t("验证码已发送，请查收邮件"));
          el.querySelector("[data-da-code]")?.focus();
        } catch (err) {
          Toast.error(err?.message || t("发送失败，请稍后再试"));
        }
      });
      el.querySelector("[data-da-password]")?.focus();
    },
    async onSubmit(el) {
      const password = el.querySelector("[data-da-password]")?.value || "";
      const code = el.querySelector("[data-da-code]")?.value.trim() || "";
      if (!password) {
        Toast.error(t("请输入登录密码"));
        return false;
      }
      if (needsCode && !/^\d{6}$/.test(code)) {
        Toast.error(t("请输入 6 位邮箱验证码"));
        return false;
      }
      try {
        const data = await api.post("/api/me/delete", { password, emailCode: code });
        if (data && data.queued) {
          Toast.success(t("注销已提交，账号已锁定并退出；后台会继续清理数据"));
        } else {
          Toast.success(t("账号已注销，正在退出…"));
        }
        return true;
      } catch (err) {
        Toast.error(err?.message || t("注销失败，请稍后再试"));
        return false;
      }
    },
  });

  if (done) {
    // 服务端已经清了 cookie；整页重载回登录页，顺便丢掉内存里的用户态
    window.setTimeout(() => window.location.assign("/"), 700);
  }
  return Boolean(done);
}
