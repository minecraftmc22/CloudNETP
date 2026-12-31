/**
 * 看板娘对话面板
 *
 * - 点看板娘悬停条上的「对话」打开，右下角浮层
 * - 流式输出（SSE）：正文逐字出、思考过程单独一块、工具调用显示成小胶囊
 * - 只有配置里打开「图片输入」时才显示发图按钮
 * - 没配置时给一条「去设置」的引导，而不是让人对着输入框发呆
 * - 历史对话：每轮问答 / 删改消息后整段存进账号（设置里可关），
 *   再打开面板自动接着上次聊；「新对话」另起一段，旧的在抽屉里随时翻
 */

import { api, escapeHtml, formatBytes, formatTime } from "../api.js";
import { H, getLang, setLang, t } from "../i18n.js";
import { store } from "../store.js";
import { patchSettingsLocal } from "../theme.js";
import { renderMarkdown } from "./markdown.js";
import { Toast } from "./toast.js";

/** 后台看板娘走独立的管理员 AI 接口；普通用户仍走 /api/ai。 */
function isAdminChat() {
  const data = document.documentElement.dataset;
  return data.adminEdition === "1" || data.adminMode === "1";
}
function aiPath(suffix) {
  return isAdminChat() ? `/api/admin/me/ai${suffix}` : `/api/ai${suffix}`;
}

const GREETING = "嘀嘀——系统就绪！我是云奈，你的专属数据管家～ 管理员，今天有什么数据需要我帮你守护呀？";
const SUGGESTIONS = ["我最近上传了什么？", "容量还剩多少？", "帮我看看文件夹乱不乱"];
const ADMIN_GREETING = "嘀嘀——后台就绪！我是云奈，你的后台管理助手～ 管理员，今天需要我帮你处理什么？";
const ADMIN_SUGGESTIONS = ["看看后台概览", "有哪些待审核申诉？", "查看最近的后台操作日志"];
const greetingText = () => (isAdminChat() ? ADMIN_GREETING : GREETING);
const suggestionsList = () => (isAdminChat() ? ADMIN_SUGGESTIONS : SUGGESTIONS);
const HISTORY_LIMIT = 20;
const MAX_IMAGES = 3;
const MAX_IMAGE_BYTES = 12 * 1024 * 1024;
const IMAGE_MAX_SIDE = 1024;
const SESSION_KEY = "mchat.session";
function sessionKey() {
  const uid = Number(store.get().user?.id || 0);
  return `mchat.session.${isAdminChat() ? "admin" : "user"}.${uid}`;
}
const DISCLAIMER_KEY = "mchat.disclaimer.off";
const SAVE_DELAY = 600; // 防抖：问答结束 600ms 后再落库

const state = {
  open: false,
  busy: false,
  ready: false,
  vision: false,
  model: "",
  messages: [], // {uid, role, content, images?, el?, errEl?, failed?}
  images: [], // 待发送的 data URL
  ctrl: null,
  // 对话代数：开新对话 / 切换历史时自增，旧 SSE 的 finally 据此放弃写入新对话
  chatEpoch: 0,
  panel: null,
  feed: null,
  input: null,
  sendBtn: null,
  modelEl: null,
  banner: null,
  attachEl: null,
  imageBtn: null,
  fileInput: null,
  editBar: null,
  usageEl: null,
  historyBtn: null,
  historyEl: null,
  historyListEl: null,
  historyTab: "chats",
  memListEl: null,
  ringEl: null,
  ringFillEl: null,
  contextLimit: 0, // 模型输入上限（maxInput > 0 时用它，否则按 32k 估）
  contextUsed: 0, // 最近一次的上下文占用（重读配置后按新分母重画圆环）
  memoryOn: true, // 设置里的「长期记忆」开关
  memTimer: 0, // 上次自动提炼记忆的时间（自动生成限频用）
  // 当前这段对话在服务端的 id；0 = 还没保存过（新对话）
  sessionId: 0,
  // 抽屉里的长期记忆列表（与账号同步）
  memories: [],
  // 设置里的「保存对话记录」开关（关掉后不再自动存，已有记录仍能翻）
  saveHistory: true,
  // 本次页面加载后是否已经恢复过历史（只恢复一次）
  restored: false,
  saveTimer: 0,
  // token 消耗：turn = 当前这一问，session = 本次对话累计（新对话清零）
  usage: {
    show: false, // 设置里开着 + 不是走管理员默认接口
    available: false, // 服务端 meta 说本轮统计不统计
    live: false, // 还在流式输出（数字是估算的）
    turn: { input: 0, output: 0 },
    session: { input: 0, output: 0 },
  },
  greeting: true,
  editing: null, // {uid} 正在编辑哪条已发送的消息
  // 被 云奈 页「收养」时（手机端整页对话），面板不再固定在右下角
  inline: false,
};

// 每条消息一个稳定 id：删除 / 编辑之后数组下标会变，靠它定位
let uidSeq = 0;

let configTimer = 0;

/* ------------------------------------------------------------------ */
/* 构建                                                               */
/* ------------------------------------------------------------------ */
function ensurePanel() {
  if (state.panel) return state.panel;

  const panel = document.createElement("section");
  panel.className = "mchat";
  panel.id = "mascot-chat";
  panel.setAttribute("aria-label", t("和 云奈 对话"));
  panel.innerHTML = H`
    <header class="mchat__head">
      <span class="mchat__avatar"><img src="/assets/brand-avatar.png" alt=""></span>
      <div class="mchat__who">
        <b>云奈</b>
        <span data-mchat-model>未配置</span>
      </div>
      <button class="icon-btn mchat__icon" type="button" data-mchat-new title="新对话" aria-label="新对话">
        <svg class="icon icon--s"><use href="#i-plus"/></svg>
      </button>
      <button class="icon-btn mchat__icon" type="button" data-mchat-history title="历史对话" aria-label="历史对话">
        <svg class="icon icon--s"><use href="#i-clock"/></svg>
      </button>
      <button class="icon-btn mchat__icon" type="button" data-mchat-fullscreen title="全屏" aria-label="全屏">
        <svg class="icon icon--s"><use href="#i-expand"/></svg>
      </button>
      <button class="icon-btn mchat__icon" type="button" data-mchat-close title="收起" aria-label="收起">
        <svg class="icon icon--s"><use href="#i-close"/></svg>
      </button>
    </header>
    <div class="mchat__banner" data-mchat-banner hidden>
      <span data-mchat-banner-text>还没有配置 AI 接口</span>
      <button class="btn btn--subtle btn--sm" type="button" data-mchat-settings>去设置</button>
    </div>
    <div class="mchat__history" data-mchat-history-panel hidden>
      <div class="mchat__history-title">${t("任务列表")}</div>
      <div class="mchat__history-head">
        <div class="mchat__history-tabs" role="tablist">
          <button type="button" class="is-active" data-htab="chats">${t("历史对话")}</button>
          <button type="button" data-htab="memory">${t("长期记忆")}</button>
        </div>
        <button class="icon-btn mchat__icon" type="button" data-mchat-history-close title="${t("关闭")}" aria-label="${t("关闭")}">
          <svg class="icon icon--s"><use href="#i-close"/></svg>
        </button>
      </div>
      <div class="mchat__history-body">
        <div class="mchat__history-list" data-mchat-history-list></div>
        <div class="mchat__mem" data-mchat-mem hidden>
          <div class="mchat__mem-add">
            <textarea data-mchat-mem-input rows="2" maxlength="200"
                      placeholder="${t("写一条你想让 云奈 一直记得的事，比如：文件按日期命名、说话别太客套")}"></textarea>
            <button class="btn btn--sm" type="button" data-mchat-mem-add>${t("添加")}</button>
          </div>
          <button class="btn btn--subtle btn--sm mchat__mem-gen" type="button" data-mchat-mem-gen>
            <svg class="icon icon--s"><use href="#i-refresh"/></svg>${t("从当前对话提炼记忆")}
          </button>
          <ul class="mchat__mem-list" data-mchat-mem-list></ul>
        </div>
      </div>
    </div>
    <div class="mchat__feed" data-mchat-feed></div>
    <form class="mchat__compose" data-mchat-form>
      <div class="mchat__editing" data-mchat-editing hidden>
        <span>${t("正在编辑已发送的消息")}</span>
        <button type="button" data-mchat-edit-cancel>${t("取消")}</button>
      </div>
      <div class="mchat__attach" data-mchat-attach hidden></div>
      <textarea class="mchat__input" data-mchat-input rows="1" maxlength="4000"
                placeholder="和 云奈 说点什么…"></textarea>
      <div class="mchat__foot">
        <button class="mchat__mini" type="button" data-mchat-image title="发送图片">
          <svg class="icon icon--s"><use href="#i-image"/></svg>
        </button>
        <input type="file" accept="image/*" hidden data-mchat-file>
        <span class="mchat__tip">Enter 发送 · Shift+Enter 换行</span>
        <span class="mchat__ring" data-mchat-ring hidden title="">
          <svg viewBox="0 0 22 22" aria-hidden="true">
            <circle class="mchat__ring-bg" cx="11" cy="11" r="8"/>
            <circle class="mchat__ring-fill" data-mchat-ring-fill cx="11" cy="11" r="8"/>
          </svg>
        </span>
        <span class="mchat__usage" data-mchat-usage hidden></span>
        <button class="btn btn--accent btn--sm mchat__send" type="submit" data-mchat-send>
          <svg class="icon icon--s"><use href="#i-send"/></svg><span>发送</span>
        </button>
      </div>
    </form>
    <div class="mchat__disclaimer" data-mchat-disclaimer hidden>
      <span>${t("AI 可能会犯错，不一定准确")}</span>
      <button type="button" data-mchat-disclaimer-close aria-label="${t("关闭提示")}">
        <svg class="icon icon--s"><use href="#i-close"/></svg>
      </button>
    </div>
    <div class="mchat__resize" data-mchat-resize role="separator" tabindex="0"
         aria-label="${t("拖动调整对话窗口大小")}" title="${t("拖动调整对话窗口大小")}"></div>
  `;
  document.body.appendChild(panel);

  state.panel = panel;
  state.feed = panel.querySelector("[data-mchat-feed]");
  state.input = panel.querySelector("[data-mchat-input]");
  state.sendBtn = panel.querySelector("[data-mchat-send]");
  state.modelEl = panel.querySelector("[data-mchat-model]");
  state.banner = panel.querySelector("[data-mchat-banner]");
  state.attachEl = panel.querySelector("[data-mchat-attach]");
  state.imageBtn = panel.querySelector("[data-mchat-image]");
  state.fileInput = panel.querySelector("[data-mchat-file]");
  state.editBar = panel.querySelector("[data-mchat-editing]");
  state.usageEl = panel.querySelector("[data-mchat-usage]");
  state.historyBtn = panel.querySelector("[data-mchat-history]");
  state.historyEl = panel.querySelector("[data-mchat-history-panel]");
  state.historyListEl = panel.querySelector("[data-mchat-history-list]");

  // 拖动左上角把手调整对话窗口大小（面板锚定右下角 + 记录宽高到 localStorage）
  const SIZE_KEY = "mchat.size";
  const MIN_W = 300;
  const MIN_H = 340;
  const clampSize = (w, h) => {
    const maxW = Math.max(MIN_W, Math.min(900, window.innerWidth - 28));
    const maxH = Math.max(MIN_H, window.innerHeight - 24);
    return {
      w: Math.max(MIN_W, Math.min(maxW, Math.round(Number(w) || 374))),
      h: Math.max(MIN_H, Math.min(maxH, Math.round(Number(h) || 560))),
    };
  };
  const applyChatSize = (w, h, save = false) => {
    const size = clampSize(w, h);
    panel.style.setProperty("--mchat-w", `${size.w}px`);
    panel.style.setProperty("--mchat-h", `${size.h}px`);
    if (save) {
      try {
        localStorage.setItem(SIZE_KEY, JSON.stringify(size));
      } catch {
        /* 隐私模式忽略 */
      }
    }
  };
  try {
    const saved = JSON.parse(localStorage.getItem(SIZE_KEY) || "null");
    if (saved && Number.isFinite(Number(saved.w)) && Number.isFinite(Number(saved.h))) {
      applyChatSize(saved.w, saved.h);
    }
  } catch {
    /* 无效缓存忽略 */
  }
  window.addEventListener("resize", () => {
    const w = parseFloat(panel.style.getPropertyValue("--mchat-w"));
    const h = parseFloat(panel.style.getPropertyValue("--mchat-h"));
    if (Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) {
      applyChatSize(w, h);
    }
  });
  const resizeHandle = panel.querySelector("[data-mchat-resize]");
  const resizeDrag = { active: false, id: 0, x: 0, y: 0, w: 0, h: 0 };
  const endResize = (event) => {
    if (!resizeDrag.active) return;
    if (event?.pointerId !== undefined && event.pointerId !== resizeDrag.id) return;
    resizeDrag.active = false;
    panel.classList.remove("is-resizing");
    try {
      resizeHandle?.releasePointerCapture?.(resizeDrag.id);
    } catch {
      /* 忽略指针捕获释放失败 */
    }
    const w = parseFloat(panel.style.getPropertyValue("--mchat-w"));
    const h = parseFloat(panel.style.getPropertyValue("--mchat-h"));
    if (Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) applyChatSize(w, h, true);
  };
  resizeHandle?.addEventListener("pointerdown", (event) => {
    if (event.button !== undefined && event.button !== 0) return;
    if (panel.classList.contains("is-fullscreen") || state.inline) return;
    resizeDrag.active = true;
    resizeDrag.id = event.pointerId;
    resizeDrag.x = event.clientX;
    resizeDrag.y = event.clientY;
    resizeDrag.w = panel.offsetWidth;
    resizeDrag.h = panel.offsetHeight;
    panel.classList.add("is-resizing");
    try {
      resizeHandle.setPointerCapture?.(event.pointerId);
    } catch {
      /* 忽略 */
    }
    event.preventDefault();
  });
  resizeHandle?.addEventListener("pointermove", (event) => {
    if (!resizeDrag.active || event.pointerId !== resizeDrag.id) return;
    if (panel.classList.contains("is-fullscreen") || state.inline) return;
    // 面板锚定右下角：向左拖变宽，向上拖变高
    applyChatSize(
      resizeDrag.w + (resizeDrag.x - event.clientX),
      resizeDrag.h + (resizeDrag.y - event.clientY)
    );
  });
  resizeHandle?.addEventListener("pointerup", endResize);
  resizeHandle?.addEventListener("pointercancel", endResize);
  resizeHandle?.addEventListener("keydown", (event) => {
    const step = event.shiftKey ? 40 : 16;
    const w = parseFloat(panel.style.getPropertyValue("--mchat-w")) || panel.offsetWidth;
    const h = parseFloat(panel.style.getPropertyValue("--mchat-h")) || panel.offsetHeight;
    let nw = w;
    let nh = h;
    if (event.key === "ArrowLeft") nw = w + step;
    else if (event.key === "ArrowRight") nw = w - step;
    else if (event.key === "ArrowUp") nh = h + step;
    else if (event.key === "ArrowDown") nh = h - step;
    else return;
    event.preventDefault();
    applyChatSize(nw, nh, true);
  });

  // 底部免责声明：关一次就记住（localStorage 不可用时只在本次隐藏）
  const disclaimer = panel.querySelector("[data-mchat-disclaimer]");
  try {
    disclaimer.hidden = localStorage.getItem(DISCLAIMER_KEY) === "1";
  } catch {
    disclaimer.hidden = false;
  }
  panel.querySelector("[data-mchat-disclaimer-close]")?.addEventListener("click", () => {
    disclaimer.hidden = true;
    try {
      localStorage.setItem(DISCLAIMER_KEY, "1");
    } catch {
      /* 隐私模式忽略 */
    }
  });

  // 全屏：先套 .is-fullscreen 铺满视口；浏览器支持时再进原生全屏
  const fsBtn = panel.querySelector("[data-mchat-fullscreen]");
  const syncFullscreen = (on) => {
    panel.classList.toggle("is-fullscreen", on);
    const use = fsBtn?.querySelector("use");
    if (use) use.setAttribute("href", on ? "#i-collapse" : "#i-expand");
    if (fsBtn) {
      fsBtn.title = t(on ? "退出全屏" : "全屏");
      fsBtn.setAttribute("aria-label", t(on ? "退出全屏" : "全屏"));
    }
    // 桌面全屏：历史对话变成左侧栏（像 DeepSeek），进入时拉一次会话列表
    if (on) {
      if (state.historyEl) state.historyEl.hidden = false;
      void renderHistory(true);
    } else if (state.historyEl) {
      state.historyEl.hidden = true;
    }
  };
  fsBtn?.addEventListener("click", () => {
    const next = !panel.classList.contains("is-fullscreen");
    syncFullscreen(next);
    if (next) {
      panel.requestFullscreen?.().catch(() => {
        /* 浏览器不允许时保留 CSS 全屏 */
      });
    } else if (document.fullscreenElement === panel) {
      document.exitFullscreen?.().catch(() => {});
    }
  });
  document.addEventListener("fullscreenchange", () => {
    if (state.panel !== panel) return;
    syncFullscreen(document.fullscreenElement === panel || panel.classList.contains("is-fullscreen"));
  });
  state.memListEl = panel.querySelector("[data-mchat-mem-list]");
  state.ringEl = panel.querySelector("[data-mchat-ring]");
  state.ringFillEl = panel.querySelector("[data-mchat-ring-fill]");

  panel.querySelector("[data-mchat-edit-cancel]").addEventListener("click", cancelEdit);

  panel.querySelector("[data-mchat-close]").addEventListener("click", closeMascotChat);
  panel.querySelector("[data-mchat-new]").addEventListener("click", () => startNewMascotChat());
  state.historyBtn.addEventListener("click", () => toggleHistory());
  panel
    .querySelector("[data-mchat-history-close]")
    .addEventListener("click", () => toggleHistory(false));
  panel.querySelectorAll("[data-htab]").forEach((tab) => {
    tab.addEventListener("click", () => switchHistoryTab(tab.dataset.htab));
  });
  state.historyListEl.addEventListener("click", (event) => {
    const del = event.target.closest("[data-hdel]");
    if (del) {
      confirmDeleteSession(del, Number(del.dataset.hdel));
      return;
    }
    const item = event.target.closest("[data-hopen]");
    if (item) openSession(Number(item.dataset.hopen));
  });
  panel.querySelector("[data-mchat-mem-add]").addEventListener("click", async () => {
    const input = panel.querySelector("[data-mchat-mem-input]");
    const text = (input.value || "").trim();
    if (!text) {
      Toast.warn(t("先写点什么再添加"));
      return;
    }
    const item = { text, source: "custom" };
    const list = await saveMemories([...state.memories, item]);
    if (list) {
      input.value = "";
      Toast.success(t("已记下这一条"));
    }
  });
  panel.querySelector("[data-mchat-mem-gen]").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (!state.messages.length) {
      Toast.warn(t("先聊几句，才有东西可以提炼"));
      return;
    }
    button.disabled = true;
    try {
      const result = await api.post(aiPath("/memories/generate"), {
        messages: state.messages.map((m) => ({ role: m.role, content: m.content || "" })),
      });
      state.memories = result.memories || state.memories;
      renderMemories();
      Toast.success(
        result.added ? t("提炼出 {n} 条新记忆", { n: result.added }) : t("这段对话里没有值得新记的内容")
      );
    } catch (err) {
      Toast.error(err.message || t("提炼失败"));
    } finally {
      button.disabled = false;
    }
  });
  state.memListEl.addEventListener("click", async (event) => {
    const del = event.target.closest("[data-mdel]");
    if (!del) return;
    const index = Number(del.dataset.mdel);
    const list = await saveMemories(state.memories.filter((_, i) => i !== index));
    if (list) Toast.success(t("已删掉这条记忆"));
  });
  panel.querySelector("[data-mchat-settings]").addEventListener("click", () => {
    location.hash = isAdminChat() ? "#/admin/personal" : "#/settings";
    closeMascotChat();
  });
  state.imageBtn.addEventListener("click", () => state.fileInput.click());
  state.fileInput.addEventListener("change", () => {
    const file = state.fileInput.files?.[0];
    state.fileInput.value = "";
    if (file) attachImage(file);
  });

  panel.querySelector("[data-mchat-form]").addEventListener("submit", (event) => {
    event.preventDefault();
    if (state.busy) stopStream();
    else send(state.input.value);
  });

  state.input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!state.busy) send(state.input.value);
    }
  });
  state.input.addEventListener("input", autoGrow);
  state.input.addEventListener("focus", () => refreshConfig());

  state.feed.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-say]");
    if (chip) {
      send(chip.dataset.say);
      return;
    }
    const button = event.target.closest("[data-act]");
    if (!button) return;
    const item = itemOf(button);
    if (!item) return;
    const act = button.dataset.act;
    if (act === "retry") retry(item);
    else if (act === "edit") startEdit(item);
    else if (act === "del") confirmRemove(button, item);
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.open) closeMascotChat();
  });

  // 看板娘被拖动 / 窗口变化时，聊天框跟着她走
  window.addEventListener("mascot:move", followMascot);
  window.addEventListener("mascot:resize", followMascot);
  window.addEventListener("resize", followMascot);
  // 设置页刚改完 AI 配置（显示 token / 图片输入）时立刻生效，不用等下一次轮询
  window.addEventListener("ai:config-changed", () => refreshConfig(true));

  return panel;
}

/**
 * 把聊天框贴到看板娘旁边：默认在她左边、底边对齐；
 * 左边放不下就翻到右边，再放不下就贴屏幕边（始终留在视口里）。
 */
function followMascot() {
  const panel = state.panel;
  const mascot = document.getElementById("mascot");
  // 嵌在页面里：位置交给 CSS（.mchat.is-embedded），别写死行内坐标
  if (state.inline) return;
  if (!panel || !mascot || !state.open) return;

  // 手机上聊天框是整屏抽屉，位置交给 CSS
  if (window.innerWidth <= 768) {
    panel.style.left = "";
    panel.style.top = "";
    panel.style.right = "";
    panel.style.bottom = "";
    return;
  }

  const rect = mascot.getBoundingClientRect();
  const width = panel.offsetWidth || 374;
  const height = panel.offsetHeight || 520;
  const gap = 14;
  const margin = 12;
  const topLimit = 64;

  let left = rect.left - width - gap;
  if (left < margin) {
    const rightSide = rect.right + gap;
    left = rightSide + width + margin <= window.innerWidth ? rightSide : window.innerWidth - width - margin;
  }
  left = Math.max(margin, Math.min(left, window.innerWidth - width - margin));

  let top = rect.bottom - height;
  top = Math.max(topLimit, Math.min(top, window.innerHeight - height - margin));

  // 用 right/bottom 锚定：调整大小时宽高变化只推动 left/top 边缘，
  // 右/下边缘保持不动，往左/上拖把手才会跟着鼠标方向扩展。
  const right = window.innerWidth - (left + width);
  const bottom = window.innerHeight - (top + height);
  panel.style.left = "auto";
  panel.style.top = "auto";
  panel.style.right = `${Math.round(right)}px`;
  panel.style.bottom = `${Math.round(bottom)}px`;
}

function autoGrow() {
  const input = state.input;
  if (!input) return;
  input.style.height = "auto";
  input.style.height = `${Math.min(140, input.scrollHeight)}px`;
}

/* ------------------------------------------------------------------ */
/* 打开 / 关闭                                                        */
/* ------------------------------------------------------------------ */
export function isMascotChatOpen() {
  return state.open;
}

/** 应用启动时先拉一次配置：管理员关掉 AI 时，操作条上的「对话」按钮立即收起 */
export function primeChatConfig() {
  refreshConfig(true);
}

export function openMascotChat() {
  const panel = ensurePanel();
  panel.classList.add("is-open");
  state.open = true;
  followMascot();
  window.requestAnimationFrame(followMascot);
  refreshConfig(true);
  // 每次页面加载只恢复一次：上次聊到一半关掉浏览器，回来还能接着聊
  if (!state.restored) {
    state.restored = true;
    restoreLastSession();
  } else if (state.greeting) {
    renderGreeting();
  }
  // 整页对话里不自动抢焦点：一进页面就弹输入法，看板娘会被键盘顶没了
  if (!state.inline) window.setTimeout(() => state.input?.focus(), 60);
  scrollFeed(true);
}

export function closeMascotChat() {
  if (!state.panel) return;
  // 整页对话里没有「收起」这回事，离开页面时由 unmount 统一收尾
  if (state.inline) return;
  state.panel.classList.remove("is-open");
  state.open = false;
  if (state.panel.classList.contains("is-fullscreen")) {
    state.panel.classList.remove("is-fullscreen");
    if (document.fullscreenElement === state.panel) document.exitFullscreen?.().catch(() => {});
  }
  if (state.busy) stopStream();
}

/** 退出登录 / 切换账号时彻底清空对话：避免下一个账号看到上一个人的消息与会话 id */
export function resetMascotChat() {
  state.restored = false;
  state.inline = false;
  if (state.panel) {
    resetChat();
    state.panel.classList.remove("is-open", "is-fullscreen");
    state.open = false;
    if (document.fullscreenElement === state.panel) {
      document.exitFullscreen?.().catch(() => {});
    }
  } else {
    state.sessionId = 0;
    state.messages = [];
    state.images = [];
    state.editing = null;
    state.greeting = true;
  }
}

/**
 * 把对话面板挂进页面（云奈 页）：复用同一个面板，
 * 历史记录、长期记忆、工具胶囊、token 圆环都跟着走，不用重写一套聊天。
 */
export function mountMascotChatInline(container) {
  if (!container) return false;
  const panel = ensurePanel();
  state.inline = true;
  panel.classList.add("is-embedded");
  panel.style.left = "";
  panel.style.top = "";
  panel.style.right = "";
  panel.style.bottom = "";
  container.appendChild(panel);
  openMascotChat();
  return true;
}

/** 离开 云奈 页：面板搬回 body 并收起（对话内容留在服务端，下次接着聊） */
export function unmountMascotChatInline() {
  if (!state.panel || !state.inline) return false;
  state.inline = false;
  state.panel.classList.remove("is-embedded");
  closeMascotChat();
  document.body.appendChild(state.panel);
  return true;
}

export function isMascotChatInline() {
  return state.inline;
}

/** 页头「开启新对话」：清掉当前这段，回到问候语 */
export function startNewMascotChat() {
  resetChat();
  toggleHistory(false);
  Toast.info(t("开了一段新对话"));
}

export function toggleMascotChat() {
  if (state.open) closeMascotChat();
  else openMascotChat();
}

/** 云奈 页顶部按钮：复用面板头部的全屏开关（内联时面板头是隐藏的） */
export function toggleMascotChatFullscreen() {
  state.panel?.querySelector("[data-mchat-fullscreen]")?.click();
}

/* ------------------------------------------------------------------ */
/* 配置                                                               */
/* ------------------------------------------------------------------ */
async function refreshConfig(force = false) {
  if (!force && configTimer && Date.now() - configTimer < 20000) return;
  configTimer = Date.now();
  try {
    const res = await fetch(aiPath("/config"), { credentials: "same-origin", cache: "no-store" });
    if (!res.ok) throw new Error(String(res.status));
    const data = await res.json();
    const cfg = data.config || {};
    const aiOn = cfg.aiEnabled !== false;
    // 总开关关掉时把操作条上的「对话」按钮一起收起来（CSS 按这个属性隐藏）
    document.documentElement.dataset.ai = aiOn ? "on" : "off";
    state.ready = Boolean(cfg.ready);
    state.vision = aiOn && Boolean(cfg.vision);
    // 用默认接口时用户看不到地址，但模型名可以显示（来自 defaultModel）
    state.model = cfg.model || cfg.defaultModel || "";
    if (state.modelEl) {
      state.modelEl.textContent = !aiOn
        ? t("已关闭")
        : state.ready
          ? state.model || t("默认接口")
          : cfg.hasKey
            ? t("还没选模型")
            : t("未配置");
    }
    if (state.imageBtn) state.imageBtn.hidden = !state.vision;
    // 走管理员默认接口时账单不归用户，服务端也不下发用量，这里一并收起来
    state.usage.show = aiOn && cfg.source !== "default" && cfg.showTokens !== false;
    paintUsage();
    // 历史对话开关：关掉后不再自动保存（已有的仍能从抽屉里翻出来看）
    state.saveHistory = aiOn && cfg.saveHistory !== false;
    // 长期记忆开关：关掉后不再自动提炼，也暂时不注入提示词
    state.memoryOn = aiOn && cfg.memory !== false;
    // 上下文圆环的分母：用户没填「输入上限」时按 32k 估一个可感知的基准
    state.contextLimit = Number(cfg.maxInput) > 0 ? Number(cfg.maxInput) : 32000;
    // 刚在设置里改过上限：用同一个占用值按新分母立刻重画，别留着旧的警示色
    paintContext(state.contextUsed);
    if (state.banner) {
      state.banner.hidden = state.ready;
      if (!state.ready) {
        const text = state.banner.querySelector("[data-mchat-banner-text]");
        if (text) {
          text.textContent = !aiOn
            ? t("管理员已关闭 AI 功能")
            : cfg.source === "default"
              ? t("默认接口还没配完整，联系管理员看看")
              : cfg.baseUrl
                ? t("还差一步：填好密钥和模型就能聊了")
                : t("先去填一下 API 地址和密钥吧");
        }
      }
    }
  } catch {
    /* 配置拿不到就按未配置处理，不影响面板本身 */
  }
}

/* ------------------------------------------------------------------ */
/* 消息渲染                                                           */
/* ------------------------------------------------------------------ */
function resetChat() {
  // 先中止仍在进行的 SSE：旧流结束后不能把回复 push 进清空后的对话、落盘或清掉新流的 busy
  state.chatEpoch += 1;
  if (state.ctrl) {
    state.ctrl.abort();
    state.ctrl = null;
  }
  setBusy(false);
  window.clearTimeout(renderTimer);
  renderTimer = 0;
  window.clearTimeout(state.saveTimer);
  state.saveTimer = 0;
  state.sessionId = 0;
  try {
    window.localStorage.removeItem(sessionKey());
  } catch {
    /* 隐私模式等存不了就算了 */
  }
  clearFeed();
  state.greeting = true;
  state.usage.turn = { input: 0, output: 0 };
  state.usage.session = { input: 0, output: 0 };
  state.usage.live = false;
  paintUsage();
  renderGreeting();
  autoGrow();
}

/** 只清界面与消息，不动 sessionId / 用量（切换历史会话时用） */
function clearFeed() {
  state.messages = [];
  state.images = [];
  state.greeting = false;
  state.feed.innerHTML = "";
  clearEdit();
  renderAttach();
}

/** 从被点的按钮找到它所在的消息对象（DOM 上只存 uid） */
function itemOf(node) {
  const uid = Number(node.closest(".mchat__msg")?.dataset.uid ?? -1);
  return state.messages.find((m) => m.uid === uid) || null;
}

function renderGreeting() {
  state.greeting = false;
  const wrap = document.createElement("div");
  wrap.className = "mchat__hello";
  wrap.innerHTML = H`
    <p>${escapeHtml(t(greetingText()))}</p>
    <div class="mchat__chips">
      ${suggestionsList().map((text) => {
        const label = t(text);
        return H`<button type="button" class="mchat__chip" data-say="${escapeHtml(label)}">${escapeHtml(label)}</button>`;
      }).join("")}
    </div>`;
  state.feed.appendChild(wrap);
}

function timeNow() {
  const now = new Date();
  return H`${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}`;
}

/* ------------------------------------------------------------------ */
/* Token 消耗                                                          */
/* ------------------------------------------------------------------ */
const CJK_RE = /[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]/g;

/** 估算 token：中日韩一个字算一个，其余按 4 字符一个。只用于流式过程中先给个大概 */
function estimateTokens(text) {
  const raw = String(text || "");
  if (!raw) return 0;
  const cjk = (raw.match(CJK_RE) || []).length;
  return Math.round(cjk + (raw.length - cjk) / 4);
}

function fmtTokens(value) {
  const n = Math.max(0, Math.round(Number(value) || 0));
  if (n >= 1000000) return `${(n / 1000000).toFixed(1).replace(/\.0$/, "")}M`;
  if (n >= 10000) return `${Math.round(n / 1000)}k`;
  if (n >= 1000) return `${(n / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  return String(n);
}

/** 底部那一行：本轮 ↑输入 ↓输出；服务端给了准确用量就把 ≈ 摘掉 */
function paintUsage() {
  const el = state.usageEl;
  if (!el) return;
  const { show, available, live, turn, session } = state.usage;
  const hasTurn = turn.input > 0 || turn.output > 0;
  const hasSession = session.input > 0 || session.output > 0;

  if (!show || !available || (!hasTurn && !hasSession)) {
    el.hidden = true;
    el.textContent = "";
    el.removeAttribute("title");
    return;
  }

  el.hidden = false;
  // 用默认接口时不上报用量；这里再兜一次，避免刚开面板那一瞬闪出旧数字
  const body = t("输入 {i} · 输出 {o}", {
    i: fmtTokens(turn.input),
    o: fmtTokens(turn.output),
  });
  el.textContent = live ? `≈ ${body}` : body;
  el.title = t("本轮 输入 {i} / 输出 {o}；本次对话累计 输入 {si} / 输出 {so}", {
    i: turn.input,
    o: turn.output,
    si: session.input,
    so: session.output,
  });
}

/** 一问一答的开始：这一轮的数字从「估算的输入 + 0 输出」起跳 */
function startUsageTurn(promptText) {
  state.usage.turn = { input: estimateTokens(promptText), output: 0 };
  state.usage.available = true;
  state.usage.live = true;
  paintUsage();
  // 圆环先按估算的输入画，done 之后有真值再覆盖
  paintContext(state.usage.turn.input);
}

/** 服务端给的 done.usage 落地：覆盖本轮的估算值，并累进会话 */
function settleUsage(usage) {
  // 服务商不给用量：数字保留估算值，≈ 也别摘掉，免得把概数当成准数
  if (!usage) {
    paintUsage();
    return;
  }
  const input = Math.max(0, Math.round(Number(usage.input) || 0));
  const output = Math.max(0, Math.round(Number(usage.output) || 0));
  state.usage.live = false;
  state.usage.turn = { input, output };
  state.usage.session = {
    input: state.usage.session.input + input,
    output: state.usage.session.output + output,
  };
  state.usage.available = true;
  paintUsage();
  // 真实的输入 token 数 ≈ 这一轮发出去的上下文占用，比估算准
  if (input > 0) paintContext(input);
}

/* ------------------------------------------------------------------ */
/* 历史对话持久化                                                       */
/* ------------------------------------------------------------------ */
function persistSchedule() {
  if (!state.saveHistory || !state.ready || !state.messages.length) return;
  window.clearTimeout(state.saveTimer);
  state.saveTimer = window.setTimeout(persistNow, SAVE_DELAY);
}

async function persistNow() {
  if (!state.saveHistory || !state.ready || !state.messages.length) return;
  const body = {
    messages: state.messages.map((m) => ({
      role: m.role,
      content: m.content || "",
      images: m.role === "user" ? m.images || [] : [],
    })),
  };
  try {
    if (state.sessionId) {
      await api.put(aiPath(`/sessions/${state.sessionId}`), body);
    } else {
      const result = await api.post(aiPath("/sessions"), body);
      state.sessionId = Number(result.id) || 0;
    }
    if (state.sessionId) {
      window.localStorage.setItem(sessionKey(), String(state.sessionId));
    }
    maybeGenerateMemory();
  } catch {
    /* 存不进去不打扰聊天：下次问答结束还会再试 */
  }
}

/** 所有消息都删光时把这段对话也一并删掉，别在列表里留一个空会话 */
async function discardSession() {
  const id = state.sessionId;
  state.sessionId = 0;
  try {
    window.localStorage.removeItem(sessionKey());
  } catch {
    /* 忽略 */
  }
  if (!id) return;
  try {
    await api.del(aiPath(`/sessions/${id}`));
  } catch {
    /* 删不掉就让它留在列表里，用户可以手动删 */
  }
}

function restoreLastSession() {
  let id = 0;
  try {
    id = Number(window.localStorage.getItem(sessionKey()) || 0);
  } catch {
    /* 忽略 */
  }
  if (!id || !state.saveHistory) {
    if (state.greeting) renderGreeting();
    return;
  }
  openSession(id, { silent: true }).catch(() => {
    // 存的会话已被删掉 / 换了账号：清掉记录回到问候页
    try {
      window.localStorage.removeItem(sessionKey());
    } catch {
      /* 忽略 */
    }
    state.sessionId = 0;
    state.greeting = true;
    renderGreeting();
  });
}

async function openSession(id, { silent = false } = {}) {
  const data = await api.get(aiPath(`/sessions/${id}`));
  if (!silent && state.busy) {
    Toast.warn(t("等这轮说完再切换对话"));
    return;
  }
  state.sessionId = id;
  try {
    window.localStorage.setItem(sessionKey(), String(id));
  } catch {
    /* 忽略 */
  }
  clearFeed();
  state.usage.turn = { input: 0, output: 0 };
  state.usage.session = { input: 0, output: 0 };
  state.usage.live = false;
  paintUsage();
  (data.messages || []).forEach((message) => {
    const item = { uid: ++uidSeq, role: message.role, content: message.content || "", images: message.images || [] };
    state.messages.push(item);
    item.el = item.role === "user" ? appendUser(item) : appendBot(item, { streaming: false }).row;
  });
  toggleHistory(false);
  if (!state.messages.length) {
    state.greeting = true;
    renderGreeting();
  }
  // 刚恢复的这段还没请求过模型，按已有消息先估一个上下文占用
  paintContext(estimateTokens(state.messages.map((m) => m.content || "").join("\n")));
  scrollFeed(true);
}

/* ------------------------------------------------------------------ */
/* 历史抽屉（对话 + 长期记忆）                                          */
/* ------------------------------------------------------------------ */
function toggleHistory(force) {
  const panel = state.historyEl;
  if (!panel) return;
  const open = force === undefined ? panel.hidden : Boolean(force);
  panel.hidden = !open;
  // 头部留在原位：抽屉打开时只把会话区收起来，三个图标仍然能点
  state.panel?.classList.toggle("is-history", open);
  if (open) renderHistory();
}

function switchHistoryTab(tab) {
  state.historyTab = tab;
  if (!state.historyEl) return;
  const fullscreen = Boolean(state.panel?.classList.contains("is-fullscreen"));
  if (!fullscreen && state.historyEl.hidden) toggleHistory(true);
  state.historyEl.querySelectorAll("[data-htab]").forEach((button) => {
    button.classList.toggle("is-active", button.dataset.htab === tab);
  });
  state.historyListEl.hidden = tab !== "chats";
  state.historyListEl.parentElement.querySelector("[data-mchat-mem]").hidden = tab !== "memory";
  if (tab === "memory") renderMemories();
}

function fmtWhen(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const diff = Date.now() - date.getTime();
  const minutes = Math.floor(diff / 60000);
  if (minutes < 1) return t("刚刚");
  if (minutes < 60) return t("{n} 分钟前", { n: minutes });
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return t("{n} 小时前", { n: hours });
  const days = Math.floor(hours / 24);
  if (days < 30) return t("{n} 天前", { n: days });
  return date.toLocaleDateString();
}

async function renderHistory(sidebar = false) {
  if (sidebar) {
    state.historyTab = "chats";
    if (state.historyEl) state.historyEl.hidden = false;
    state.historyEl.querySelectorAll("[data-htab]").forEach((button) => {
      button.classList.toggle("is-active", button.dataset.htab === "chats");
    });
    state.historyListEl.hidden = false;
    const mem = state.historyListEl.parentElement.querySelector("[data-mchat-mem]");
    if (mem) mem.hidden = true;
  } else {
    switchHistoryTab(state.historyTab || "chats");
  }
  state.historyListEl.innerHTML = `<div class="mchat__history-empty">${t("正在加载")}</div>`;
  try {
    const data = await api.get(aiPath("/sessions"));
    const list = data.sessions || [];
    if (!list.length) {
      state.historyListEl.innerHTML = `<div class="mchat__history-empty">${t("还没有保存过对话")}</div>`;
      return;
    }
    state.historyListEl.innerHTML = list
      .map(
        (item) => H`<div class="mchat__history-item ${item.id === state.sessionId ? "is-active" : ""}" data-hopen="${item.id}">
          <div class="mchat__history-text">
            <b>${escapeHtml(item.title || t("新对话"))}</b>
            <span>${t("{n} 条消息", { n: item.count })} · ${fmtWhen(item.updatedAt)}</span>
          </div>
          <button type="button" class="icon-btn mchat__icon" data-hdel="${item.id}" title="${t("删除")}" aria-label="${t("删除")}">
            <svg class="icon icon--s"><use href="#i-trash"/></svg>
          </button>
        </div>`
      )
      .join("");
  } catch {
    state.historyListEl.innerHTML = `<div class="mchat__history-empty">${t("加载历史对话失败")}</div>`;
  }
}

function confirmDeleteSession(button, id) {
  if (button.dataset.armed === "1") {
    window.clearTimeout(Number(button.dataset.timer || 0));
    delete button.dataset.armed;
    button.textContent = "";
    button.innerHTML = H`<svg class="icon icon--s"><use href="#i-trash"/></svg>`;
    deleteSession(id);
    return;
  }
  button.dataset.armed = "1";
  button.textContent = t("确认");
  const timer = window.setTimeout(() => {
    delete button.dataset.armed;
    button.textContent = "";
    button.innerHTML = H`<svg class="icon icon--s"><use href="#i-trash"/></svg>`;
  }, 3000);
  button.dataset.timer = String(timer);
}

async function deleteSession(id) {
  try {
    await api.del(aiPath(`/sessions/${id}`));
    if (id === state.sessionId) {
      resetChat();
      toggleHistory(false);
    } else {
      renderHistory();
    }
    Toast.success(t("已删除这段对话"));
  } catch (err) {
    Toast.error(err.message || t("删除失败"));
  }
}

/* ------------------------------------------------------------------ */
/* 长期记忆                                                            */
/* ------------------------------------------------------------------ */
async function renderMemories() {
  if (!state.memListEl) return;
  const list = state.memListEl;
  list.innerHTML = `<div class="mchat__history-empty">${t("正在加载")}</div>`;
  try {
    if (!state.memories.length) {
      const data = await api.get(aiPath("/memories"));
      state.memories = data.memories || [];
    }
    if (!state.memories.length) {
      list.innerHTML = `<div class="mchat__history-empty">${t("还没有记忆；聊几句之后 云奈 会自动把值得记的提炼出来，也可以在这里手动添加")}</div>`;
      return;
    }
    list.innerHTML = state.memories
      .map(
        (item, index) => H`<li class="mchat__mem-item">
          <span class="chip ${item.source === "auto" ? "chip--accent" : ""}">${item.source === "auto" ? t("自动") : t("自定义")}</span>
          <span class="mchat__mem-text">${escapeHtml(item.text)}</span>
          <button type="button" class="icon-btn mchat__icon" data-mdel="${index}" title="${t("删除")}" aria-label="${t("删除")}">
            <svg class="icon icon--s"><use href="#i-close"/></svg>
          </button>
        </li>`
      )
      .join("");
  } catch {
    list.innerHTML = `<div class="mchat__history-empty">${t("加载记忆失败")}</div>`;
  }
}

async function saveMemories(items) {
  try {
    const data = await api.put(aiPath("/memories"), {
      memories: items.map((item) => ({ text: item.text, source: item.source })),
    });
    state.memories = data.memories || [];
    renderMemories();
    return state.memories;
  } catch (err) {
    Toast.error(err.message || t("保存失败"));
    return null;
  }
}

/** 一轮问答结束后：对话够长且离上次提炼超过 10 分钟，就在后台提炼一次记忆 */
function maybeGenerateMemory() {
  if (!state.memoryOn || state.messages.length < 6) return;
  const last = Number(window.localStorage.getItem("mchat.memgen") || 0);
  if (Date.now() - last < 10 * 60 * 1000) return;
  try {
    window.localStorage.setItem("mchat.memgen", String(Date.now()));
  } catch {
    /* 忽略 */
  }
  api
    .post(aiPath("/memories/generate"), {
      messages: state.messages.map((m) => ({ role: m.role, content: m.content || "" })),
    })
    .then((result) => {
      state.memories = result.memories || state.memories;
    })
    .catch(() => {
      /* 自动提炼失败就等下次 */
    });
}

/* ------------------------------------------------------------------ */
/* 上下文占用（圆环）                                                   */
/* ------------------------------------------------------------------ */
const RING_LENGTH = 2 * Math.PI * 8; // r=8 的周长

function paintContext(inputTokens) {
  const el = state.ringEl;
  if (!el) return;
  const limit = state.contextLimit || 0;
  const used = Math.max(0, Math.round(Number(inputTokens) || 0));
  state.contextUsed = used;
  if (!limit || !used) {
    el.hidden = true;
    return;
  }
  const ratio = Math.min(1, used / limit);
  el.hidden = false;
  el.classList.toggle("is-warn", ratio >= 0.8);
  state.ringFillEl.style.strokeDashoffset = String(RING_LENGTH * (1 - ratio));
  el.title = t("当前对话约占上下文 {u} / {limit} tokens（{pct}%）", {
    u: fmtTokens(used),
    limit: fmtTokens(limit),
    pct: Math.round(ratio * 100),
  });
}

/* ------------------------------------------------------------------ */
/* ask 事件：云奈 向用户提问                                          */
/* ------------------------------------------------------------------ */
function appendAsk(question, options) {
  const item = { uid: ++uidSeq, role: "assistant", content: question };
  state.messages.push(item);
  const target = appendBot(item, { streaming: false });
  item.el = target.row;
  const list = (options || []).map((text) => String(text).trim()).filter(Boolean).slice(0, 6);
  const chips = document.createElement("div");
  chips.className = "mchat__chips mchat__chips--ask";
  chips.innerHTML = H`
    ${list.map((text) => H`<button type="button" class="mchat__chip" data-say="${escapeHtml(text)}">${escapeHtml(text)}</button>`).join("")}
    <button type="button" class="mchat__chip" data-ask-custom>${t("自定义…")}</button>`;
  target.row.insertBefore(chips, target.row.querySelector(".mchat__ops"));
  chips.querySelector("[data-ask-custom]")?.addEventListener("click", () => {
    state.input?.focus();
  });
  scrollFeed();
}

function appendUser(item) {
  state.feed.querySelector(".mchat__hello")?.remove();
  const row = document.createElement("div");
  row.className = "mchat__msg is-me";
  row.dataset.uid = String(item.uid);
  const thumbs = (item.images || [])
    .map((url) => H`<img class="mchat__thumb" src="${url}" alt="附件">`)
    .join("");
  row.innerHTML = H`
    <div class="mchat__line">
      <button class="mchat__retry" type="button" data-act="retry" aria-label="${t("重新发送")}" hidden>
        <svg class="icon icon--s"><use href="#i-refresh"/></svg>
      </button>
      <div class="mchat__col">
        ${thumbs ? `<div class="mchat__thumbs">${thumbs}</div>` : ""}
        ${item.content ? `<div class="mchat__bubble">${escapeHtml(item.content)}</div>` : ""}
      </div>
    </div>
    <time class="mchat__time">${timeNow()}</time>
    <div class="mchat__ops">
      <button class="mchat__op" type="button" data-act="edit">${t("编辑")}</button>
      <button class="mchat__op" type="button" data-act="del">${t("删除")}</button>
    </div>`;
  state.feed.appendChild(row);
  scrollFeed();
  return row;
}

function appendBot(item, { streaming = true } = {}) {
  state.feed.querySelector(".mchat__hello")?.remove();
  const row = document.createElement("div");
  row.className = "mchat__msg is-bot";
  row.dataset.uid = String(item.uid);
  row.innerHTML = H`
    <details class="mchat__think" hidden>
      <summary class="mchat__think-head">${t("思考过程")}</summary>
      <div class="mchat__think-body"></div>
    </details>
    <div class="mchat__bubble mchat__bubble--bot ${streaming ? "is-streaming" : ""}"></div>
    <div class="mchat__cards" data-cards hidden></div>
    <details class="mchat__tools" hidden>
      <summary class="mchat__tools-head">
        <svg class="icon"><use href="#i-bolt"/></svg>
        <span>${t("使用工具")}</span>
        <span class="mchat__tools-count" data-tool-count>0</span>
      </summary>
      <div class="mchat__tools-body"></div>
    </details>
    <div class="mchat__ops">
      <button class="mchat__op" type="button" data-act="del">${t("删除")}</button>
    </div>`;
  if (!streaming) {
    const bubble = row.querySelector(".mchat__bubble");
    bubble.innerHTML = renderMarkdown(item.content || "") || "";
  }
  // 展开「使用工具」时顺带把每条结果也打开：一次点击就能看到全部细节
  const toolsEl = row.querySelector(".mchat__tools");
  toolsEl.addEventListener("toggle", (event) => {
    if (event.target !== toolsEl || !toolsEl.open) return;
    toolsEl.querySelectorAll(".mchat__tool").forEach((item) => {
      item.open = true;
    });
  });
  state.feed.appendChild(row);
  scrollFeed();
  return {
    row,
    think: row.querySelector(".mchat__think"),
    thinkBody: row.querySelector(".mchat__think-body"),
    tools: row.querySelector(".mchat__tools"),
    toolsBody: row.querySelector(".mchat__tools-body"),
    toolCount: row.querySelector("[data-tool-count]"),
    bubble: row.querySelector(".mchat__bubble"),
    cards: row.querySelector("[data-cards]"),
  };
}

/** 把 #/files?parentId=...&focus=... 的定位意图交给当前已挂载的文件页。
 *
 * 同 hash 再次点「打开」时，改 location.hash 不会触发 hashchange，文件页会
 * 以为已经加载过而什么都不做（用户看到的就是「只关了对话框」）。这里用一个
 * 轻量事件通知文件页立刻按新目标重载 / 高亮；文件页没挂载时由 hash 路由正常渲染。
 */
function requestFilesLocate(card) {
  const parent = card.parentId == null ? "" : String(card.parentId);
  const focus = card.nodeId == null ? "" : String(card.nodeId);
  window.dispatchEvent(
    new CustomEvent("files:locate", { detail: { parentId: parent, focus } })
  );
}

function goToFilesNode(card) {
  const parent = card.parentId == null ? "" : String(card.parentId);
  const nextHash = `#/files?parentId=${encodeURIComponent(parent)}&focus=${encodeURIComponent(
    String(card.nodeId || "")
  )}`;
  if (location.hash === nextHash) {
    // 地址没变：hashchange 不会触发，直接让当前文件页按事件重新定位
    requestFilesLocate(card);
    return;
  }
  // 地址变了：由 hashchange → route() 重建文件页（文件页会读取 hash 里的参数）
  location.hash = nextHash;
}

/** 点到文件 / 文件夹的「打开」时：只把文件页定位到该节点，不关闭对话框。 */
function locateFromCard(card) {
  goToFilesNode(card);
}

function downloadNode(card) {
  if (!card.nodeId) return;
  const a = document.createElement("a");
  a.href = `/api/nodes/${card.nodeId}/download`;
  a.download = card.name || "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function copyShareLink(card) {
  const url = card.url ? new URL(card.url, location.origin).href : "";
  if (!url) return;
  try {
    await navigator.clipboard.writeText(url);
    Toast.success(t("分享链接已复制"));
  } catch {
    Toast.error(t("复制失败，请点「打开」后从地址栏复制"));
  }
}

/** 工具结果卡片：定位 / 下载 / 分享。
 *
 * ``auto`` 由服务端在单结果时给出（locate_item / download_item）。这里只把它
 * 收集到 autoActions 交给本轮结束后的统一处理——不能边收边跳：模型常常先用
 * locate 确认路径、紧接着再 move/delete，中途跳转 + 关闭面板会把仍在进行的
 * SSE 流直接中断（用户看到的就是「页面莫名刷新 / 已停止，没收到回复」）。
 */
function renderCards(target, cards, autoActions) {
  const box = target?.cards;
  if (!box || !Array.isArray(cards) || !cards.length) return;
  box.hidden = false;
  for (const card of cards) {
    if (!card || typeof card !== "object") continue;
    if (card.kind === "share") {
      const row = document.createElement("div");
      row.className = "mchat__card";
      row.innerHTML = H`
        <span class="mchat__card-icon"><svg class="icon"><use href="#i-link"/></svg></span>
        <span class="mchat__card-main">
          <span class="mchat__card-name">${escapeHtml(card.name || t("分享链接"))}</span>
          <span class="mchat__card-meta">${escapeHtml(card.url || "")}${
            card.code ? t(" · 提取码 {code}", { code: card.code }) : ""
          }</span>
        </span>
        <span class="mchat__card-actions">
          <button type="button" data-share-open title="${t("打开")}"><svg class="icon icon--s"><use href="#i-arrow-up-right"/></svg></button>
          <button type="button" data-share-copy title="${t("复制链接")}"><svg class="icon icon--s"><use href="#i-copy"/></svg></button>
        </span>`;
      row.querySelector("[data-share-open]")?.addEventListener("click", () => {
        if (card.url) window.open(new URL(card.url, location.origin).href, "_blank", "noopener");
      });
      row.querySelector("[data-share-copy]")?.addEventListener("click", () => void copyShareLink(card));
      box.appendChild(row);
      continue;
    }
    if (card.kind === "delete_confirm") {
      const items = Array.isArray(card.items) ? card.items.filter((x) => x && x.nodeId) : [];
      if (!items.length) continue;
      const permanent = Boolean(card.permanent);
      const row = document.createElement("div");
      row.className = "mchat__card mchat__card--confirm";
      row.dataset.deleteConfirm = "1";
      row.innerHTML = H`
        <div class="mchat__confirm-list">
          ${items
            .map(
              (it) => H`
            <div class="mchat__confirm-item">
              <span class="mchat__card-icon"><svg class="icon"><use href="#${it.type === "folder" ? "i-folder" : "i-file"}"/></svg></span>
              <span class="mchat__confirm-main">
                <span class="mchat__card-name">${escapeHtml(it.name || it.path || "")}</span>
                <span class="mchat__card-meta">${
                  it.type === "folder" ? t("文件夹") : formatBytes(it.size || 0)
                }${it.updatedAt ? ` · ${escapeHtml(formatTime(it.updatedAt))}` : ""}</span>
              </span>
            </div>`
            )
            .join("")}
        </div>
        <div class="mchat__confirm-actions">
          <button class="btn btn--danger btn--sm" type="button" data-confirm-delete>${
            permanent ? t("彻底删除") : t("删除")
          }</button>
          <button class="btn btn--subtle btn--sm" type="button" data-confirm-cancel>${t("取消")}</button>
        </div>`;
      const delBtn = row.querySelector("[data-confirm-delete]");
      const cancelBtn = row.querySelector("[data-confirm-cancel]");
      const label = permanent ? t("彻底删除") : t("删除");
      cancelBtn?.addEventListener("click", () => {
        if (delBtn) delBtn.disabled = true;
        if (cancelBtn) cancelBtn.disabled = true;
        row.classList.add("is-cancelled");
        const actions = row.querySelector(".mchat__confirm-actions");
        if (actions) actions.innerHTML = H`<span class="mchat__confirm-state">${t("已取消删除")}</span>`;
      });
      delBtn?.addEventListener("click", async () => {
        if (!delBtn || delBtn.disabled) return;
        delBtn.disabled = true;
        if (cancelBtn) cancelBtn.disabled = true;
        delBtn.textContent = t("正在删除…");
        try {
          const res = await api.post("/api/ai/delete/confirm", {
            nodeIds: items.map((it) => Number(it.nodeId)).filter(Boolean),
            permanent,
          });
          row.classList.add("is-done");
          row.classList.remove("is-cancelled");
          row.innerHTML = H`<span class="mchat__confirm-done">
            <svg class="icon icon--s"><use href="#i-check"/></svg>
            <span>${escapeHtml(res?.message || t("已删除"))}</span>
          </span>`;
          window.dispatchEvent(new CustomEvent("files:changed", { detail: { tool: "delete_item" } }));
          Toast.success(permanent ? t("已彻底删除") : t("已移入回收站"));
          scrollFeed();
        } catch (err) {
          delBtn.disabled = false;
          if (cancelBtn) cancelBtn.disabled = false;
          delBtn.textContent = label;
          Toast.error(err?.message || t("删除失败"));
        }
      });
      box.appendChild(row);
      scrollFeed();
      continue;
    }
    const folder = card.type === "folder";
    const row = document.createElement("div");
    row.className = "mchat__card";
    row.innerHTML = H`
      <span class="mchat__card-icon"><svg class="icon"><use href="#${folder ? "i-folder" : "i-file"}"/></svg></span>
      <span class="mchat__card-main">
        <span class="mchat__card-name">${escapeHtml(card.name || "")}</span>
        <span class="mchat__card-meta">${escapeHtml(card.path || "")}${
          folder ? "" : t(" · {size}", { size: formatBytes(card.size || 0) })
        }${card.updatedAt ? t(" · {when}", { when: formatTime(card.updatedAt) }) : ""}</span>
      </span>
      <span class="mchat__card-actions">
        <button class="mchat__card-act" type="button" data-card-locate title="${t("在文件夹中定位")}"><svg class="icon icon--s"><use href="#i-folder"/></svg><span>${t("打开")}</span></button>
        ${
          folder
            ? ""
            : H`<button class="mchat__card-act" type="button" data-card-download title="${t("下载")}"><svg class="icon icon--s"><use href="#i-download"/></svg><span>${t("下载")}</span></button>`
        }
      </span>`;
    row.querySelector("[data-card-locate]")?.addEventListener("click", () => goToFilesNode(card));
    row.querySelector("[data-card-download]")?.addEventListener("click", () => downloadNode(card));
    box.appendChild(row);
    if (Array.isArray(autoActions) && card.auto) {
      autoActions.push({ kind: card.auto, card });
    }
  }
  scrollFeed();
}

/** 本轮结束后才执行自动动作（定位 / 下载）。
 *
 * ``allow=false``（本轮发生过文件写操作、或流被中断/出错）时一个都不执行：
 * 用户只是让云奈移动 / 删除文件，不应该被强制跳去源文件夹或触发下载；
 * 卡片仍在对话里，需要时手动点「打开 / 下载」即可。
 */
function runAutoActions(autoActions, allow) {
  if (!allow || !Array.isArray(autoActions) || !autoActions.length) return;
  const seen = new Set();
  for (const entry of autoActions) {
    if (!entry || !entry.card) continue;
    if (entry.kind === "download") {
      const id = entry.card.nodeId || "";
      if (!id || seen.has(`download:${id}`)) continue;
      seen.add(`download:${id}`);
      downloadNode(entry.card);
    }
  }
  // 定位只执行最后一个：多次定位时停在最终指向的那个文件夹
  const locates = autoActions.filter((entry) => entry.kind === "locate" && entry.card);
  const last = locates[locates.length - 1];
  if (last) goToFilesNode(last.card);
}

function appendNotice(text, tone = "info") {
  const row = document.createElement("div");
  row.className = `mchat__notice is-${tone}`;
  row.textContent = text;
  state.feed.appendChild(row);
  scrollFeed();
  return row;
}

function scrollFeed(force = false) {
  const feed = state.feed;
  if (!feed) return;
  const nearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 140;
  if (force || nearBottom) feed.scrollTop = feed.scrollHeight;
}

/* 思考 / 工具 块的增量更新 */
let renderTimer = 0;
function scheduleRender(target, text) {
  if (renderTimer) return;
  renderTimer = window.setTimeout(() => {
    renderTimer = 0;
    target.bubble.innerHTML = renderMarkdown(text) || "";
    scrollFeed();
    // 还没拿到服务端的准确用量，先按已收到的字符估一个，让数字跟着字一起长
    state.usage.turn.output = estimateTokens(text);
    paintUsage();
  }, 90);
}

function toolEntry(container, data) {
  const group = container.closest(".mchat__tools");
  if (group) {
    group.hidden = false;
    const count = container.querySelectorAll(".mchat__tool").length;
    const badge = group.querySelector("[data-tool-count]");
    if (badge) badge.textContent = String(count);
  }
  // 用调用 id 做键：同一轮调两次同一个工具、或者连着几轮调同一个，都要各自一条
  const key = data.id || data.name || "tool";
  let node = container.querySelector(`[data-tool="${CSS.escape(key)}"]`);
  if (!node) {
    node = document.createElement("details");
    node.className = "mchat__tool";
    node.dataset.tool = key;
    node.innerHTML = H`<summary><span class="mchat__dot"></span><span data-tool-label></span></summary><pre data-tool-result></pre>`;
    container.appendChild(node);
  }
  const label = node.querySelector("[data-tool-label]");
  const pre = node.querySelector("[data-tool-result]");
  if (data.write) node.classList.add("is-write");
  if (data.status === "running") {
    node.classList.add("is-running");
    label.textContent = t("正在{label}…", { label: t(data.label || "处理") });
  } else {
    node.classList.remove("is-running");
    label.textContent = t("已{label}", { label: t(data.label || "完成") });
    if (data.result) pre.textContent = data.result;
  }
  if (group) {
    const badge = group.querySelector("[data-tool-count]");
    if (badge) badge.textContent = String(container.querySelectorAll(".mchat__tool").length);
  }
  return node;
}

/**
 * 工具改了界面偏好（目前只有主题色）：写进本地 store 并立即套用外观，
 * 再通知设置页把取色控件同步过去，免得两处显示的颜色不一致。
 */
function applyToolSettings(patch) {
  if (!patch || typeof patch !== "object") return;
  if (!patchSettingsLocal(patch)) return;
  window.dispatchEvent(new CustomEvent("accent:change", { detail: patch }));
  if (typeof patch.language === "string" && patch.language) {
    setLang(patch.language, { persist: true });
    // 静态文案已经换了，当前视图还要按新语言重画一次
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  }
  if (patch.webdavEnabled !== undefined) {
    Toast.success(t(patch.webdavEnabled ? "WebDAV 已开启" : "WebDAV 已关闭"));
  }
  const colors = Array.isArray(patch.accentStyle?.colors) ? patch.accentStyle.colors : [];
  if (colors.length > 1) {
    Toast.success(t("主题色已换成 {n} 色渐变，不满意可以让我再调", { n: colors.length }));
  } else if (colors[0]) {
    Toast.success(t("主题色已换成 {color}，不满意可以让我再调", { color: colors[0] }));
  } else if (
    patch.themeMode !== undefined ||
    patch.themeStyle !== undefined ||
    patch.fontScale !== undefined
  ) {
    Toast.success(t("界面设置已更新"));
  }
}

/** 这些工具会真正改动「我的文件」列表：建 / 写 / 改名 / 移动 / 复制 / 删除 / 取件保存。
 *  与服务端 WRITE_TOOL_NAMES 对应，但排除只换主题色、只生成取件码的写工具。 */
const FILE_MUTATION_TOOLS = new Set([
  "create_folder", "write_file", "rename_item", "copy_item", "move_item",
  "delete_item", "empty_trash", "pickup_files",
]);
function isFileMutation(name) {
  return FILE_MUTATION_TOOLS.has(name);
}

/* ------------------------------------------------------------------ */
/* 图片                                                               */
/* ------------------------------------------------------------------ */
function renderAttach() {
  if (!state.attachEl) return;
  state.attachEl.hidden = state.images.length === 0;
  state.attachEl.innerHTML = state.images
    .map(
      (url, index) => H`<span class="mchat__attach-item">
        <img src="${url}" alt="">
        <button type="button" data-drop="${index}" aria-label="移除">
          <svg class="icon icon--s"><use href="#i-close"/></svg>
        </button>
      </span>`
    )
    .join("");
}

async function attachImage(file) {
  if (!state.vision) {
    Toast.warn(t("这个模型没开「图片输入」，去设置里打开再试"));
    return;
  }
  if (state.images.length >= MAX_IMAGES) {
    Toast.warn(t("一次最多带 {n} 张图", { n: MAX_IMAGES }));
    return;
  }
  if (file.size > MAX_IMAGE_BYTES) {
    Toast.warn(t("图片太大了（超过 12MB）"));
    return;
  }
  try {
    const url = await shrinkImage(file);
    state.images.push(url);
    renderAttach();
    state.attachEl.querySelectorAll("[data-drop]").forEach((button) => {
      button.addEventListener("click", () => {
        state.images.splice(Number(button.dataset.drop), 1);
        renderAttach();
      });
    });
  } catch {
    Toast.error(t("这张图读不出来，换一张试试"));
  }
}

/** 压到长边 1024 的 jpeg，既省 token 又避免超出各家 payload 限制 */
function shrinkImage(file) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = () => {
      URL.revokeObjectURL(url);
      const long = Math.max(img.width, img.height) || 1;
      const scale = Math.min(1, IMAGE_MAX_SIDE / long);
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(img.width * scale));
      canvas.height = Math.max(1, Math.round(img.height * scale));
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      resolve(canvas.toDataURL("image/jpeg", 0.82));
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error("decode failed"));
    };
    img.src = url;
  });
}

/* ------------------------------------------------------------------ */
/* 发送                                                               */
/* ------------------------------------------------------------------ */
function historyPayload() {
  const tail = state.messages.slice(-HISTORY_LIMIT);
  const lastUser = tail.map((m) => m.role).lastIndexOf("user");
  const out = [];
  tail.forEach((message, index) => {
    const previous = out[out.length - 1];
    // 删掉一条回答后可能出现两条连着说的同角色消息，有的接口（Anthropic）会直接拒收，先合并
    if (previous && previous.role === message.role) {
      previous.content = [previous.content, message.content].filter(Boolean).join("\n\n");
      if (index === lastUser && message.images?.length) previous.images = message.images;
      return;
    }
    out.push({
      role: message.role,
      content: message.content,
      // 历史图片不再重发（既贵又慢），只带最新那条
      images: index === lastUser ? message.images || [] : [],
    });
  });
  // 第一条提问被删掉后可能以 assistant 开头，首条必须是 user
  while (out.length && out[0].role !== "user") out.shift();
  return out;
}

async function send(text) {
  if (state.busy) return;
  const content = String(text || "").trim();
  const images = state.images.slice();
  if (!content && !images.length) return;

  if (!state.ready) {
    await refreshConfig(true);
    if (!state.ready) {
      const off = document.documentElement.dataset.ai === "off";
      appendNotice(
        off ? t("管理员已关闭 AI 功能，暂时聊不了") : t("还没配置 AI 接口，去「设置 → 看板娘 → 对话设置」填一下吧"),
        "warn"
      );
      if (state.banner) state.banner.hidden = false;
      return;
    }
  }

  // 编辑已发送的消息：改完再发，等同于从那条重新开始，后面的问答一起作废
  const editingUid = state.editing?.uid;
  if (editingUid) {
    const at = state.messages.findIndex((m) => m.uid === editingUid);
    if (at >= 0) dropFrom(at);
    clearEdit();
  }

  state.input.value = "";
  autoGrow();
  state.images = [];
  renderAttach();

  const item = { uid: ++uidSeq, role: "user", content, images };
  state.messages.push(item);
  item.el = appendUser(item);
  // 之前那道「选择题」已经作答：把候选胶囊收走，避免再点出别的答案
  state.feed.querySelectorAll(".mchat__chips--ask").forEach((node) => node.remove());

  await streamReply(item);
}

async function streamReply(item) {
  const reply = { uid: ++uidSeq, role: "assistant", content: "" };
  const target = appendBot(reply);
  const ctrl = new AbortController();
  const epoch = state.chatEpoch;
  state.ctrl = ctrl;
  setBusy(true);
  // 输入用量按这次真正发出去的历史估算；服务端 done 里有准数时会覆盖
  startUsageTurn(state.messages.map((m) => m.content || "").join("\n"));

  let text = "";
  let thinking = "";
  let serverError = "";
  let stopped = false;
  // 卡片的自动定位 / 自动下载不边收边执行：等本轮 SSE 全部结束再统一处理，
  // 并且本轮只要发生过文件改动（比如先 locate 确认路径再 move），就只展示卡片、
  // 不自动跳转——否则中途跳走会打断仍在进行的工具调用，用户看到的是「莫名刷新 / 已停止」。
  const autoActions = [];
  let mutated = false;

  try {
    const res = await fetch(aiPath("/chat"), {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      credentials: "same-origin",
      body: JSON.stringify({ messages: historyPayload(), lang: getLang() }),
      signal: ctrl.signal,
    });

    if (res.status === 401) {
      window.dispatchEvent(new CustomEvent("session:expired"));
      throw new Error(t("登录状态已失效"));
    }
    if (!res.ok) {
      const data = await res.json().catch(() => null);
      const detail = typeof data?.detail === "string" ? data.detail : t("请求失败（{status}）", { status: res.status });
      throw new Error(detail);
    }

    await readSSE(res, (event, data) => {
      // 这段回复所属的对话已经被重置/切走：旧流事件全部丢弃
      if (epoch !== state.chatEpoch) return;
      if (event === "delta") {
        text += data.text || "";
        scheduleRender(target, text);
        return;
      }
      if (event === "think") {
        thinking += data.text || "";
        target.think.hidden = false;
        target.think.open = true;
        target.thinkBody.textContent = thinking;
        scrollFeed();
        return;
      }
      if (event === "tool") {
        toolEntry(target.toolsBody, data);
        // 工具顺手改了界面偏好（主题色 / 主题模式 / 语言）：立刻套上，别等刷新页面才变
        if (data.status === "done" && data.settings) applyToolSettings(data.settings);
        // 定位 / 下载 / 分享结果：在对话里出卡片，可点按钮跳转或下载
        if (data.status === "done" && Array.isArray(data.cards) && data.cards.length) {
          renderCards(target, data.cards, autoActions);
        }
        // 工具动了文件（建/写/改名/移动/复制/删除/取件保存）：让「我的文件」自动刷新，
        // 不用用户手动点刷新才看到结果。纯主题色 / 只生成取件码的工具不算。
        if (data.status === "done" && isFileMutation(data.name)) {
          mutated = true;
          window.dispatchEvent(new CustomEvent("files:changed", { detail: { tool: data.name } }));
        }
        scrollFeed();
        return;
      }
      if (event === "ask") {
        // 问答工具：云奈 反过来向用户提问，选项渲染成胶囊，点选即回答
        appendAsk(data.question || "", data.options || []);
        return;
      }
      if (event === "meta") {
        if (state.modelEl && data.model) state.modelEl.textContent = data.model;
        // 服务端明确说「这轮不统计用量」（例如走管理员默认接口）就别算了
        state.usage.available = data.usage !== false;
        paintUsage();
        return;
      }
      if (event === "done") {
        settleUsage(data.usage);
        return;
      }
      if (event === "notice") {
        appendNotice(data.message || t("工具调用已达上限，先按已有结果回答"), "warn");
        return;
      }
      if (event === "error") {
        serverError = data.message || t("接口返回错误");
      }
    });
  } catch (err) {
    if (epoch !== state.chatEpoch) {
      // 重置掉旧流导致的 abort：什么都不用记
    } else if (err.name === "AbortError") {
      stopped = true;
    } else {
      serverError = err.message || t("对话失败");
    }
  } finally {
    if (state.ctrl === ctrl) {
      state.ctrl = null;
      setBusy(false);
    }
    // 旧对话被「开启新对话」/切换历史重置过：别动新对话的 DOM/消息/落盘/自动动作
    if (epoch !== state.chatEpoch) return;
    window.clearTimeout(renderTimer);
    renderTimer = 0;
    target.bubble.classList.remove("is-streaming");
    // 没拿到准数（流被中断 / 服务商不给用量）：按最终文本再估一次，别停在半路
    if (state.usage.live) {
      state.usage.turn.output = estimateTokens(text);
      paintUsage();
    }
    if (target.row.querySelector(".mchat__think-body")?.textContent) {
      target.think.open = false;
    }

    // 失败：一个字没吐出来就把空泡泡收掉，只在用户那条消息左边亮出「重新发送」；
    // 已经吐了一半就留着，让用户至少能看到收到哪儿了。
    const failed = Boolean(serverError) || (stopped && !text.trim());
    reply.content = text;
    if (text.trim()) {
      target.bubble.innerHTML = renderMarkdown(text);
      reply.el = target.row;
      state.messages.push(reply);
    } else {
      target.row.remove();
    }
    markFailed(item, failed);
    if (serverError) {
      item.errEl = appendNotice(serverError, "warn");
    } else if (failed) {
      item.errEl = appendNotice(t("已停止，这次没收到回复"), "muted");
    } else if (stopped) {
      appendNotice(t("已停止"), "muted");
    }
    scrollFeed();
    // 一轮落定（成功 / 失败 / 停止都算）：把这段对话整存进历史记录
    persistSchedule();
    // 自动定位 / 自动下载只在「本轮干净结束、且没动过文件」时执行
    runAutoActions(autoActions, !failed && !stopped && !mutated);
  }
}

/** 给用户消息打「失败」标记：左边那句「重新发送」只在这时露出来 */
function markFailed(item, failed) {
  item.failed = Boolean(failed);
  if (!item.el) return;
  item.el.classList.toggle("is-failed", item.failed);
  const button = item.el.querySelector('[data-act="retry"]');
  if (button) button.hidden = !item.failed;
}

async function retry(item) {
  if (state.busy || item.role !== "user") return;
  const at = state.messages.indexOf(item);
  if (at < 0) return;
  // 这一轮之后的回答（含半截的）都作废，重新问一次
  dropFrom(at + 1);
  markFailed(item, false);
  item.errEl?.remove();
  item.errEl = null;
  await streamReply(item);
}

/** 从 index 开始（含）把消息与对应的 DOM 一起丢掉 */
function dropFrom(index) {
  for (let i = state.messages.length - 1; i >= index; i -= 1) {
    const message = state.messages[i];
    message.el?.remove();
    message.errEl?.remove();
    if (state.editing?.uid === message.uid) clearEdit();
  }
  state.messages.length = Math.min(Math.max(0, index), state.messages.length);
}

function removeItem(item) {
  const at = state.messages.indexOf(item);
  if (at < 0) return;
  // 删掉自己的提问时，顺带把它的回答一起删掉，免得留下没头没尾的一段
  const withReply = item.role === "user" && state.messages[at + 1]?.role === "assistant";
  const count = withReply ? 2 : 1;
  const removed = state.messages.splice(at, count);
  removed.forEach((message) => {
    message.el?.remove();
    message.errEl?.remove();
    if (state.editing?.uid === message.uid) clearEdit();
  });
  if (!state.messages.length) {
    // 删光了：这段对话没内容了，服务端那份也一起删掉
    void discardSession();
  } else {
    persistSchedule();
  }
  Toast.success(t("已删除这条消息"));
}

/** 删除要按两下（第二下 3 秒内有效），比弹窗轻，也不至于误删 */
function confirmRemove(button, item) {
  if (state.busy) return;
  if (button.dataset.armed === "1") {
    window.clearTimeout(Number(button.dataset.timer || 0));
    delete button.dataset.armed;
    button.textContent = t("删除");
    removeItem(item);
    return;
  }
  button.dataset.armed = "1";
  button.textContent = t("确认删除");
  const timer = window.setTimeout(() => {
    delete button.dataset.armed;
    button.textContent = t("删除");
  }, 3000);
  button.dataset.timer = String(timer);
}

/* ------------------------------------------------------------------ */
/* 编辑已发送的消息                                                    */
/* ------------------------------------------------------------------ */
function startEdit(item) {
  if (state.busy || item.role !== "user" || !item.el) return;
  if (state.editing?.uid === item.uid) {
    state.input.focus();
    return;
  }
  clearEdit();
  state.editing = { uid: item.uid };
  item.el.classList.add("is-editing");
  state.input.value = item.content || "";
  state.images = (item.images || []).slice(0, MAX_IMAGES);
  renderAttach();
  autoGrow();
  if (state.editBar) state.editBar.hidden = false;
  state.input.focus();
  const end = state.input.value.length;
  state.input.setSelectionRange(end, end);
}

function clearEdit() {
  const uid = state.editing?.uid;
  if (uid) {
    state.messages
      .find((m) => m.uid === uid)
      ?.el?.classList.remove("is-editing");
  }
  state.editing = null;
  if (state.editBar) state.editBar.hidden = true;
}

/** 取消编辑：把放回输入框的内容与图片清掉，原来的消息不动 */
function cancelEdit() {
  if (!state.editing) return;
  clearEdit();
  state.input.value = "";
  autoGrow();
  state.images = [];
  renderAttach();
  state.input.focus();
}

function stopStream() {
  state.ctrl?.abort();
  state.ctrl = null;
  setBusy(false);
}

function setBusy(busy) {
  state.busy = busy;
  if (!state.sendBtn) return;
  state.sendBtn.classList.toggle("is-stop", busy);
  state.sendBtn.querySelector("span").textContent = t(busy ? "停止" : "发送");
  state.sendBtn.querySelector("use").setAttribute("href", busy ? "#i-close" : "#i-send");
}

async function readSSE(res, onEvent) {
  const reader = res.body?.getReader();
  if (!reader) throw new Error(t("浏览器不支持流式读取"));
  const decoder = new TextDecoder();
  let buffer = "";

  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let cut = buffer.indexOf("\n\n");
    while (cut >= 0) {
      const chunk = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      let event = "message";
      const dataLines = [];
      for (const line of chunk.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      if (dataLines.length) {
        try {
          onEvent(event, JSON.parse(dataLines.join("\n")));
        } catch {
          /* 单个事件坏了不影响后面的 */
        }
      }
      cut = buffer.indexOf("\n\n");
    }
  }
}
