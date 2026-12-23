/**
 * 消息中心角标：标题栏铃铛 + 底部导航「好友」上的待处理数。
 *
 * 只做两件事：
 * 1. 轮询 /api/notices/unread（45 秒一次，页面回到前台时立刻补一次）
 * 2. 把数字画到铃铛和数据导航项上；点铃铛直接进 #/notices
 *
 * 轮询很轻（两个 count），所以没必要做 SSE。
 */
import { api, escapeHtml, formatTime } from "../api.js";
import { H, t } from "../i18n.js";
import { store } from "../store.js";

const POLL_MS = 45_000;
const state = { unread: 0, pending: {}, chat: 0, timer: 0, scope: "" };
const PEEK_TTL = 5000;
let peekEl = null;
let peekData = null;
let peekAt = 0;
let peekHideTimer = 0;

/**
 * 当前上下文该看哪一类通知：
 * - 后台端口（分离部署的管理后台）→ admin；
 * - 单端口部署：停在 #/admin 页签里 → admin，其余 → user；
 * - 消息中心自己（#/notices）不知道来路，看 openNotices 记下的上一页。
 * 网盘只显示 user，管理待办只在管理后台显示。
 */
export function noticeScope() {
  if (document.documentElement.dataset.adminEdition === "1") return "admin";
  const route = location.hash.replace(/^#\/?/, "").split("/")[0];
  if (route === "admin") return "admin";
  if (route === "notices") {
    try {
      return (sessionStorage.getItem("cn:notices-back") || "").startsWith("#/admin")
        ? "admin"
        : "user";
    } catch {
      return "user";
    }
  }
  return "user";
}

/** 路由切换后调用：口径变了才重新拉角标（网盘 ↔ 管理后台） */
export function syncNoticeScope() {
  if (!store.get().user) return;
  if (state.scope && state.scope !== noticeScope()) void refreshNoticeBadge();
}

function paint() {
  const btn = document.getElementById("notice-btn");
  if (btn) {
    const n = state.unread;
    const dot = btn.querySelector("[data-notice-dot]");
    if (dot) {
      dot.hidden = n <= 0;
      dot.textContent = n > 99 ? "99+" : String(n);
    }
    btn.classList.toggle("has-unread", n > 0);
    const label = n ? t("消息中心（{n} 条未读）", { n }) : t("消息中心");
    btn.title = label;
    btn.setAttribute("aria-label", label);
  }
  // 好友项上的小角标：待处理的好友申请数
  const badge = document.querySelector('.nav-item[data-route="friends"] [data-nav-badge]');
  if (badge) {
    const fr = Number(state.pending?.friendRequests || 0);
    badge.textContent = fr > 9 ? "9+" : String(fr);
    badge.hidden = fr <= 0;
  }
  // 聊天项：未读消息数（跟铃铛一起刷，不用为它单独挂一个计时器）
  const chatBadge = document.querySelector('.nav-item[data-route="chat"] [data-nav-badge]');
  if (chatBadge) {
    const n = Number(state.chat || 0);
    chatBadge.textContent = n > 99 ? "99+" : String(n);
    chatBadge.hidden = n <= 0;
  }
}

export async function refreshNoticeBadge() {
  if (!store.get().user) {
    state.unread = 0;
    state.pending = {};
    state.chat = 0;
    paint();
    return;
  }
  const scope = noticeScope();
  if (state.scope !== scope) {
    // 换了上下文：先把另一侧的角标清掉，别把管理后台的数字带到网盘
    state.scope = scope;
    state.unread = 0;
    state.pending = {};
    peekData = null;
    peekAt = 0;
    paint();
  }
  try {
    const [data, chat] = await Promise.all([
      api.get(`/api/notices/unread?scope=${scope}`),
      // 聊天未读单独一个接口：管理后台没有普通用户会话，不请求它
      scope === "admin" ? Promise.resolve(null) : api.get("/api/chat/unread").catch(() => null),
    ]);
    state.unread = Number(data.unread) || 0;
    state.pending = data.pending || {};
    state.chat = Number(chat?.unread) || 0;
    paint();
  } catch {
    /* 网络抖动就保持上一次的数字，别把角标清空 */
  }
}

export async function markAllNoticesRead() {
  try {
    await api.post(`/api/notices/read?scope=${noticeScope()}`, {});
  } catch {
    /* 失败也照常刷新，让用户看到真实状态 */
  }
  peekData = null;
  await refreshNoticeBadge();
}

/** 打开消息中心；记下来路，页面里的关闭按钮可以回到原页。 */
export function openNotices() {
  peekData = null;
  const current = location.hash;
  if (current && !current.startsWith("#/notices")) {
    try {
      sessionStorage.setItem("cn:notices-back", current);
    } catch {
      /* 隐私模式下没有 storage，关闭时退回默认页 */
    }
  }
  location.hash = "#/notices";
}

/** 关闭消息中心：优先回打开前的页面，否则后台回管理页、前台回文件页。 */
export function closeNotices() {
  let back = "";
  try {
    back = sessionStorage.getItem("cn:notices-back") || "";
    sessionStorage.removeItem("cn:notices-back");
  } catch {
    back = "";
  }
  if (back.startsWith("#/") && !back.startsWith("#/notices")) {
    location.hash = back;
    return;
  }
  location.hash = document.documentElement.dataset.adminEdition === "1" ? "#/admin" : "#/files";
}

export function startNoticeWatch() {
  stopNoticeWatch();
  paint();
  void refreshNoticeBadge();
  state.timer = window.setInterval(() => {
    if (document.visibilityState === "visible") void refreshNoticeBadge();
  }, POLL_MS);
}

export function stopNoticeWatch() {
  if (state.timer) {
    window.clearInterval(state.timer);
    state.timer = 0;
  }
  state.unread = 0;
  state.pending = {};
  peekData = null;
  peekAt = 0;
  if (peekEl) {
    peekEl.hidden = true;
    peekEl.innerHTML = "";
  }
  paint();
}

/* ---------------- 铃铛悬停快速预览 ---------------- */
function placePeek(btn) {
  if (!peekEl) return;
  const width = Math.min(340, window.innerWidth - 24);
  const rect = btn.getBoundingClientRect();
  const left = Math.max(12, Math.min(window.innerWidth - width - 12, rect.right - width));
  peekEl.style.width = `${width}px`;
  peekEl.style.left = `${Math.round(left)}px`;
  peekEl.style.top = `${Math.round(rect.bottom + 6)}px`;
}

function paintPeek() {
  if (!peekEl) return;
  const items = peekData?.items || [];
  const unread = Number(peekData?.unread || items.length || 0);
  peekEl.innerHTML = H`
    <div class="notice-peek__head">
      <span class="notice-peek__title"><svg class="icon icon--s"><use href="#i-bell"/></svg>${t("消息中心")}</span>
      <span class="notice-peek__count">${unread ? t("{n} 条未读", { n: unread }) : t("全部已读")}</span>
    </div>
    ${
      items.length
        ? H`<div class="notice-peek__list">${items
            .map(
              (item) => H`<button class="notice-peek__item" type="button" data-peek-id="${item.id}">
                <span class="notice-peek__item-title">${escapeHtml(item.title || "")}</span>
                ${
                  item.body
                    ? H`<span class="notice-peek__item-body">${escapeHtml(item.body)}</span>`
                    : ""
                }
                <span class="notice-peek__item-time">${formatTime(item.createdAt)}</span>
              </button>`
            )
            .join("")}</div>`
        : H`<div class="notice-peek__empty">${t("没有未读消息")}</div>`
    }
    <button class="notice-peek__foot" type="button" data-peek-all>
      <span>${t("打开消息中心")}</span>
      <svg class="icon icon--s"><use href="#i-chevron"/></svg>
    </button>`;
}

async function loadPeek() {
  if (!peekEl) return;
  peekEl.innerHTML = H`<div class="notice-peek__empty">${t("读取中…")}</div>`;
  try {
    const data = await api.get(
      `/api/notices?unreadOnly=true&limit=5&scope=${noticeScope()}`
    );
    peekData = data;
    peekAt = Date.now();
    if (peekEl && !peekEl.hidden) paintPeek();
  } catch {
    if (!peekEl) return;
    peekEl.innerHTML = H`<div class="notice-peek__empty">${t("加载失败")}</div>`;
  }
}

function hidePeekNow() {
  window.clearTimeout(peekHideTimer);
  peekHideTimer = 0;
  if (peekEl) peekEl.hidden = true;
  document.getElementById("notice-btn")?.setAttribute("aria-expanded", "false");
}

function hidePeekSoon() {
  window.clearTimeout(peekHideTimer);
  peekHideTimer = window.setTimeout(hidePeekNow, 220);
}

async function openPeekItem(item) {
  hidePeekNow();
  if (!item) return;
  try {
    await api.post(`/api/notices/read?scope=${noticeScope()}`, { ids: [Number(item.id)] });
  } catch {
    /* 标记失败也照常跳转 */
  }
  peekData = null;
  void refreshNoticeBadge();
  if (item.link) location.hash = item.link;
  else openNotices();
}

function ensurePeek(btn) {
  if (!peekEl) {
    peekEl = document.createElement("div");
    peekEl.className = "notice-peek";
    peekEl.hidden = true;
    peekEl.setAttribute("role", "dialog");
    peekEl.setAttribute("aria-label", t("消息中心"));
    peekEl.addEventListener("mouseenter", () => window.clearTimeout(peekHideTimer));
    peekEl.addEventListener("mouseleave", hidePeekSoon);
    peekEl.addEventListener("click", (event) => {
      if (event.target.closest("[data-peek-all]")) {
        hidePeekNow();
        openNotices();
        return;
      }
      const row = event.target.closest("[data-peek-id]");
      if (!row) return;
      const item = (peekData?.items || []).find(
        (entry) => String(entry.id) === row.dataset.peekId
      );
      void openPeekItem(item);
    });
    document.body.appendChild(peekEl);
  }
  placePeek(btn);
  return peekEl;
}

function showPeek(btn) {
  if (location.hash === "#/notices" || !store.get().user) return;
  if (window.matchMedia && !window.matchMedia("(hover: hover)").matches) return;
  window.clearTimeout(peekHideTimer);
  const panel = ensurePeek(btn);
  panel.hidden = false;
  btn.setAttribute("aria-expanded", "true");
  if (peekData && Date.now() - peekAt < PEEK_TTL) paintPeek();
  else void loadPeek();
}

export function initNoticeBell() {
  const btn = document.getElementById("notice-btn");
  if (!btn) return;
  btn.setAttribute("aria-expanded", "false");
  btn.addEventListener("mouseenter", () => showPeek(btn));
  btn.addEventListener("mouseleave", hidePeekSoon);
  btn.addEventListener("focus", () => showPeek(btn));
  btn.addEventListener("blur", hidePeekSoon);
  btn.addEventListener("click", () => {
    hidePeekNow();
    if (location.hash === "#/notices") {
      closeNotices();
      return;
    }
    openNotices();
  });
  window.addEventListener("hashchange", hidePeekNow);
  window.addEventListener("resize", hidePeekNow);
  // 从后台切回前台立刻补一次，别让人等满一个轮询周期
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && state.timer) void refreshNoticeBadge();
  });
  // 好友页处理完申请 / 后台处理完审核，都会广播这个事件让角标即时更新
  window.addEventListener("notice:refresh", () => void refreshNoticeBadge());
}
