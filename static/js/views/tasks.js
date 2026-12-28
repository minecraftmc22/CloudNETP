/**
 * 任务中心：完成管理员配置的任务获得额外存储空间（永久或限时）。
 */
import { api, escapeHtml, formatBytes, formatTime } from "../api.js";
import { H, t } from "../i18n.js";
import { store } from "../store.js";
import { Toast } from "../ui/toast.js";

const TYPE_LABELS = {
  checkin: "每日签到",
  upload: "上传文件",
  share: "分享文件",
  profile: "完善资料",
  reading: "阅读确认",
  manual: "管理员审核",
  simple: "一键完成",
};
const REPEAT_LABELS = {
  once: "一次性",
  daily: "每日可做",
  weekly: "每周可做",
  unlimited: "可重复",
};
const STATUS_LABELS = {
  available: "可完成",
  in_progress: "进行中",
  pending: "待审核",
  completed: "已完成",
  rejected: "未通过",
};
const PROFILE_LABELS = {
  email: "绑定邮箱",
  avatar: "设置头像",
  bio: "填写简介",
  password: "设置登录密码",
  two_factor: "开启两步验证",
};

function rewardText(item) {
  const amount = formatBytes(item.rewardBytes || 0);
  return item.rewardExpireDays > 0
    ? t("+{amount} · 限 {days} 天", { amount, days: item.rewardExpireDays })
    : t("+{amount} · 永久", { amount });
}

function safeActionUrl(raw) {
  const url = String(raw || "").trim();
  if (!url) return "#/files";
  return /^(#\/|\/(?!\/)|https?:\/\/)/i.test(url) ? url : "#/files";
}

function statusChip(item) {
  const key = item.status || "available";
  return H`<span class="task-status is-${escapeHtml(key)}">${escapeHtml(t(STATUS_LABELS[key] || key))}</span>`;
}

function progressHtml(item) {
  if (item.taskType === "profile") {
    const checks = (item.profileItems || [])
      .map(
        (p) => H`<li class="task-check ${p.done ? "is-done" : ""}">
          <svg class="icon icon--s"><use href="#${p.done ? "i-check" : "i-close"}"/></svg>
          <span>${escapeHtml(t(PROFILE_LABELS[p.key] || p.label))}</span>
        </li>`
      )
      .join("");
    return H`<div class="task-profile">
      <div class="task-profile__hint">${t("完成以下资料项即可自动领取奖励")}</div>
      <ul class="task-checks">${checks}</ul>
    </div>`;
  }
  if (item.taskType === "upload" || item.taskType === "share") {
    const target = Number(item.target || 0);
    const progress = Number(item.progress || 0);
    const pct = target > 0 ? Math.min(100, Math.round((progress / target) * 100)) : 0;
    const text =
      item.metric === "bytes"
        ? `${formatBytes(progress)} / ${formatBytes(target)}`
        : t("{current} / {target}", { current: progress, target });
    return H`<div class="task-progress">
      <div class="task-progress__row">
        <span class="task-progress__text">${t("进度：{progress}", { progress: text })}</span>
        <a class="btn btn--subtle btn--sm" href="${escapeHtml(safeActionUrl(item.actionUrl))}">${item.taskType === "upload" ? t("去上传") : t("去分享")}</a>
      </div>
      <div class="progress"><div class="progress__bar" style="width:${pct}%"></div></div>
    </div>`;
  }
  return "";
}

function actionHtml(item) {
  if (item.taskType === "manual") {
    if (item.status === "pending") {
      return H`<div class="task-done-note">${t("已提交，等待管理员审核")}</div>`;
    }
    if (item.canSubmit) {
      return H`<div class="task-submit">
        <textarea class="textarea task-proof" data-proof rows="3" maxlength="500"
          placeholder="${t("写明你完成了什么，方便管理员审核")}">${escapeHtml(item.proofText || "")}</textarea>
        <button class="btn btn--accent btn--sm" type="button" data-task-act="submit" data-task-id="${item.id}">${t("提交审核")}</button>
      </div>`;
    }
    return "";
  }
  if (item.taskType === "checkin" || item.taskType === "reading" || item.taskType === "simple") {
    if (!item.canComplete) {
      return H`<div class="task-done-note">${t("这个周期已经完成")}</div>`;
    }
    const label =
      item.taskType === "checkin" ? t("签到") : item.taskType === "reading" ? t("已完成阅读") : t("完成");
    return H`<div class="task-actions">
      <button class="btn btn--accent btn--sm" type="button" data-task-act="complete" data-task-id="${item.id}">${label}</button>
    </div>`;
  }
  return "";
}

function taskCard(item) {
  const chips = [
    H`<span class="task-chip">${escapeHtml(t(TYPE_LABELS[item.taskType] || item.taskType))}</span>`,
    H`<span class="task-chip">${escapeHtml(t(REPEAT_LABELS[item.repeatType] || item.repeatType))}</span>`,
  ];
  if (item.endsAt) {
    chips.push(H`<span class="task-chip">${t("截止：{time}", { time: formatTime(item.endsAt) })}</span>`);
  }
  return H`<article class="task-card" data-task-card="${item.id}">
    <div class="task-card__top">
      <div class="task-card__title">${escapeHtml(item.title)}</div>
      ${statusChip(item)}
    </div>
    <div class="task-card__meta">
      <span class="task-reward">${rewardText(item)}</span>
      ${chips.join("")}
    </div>
    ${item.description ? H`<p class="task-card__desc">${escapeHtml(item.description)}</p>` : ""}
    ${progressHtml(item)}
    ${item.reply ? H`<div class="task-reply">${t("管理员回复：{reply}", { reply: escapeHtml(item.reply) })}</div>` : ""}
    ${actionHtml(item)}
  </article>`;
}

function summaryHtml(data) {
  const quota = data.quotaBytes || 0;
  const used = data.usedBytes || 0;
  const pct = quota ? Math.min(100, Math.round((used / quota) * 100)) : 0;
  return H`<div class="task-summary">
    <div class="task-summary__row">
      <span>${t("已用 {used} / 总配额 {quota}", { used: formatBytes(used), quota: formatBytes(quota) })}</span>
      <span>${pct}%</span>
    </div>
    <div class="progress"><div class="progress__bar" style="width:${pct}%"></div></div>
    ${data.bonusQuotaBytes > 0
      ? H`<div class="task-summary__sub">${t("基础配额 {base} + 任务奖励 {bonus}", {
          base: formatBytes(data.baseQuotaBytes || 0),
          bonus: formatBytes(data.bonusQuotaBytes || 0),
        })}</div>`
      : ""}
    ${data.bonusExpiresAt
      ? H`<div class="task-summary__sub">${t("最近奖励到期：{time}", { time: formatTime(data.bonusExpiresAt) })}</div>`
      : ""}
  </div>`;
}

function recentHtml(items) {
  if (!items?.length) {
    return H`<div class="feedback-empty">
      <svg class="icon"><use href="#i-clock"/></svg>
      <span>${t("还没有任务记录")}</span>
    </div>`;
  }
  return H`<div class="task-recent">${items
    .map((row) => {
      const key = row.status || "completed";
      return H`<div class="task-recent__item">
        <div class="task-recent__top">
          <span class="task-recent__title">${escapeHtml(row.taskTitle)}</span>
          <span class="task-status is-${escapeHtml(key)}">${escapeHtml(t(STATUS_LABELS[key] || key))}</span>
          <span class="fb-item__time">${escapeHtml(formatTime(row.createdAt))}</span>
        </div>
        <div class="task-recent__meta">
          ${t("奖励 {amount}", { amount: formatBytes(row.rewardBytes || 0) })}
          ${row.reply ? ` · ${t("回复：{reply}", { reply: escapeHtml(row.reply) })}` : ""}
        </div>
      </div>`;
    })
    .join("")}</div>`;
}

let tasksViewAbort = null;

export function renderTasks(root) {
  // #view-root 是常驻节点，挂在 window 上的监听要自己收尾，否则每次进任务页都会叠一套
  tasksViewAbort?.abort();
  const view = new AbortController();
  tasksViewAbort = view;
  root.innerHTML = H`
    <div class="view-head">
      <div class="view-title"><svg class="icon"><use href="#i-star"/></svg>${t("任务中心")}</div>
      <span class="view-sub">${t("完成任务可以增加存储空间，奖励可能是永久或限时")}</span>
      <span data-quota-slot></span>
    </div>
    <div class="view-body">
      <div class="tasks-page">
        <section class="settings-card" data-summary><div class="admin-loading"><span class="spinner"></span></div></section>
        <section class="settings-card">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-list"/></svg>${t("可做任务")}<span class="feedback-total" data-total></span></div>
          <div class="task-list" data-list><div class="admin-loading"><span class="spinner"></span></div></div>
        </section>
        <section class="settings-card">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-clock"/></svg>${t("最近记录")}</div>
          <div data-recent></div>
        </section>
      </div>
    </div>`;

  const summaryEl = root.querySelector("[data-summary]");
  const listEl = root.querySelector("[data-list]");
  const recentEl = root.querySelector("[data-recent]");
  const totalEl = root.querySelector("[data-total]");
  const quotaSlot = root.querySelector("[data-quota-slot]");
  let busy = false;

  function syncQuotaEntry() {
    if (!quotaSlot) return;
    const enabled = store.get().meta?.quotaRequestEnabled !== false;
    quotaSlot.innerHTML = enabled
      ? H`<a class="btn btn--subtle btn--sm" href="#/quota">${t("申请扩容")}</a>`
      : "";
  }
  syncQuotaEntry();
  // 后台改了「是否开放扩容申请」要跟着显隐；信号挂在 view 上，下次进任务页自动解绑
  window.addEventListener("meta:change", syncQuotaEntry, { signal: view.signal });

  function syncQuota(data) {
    const { user } = store.get();
    if (!user) return;
    if (
      user.quotaBytes === data.quotaBytes &&
      user.usedBytes === data.usedBytes &&
      user.bonusQuotaBytes === data.bonusQuotaBytes &&
      user.bonusExpiresAt === data.bonusExpiresAt
    ) {
      return;
    }
    const next = {
      ...user,
      quotaBytes: data.quotaBytes,
      baseQuotaBytes: data.baseQuotaBytes,
      bonusQuotaBytes: data.bonusQuotaBytes,
      bonusExpiresAt: data.bonusExpiresAt,
      usedBytes: data.usedBytes,
    };
    store.set({ user: next });
    window.dispatchEvent(new CustomEvent("user:refresh", { detail: next }));
  }

  function paint(data) {
    summaryEl.innerHTML = H`
      <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-database"/></svg>${t("我的存储空间")}</div>
      ${summaryHtml(data)}`;
    const items = data.items || [];
    totalEl.textContent = items.length ? t("共 {n} 个", { n: items.length }) : "";
    if (!items.length) {
      listEl.innerHTML = H`<div class="feedback-empty">
        <svg class="icon"><use href="#i-star"/></svg>
        <span>${t("暂时没有可做的任务")}</span>
      </div>`;
    } else {
      listEl.innerHTML = items.map(taskCard).join("");
      listEl.querySelectorAll("[data-task-act]").forEach((btn) => {
        btn.addEventListener("click", () => onAction(btn));
      });
    }
    recentEl.innerHTML = recentHtml(data.recent || []);
    syncQuota(data);
  }

  async function load() {
    try {
      const data = await api.get("/api/tasks");
      paint(data);
    } catch (err) {
      summaryEl.innerHTML = H`<div class="feedback-empty is-error">${escapeHtml(err.message)}</div>`;
      listEl.innerHTML = "";
      recentEl.innerHTML = "";
    }
  }

  async function onAction(btn) {
    if (busy) return;
    const taskId = Number(btn.dataset.taskId);
    const card = btn.closest("[data-task-card]");
    const act = btn.dataset.taskAct;
    busy = true;
    btn.disabled = true;
    try {
      if (act === "complete") {
        await api.post(`/api/tasks/${taskId}/complete`, {});
        Toast.success(t("任务完成，奖励已发放"));
      } else if (act === "submit") {
        const proof = (card?.querySelector("[data-proof]")?.value || "").trim();
        if (!proof) {
          Toast.error(t("请填写完成说明"));
          return;
        }
        await api.post(`/api/tasks/${taskId}/submit`, { proofText: proof });
        Toast.success(t("已提交，等待管理员审核"));
      }
      await load();
    } catch (err) {
      Toast.error(err.message);
    } finally {
      busy = false;
      if (btn.isConnected) btn.disabled = false;
    }
  }

  void load();
}
