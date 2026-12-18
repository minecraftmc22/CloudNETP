/**
 * 群成员右键菜单（聊天页头像 / 群面板成员列表共用）
 *
 * 权限跟服务端一一对应，前端只是「不给入口」，真正的拦截在 group_service：
 * - 群主：能禁言任何人（含管理员）、能设/取消管理员、能移出任何人
 * - 管理员：只能禁言 / 移出普通成员，不能碰群主和同级管理员
 */
import { api, escapeHtml } from "../api.js";
import { H, t } from "../i18n.js";
import { Dialog } from "./dialog.js";
import { openMenu } from "./menu.js";
import { Toast } from "./toast.js";

/** 禁言预设档位；服务端上限 30 天。写成函数是因为 t() 要按当前语言现算 */
function muteOptions() {
  return [
    { label: t("10 分钟"), minutes: 10 },
    { label: t("1 小时"), minutes: 60 },
    { label: t("6 小时"), minutes: 360 },
    { label: t("1 天"), minutes: 1440 },
    { label: t("7 天"), minutes: 10080 },
  ];
}

const MUTE_UNITS = [
  { label: "分钟", unit: "minute", factor: 1 },
  { label: "小时", unit: "hour", factor: 60 },
  { label: "天", unit: "day", factor: 1440 },
];
const MUTE_MAX_MINUTES = 30 * 24 * 60;

/** 服务端只在「禁言还没过期」时下发 muteUntil，所以有值就是禁言中 */
export function isMuted(member) {
  return Boolean(member?.muteUntil);
}

export function canMuteMember(conv, member) {
  if (!conv || conv.kind !== "group" || !conv.canManage || !member) return false;
  if (member.id === conv.me?.id) return false;
  if (member.id === conv.ownerId) return false;
  // 管理员之间平级：只有群主能禁言管理员
  if (member.isAdmin && !conv.isOwner) return false;
  return true;
}

export function canKickMember(conv, member) {
  if (!conv || conv.kind !== "group" || !conv.canManage || !member) return false;
  if (member.id === conv.me?.id) return false;
  if (member.id === conv.ownerId) return false;
  if (member.isAdmin && !conv.isOwner) return false;
  return true;
}

async function muteMember(conv, member, minutes, onChanged) {
  try {
    await api.post(`/api/chat/conversations/${conv.id}/members/${member.id}/mute`, {
      userId: member.id,
      minutes,
    });
    Toast.success(minutes > 0 ? t("已禁言") : t("已解除禁言"));
    onChanged?.();
  } catch (err) {
    Toast.error(err?.message || t("操作失败"));
  }
}

/** 禁言弹窗：预设档位 + 自定义时长（数字 + 单位），确认后提交；取消返回 null */
function askMuteMinutes(conv, member, onChanged) {
  const name = escapeHtml(member.alias || member.displayName || "");
  let picked = 10; // 默认「10 分钟」
  let custom = false;
  const html = H`
    <div class="mute-dialog">
      <p class="dialog__hint">${t("选择禁言「{name}」的时长。", { name })}</p>
      <div class="mute-presets">
        ${muteOptions()
          .map(
            (opt, idx) => H`<button type="button" class="chip mute-preset ${idx === 0 ? "is-active" : ""}"
              data-mute-min="${opt.minutes}">${escapeHtml(opt.label)}</button>`
          )
          .join("")}
        <button type="button" class="chip mute-preset" data-mute-custom>${t("自定义")}</button>
      </div>
      <div class="mute-custom" data-mute-custom-row hidden>
        <span class="textbox">
          <input type="number" min="1" max="43200" step="1" value="30" data-mute-num inputmode="numeric">
        </span>
        <span class="selectbox">
          <select data-mute-unit>
            ${MUTE_UNITS.map((u) => H`<option value="${u.unit}">${t(u.label)}</option>`).join("")}
          </select>
          <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
        </span>
      </div>
      <p class="field__error" data-mute-error hidden></p>
    </div>`;
  return Dialog.custom({
    title: t("禁言成员"),
    html,
    confirmText: t("禁言"),
    onMount(el) {
      const row = el.querySelector("[data-mute-custom-row]");
      const errorEl = el.querySelector("[data-mute-error]");
      const presets = [...el.querySelectorAll("[data-mute-min]")];
      const sync = () => {
        presets.forEach((b) =>
          b.classList.toggle("is-active", !custom && Number(b.dataset.muteMin) === picked)
        );
        el.querySelector("[data-mute-custom]")?.classList.toggle("is-active", custom);
        row.hidden = !custom;
        errorEl.hidden = true;
      };
      presets.forEach((btn) =>
        btn.addEventListener("click", () => {
          picked = Number(btn.dataset.muteMin) || 10;
          custom = false;
          sync();
        })
      );
      el.querySelector("[data-mute-custom]")?.addEventListener("click", () => {
        custom = true;
        sync();
        el.querySelector("[data-mute-num]")?.focus();
      });
      sync();
    },
    onSubmit(el) {
      const errorEl = el.querySelector("[data-mute-error]");
      let minutes = picked;
      if (custom) {
        const num = Number(el.querySelector("[data-mute-num]")?.value || 0);
        const unit = el.querySelector("[data-mute-unit]")?.value || "minute";
        const factor = MUTE_UNITS.find((u) => u.unit === unit)?.factor || 1;
        if (!Number.isFinite(num) || num < 1 || !Number.isInteger(num)) {
          errorEl.textContent = t("请输入大于 0 的整数");
          errorEl.hidden = false;
          return false;
        }
        minutes = num * factor;
        if (minutes > MUTE_MAX_MINUTES) {
          errorEl.textContent = t("禁言最长 30 天");
          errorEl.hidden = false;
          return false;
        }
      }
      void muteMember(conv, member, minutes, onChanged);
      return true;
    },
  });
}

async function setAdmin(conv, member, on, onChanged) {
  try {
    await api.post(`/api/chat/conversations/${conv.id}/admins`, {
      userId: member.id,
      admin: on,
    });
    Toast.success(on ? t("已设为管理员") : t("已取消管理员"));
    onChanged?.();
  } catch (err) {
    Toast.error(err?.message || t("操作失败"));
  }
}

async function kickMember(conv, member, onChanged) {
  const ok = await Dialog.confirm({
    title: t("移出成员"),
    message: t("「{name}」会收到一条通知，之前的消息仍留在群里。", {
      name: escapeHtml(member.alias || member.displayName || ""),
    }),
    confirmText: t("移出"),
    danger: true,
  });
  if (!ok) return;
  try {
    await api.del(`/api/chat/conversations/${conv.id}/members/${member.id}`);
    Toast.success(t("已移出"));
    onChanged?.();
  } catch (err) {
    Toast.error(err?.message || t("操作失败"));
  }
}

async function setNote(conv, member, onChanged) {
  const alias = await Dialog.prompt({
    title: t("设置群内备注"),
    message: t("只对你自己可见，留空则恢复对方的昵称。"),
    label: t("备注"),
    value: member.alias || "",
    placeholder: member.displayName || "",
    confirmText: t("保存"),
  });
  if (alias === null) return;
  try {
    await api.put(`/api/chat/conversations/${conv.id}/members/${member.id}/note`, {
      userId: member.id,
      alias,
    });
    Toast.success(t("备注已更新"));
    onChanged?.();
  } catch (err) {
    Toast.error(err?.message || t("操作失败"));
  }
}

/**
 * 弹出成员菜单。没有任何可操作项时返回 false（调用方可以退回别的菜单）。
 * ``onMention``：点「@ 他」时回调（聊天页用来把该成员 @ 进输入框；群面板没传则隐藏该项）。
 */
export function openMemberMenu({
  conv,
  member,
  x = 0,
  y = 0,
  anchor = null,
  onChanged,
  onMention,
} = {}) {
  if (!conv || !member) return false;
  const isMe = member.id === conv.me?.id;
  const items = [];

  if (isMe) {
    // 自己：只能改备注以外的东西，菜单里留个「我」的说明就够了
    return false;
  }

  if (onMention && conv.kind === "group") {
    items.push({
      label: t("@ 他"),
      icon: "i-reply",
      onClick: () => onMention(member),
    });
  }

  const muted = isMuted(member);
  const canMute = canMuteMember(conv, member);
  if (canMute) {
    if (muted) {
      items.push({
        label: t("解除禁言"),
        icon: "i-bell",
        onClick: () => void muteMember(conv, member, 0, onChanged),
      });
    } else {
      // 点「禁言」弹窗选时长（预设 + 自定义）
      items.push({
        label: t("禁言"),
        icon: "i-mute",
        onClick: () => void askMuteMinutes(conv, member, onChanged),
      });
    }
  }

  items.push({
    label: t("备注"),
    icon: "i-text",
    onClick: () => void setNote(conv, member, onChanged),
  });

  if (conv.isOwner && member.id !== conv.ownerId) {
    items.push({
      label: member.isAdmin ? t("取消管理员") : t("设为管理员"),
      icon: "i-users",
      onClick: () => void setAdmin(conv, member, !member.isAdmin, onChanged),
    });
  }

  const canKick = canKickMember(conv, member);
  if (canKick) {
    items.push({ sep: true });
    items.push({
      label: t("移出群聊"),
      icon: "i-trash",
      danger: true,
      onClick: () => void kickMember(conv, member, onChanged),
    });
  }

  if (!items.some((item) => item && !item.sep)) return false;

  openMenu({
    x,
    y,
    anchor,
    items,
    header: {
      name: member.alias || member.displayName || "",
      meta: member.username ? `@${member.username}` : "",
    },
  });
  return true;
}

