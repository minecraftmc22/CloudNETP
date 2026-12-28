/**
 * 公开分享页：提取码校验 → 文件预览 / 文件夹浏览 → 下载。
 * 与主应用共用主题 token，与 i18n 字典，但不依赖登录态与 store。
 *
 * 语言：先按本机 / 浏览器定（initI18n），拿到登录态后若账号里存了语言再以账号为准，
 * 这样未登录的访客看自己浏览器语言，登录用户看自己设置里的语言。
 */
import { registerPwa } from "./pwa.js";
import { H, getLang, initI18n, langTag, normalizeLang, setLang, t } from "./i18n.js";
import { renderMarkdown } from "./ui/markdown.js";
import { mountOffice, OFFICE_KINDS } from "./ui/office.js";
import {
  applySiteAppearance,
  applyUserAppearance,
  bootstrapPublicTheme,
} from "./public-theme.js";

registerPwa();
initI18n();

const root = document.getElementById("share-root");
const token = (location.pathname.match(/\/s\/([^/?#]+)/) || [])[1] || "";
const codeFromUrl = new URLSearchParams(location.search).get("code") || "";
let code = codeFromUrl;
let meta = null;
let trail = []; // 文件夹导航栈 [{id, name}]

/* ---------------- 主题（与主应用共用同一套外观规则） ---------------- */
bootstrapPublicTheme();

/* ---------------- 工具 ---------------- */
const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = n / 1024;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i += 1;
  }
  return `${value >= 100 ? Math.round(value) : value.toFixed(1)} ${units[i]}`;
}

/** 「 · 2026/11/8 到期」，日期按当前语言格式化 */
function expirySuffix(iso) {
  if (!iso) return "";
  const date = new Date(iso).toLocaleDateString(langTag());
  return ` · ${t("{date} 到期", { date })}`;
}

/**
 * 分享标题。合集分享的名字是后端拼的「N 个项目」，不是用户起的名字，
 * 所以这里用 itemCount 按当前语言重拼一遍；其它类型沿用后端给的 name。
 */
function shareName(share) {
  if (share?.type === "multi" && Number.isFinite(Number(share.itemCount))) {
    return t("{n} 个项目", { n: Number(share.itemCount) });
  }
  if (share?.name) return share.name;
  // 带提取码的分享未解锁时后端不下发文件名：门槛页显示通用名称
  return share?.type === "folder" ? t("文件夹") : t("文件");
}

function apiUrl(path, params = {}) {
  const url = new URL(`/api/public/shares/${encodeURIComponent(token)}${path}`, location.origin);
  if (code) url.searchParams.set("code", code);
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, v);
  });
  return url.pathname + url.search;
}

async function request(path, options = {}) {
  const res = await fetch(apiUrl(path, options.params), {
    method: options.method || "GET",
    headers: options.body ? { "Content-Type": "application/json" } : undefined,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  const type = res.headers.get("content-type") || "";
  const data = type.includes("json") ? await res.json().catch(() => null) : null;
  if (!res.ok) {
    // 后端 detail 也是中文 msgid，过一遍 t()：字典里有就翻，没有就原样显示
    const detail = data && (data.detail || data.message);
    const err = new Error((detail && t(detail)) || t("请求失败（{status}）", { status: res.status }));
    err.status = res.status;
    throw err;
  }
  return data;
}

const icon = (name) => `<svg class="icon"><use href="#${name}"/></svg>`;

/* ---------------- 轻量对话框（自定义，不用原生弹窗） ---------------- */
function showModal({ title, body, confirmText = "确定", danger = false, wide = false, onConfirm }) {
  const backdrop = document.createElement("div");
  backdrop.className = "share-modal__backdrop";
  backdrop.innerHTML = `
    <div class="share-modal${wide ? " share-modal--wide" : ""}" role="dialog" aria-modal="true">
      <h2 class="share-modal__title">${esc(t(title))}</h2>
      <div class="share-modal__body">${body}</div>
      <div class="share-modal__foot">
        <button class="btn" type="button" data-cancel>${t("取消")}</button>
        <button class="btn ${danger ? "btn--danger" : "btn--accent"}" type="button" data-ok>${esc(t(confirmText))}</button>
      </div>
    </div>`;
  const close = () => backdrop.remove();
  backdrop.addEventListener("click", (event) => {
    if (event.target === backdrop) close();
  });
  backdrop.querySelector("[data-cancel]").addEventListener("click", close);
  backdrop.querySelector("[data-ok]").addEventListener("click", async () => {
    const okBtn = backdrop.querySelector("[data-ok]");
    okBtn.disabled = true;
    try {
      await onConfirm?.(backdrop);
      close();
    } catch (err) {
      const tip = backdrop.querySelector("[data-modal-error]");
      if (tip) {
        tip.textContent = err.message || t("操作失败");
        tip.hidden = false;
      }
      okBtn.disabled = false;
    }
  });
  document.body.appendChild(backdrop);
  return backdrop;
}

function infoModal(title, message) {
  const backdrop = document.createElement("div");
  backdrop.className = "share-modal__backdrop";
  backdrop.innerHTML = `
    <div class="share-modal" role="dialog" aria-modal="true">
      <h2 class="share-modal__title">${esc(t(title))}</h2>
      <div class="share-modal__body">${message}</div>
      <div class="share-modal__foot">
        <button class="btn btn--accent" type="button" data-ok>${t("好的")}</button>
      </div>
    </div>`;
  const close = () => backdrop.remove();
  backdrop.addEventListener("click", (event) => {
    if (event.target === backdrop) close();
  });
  backdrop.querySelector("[data-ok]").addEventListener("click", close);
  document.body.appendChild(backdrop);
}

/* ---------------- 登录态 ---------------- */
let me = null; // 登录用户信息；null = 未登录
let mePromise = null;
function loadMe() {
  mePromise = fetch("/api/me", { credentials: "include" })
    .then((res) => (res.ok ? res.json() : null))
    .then((data) => {
      me = data || null;
      // 登录用户按账号设置上色，和主应用一致
      applyUserAppearance(me?.user?.settings);
    })
    .catch(() => {
      me = null;
    });
  return mePromise;
}

/** 站点默认外观（管理员在后台「默认外观」里配的）；匿名访客与主应用登录页一致 */
let siteMetaLoaded = false;
async function loadSiteAppearance() {
  if (siteMetaLoaded) return;
  siteMetaLoaded = true;
  try {
    const res = await fetch("/api/meta", { credentials: "include" });
    if (!res.ok) return;
    const data = await res.json();
    if (!me?.user?.settings) applySiteAppearance(data);
  } catch {
    /* 站点外观拉不到就保持默认深色纯底 */
  }
}

/** 登录后回到当前分享页（带提取码的链接也要原样带回来） */
function loginHref(mode) {
  const params = new URLSearchParams({ next: location.pathname + location.search });
  if (mode === "register") params.set("mode", "register");
  return `/?${params.toString()}`;
}

/**
 * 右上角：没登录给「登录 / 注册」，登录了显示是谁在看。
 * 登录态是异步拿的，这里只在拿到结果后渲染一次，拉失败就当未登录。
 */
function renderAuthBar() {
  const host = document.querySelector("[data-auth]");
  if (!host) return;
  if (!me) {
    host.innerHTML = `
      <a class="btn btn--subtle" href="${loginHref("login")}" data-auth-login>${icon("i-login")}<span>${t("登录")}</span></a>
      <a class="btn btn--accent" href="${loginHref("register")}" data-auth-register><span>${t("注册")}</span></a>`;
  } else {
    const user = me.user || {};
    const name = user.displayName || user.username || t("我");
    const face = user.avatarUrl
      ? `<img class="share-auth__avatar" src="${esc(user.avatarUrl)}" alt="">`
      : `<span class="share-auth__avatar">${esc(name.slice(0, 1).toUpperCase())}</span>`;
    host.innerHTML = `
      <a class="share-auth__who" href="/#/files" title="${t("回到我的网盘")}" data-auth-me>
        ${face}<span class="share-auth__name">${esc(name)}</span>${icon("i-chevron")}
      </a>`;
  }
  host.hidden = false;
}

/* ---------------- 举报 ---------------- */
function openReport() {
  showModal({
    title: "举报分享",
    body: H`
      <p class="share-modal__desc">如果该分享包含违规内容，请提交举报。管理员审核确认后会禁止该文件的分享，你的举报会匿名处理。</p>
      <label class="share-modal__label" for="report-reason">举报理由（选填）</label>
      <textarea class="share-modal__textarea" id="report-reason" maxlength="200"
                placeholder="例如：包含违法违规内容 / 侵权 / 垃圾广告"></textarea>
      <p class="share-modal__error" data-modal-error hidden></p>`,
    confirmText: "提交举报",
    danger: true,
    onConfirm: async (backdrop) => {
      const reason = backdrop.querySelector("#report-reason").value.trim();
      await request("/report", { method: "POST", body: { reason } });
      infoModal("举报已提交", H`<p class="share-modal__desc">感谢你的反馈，管理员会尽快审核处理。</p>`);
    },
  });
}

/* ---------------- 转存到我的网盘 ---------------- */
/**
 * 列出自己网盘里某个目录下的文件夹（只取文件夹，文件不参与选择）。
 * 与主应用同一个接口，靠同源 Cookie 认人。
 */
async function listOwnFolders(parentId) {
  const params = new URLSearchParams({ sort: "name", order: "asc" });
  if (parentId !== null && parentId !== undefined) params.set("parentId", String(parentId));
  const res = await fetch(`/api/nodes?${params.toString()}`, { credentials: "include" });
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const detail = data && data.detail;
    throw new Error((detail && t(detail)) || t("无法读取文件夹（{status}）", { status: res.status }));
  }
  const crumbs = (data?.breadcrumb || []).map((item, index) =>
    // 第一项是后端写死的「我的文件」，其余是用户自己的目录名，不能过翻译
    index === 0 ? { ...item, name: t(item.name) } : item
  );
  return {
    crumbs,
    folders: (data?.items || []).filter((item) => item.type === "folder"),
  };
}

/**
 * 转存到我的网盘：先选保存位置（可视化浏览自己的文件夹），再确认。
 * @param {Array<{id:number,name:string}>|null} items 要转存的项；传 null / 空数组表示整条分享
 */
async function saveToMyDrive(items) {
  // 登录态是并发拉取的，点得太快时先等它落地，免得误判成未登录
  if (mePromise) await mePromise;
  if (!me) {
    infoModal(
      "需要登录",
      H`<p class="share-modal__desc">转存到我的网盘需要先登录账号。</p>
       <div class="share-modal__foot" style="margin-top:14px">
         <a class="btn btn--subtle" href="${loginHref("register")}">${t("注册")}</a>
         <a class="btn btn--accent" href="${loginHref("login")}">${t("去登录")}</a>
       </div>`
    );
    return;
  }
  const list = Array.isArray(items) ? items.filter(Boolean) : [];
  const count = list.length;
  // 名字直接加粗内嵌在句子里：中文的「」在英文界面里没有对应写法，套上去反而像乱码
  const bold = (name) => `<b>${esc(name)}</b>`;
  const what =
    count === 1
      ? bold(list[0].name)
      : count > 1
        ? t("这 {n} 个项目", { n: `<b>${count}</b>` })
        : bold(shareName(meta) || t("文件"));

  // trail：从根到当前浏览目录的面包屑，最后一项就是这次的目标
  let trail = [{ id: null, name: t("我的文件") }];

  const backdrop = showModal({
    wide: true,
    title: "转存到我的网盘",
    body: H`
      <p class="share-modal__desc">${t(
        "{what}会存到你选择的位置。文件不会占用额外存储（相同内容只存一份），但会占用你的空间配额。",
        { what }
      )}</p>
      <div class="save-pick__label">${icon("i-folder")}<span>${t("保存到")}</span></div>
      <div class="save-crumb" data-save-crumb></div>
      <div class="save-tree" data-save-tree></div>
      <p class="save-tree__hint">${t("点文件夹进去选更深的目录，或者直接点「保存到这里」存到当前位置")}</p>
      <p class="share-modal__error" data-modal-error hidden></p>`,
    confirmText: "保存到这里",
    onConfirm: async () => {
      const body = count ? { nodeIds: list.map((i) => i.id) } : {};
      const parentId = trail[trail.length - 1].id;
      // 根目录不用传，后端缺省就是根
      if (parentId !== null && parentId !== undefined) body.parentId = parentId;
      const data = await fetch(apiUrl("/save"), {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const payload = await data.json().catch(() => null);
      if (!data.ok) throw new Error((payload?.detail && t(payload.detail)) || t("转存失败（{status}）", { status: data.status }));
      const savedName =
        payload.count > 1
          ? t("这 {n} 个项目", { n: payload.count })
          : bold(payload.name || shareName(meta) || t("文件"));
      const where = trail.map((item) => esc(item.name)).join(" / ");
      infoModal(
        "转存成功",
        H`<p class="share-modal__desc">${t("{what}已保存到 {where}。", { what: savedName, where: `<b>${where}</b>` })}</p>`
      );
    },
  });

  const crumbEl = backdrop.querySelector("[data-save-crumb]");
  const treeEl = backdrop.querySelector("[data-save-tree]");
  const currentId = () => trail[trail.length - 1].id;

  function paintCrumb() {
    crumbEl.innerHTML = trail
      .map(
        (item, index) =>
          H`<button type="button" data-index="${index}" class="${
            index === trail.length - 1 ? "is-current" : ""
          }">${esc(item.name)}</button>${index < trail.length - 1 ? '<svg class="icon"><use href="#i-chevron"/></svg>' : ""}`
      )
      .join("");
    crumbEl.querySelectorAll("button").forEach((btn, index) => {
      btn.addEventListener("click", () => {
        trail = trail.slice(0, index + 1);
        void loadTree();
      });
    });
    // 目录很深时把当前层级滚到能看见的位置
    crumbEl.scrollLeft = crumbEl.scrollWidth;
  }

  async function loadTree() {
    paintCrumb();
    treeEl.innerHTML = `<div class="save-tree__empty">${t("加载中…")}</div>`;
    try {
      const { folders } = await listOwnFolders(currentId());
      if (!folders.length) {
        treeEl.innerHTML = `<div class="save-tree__empty">${t("这里没有子文件夹，直接点「保存到这里」就行")}</div>`;
        return;
      }
      treeEl.innerHTML = folders
        .map(
          (folder) => H`
          <button class="save-tree__row" type="button" data-id="${folder.id}" data-name="${esc(folder.name)}">
            ${icon("i-folder")}<span>${esc(folder.name)}</span>
            <svg class="icon icon--chev"><use href="#i-chevron"/></svg>
          </button>`
        )
        .join("");
      treeEl.querySelectorAll(".save-tree__row").forEach((row) => {
        row.addEventListener("click", () => {
          trail = [...trail, { id: Number(row.dataset.id), name: row.dataset.name }];
          void loadTree();
        });
      });
    } catch (err) {
      treeEl.innerHTML = H`<div class="save-tree__empty">${esc(err.message)}</div>`;
    }
  }

  void loadTree();
}

/** 分享者标签：关闭「显示完整昵称」时后端只会给出前两个字，头像也不下发 */
function authorChip(share) {
  const a = share?.author;
  if (!a || !a.name) return "";
  const face = a.avatar
    ? `<img class="share-author__img" src="${esc(a.avatar)}" alt="">`
    : `<span class="share-author__initial">${esc(a.name.slice(0, 1).toUpperCase())}</span>`;
  return `<span class="share-author" title="${a.masked ? t("分享者只公开昵称的前两位") : ""}">
      <span class="share-author__avatar">${face}</span>
      <span class="share-author__text">${t("由 {name} 分享", { name: `<b>${esc(a.name)}</b>` })}</span>
    </span>`;
}

/* ---------------- 状态渲染 ---------------- */
function renderError(title, desc) {
  root.innerHTML = `
    <section class="share-card share-card--center">
      <div class="share-empty__art">${icon("i-alert")}</div>
      <h1 class="share-empty__title">${esc(t(title))}</h1>
      <p class="share-empty__desc">${esc(t(desc))}</p>
    </section>`;
}

function renderGate() {
  root.innerHTML = `
    <section class="share-card share-card--center">
      <div class="share-empty__art">${icon("i-lock")}</div>
      <h1 class="share-empty__title">${t("需要提取码")}</h1>
      <p class="share-empty__desc">${t("「{name}」受提取码保护，请输入提取码。", { name: esc(shareName(meta)) })}</p>
      ${authorChip(meta)}
      <form class="share-gate" data-gate>
        <span class="textbox">
          <input type="text" name="code" maxlength="8" placeholder="${t("请输入提取码")}"
                 autocomplete="off" spellcheck="false" autocapitalize="characters" data-code>
        </span>
        <button class="btn btn--accent" type="submit" data-submit>${t("打开")}</button>
      </form>
      <p class="share-gate__error" data-error hidden></p>
    </section>`;

  const form = root.querySelector("[data-gate]");
  const input = root.querySelector("[data-code]");
  const errorEl = root.querySelector("[data-error]");
  input.focus();

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const value = input.value.trim();
    if (!value) {
      errorEl.textContent = t("请先输入提取码");
      errorEl.hidden = false;
      return;
    }
    const btn = root.querySelector("[data-submit]");
    btn.disabled = true;
    errorEl.hidden = true;
    try {
      code = value;
      const data = await request("/unlock", { method: "POST", body: { code: value } });
      meta = data.share;
      await enter();
    } catch (err) {
      code = "";
      errorEl.textContent = err.message || t("提取码不正确");
      errorEl.hidden = false;
      input.select();
    } finally {
      btn.disabled = false;
    }
  });
}

/* ---------------- 文件预览 ---------------- */
function previewMarkup(share, nodeId = null) {
  const params = nodeId ? { nodeId } : {};
  const src = apiUrl("/preview", params);
  switch (share.previewKind) {
    case "image":
      return `<div class="share-preview share-preview--image">
          <span class="share-preview__fallback" aria-hidden="true">${icon("i-file")}</span>
          <img src="${src}" alt="${esc(share.name)}" data-preview-img>
        </div>`;
    case "video":
      return `<div class="share-preview share-preview--video">
          <video src="${src}" controls preload="metadata" playsinline></video>
        </div>`;
    case "audio":
      return `<div class="share-preview share-preview--audio">
          <div class="share-audio__art">${icon("i-star")}</div>
          <audio src="${src}" controls preload="metadata"></audio>
        </div>`;
    case "pdf":
      return `<div class="share-preview share-preview--pdf">
          <iframe src="${src}" title="${esc(share.name)}"></iframe>
        </div>`;
    case "text":
      return `<div class="share-preview share-preview--text">
          <pre data-text>${t("加载中…")}</pre>
        </div>`;
    case "markdown":
      return `<div class="share-preview share-preview--md">
          <article class="md-body" data-md>${t("加载中…")}</article>
        </div>`;
    case "docx":
    case "doc":
    case "odoc":
    case "rtf":
    case "sheet":
    case "osheet":
    case "slide":
    case "oslide":
    case "ppt":
      return `<div class="share-preview share-preview--office">
          <div class="office-host" data-office><div class="share-preview__loading">${t("正在解析文档…")}</div></div>
        </div>`;
    case "toolarge":
      return `<div class="share-nopreview">${t("文件较大（{size}），超过 50 MB 的文档不在线预览，请下载到本地后打开。", {
        size: formatBytes(share.size),
      })}</div>`;
    default:
      return "";
  }
}

/** 文本 / Markdown / Office 需要额外拉数据，单文件页与列表预览弹层共用 */
function hydratePreview(container, share, nodeId = null) {
  const params = nodeId ? { nodeId } : {};

  if (share.previewKind === "image") {
    // 图片挂了（假数据 / 链接失效 / 格式不对）别摆破图图标：整个换成文件图标占位
    const img = container.querySelector("[data-preview-img]");
    if (img) {
      const fallback = () => {
        img.closest(".share-preview")?.classList.add("is-img-broken");
        img.remove();
      };
      img.addEventListener("error", fallback, { once: true });
      // 缓存里的失败图不会补发 error 事件，绑定完主动查一次
      if (img.complete && img.naturalWidth === 0) fallback();
    }
  }

  if (share.previewKind === "text") {
    const pre = container.querySelector("[data-text]");
    if (!pre) return;
    request("/text", { params })
      .then((data) => {
        pre.textContent = data.content || "";
        if (data.truncated) pre.insertAdjacentHTML("afterend", `<p class="share-tip">${t("仅显示前 1 MB 内容")}</p>`);
      })
      .catch((err) => {
        pre.textContent = t("无法预览文本：{msg}", { msg: err.message });
      });
  }

  if (share.previewKind === "markdown") {
    const article = container.querySelector("[data-md]");
    if (!article) return;
    request("/text", { params })
      .then((data) => {
        article.innerHTML = renderMarkdown(data.content || "");
      })
      .catch((err) => {
        article.textContent = t("无法预览 Markdown：{msg}", { msg: err.message });
      });
  }

  if (OFFICE_KINDS.has(share.previewKind)) {
    const host = container.querySelector("[data-office]");
    if (!host) return;
    mountOffice(host, share, share.previewKind, apiUrl("/preview", params)).catch((err) => {
      host.innerHTML = `<p class="share-tip">${t("文档解析失败：{msg}，可以下载后查看。", { msg: esc(err.message) })}</p>`;
    });
  }
}

function renderFile(share) {
  const downloadUrl = apiUrl("/download");
  root.innerHTML = `
    <section class="share-card">
      <header class="share-file">
        <span class="share-file__icon" data-kind="${(share.icon || "i-file").slice(2)}">${icon(share.icon || "i-file")}</span>
        <div class="share-file__main">
          <h1 class="share-file__name" title="${esc(share.name)}">${esc(share.name)}</h1>
          <p class="share-file__meta">${formatBytes(share.size)}${expirySuffix(share.expiresAt)}</p>
          ${authorChip(share)}
        </div>
        <div class="share-card__actions">
          <button class="btn" type="button" data-save-drive title="${t("转存到我的网盘")}">
            ${icon("i-cloud")}<span>${t("转存")}</span>
          </button>
          <button class="btn" type="button" data-report title="${t("举报该分享")}">
            ${icon("i-alert")}<span>${t("举报")}</span>
          </button>
          <a class="btn btn--accent" href="${downloadUrl}" download>
            ${icon("i-download")}<span>${t("下载")}</span>
          </a>
        </div>
      </header>
      ${previewMarkup(share) || `<div class="share-nopreview">${t("这类文件暂不支持在线预览，请下载后查看。")}</div>`}
      ${
        share.remainingDownloads !== null
          ? `<p class="share-tip">${t("剩余可下载 {n} 次", { n: share.remainingDownloads })}</p>`
          : ""
      }
    </section>`;

  root.querySelector("[data-save-drive]").addEventListener("click", () => saveToMyDrive());
  root.querySelector("[data-report]").addEventListener("click", openReport);
  hydratePreview(root, share);
}

/* ---------------- 列表内预览弹层（双击文件打开） ---------------- */
let previewModal = null;

function ensurePreviewModal() {
  if (previewModal) return previewModal;
  previewModal = document.createElement("div");
  previewModal.className = "share-preview-modal";
  previewModal.hidden = true;
  previewModal.innerHTML = `
    <div class="share-preview-modal__backdrop" data-close></div>
    <div class="share-preview-modal__panel" role="dialog" aria-modal="true" aria-label="${t("文件预览")}">
      <header class="share-preview-modal__head">
        <span class="share-preview-modal__icon" data-modal-icon data-kind="file">${icon("i-file")}</span>
        <div class="share-preview-modal__title">
          <h2 data-modal-name></h2>
          <p class="share-preview-modal__meta" data-modal-meta></p>
        </div>
        <a class="icon-btn" data-modal-download download title="${t("下载")}">${icon("i-download")}</a>
        <button class="icon-btn" type="button" data-close title="${t("关闭预览")}">${icon("i-close")}</button>
      </header>
      <div class="share-preview-modal__body" data-modal-body></div>
    </div>`;
  document.body.appendChild(previewModal);
  previewModal.addEventListener("click", (event) => {
    if (event.target.closest("[data-close]")) closePreview();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && previewModal && !previewModal.hidden) closePreview();
  });
  return previewModal;
}

function closePreview() {
  if (!previewModal) return;
  previewModal.hidden = true;
  document.body.classList.remove("is-preview-open");
  previewModal.querySelector("[data-modal-body]").innerHTML = ""; // 顺带停掉音视频
}

function openPreview(item) {
  if (!item || item.type === "folder") return;
  const el = ensurePreviewModal();
  const iconEl = el.querySelector("[data-modal-icon]");
  iconEl.dataset.kind = (item.icon || "i-file").slice(2);
  iconEl.innerHTML = icon(item.icon || "i-file");
  el.querySelector("[data-modal-name]").textContent = item.name;
  el.querySelector("[data-modal-meta]").textContent = formatBytes(item.size);
  el.querySelector("[data-modal-download]").href = apiUrl("/download", { nodeId: item.id });

  const body = el.querySelector("[data-modal-body]");
  body.innerHTML =
    previewMarkup(item, item.id) ||
    `<div class="share-nopreview">${t("这类文件暂不支持在线预览，请下载后查看。")}</div>`;
  el.hidden = false;
  document.body.classList.add("is-preview-open");
  hydratePreview(body, item, item.id);
}

/* ---------------- 列表（合集与文件夹布局一致） ---------------- */
function itemRowHtml(item) {
  const isFolder = item.type === "folder";
  const iconName = item.icon || (isFolder ? "i-folder" : "i-file");
  return `
    <div class="share-item" data-id="${item.id}" data-type="${item.type}">
      <label class="share-item__pick" title="${t("选择这一项")}">
        <input class="pickbox" type="checkbox" data-check>
      </label>
      <span class="share-item__icon" data-kind="${iconName.slice(2)}">${icon(iconName)}</span>
      <span class="share-item__name" title="${esc(item.name)}">${esc(item.name)}</span>
      <span class="share-item__size">${isFolder ? t("{n} 项", { n: item.childCount ?? 0 }) : formatBytes(item.size)}</span>
      <span class="share-item__actions">
        ${
          isFolder
            ? ""
            : `<button class="icon-btn" type="button" data-preview title="${t("预览")}">${icon("i-eye")}</button>`
        }
        ${
          isFolder
            ? `<button class="icon-btn" type="button" data-enter title="${t("打开文件夹")}">${icon("i-folder")}</button>`
            : `<a class="icon-btn" href="${apiUrl("/download", { nodeId: item.id })}" download title="${t("下载")}">${icon("i-download")}</a>`
        }
      </span>
    </div>`;
}

function listItemsHtml(items, emptyText) {
  if (!items.length) {
    return `<div class="share-empty__desc" style="text-align:center;padding:28px 0">${t(emptyText)}</div>`;
  }
  return `<div class="share-listbar">
      <label class="share-listbar__all">
        <input class="pickbox" type="checkbox" data-pick-all>
        <span>${t("全选")}</span>
      </label>
      <span class="share-listbar__count" data-picked-count></span>
    </div>
    <div class="share-items">${items.map(itemRowHtml).join("")}</div>`;
}

/** 勾选与转存按钮的公共绑定：文件夹内页和合集页都用这一套。 */
function bindList({ items, onEnter }) {
  const rows = [...root.querySelectorAll(".share-item")];
  const saveBtn = root.querySelector("[data-save-picked]");
  const saveLabel = root.querySelector("[data-picked-label]");
  const allBox = root.querySelector("[data-pick-all]");
  const countEl = root.querySelector("[data-picked-count]");
  const picked = new Set();

  const sync = () => {
    const n = picked.size;
    if (saveBtn) saveBtn.disabled = n === 0;
    if (saveLabel) saveLabel.textContent = n ? t("转存 {n} 项", { n }) : t("转存选中");
    if (countEl) countEl.textContent = n ? t("已选 {n} 项", { n }) : "";
    if (allBox) allBox.checked = rows.length > 0 && n === rows.length;
  };

  rows.forEach((row) => {
    const id = Number(row.dataset.id);
    const box = row.querySelector("[data-check]");
    box.addEventListener("change", () => {
      if (box.checked) picked.add(id);
      else picked.delete(id);
      row.classList.toggle("is-picked", box.checked);
      sync();
    });
    row.querySelector("[data-enter]")?.addEventListener("click", () => {
      onEnter?.(items.find((i) => i.id === id));
    });
    row.querySelector("[data-preview]")?.addEventListener("click", (event) => {
      event.stopPropagation();
      openPreview(items.find((i) => i.id === id));
    });
    // 双击行：文件直接预览，文件夹进入下一级（与资源管理器一致）
    row.addEventListener("dblclick", (event) => {
      if (event.target.closest("a, button, input, label")) return;
      const item = items.find((i) => i.id === id);
      if (!item) return;
      if (item.type === "folder") onEnter?.(item);
      else openPreview(item);
    });
  });

  allBox?.addEventListener("change", () => {
    rows.forEach((row) => {
      const id = Number(row.dataset.id);
      row.querySelector("[data-check]").checked = allBox.checked;
      row.classList.toggle("is-picked", allBox.checked);
      if (allBox.checked) picked.add(id);
      else picked.delete(id);
    });
    sync();
  });

  saveBtn?.addEventListener("click", () => {
    const chosen = items.filter((i) => picked.has(i.id));
    if (chosen.length) saveToMyDrive(chosen);
  });

  sync();
}

/* ---------------- 合集分享（一条链接含多个项目） ---------------- */
function renderCollection(share, items) {
  root.innerHTML = `
    <section class="share-card">
      <header class="share-folder__head">
        <div class="share-folder__title">
          <span class="share-folder__icon">${icon("i-folder")}</span>
          <div>
            <h1 class="share-file__name">${esc(shareName(share))}</h1>
            <p class="share-file__meta">${t("共 {n} 项 · {size}", {
              n: items.length,
              size: formatBytes(share.size),
            })}${expirySuffix(share.expiresAt)}</p>
            ${authorChip(share)}
          </div>
        </div>
        <div class="share-card__actions">
          ${
            items.length
              ? `<button class="btn" type="button" data-save-picked disabled title="${t("勾选项目后转存到自己网盘")}">
            ${icon("i-cloud")}<span data-picked-label>${t("转存选中")}</span>
          </button>`
              : ""
          }
          <button class="btn" type="button" data-report title="${t("举报该分享")}">
            ${icon("i-alert")}<span>${t("举报")}</span>
          </button>
        </div>
      </header>
      ${listItemsHtml(items, "分享的内容都已被删除。")}
      ${
        share.remainingDownloads !== null
          ? `<p class="share-tip">${t("剩余可下载 {n} 次", { n: share.remainingDownloads })}</p>`
          : ""
      }
    </section>`;

  root.querySelector("[data-report]").addEventListener("click", openReport);
  bindList({
    items,
    onEnter: (item) => {
      trail.push({ id: item.id, name: item.name });
      loadFolder(item.id);
    },
  });
}

/* ---------------- 文件夹浏览 ---------------- */
function renderFolder(folder, items) {
  // 合集分享的虚拟根（id 为 null）没有单一可转存的对象，靠勾选来转存
  const virtualRoot = folder.id === null;

  root.innerHTML = `
    <section class="share-card">
      <header class="share-folder__head">
        <div class="share-folder__title">
          ${
            trail.length > 1
              ? `<button class="icon-btn" type="button" data-back title="${t("返回上一级")}">${icon("i-back")}</button>`
              : ""
          }
          <span class="share-folder__icon">${icon("i-folder")}</span>
          <div>
            <h1 class="share-file__name">${esc(folder.name)}</h1>
            <p class="share-file__meta">${t("共 {n} 项", { n: items.length })}${expirySuffix(meta?.expiresAt)}</p>
            ${authorChip(meta)}
          </div>
        </div>
        <div class="share-card__actions">
          ${
            items.length
              ? `<button class="btn" type="button" data-save-picked disabled title="${t("勾选项目后转存到自己网盘")}">
            ${icon("i-cloud")}<span data-picked-label>${t("转存选中")}</span>
          </button>`
              : ""
          }
          ${
            virtualRoot
              ? ""
              : `<button class="btn" type="button" data-save-drive title="${t("转存整个文件夹到我的网盘")}">
            ${icon("i-cloud")}<span>${t("转存此文件夹")}</span>
          </button>`
          }
          <button class="btn" type="button" data-report title="${t("举报该分享")}">
            ${icon("i-alert")}<span>${t("举报")}</span>
          </button>
        </div>
      </header>
      ${listItemsHtml(items, "这个文件夹是空的。")}
    </section>`;

  root
    .querySelector("[data-save-drive]")
    ?.addEventListener("click", () => saveToMyDrive([{ id: folder.id, name: folder.name }]));
  root.querySelector("[data-report]").addEventListener("click", openReport);

  root.querySelector("[data-back]")?.addEventListener("click", () => {
    trail.pop();
    loadFolder(trail[trail.length - 1].id);
  });

  bindList({
    items,
    onEnter: (item) => {
      trail.push({ id: item.id, name: item.name });
      loadFolder(item.id);
    },
  });
}

/* ---------------- 加载 ---------------- */
async function loadFolder(folderId) {
  root.querySelector(".share-card")?.classList.add("is-loading");
  try {
    const data = await request("/list", { params: { folderId } });
    renderFolder(data.folder, data.items);
  } catch (err) {
    renderError("无法打开文件夹", err.message);
  }
}

async function enter() {
  if (meta.type === "multi") {
    trail = [{ id: null, name: meta.name }];
    renderCollection(meta, meta.items || []);
  } else if (meta.type === "folder") {
    trail = [{ id: null, name: meta.name }];
    await loadFolder(null);
  } else {
    renderFile(meta);
  }
}

/**
 * 拉登录态，顺便对齐语言：登录用户以账号里存的语言为准，
 * 未登录就走 initI18n 那套（本机 → 浏览器）。渲染前 await 一次即可。
 */
async function syncAccountLang() {
  try {
    await loadMe();
  } catch {
    /* 未登录 / 网络抖动都不影响分享页本身 */
  }
  const lang = normalizeLang(me?.user?.settings?.language);
  if (lang && lang !== getLang()) setLang(lang, { persist: true, silent: true });
  // 登录态拿到的第一时间把右上角刷出来（未登录也要显示登录入口）
  renderAuthBar();
}

async function boot() {
  const langTask = syncAccountLang(); // 与首个请求并行，别为语言多等一个来回
  const metaTask = loadSiteAppearance();
  if (!token) {
    await Promise.all([langTask, metaTask]);
    renderError("链接不完整", "请确认分享链接是否复制完整。");
    return;
  }
  try {
    const data = await request("");
    await Promise.all([langTask, metaTask]);
    meta = data.share;
    document.title = t("{name} · 分享", { name: shareName(meta) });
    document.querySelector("[data-brand]").textContent = t("CloudNETP 分享");
    if (meta.hasCode && !meta.unlocked) {
      if (code) {
        // 链接里带 code，直接换授权
        try {
          const unlocked = await request("/unlock", { method: "POST", body: { code } });
          meta = unlocked.share;
          history.replaceState(null, "", location.pathname);
        } catch {
          renderGate();
          return;
        }
      } else {
        renderGate();
        return;
      }
    }
    await enter();
  } catch (err) {
    await Promise.all([langTask, metaTask]);
    if (err.status === 403) renderError("分享已被禁止访问", err.message || "该文件因违规被管理员禁止分享。");
    else if (err.status === 410) renderError("分享已失效", err.message);
    else if (err.status === 404) renderError("分享不存在", "链接可能输入有误，或者分享者已取消分享。");
    else renderError("打开失败", err.message || "请稍后重试。");
  }
}

boot();
