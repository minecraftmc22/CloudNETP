/**
 * 存储扩容：用户填写想增加的容量和理由，管理员后台审批。
 */
import { api, escapeHtml, formatBytes, formatTime } from "../api.js";
import { H, t } from "../i18n.js";
import { store } from "../store.js";
import { Toast } from "../ui/toast.js";

const GB = 1024 ** 3;
const STATUS_LABELS = { pending: "待审核", approved: "已通过", rejected: "已拒绝" };

function statusChip(item) {
  return H`<span class="task-status is-${escapeHtml(item.status)}">${escapeHtml(t(STATUS_LABELS[item.status] || item.statusLabel || item.status))}</span>`;
}

function itemHtml(item) {
  return H`<article class="fb-item">
    <div class="fb-item__top">
      <span class="fb-tag">${t("增加 {amount}", { amount: formatBytes(item.requestedBytes || 0) })}</span>
      ${statusChip(item)}
      <span class="fb-item__time">${escapeHtml(formatTime(item.createdAt))}</span>
    </div>
    <p class="fb-item__content">${escapeHtml(item.reason || "")}</p>
    ${item.approvedBytes != null
      ? H`<div class="fb-item__meta">${t("批准增加：{amount}", { amount: formatBytes(item.approvedBytes) })}</div>`
      : ""}
    ${item.reply ? H`<div class="fb-item__meta">${t("管理员回复：{reply}", { reply: escapeHtml(item.reply) })}</div>` : ""}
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

export function renderQuotaRequests(root) {
  root.innerHTML = H`
    <div class="view-head">
      <div class="view-title"><svg class="icon"><use href="#i-database"/></svg>${t("存储扩容")}</div>
      <span class="view-sub">${t("填写想增加的容量和理由，管理员审核通过后自动提高配额")}</span>
      <a class="btn btn--subtle btn--sm" href="#/tasks">${t("任务中心")}</a>
    </div>
    <div class="view-body">
      <div class="quota-page">
        <section class="settings-card" data-summary><div class="admin-loading"><span class="spinner"></span></div></section>
        <section class="settings-card">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-upload"/></svg>${t("申请扩容")}</div>
          <div class="settings-card__note" data-note></div>
          <form class="quota-form" data-quota-form hidden novalidate>
            <label class="field">
              <span class="field__label">${t("希望增加（GB）")}</span>
              <span class="textbox"><input type="number" name="gb" min="1" step="1" data-gb required></span>
            </label>
            <label class="field">
              <span class="field__label">${t("申请理由")}</span>
              <textarea class="feedback-textarea" name="reason" rows="4" maxlength="500" data-reason required
                placeholder="${t("说明为什么需要更多空间，比如要备份的文件大小")}"></textarea>
              <span class="feedback-count" data-count>0 / 500</span>
            </label>
            <div class="feedback-actions">
              <span class="muted" data-hint></span>
              <button class="btn btn--accent" type="submit" data-submit>${t("提交申请")}</button>
            </div>
          </form>
        </section>
        <section class="settings-card">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-clock"/></svg>${t("我的申请")}<span class="feedback-total" data-total></span></div>
          <div class="feedback-list" data-list><div class="admin-loading"><span class="spinner"></span></div></div>
        </section>
      </div>
    </div>`;

  const summaryEl = root.querySelector("[data-summary]");
  const noteEl = root.querySelector("[data-note]");
  const form = root.querySelector("[data-quota-form]");
  const gbInput = root.querySelector("[data-gb]");
  const reasonEl = root.querySelector("[data-reason]");
  const countEl = root.querySelector("[data-count]");
  const hintEl = root.querySelector("[data-hint]");
  const submitBtn = root.querySelector("[data-submit]");
  const listEl = root.querySelector("[data-list]");
  const totalEl = root.querySelector("[data-total]");
  let submitting = false;
  let maxGb = 100;

  const paintCount = () => {
    countEl.textContent = `${reasonEl.value.length} / 500`;
  };
  reasonEl.addEventListener("input", paintCount);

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
    const pending = items.find((row) => row.status === "pending");
    maxGb = Math.max(1, Math.floor((data.maxIncreaseBytes || GB) / GB));
    gbInput.max = String(maxGb);
    if (data.enabled === false) {
      noteEl.textContent = t("扩容申请暂未开放");
      form.hidden = true;
    } else if (pending) {
      noteEl.textContent = t("已有一条申请正在审核中，请等待管理员处理");
      form.hidden = true;
    } else {
      noteEl.textContent = t("单次最多申请 {max} GB，24 小时内最多提交 {per} 次", {
        max: maxGb,
        per: data.perDay || 3,
      });
      form.hidden = false;
      hintEl.textContent = t("提交后由管理员审核，批准容量可能被调整");
    }
    totalEl.textContent = items.length ? t("最近 {n} 条", { n: items.length }) : "";
    if (!items.length) {
      listEl.innerHTML = H`<div class="feedback-empty">
        <svg class="icon"><use href="#i-database"/></svg>
        <span>${t("还没有提交过扩容申请")}</span>
      </div>`;
    } else {
      listEl.innerHTML = items.map(itemHtml).join("");
    }
    syncQuota(data);
  }

  let loadSeq = 0;
  async function load() {
    const seq = ++loadSeq;
    try {
      const data = await api.get("/api/quota/requests");
      if (seq !== loadSeq || !root.isConnected) return;
      paint(data);
    } catch (err) {
      if (seq !== loadSeq || !root.isConnected) return;
      summaryEl.innerHTML = H`<div class="feedback-empty is-error">${escapeHtml(err.message)}</div>`;
      listEl.innerHTML = "";
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submitting) return;
    const gb = Number(gbInput.value);
    if (!Number.isFinite(gb) || gb <= 0) {
      Toast.error(t("请输入大于 0 的容量"));
      return;
    }
    if (gb < 1) {
      Toast.error(t("单次至少增加 1 GB"));
      return;
    }
    if (gb > maxGb) {
      Toast.error(t("单次最多申请 {max} GB", { max: maxGb }));
      return;
    }
    const reason = reasonEl.value.trim();
    if (reason.length < 5) {
      Toast.error(t("申请理由至少写 5 个字"));
      return;
    }
    submitting = true;
    submitBtn.disabled = true;
    try {
      await api.post("/api/quota/requests", {
        increaseBytes: Math.round(gb * GB),
        reason,
      });
      Toast.success(t("申请已提交，等待管理员审核"));
      form.reset();
      paintCount();
      await load();
    } catch (err) {
      Toast.error(err.message);
    } finally {
      submitting = false;
      submitBtn.disabled = false;
    }
  });

  void load();
}
