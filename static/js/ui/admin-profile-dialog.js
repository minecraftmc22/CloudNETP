/**
 * 后台「修改用户资料」弹窗：昵称 / 邮箱 / 简介 + 头像。
 *
 * 头像单独走 PUT/DELETE /api/admin/users/<id>/avatar：上传在弹窗里直接完成
 * （选图→本地裁方压缩→上传→即时回显），保存资料仍走 PATCH /api/admin/users/<id>。
 * 这样管理员可以先换头像再决定是否一起改昵称，也不会因为头像上传失败把
 * 其它字段的修改一并丢掉。
 */
import { api, escapeHtml } from "../api.js";
import { H, t } from "../i18n.js";
import { store } from "../store.js";
import { Dialog } from "./dialog.js";
import { Toast } from "./toast.js";
import { prepareAvatarFile, uploadAvatarBlob } from "./avatar-upload.js";

function avatarMarkup(user) {
  if (user?.avatarUrl) {
    return `<img class="avatar-img" src="${escapeHtml(user.avatarUrl)}" alt="" draggable="false">`;
  }
  const name = (user?.displayName || user?.username || "?").trim();
  return `<span class="avatar-initial">${escapeHtml((name[0] || "?").toUpperCase())}</span>`;
}

/**
 * 打开「修改用户资料」弹窗。
 * @param {object} user 用户列表行（含 id/username/displayName/email/emailVerified/bio/avatarUrl/avatarBanned）
 * @param {{ reload: () => void }} options 保存或改头像成功后回调刷新列表
 */
export async function openAdminProfileDialog(user, { reload } = {}) {
  const me = store.get().user || {};
  const self = me.id === user.id;
  // 用户名是登录标识，只有超管能动，而且不能在这里改自己（会把自己踢下线）
  const canRename = Boolean(me.isSuper) && !self;
  // 头像和昵称/简介同属资料：普通管理员碰不到管理员 / 超管的资料
  const locked = user.role === 1 && !me.isSuper;
  const avatarLocked = locked || Boolean(user.avatarBanned);

  let avatarUrl = user.avatarUrl || "";
  let avatarTouched = false; // 弹窗里换过 / 移除过头像
  let avatarUploading = false;

  const html = H`
    <div class="admin-profile-dialog">
      <p class="dialog__hint">${t(
        "直接修改该用户的头像、昵称、邮箱与简介。用户名改动会让该用户退出所有已登录设备，WebDAV 需要重新网页登录一次后恢复；昵称 / 邮箱 / 简介立即生效。"
      )}</p>
      <div class="admin-profile-avatar">
        <button class="profile__avatar" type="button" data-ap-avatar-pick
                title="${t("更换头像")}" ${avatarLocked ? "disabled" : ""}>
          <span class="profile__avatar-inner" data-ap-avatar>${avatarMarkup(user)}</span>
          <span class="profile__avatar-mask">
            <svg class="icon icon--s"><use href="#i-image"/></svg>
            <span>${t("更换")}</span>
          </span>
          <span class="profile__spinner" data-ap-avatar-busy hidden><span class="spinner"></span></span>
        </button>
        <div class="admin-profile-avatar__ops">
          <button class="btn btn--subtle btn--sm" type="button" data-ap-avatar-pick
                  ${avatarLocked ? "disabled" : ""}>${t("更换头像")}</button>
          <button class="btn btn--subtle btn--sm" type="button" data-ap-avatar-clear
                  ${avatarLocked || !avatarUrl ? "disabled" : ""}>${t("移除头像")}</button>
          <span class="field__hint" data-ap-avatar-hint>${
            avatarLocked
              ? user.avatarBanned
                ? t("该用户的头像已被封禁，请先在封禁设置里解禁")
                : t("只有超级管理员能修改管理员 / 超管的资料")
              : t("支持 png / jpg / webp，会自动裁成正方形并压缩")
          }</span>
        </div>
        <input type="file" accept="image/*" hidden data-ap-avatar-input>
      </div>
      ${canRename ? H`
      <label class="field">
        <span class="field__label">${t("用户名（登录名）")}</span>
        <span class="textbox">
          <input name="username" value="${escapeHtml(user.username)}" maxlength="32" autocomplete="off" spellcheck="false">
        </span>
      </label>` : ""}
      <label class="field">
        <span class="field__label">${t("昵称")}</span>
        <span class="textbox">
          <input name="displayName" value="${escapeHtml(
            user.displayName === user.username ? "" : user.displayName || ""
          )}" maxlength="32" autocomplete="off" placeholder="${t("留空则显示用户名")}">
        </span>
      </label>
      <label class="field">
        <span class="field__label">${t("邮箱")}</span>
        <span class="textbox">
          <input name="email" value="${escapeHtml(user.email || "")}" maxlength="254" autocomplete="off"
                 placeholder="${t("留空表示解绑")}">
        </span>
      </label>
      <label class="field field--check">
        <span class="dialog-check">
          <input type="checkbox" name="emailVerified" ${user.emailVerified ? "checked" : ""}>
          <span>${t("标记邮箱为已验证")}</span>
        </span>
      </label>
      <label class="field">
        <span class="field__label">${t("个人简介")}</span>
        <span class="textarea">
          <textarea name="bio" rows="3" maxlength="200">${escapeHtml(user.bio || "")}</textarea>
        </span>
      </label>
    </div>`;

  const applyAvatar = (el, url) => {
    avatarUrl = url || "";
    const box = el.querySelector("[data-ap-avatar]");
    if (box) box.innerHTML = avatarMarkup({ ...user, avatarUrl });
    const clear = el.querySelector("[data-ap-avatar-clear]");
    if (clear) clear.disabled = avatarLocked || !avatarUrl;
  };

  await Dialog.custom({
    title: t("修改用户资料 · {name}", { name: user.username }),
    html,
    confirmText: t("保存"),
    cancelText: t("取消"),
    onMount(el) {
      const input = el.querySelector("[data-ap-avatar-input]");
      const busy = el.querySelector("[data-ap-avatar-busy]");
      const pick = (event) => {
        event?.preventDefault?.();
        if (avatarLocked) return;
        input?.click();
      };
      el.querySelectorAll("[data-ap-avatar-pick]").forEach((btn) =>
        btn.addEventListener("click", pick)
      );
      input?.addEventListener("change", async () => {
        const file = input.files?.[0];
        input.value = "";
        if (!file) return;
        if (busy) busy.hidden = false;
        avatarUploading = true;
        try {
          const blob = await prepareAvatarFile(file);
          const res = await uploadAvatarBlob(blob, {
            url: `/api/admin/users/${user.id}/avatar`,
          });
          applyAvatar(el, (res?.user || {}).avatarUrl || "");
          avatarTouched = true;
          Toast.success(t("头像已更新"));
          reload?.();
        } catch (err) {
          Toast.error(err?.message || t("头像上传失败"));
        } finally {
          avatarUploading = false;
          if (busy) busy.hidden = true;
        }
      });
      const clearBtn = el.querySelector("[data-ap-avatar-clear]");
      clearBtn?.addEventListener("click", async () => {
        if (avatarLocked) return;
        // 两击确认而不是再弹一个 Dialog.confirm：Dialog 是单例，弹确认框会把
        // 正在编辑的资料弹窗顶掉，管理员填了一半的昵称 / 邮箱会丢。
        if (clearBtn.dataset.armed !== "1") {
          clearBtn.dataset.armed = "1";
          clearBtn.textContent = t("确认移除");
          window.clearTimeout(Number(clearBtn.dataset.timer || 0));
          clearBtn.dataset.timer = String(
            window.setTimeout(() => {
              delete clearBtn.dataset.armed;
              clearBtn.textContent = t("移除头像");
            }, 3000)
          );
          return;
        }
        window.clearTimeout(Number(clearBtn.dataset.timer || 0));
        delete clearBtn.dataset.armed;
        clearBtn.disabled = true;
        try {
          await api.del(`/api/admin/users/${user.id}/avatar`);
          applyAvatar(el, "");
          avatarTouched = true;
          Toast.success(t("头像已移除"));
          reload?.();
        } catch (err) {
          Toast.error(err?.message || t("移除失败"));
        } finally {
          clearBtn.textContent = t("移除头像");
          clearBtn.disabled = avatarLocked || !avatarUrl;
        }
      });
    },
    async onSubmit(el) {
      if (avatarUploading) {
        Toast.warn(t("头像还在上传，稍等一下再保存"));
        return false;
      }
      // 头像已经在弹窗里即时上传完成；这里只提交资料字段。
      const username = canRename ? String(el.querySelector('input[name="username"]')?.value || "").trim() : "";
      if (canRename && username.length < 4) {
        Toast.error(t("用户名至少 4 个字符"));
        return false;
      }
      const payload = {
        displayName: String(el.querySelector('input[name="displayName"]')?.value || "").trim(),
        email: String(el.querySelector('input[name="email"]')?.value || "").trim(),
        emailVerified: Boolean(el.querySelector('input[name="emailVerified"]')?.checked),
        bio: String(el.querySelector('textarea[name="bio"]')?.value || "").trim(),
      };
      if (canRename && username !== user.username) payload.username = username;
      try {
        await api.patch(`/api/admin/users/${user.id}`, payload);
        Toast.success(t("用户资料已更新"));
        reload?.();
        return true;
      } catch (err) {
        Toast.error(err?.message || t("保存失败"));
        return false;
      }
    },
  });
}
