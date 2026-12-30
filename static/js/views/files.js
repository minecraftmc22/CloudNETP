/**
 * 文件视图：目录树浏览、网格/列表、多选、右键菜单、拖拽上传
 */
import { api, escapeHtml, formatBytes, formatTime } from "../api.js";
import { H, t } from "../i18n.js";
import { store } from "../store.js";
import { Dialog } from "../ui/dialog.js";
import { Toast } from "../ui/toast.js";
import { openMenu } from "../ui/menu.js";
import { DROP_MAX_FILES, collectDropped, dirOf, ensureDropTree } from "../ui/drop-tree.js";
import { enableDragMove } from "../ui/drag-move.js";
import { pickFolder } from "../ui/picker.js";
import { runTask } from "../ui/tasks.js";
import { canPreview, openViewer } from "../ui/viewer.js";
import { shareItem, shareItems } from "../ui/share.js";
import { enqueue as enqueueUploadsQueue, onChange as onUploadChange } from "../ui/upload-queue.js";

const SORT_LABELS = { name: "名称", size: "大小", updated: "修改时间", created: "创建时间" };
const UPLOAD_CONCURRENCY = 2;
// 大目录分页：每页 100 条，滚到底/点按钮再拉下一页，避免一次渲染几千个节点卡死页面
const PAGE_SIZE = 100;

/**
 * #view-root 是常驻元素（每次路由只换 innerHTML），所以挂在它上面的拖拽与 keydown
 * 监听必须自己收尾：否则切一次页面就多叠一套 handler，拖一次文件夹会重复建目录、
 * 重复上传文件（「拖进来出现好几份同名文件夹」就是这么来的）。
 */
let viewAbort = null;

/**
 * 登出 / 换账号时收尾：撤掉挂在 document 上的键盘监听与拖拽监听。
 * 只清 #view-root 的 innerHTML 不够——监听还活着，退出登录后按 Delete
 * 依然会对上一次选中的文件弹删除确认，点下去报「未登录」。
 */
export function disposeFilesView() {
  viewAbort?.abort();
  viewAbort = null;
}

export function renderFiles(root) {
  viewAbort?.abort();
  const view = new AbortController();
  viewAbort = view;
  const on = { signal: view.signal };

  const state = {
    parentId: null,
    breadcrumb: [{ id: null, name: "我的文件" }],
    items: [],
    view: store.get().user?.settings?.viewMode || "grid",
    sort: "name",
    order: "asc",
    selected: new Set(),
    cursor: -1,
    keyword: "",
    searchMode: false,
    loading: false,
    focusId: 0,
    total: 0,
    hasMore: false,
    nextOffset: null,
    loadingMore: false,
  };

  // 云奈 的「在文件夹中定位」会跳到 #/files?parentId=…&focus=…：
  // parentId 决定打开哪一层，focus 是加载后要高亮的节点
  const hashQuery = new URLSearchParams((location.hash.split("?")[1] || ""));
  const initialParent = hashQuery.get("parentId");
  state.parentId =
    initialParent !== null && initialParent !== "" ? Number(initialParent) : null;
  state.focusId = Number(hashQuery.get("focus") || 0) || 0;

  root.innerHTML = H`
    <div class="view-head">
      <div class="view-title">
        <svg class="icon"><use href="#i-folder"/></svg>
        <span data-title>我的文件</span>
      </div>
      <span class="view-sub" data-quota></span>
      <div class="grow"></div>
      <button class="icon-btn" type="button" data-act="collab" title="${t("协作文件夹")}">
        <svg class="icon"><use href="#i-users"/></svg>
      </button>
      <button class="icon-btn" type="button" data-act="refresh" title="刷新列表">
        <svg class="icon"><use href="#i-refresh"/></svg>
      </button>
      <button class="btn" type="button" data-act="new-folder">
        <svg class="icon icon--s"><use href="#i-plus"/></svg>新建文件夹
      </button>
      <button class="btn btn--accent" type="button" data-act="upload">
        <svg class="icon icon--s"><use href="#i-upload"/></svg>上传
      </button>
      <input type="file" multiple hidden data-file-input>
    </div>

    <div class="crumb-bar">
      <nav class="crumb" data-crumb aria-label="路径"></nav>
      <div class="grow"></div>
      <button class="sort-btn" type="button" data-act="sort" title="切换排序">
        <span data-sort-label>${t("名称")}</span>
        <svg class="icon"><use href="#i-chevron"/></svg>
      </button>
    </div>

    <div class="toolbar">
      <div class="searchbox">
        <span class="textbox">
          <svg class="icon"><use href="#i-search"/></svg>
          <input type="search" placeholder="搜索全部文件…" data-search autocomplete="off"
                 title="支持多个关键词，用空格分开；不用记得全名">
        </span>
      </div>
      <div class="toolbar__spacer"></div>
      <div class="row">
        <button class="icon-btn" type="button" data-view="grid" title="网格视图">
          <svg class="icon"><use href="#i-grid"/></svg>
        </button>
        <button class="icon-btn" type="button" data-view="list" title="列表视图">
          <svg class="icon"><use href="#i-list"/></svg>
        </button>
      </div>
    </div>

    <!-- 手机端：分享与回收站不再占底部导航，改成这里的两个入口（桌面端隐藏） -->
    <div class="files-links" data-mobile-only>
      <a class="btn btn--subtle" href="#/shares">
        <svg class="icon icon--s"><use href="#i-share"/></svg>${t("我的分享")}
      </a>
      ${
        store.get().user?.settings?.trashEnabled === false
          ? ""
          : H`<a class="btn btn--subtle" href="#/trash">
        <svg class="icon icon--s"><use href="#i-trash"/></svg>${t("回收站")}
      </a>`
      }
    </div>

    <div class="files-stage">
      <div class="view-body" data-body></div>
      <div class="files-loading" data-loading hidden>
        <div class="spinner"></div>
        <span>${t("加载中…")}</span>
      </div>
    </div>

    <div class="selbar" data-selbar>
      <span class="selbar__count">${t("已选")} <b data-sel-count>0</b> ${t("项")}</span>
      <button class="btn btn--subtle" type="button" data-act="sel-download">
        <svg class="icon icon--s"><use href="#i-download"/></svg>下载
      </button>
      <button class="btn btn--subtle" type="button" data-act="sel-share">
        <svg class="icon icon--s"><use href="#i-link"/></svg>分享
      </button>
      <button class="btn btn--subtle" type="button" data-act="sel-move">
        <svg class="icon icon--s"><use href="#i-folder"/></svg>移动
      </button>
      <button class="btn btn--subtle" type="button" data-act="sel-copy">
        <svg class="icon icon--s"><use href="#i-copy"/></svg>复制
      </button>
      <button class="btn btn--danger" type="button" data-act="sel-delete">
        <svg class="icon icon--s"><use href="#i-trash"/></svg>删除
      </button>
      <button class="icon-btn" type="button" data-act="sel-clear" title="取消选择">
        <svg class="icon"><use href="#i-close"/></svg>
      </button>
    </div>

    <div class="drop-mask" data-drop>
      <div class="drop-mask__inner">
        <svg class="icon"><use href="#i-upload"/></svg>
        <span>松手即上传到当前目录，文件夹会保留原有目录结构</span>
      </div>
    </div>
  `;

  const bodyEl = root.querySelector("[data-body]");
  const loadingEl = root.querySelector("[data-loading]");
  const crumbEl = root.querySelector("[data-crumb]");
  const selbar = root.querySelector("[data-selbar]");
  const selCount = root.querySelector("[data-sel-count]");
  const searchEl = root.querySelector("[data-search]");
  const dropMask = root.querySelector("[data-drop]");
  const fileInput = root.querySelector("[data-file-input]");

  /* ------------------------------------------------------------------ */
  /* 数据加载                                                            */
  /* ------------------------------------------------------------------ */
  // 请求序号：快速切目录 / 搜索时，慢的旧回包不能覆盖新状态
  let loadSeq = 0;
  // 加载遮罩由「最新一次非静默加载」独占：A 慢 B 快时 B 完成就收遮罩，
  // 不能让仍在途的 A 把 loading 计数留着压住新内容
  let loadingSeq = 0;
  async function load({ keepScroll = false, silent = false } = {}) {
    const seq = ++loadSeq;
    state.loading = true;
    // silent：后台自动刷新（上传完成 / AI 改文件）不盖遮罩、不清选中、不重置滚动，
    // 只在数据回来后重画列表——否则用户正在操作时整页一闪，看起来像页面被刷新了。
    if (!silent) {
      loadingSeq = seq;
      paintLoading();
      if (!keepScroll) bodyEl.scrollTop = 0;
    }
    const searchMode = state.searchMode;
    const keyword = state.keyword;
    const parentId = state.parentId;
    const sort = state.sort;
    const order = state.order;
    let shouldRender = false;
    try {
      let data;
      if (searchMode) {
        data = await api.get(`/api/search?q=${encodeURIComponent(keyword)}`);
      } else {
        // 静默刷新保留已经加载的页数（上限 1000，避免一个请求重新拉超大目录全部）
        const want = silent && state.items.length > PAGE_SIZE
          ? Math.min(1000, Math.max(PAGE_SIZE, state.items.length))
          : PAGE_SIZE;
        const params = new URLSearchParams({ sort, order, limit: String(want), offset: "0" });
        if (parentId !== null && parentId !== undefined) {
          params.set("parentId", String(parentId));
        }
        data = await api.get(`/api/nodes?${params.toString()}`);
      }
      if (seq !== loadSeq || view.signal.aborted || !root.isConnected) return;
      if (searchMode) {
        state.items = data.items || [];
        state.total = state.items.length;
        state.hasMore = false;
        state.nextOffset = null;
      } else {
        state.items = data.items || [];
        state.breadcrumb = data.breadcrumb || [{ id: null, name: "我的文件" }];
        state.total = Number(data.total ?? state.items.length);
        state.hasMore = Boolean(data.hasMore);
        state.nextOffset = data.nextOffset ?? null;
      }
      state.loadingMore = false;
      // 只保留仍然存在的选中项
      for (const id of [...state.selected]) {
        if (!state.items.some((item) => item.id === id)) state.selected.delete(id);
      }
      if (!silent) {
        state.selected.clear();
        state.cursor = -1;
      }
      shouldRender = true;
    } catch (err) {
      if (seq !== loadSeq || view.signal.aborted || !root.isConnected) return;
      if (!silent) {
        bodyEl.innerHTML = H`<div class="empty"><div class="empty__art"><svg class="icon"><use href="#i-alert"/></svg></div>
          <div class="empty__title">加载失败</div><div class="empty__desc">${escapeHtml(err.message)}</div></div>`;
      }
    } finally {
      if (seq === loadSeq) state.loading = false;
      if (!silent && loadingSeq === seq) {
        loadingSeq = 0;
        paintLoading();
      }
      if (shouldRender && seq === loadSeq) render();
    }
  }

  /** 拉取下一页并追加（保留当前滚动位置与选择） */
  async function loadMore() {
    if (state.loadingMore || !state.hasMore || state.searchMode || state.nextOffset == null) {
      return;
    }
    const seq = loadSeq;
    const parentId = state.parentId;
    const sort = state.sort;
    const order = state.order;
    const offset = state.nextOffset;
    state.loadingMore = true;
    renderMore();
    try {
      const params = new URLSearchParams({
        sort,
        order,
        limit: String(PAGE_SIZE),
        offset: String(offset),
      });
      if (parentId !== null && parentId !== undefined) {
        params.set("parentId", String(parentId));
      }
      const data = await api.get(`/api/nodes?${params.toString()}`);
      if (seq !== loadSeq || view.signal.aborted || !root.isConnected) return;
      const known = new Set(state.items.map((item) => item.id));
      const fresh = (data.items || []).filter((item) => !known.has(item.id));
      state.items = [...state.items, ...fresh];
      state.total = Number(data.total ?? state.total);
      state.hasMore = Boolean(data.hasMore);
      state.nextOffset = data.nextOffset ?? null;
      const top = bodyEl.scrollTop;
      render();
      bodyEl.scrollTop = top;
    } catch (err) {
      Toast.error(err?.message || t("加载更多失败，请稍后再试"));
    } finally {
      state.loadingMore = false;
      renderMore();
    }
  }

  /** 列表尾部「加载更多」按钮 / 进度；没有更多时不显示 */
  function renderMore() {
    bodyEl.querySelector("[data-more-wrap]")?.remove();
    if (state.searchMode || !state.hasMore) return;
    const wrap = document.createElement("div");
    wrap.dataset.moreWrap = "";
    wrap.style.cssText = "display:flex;justify-content:center;padding:14px 0 4px";
    wrap.innerHTML = H`<button class="btn" type="button" data-load-more ${state.loadingMore ? "disabled" : ""}>
      ${state.loadingMore ? t("加载中…") : t("加载更多（已加载 {n} / {total}）", { n: state.items.length, total: state.total })}
    </button>`;
    bodyEl.appendChild(wrap);
    wrap.querySelector("[data-load-more]")?.addEventListener("click", loadMore);
  }

  /** 切目录 / 首次进入时的加载提示：盖在列表上，带旋转图标 */
  function paintLoading() {
    if (!loadingEl) return;
    const busy = loadingSeq > 0;
    loadingEl.hidden = !busy;
    bodyEl.classList.toggle("is-loading", busy);
  }

  // 上传队列是全局的，切页回来要能看到期间传完的文件
  let refreshTimer = 0;
  // 上传队列 / 云奈 AI 改文件后的自动刷新：静默重拉，不盖遮罩、不清选中、不跳滚动
  function scheduleRefresh() {
    if (view.signal.aborted || !root.isConnected) return;
    window.clearTimeout(refreshTimer);
    refreshTimer = window.setTimeout(() => {
      if (view.signal.aborted || !root.isConnected) return;
      load({ keepScroll: true, silent: true });
      refreshUser();
    }, 600);
  }
  const unsubscribe = () => onUploadChange(null);
  view.signal.addEventListener("abort", unsubscribe, { once: true });
  onUploadChange(scheduleRefresh);
  // 云奈 的 AI 工具改了文件（建/写/移动/删除/取件保存）后自动刷新：
  // 对话浮层盖在文件页上时，工具结果一回来列表就跟着更新，不用手动点刷新。
  // 注意：监听挂在 view.signal 上，切到别的视图就自动解绑——否则旧的文件页
  // 监听会在回收站等页面上继续响应 files:changed，把当前页面的列表数据串掉。
  window.addEventListener("files:changed", scheduleRefresh, on);

  // 云奈 卡片的「打开」：即使当前 hash 已经是同一个 parentId/focus（改 hash 不会
  // 触发 hashchange），也要按新目标切目录并高亮节点，不能只关对话框不跳转。
  window.addEventListener(
    "files:locate",
    (event) => {
      if (view.signal.aborted || !root.isConnected || !bodyEl.isConnected) return;
      const detail = event.detail || {};
      const rawParent = detail.parentId == null ? "" : String(detail.parentId);
      const parentId = rawParent === "" ? null : Number(rawParent);
      const focusId = Number(detail.focus || 0) || 0;
      state.searchMode = false;
      state.keyword = "";
      searchEl.value = "";
      state.focusId = focusId;
      if (state.parentId === parentId) {
        // 已经在目标目录：直接重新高亮（并滚过去），不用重新拉列表
        highlightFocus();
        return;
      }
      state.parentId = Number.isFinite(parentId) ? parentId : null;
      load({ keepScroll: false });
    },
    on
  );

  async function refreshUser() {
    try {
      const data = await api.get("/api/me");
      store.set({ user: data.user });
      window.dispatchEvent(new CustomEvent("user:refresh", { detail: data.user }));
      renderQuota();
    } catch {
      /* 忽略 */
    }
  }

  /* ------------------------------------------------------------------ */
  /* 渲染                                                                */
  /* ------------------------------------------------------------------ */
  function renderQuota() {
    const user = store.get().user;
    const quotaEl = root.querySelector("[data-quota]");
    if (user && quotaEl) quotaEl.textContent = `${formatBytes(user.usedBytes)} / ${formatBytes(user.quotaBytes)}`;
    const title = root.querySelector("[data-title]");
    if (title) title.textContent = state.searchMode ? t("搜索结果") : t("我的文件");
    const total = state.items.length;
    if (quotaEl && state.searchMode) quotaEl.textContent = t("找到 {n} 项", { n: total });
  }

  function renderCrumb() {
    if (state.searchMode) {
      crumbEl.innerHTML = `<span class="crumb__item is-current">${t("搜索「{q}」", { q: escapeHtml(state.keyword) })}</span>`;
      return;
    }
    // 根目录下面包屑与标题重复，只留排序按钮
    if (state.breadcrumb.length <= 1) {
      crumbEl.innerHTML = "";
      return;
    }
    crumbEl.innerHTML = state.breadcrumb
      .map(
        (item, index) => H`
        <button class="crumb__item ${index === state.breadcrumb.length - 1 ? "is-current" : ""}"
                type="button" data-crumb-id="${item.id ?? ""}"
                data-drop-folder="${item.id ?? ""}" data-drop-name="${escapeHtml(
                  item.id == null ? t(item.name) : item.name
                )}">${escapeHtml(item.id == null ? t(item.name) : item.name)}</button>
        ${index < state.breadcrumb.length - 1 ? '<span class="crumb__sep"><svg class="icon"><use href="#i-chevron"/></svg></span>' : ""}`
      )
      .join("");
    crumbEl.querySelectorAll("[data-crumb-id]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const raw = btn.dataset.crumbId;
        state.parentId = raw === "" ? null : Number(raw);
        state.searchMode = false;
        state.keyword = "";
        searchEl.value = "";
        load();
      });
    });
  }

  function render() {
    renderCrumb();
    renderQuota();
    renderViewToggle();
    renderSortLabel();
    updateSelbar();

    if (!state.items.length) {
      bodyEl.innerHTML = state.searchMode
        ? H`<div class="empty">
             <div class="empty__art"><svg class="icon"><use href="#i-search"/></svg></div>
             <div class="empty__title">没有匹配的文件</div>
             <div class="empty__desc">${t("换个关键词试试，搜索会匹配所有文件夹里的名称。")}</div>
           </div>`
        : H`<div class="empty">
             <div class="empty__art"><svg class="icon"><use href="#i-cloud"/></svg></div>
             <div class="empty__title">这里还空空的</div>
             <div class="empty__desc">把文件拖到窗口里，或点右上角「上传」。<br>相同内容只占一份空间（按 SHA-256 去重）。</div>
             <button class="btn btn--accent" type="button" data-act="upload">
               <svg class="icon icon--s"><use href="#i-upload"/></svg>上传第一个文件
             </button>
           </div>`;
      bodyEl.querySelector('[data-act="upload"]')?.addEventListener("click", () => fileInput.click());
      return;
    }

    bodyEl.innerHTML = state.view === "list" ? renderList() : renderGrid();
    bindItems();
    highlightFocus();
    renderMore();
  }

  function highlightFocus() {
    if (!state.focusId) return;
    const target = bodyEl.querySelector(`[data-id="${state.focusId}"]`);
    state.focusId = 0;
    if (!target) return;
    // 连续定位同一个节点时先清掉旧高亮再重加，让高亮动画重新触发
    bodyEl.querySelectorAll(".is-focus").forEach((el) => el.classList.remove("is-focus"));
    target.classList.add("is-focus");
    target.scrollIntoView({ block: "center", behavior: "smooth" });
    window.setTimeout(() => target.classList.remove("is-focus"), 3600);
  }

  function metaOf(item) {
    if (item.type === "folder") {
      const count = item.childCount ?? 0;
      return H`${t("{n} 项", { n: count })} · ${formatTime(item.updatedAt)}`;
    }
    return H`${formatBytes(item.size)} · ${formatTime(item.updatedAt)}`;
  }

  /**
   * 拖动移动用的属性：每个条目都是可拖源（data-drag-id），
   * 文件夹额外是投放目标（data-drop-folder / data-drop-name）。
   */
  function dragAttrs(item) {
    const base = ` data-drag-id="${item.id}"`;
    return item.type === "folder"
      ? `${base} data-drop-folder="${item.id}" data-drop-name="${escapeHtml(item.name)}"`
      : base;
  }

  function renderGrid() {
    return H`<div class="file-grid">
      ${state.items
        .map(
          (item, index) => H`
        <div class="tile ${state.selected.has(item.id) ? "is-selected" : ""} ${state.cursor === index ? "is-cursor" : ""}"
             data-id="${item.id}" data-type="${item.type}" data-index="${index}"${dragAttrs(item)} tabindex="0" role="button">
          <div class="tile__icon" data-kind="${(item.icon || "i-file").slice(2)}"><svg class="icon"><use href="#${item.icon || "i-file"}"/></svg></div>
          <div class="tile__name" title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</div>
          <div class="tile__meta">${escapeHtml(metaOf(item))}</div>
          <button class="tile__more" type="button" data-more="${item.id}" title="更多">
            <svg class="icon"><use href="#i-menu"/></svg>
          </button>
        </div>`
        )
        .join("")}
    </div>`;
  }

  function renderList() {
    const arrow = (key) =>
      state.sort === key
        ? H`<svg class="icon"><use href="#i-chevron"/></svg>`
        : H`<svg class="icon" style="opacity:0"><use href="#i-chevron"/></svg>`;
    return H`<div class="file-list">
      <div class="frow frow--head">
        <span></span><span></span>
        <button type="button" data-sort="name" class="${state.sort === "name" ? H`is-sorted ${state.order === "desc" ? "is-desc" : ""}` : ""}">${t("名称")}${arrow("name")}</button>
        <button type="button" data-sort="size" class="${state.sort === "size" ? H`is-sorted ${state.order === "desc" ? "is-desc" : ""}` : ""}">${t("大小")}${arrow("size")}</button>
        <button type="button" data-sort="updated" class="${state.sort === "updated" ? H`is-sorted ${state.order === "desc" ? "is-desc" : ""}` : ""}">${t("修改时间")}${arrow("updated")}</button>
        <span></span>
      </div>
      ${state.items
        .map(
          (item, index) => H`
        <div class="frow ${state.selected.has(item.id) ? "is-selected" : ""}"
             data-id="${item.id}" data-type="${item.type}" data-index="${index}"${dragAttrs(item)} tabindex="0" role="button">
          <span class="frow__check"><input type="checkbox" ${state.selected.has(item.id) ? "checked" : ""} tabindex="-1"></span>
          <span class="frow__icon" data-kind="${(item.icon || "i-file").slice(2)}"><svg class="icon"><use href="#${item.icon || "i-file"}"/></svg></span>
          <span class="frow__name">
            <span title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</span>
            ${item.path ? H`<span class="frow__path">${escapeHtml(item.path)}</span>` : ""}
          </span>
          <span class="frow__size">${item.type === "folder" ? t("{n} 项", { n: item.childCount ?? 0 }) : formatBytes(item.size)}</span>
          <span class="frow__time">${formatTime(item.updatedAt)}</span>
          <button class="frow__more" type="button" data-more="${item.id}" title="更多">
            <svg class="icon"><use href="#i-menu"/></svg>
          </button>
        </div>`
        )
        .join("")}
    </div>`;
  }

  function bindItems() {
    bodyEl.querySelectorAll("[data-id]").forEach((el) => {
      el.addEventListener("click", (event) => onItemClick(event, el));
      el.addEventListener("dblclick", () => {
        const item = findItem(Number(el.dataset.id));
        if (item) openItem(item);
      });
      el.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        const item = findItem(Number(el.dataset.id));
        if (!item) return;
        if (!state.selected.has(item.id)) {
          state.selected.clear();
          state.selected.add(item.id);
          updateSelectionStyles();
        }
        openItemMenu(event.clientX, event.clientY, item);
      });
    });

    bodyEl.querySelectorAll("[data-more]").forEach((btn) => {
      btn.addEventListener("click", (event) => {
        event.stopPropagation();
        const item = findItem(Number(btn.dataset.more));
        if (!item) return;
        if (!state.selected.has(item.id)) {
          state.selected.clear();
          state.selected.add(item.id);
          updateSelectionStyles();
        }
        const rect = btn.getBoundingClientRect();
        openItemMenu(rect.left, rect.bottom + 4, item);
      });
    });

    bodyEl.querySelectorAll("[data-sort]").forEach((btn) => {
      btn.addEventListener("click", () => toggleSort(btn.dataset.sort));
    });
  }

  function renderViewToggle() {
    root.querySelectorAll("[data-view]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.view === state.view);
    });
  }

  function renderSortLabel() {
    const label = root.querySelector("[data-sort-label]");
    const btn = root.querySelector('[data-act="sort"]');
    if (label) label.textContent = t(SORT_LABELS[state.sort] || "名称");
    if (btn) btn.classList.toggle("is-desc", state.order === "desc");
  }

  /* ------------------------------------------------------------------ */
  /* 选择                                                                */
  /* ------------------------------------------------------------------ */
  const findItem = (id) => state.items.find((item) => item.id === id);

  function onItemClick(event, el) {
    const id = Number(el.dataset.id);
    const index = Number(el.dataset.index);
    state.cursor = index;

    // 勾选框是「累加选择」的入口：点它只切换自己，不清空别的选择。
    // 单击行体仍是单选（触屏没有 ctrl，多选只能靠勾选框，这条别改回去）。
    const viaCheck = Boolean(event.target.closest?.(".frow__check"));

    if (!viaCheck && event.shiftKey && state.selected.size) {
      const anchor = state.items.findIndex((item) => state.selected.has(item.id));
      if (anchor >= 0) {
        const [from, to] = anchor < index ? [anchor, index] : [index, anchor];
        state.selected.clear();
        state.items.slice(from, to + 1).forEach((item) => state.selected.add(item.id));
      }
    } else if (viaCheck || event.ctrlKey || event.metaKey) {
      if (state.selected.has(id)) state.selected.delete(id);
      else state.selected.add(id);
    } else {
      state.selected.clear();
      state.selected.add(id);
    }
    updateSelectionStyles();
  }

  function updateSelectionStyles() {
    bodyEl.querySelectorAll("[data-id]").forEach((el) => {
      const id = Number(el.dataset.id);
      el.classList.toggle("is-selected", state.selected.has(id));
      const box = el.querySelector('input[type="checkbox"]');
      if (box) box.checked = state.selected.has(id);
      el.classList.toggle("is-cursor", Number(el.dataset.index) === state.cursor);
    });
    updateSelbar();
  }

  function updateSelbar() {
    const count = state.selected.size;
    selbar.classList.toggle("is-on", count > 0);
    selCount.textContent = String(count);
  }

  function selectedItems() {
    return state.items.filter((item) => state.selected.has(item.id));
  }

  /* ------------------------------------------------------------------ */
  /* 操作                                                                */
  /* ------------------------------------------------------------------ */
  async function openItem(item) {
    if (item.type === "folder") {
      state.parentId = item.id;
      state.searchMode = false;
      state.keyword = "";
      searchEl.value = "";
      await load();
      return;
    }
    // 文件一律进预览器；不支持的格式由查看器展示「暂不支持此格式」并提供下载
    openViewer(item, { onDownload: downloadItem });
  }

  function downloadItem(item) {
    if (item.type !== "file") {
      Toast.warn(t("文件夹暂不支持打包下载"));
      return;
    }
    const a = document.createElement("a");
    a.href = `/api/nodes/${item.id}/download`;
    a.download = item.name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  async function renameItem(item) {
    const value = await Dialog.prompt({
      title: t("重命名"),
      label: t("新名称"),
      value: item.name,
      confirmText: t("保存"),
      validate: (text) => {
        const name = text.trim();
        if (!name) return t("名称不能为空");
        if (name.length > 255) return t("名称过长（上限 255 字符）");
        if (/[\\/:*?"<>|]/.test(name)) return t('文件名不能包含 : * ? " < > | 或斜杠');
        if (name === item.name) return t("名称没有变化");
        return null;
      },
    });
    if (!value) return;
    try {
      await api.patch(`/api/nodes/${item.id}`, { name: value.trim() });
      Toast.success(t("已重命名"));
      await load({ keepScroll: true });
    } catch (err) {
      Toast.error(err.message);
    }
  }

  /** 真正执行移动：拖放和「移动到…」对话框共用这一段 */
  async function applyMove(items, target, { destName = "" } = {}) {
    if (!items.length) return;
    if (!state.searchMode && target === state.parentId) {
      Toast.info(t("已经在当前目录了"));
      return;
    }

    const result = await runTask({
      title: t("正在移动"),
      icon: "i-folder",
      items,
      run: (item) => api.post(`/api/nodes/${item.id}/move`, { parentId: target }),
    });

    if (result.failed) {
      Toast.error(t("{n} 项移动失败", { n: result.failed }));
    } else if (result.canceled) {
      Toast.info(t("已停止，成功移动 {n} 项", { n: result.done }));
    } else if (destName) {
      Toast.success(
        items.length > 1
          ? t("已把 {n} 项移到「{name}」", { n: items.length, name: destName })
          : t("已移到「{name}」", { name: destName })
      );
    } else {
      Toast.success(items.length > 1 ? t("已移动 {n} 项", { n: items.length }) : t("已移动"));
    }
    if (result.done) await load({ keepScroll: true });
  }

  async function moveItems(items) {
    if (!items.length) return;
    // 正在移动的文件夹不能当目标（含自身与子孙，后端也会拦），这里一次把它们全传进去：
    // 只传第一项的话，另外几个还会留在候选里，看着像「能移进自己」，也容易让人以为漏了文件
    const movingFolderIds = items.filter((item) => item.type === "folder").map((item) => item.id);
    const target = await pickFolder({
      title: items.length > 1 ? t("移动 {n} 项到", { n: items.length }) : t("移动到"),
      excludeIds: movingFolderIds,
    });
    if (target === undefined) return; // 取消；null 表示移到根目录
    await applyMove(items, target);
  }

  /** 拖动松手：把拖起来的那批（可能是多选）移进目标文件夹 */
  function onDropMove({ ids, targetId, targetName }) {
    const items = ids.map(findItem).filter(Boolean);
    if (!items.length) return;
    void applyMove(items, targetId, { destName: targetName });
  }

  async function deleteItems(items) {
    if (!items.length) return;
    const onlyFolders = items.every((item) => item.type === "folder");
    const trashOn = store.get().user?.settings?.trashEnabled !== false;
    const subject = items.length > 1
      ? t("「{name}」 等 {n} 项", { name: items[0].name, n: items.length })
      : t("「{name}」", { name: items[0].name });
    const subjectText = onlyFolders ? t("{subject}（含里面的全部内容）", { subject }) : subject;
    const ok = await Dialog.confirm({
      title: items.length > 1 ? t("删除 {n} 项", { n: items.length }) : t("删除文件"),
      message: trashOn
        ? t("{subject} 会被移到回收站，可以随时还原。", { subject: subjectText })
        : t("{subject} 会被永久删除，无法恢复（你已关闭回收站）。", { subject: subjectText }),
      confirmText: trashOn ? t("移到回收站") : t("永久删除"),
      danger: true,
    });
    if (!ok) return;
    try {
      for (const item of items) {
        await api.del(`/api/nodes/${item.id}`);
      }
      Toast.success(trashOn ? t("已移到回收站") : t("已永久删除"));
      await load({ keepScroll: true });
      await refreshUser();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  /** 原地复制：副本落在源所在目录，重名自动加序号；服务端复用 blob，只计逻辑字节 */
  async function copyItems(items) {
    if (!items.length) return;
    try {
      for (const item of items) {
        await api.post(`/api/nodes/${item.id}/copy`);
      }
      Toast.success(items.length > 1 ? t("已复制 {n} 项", { n: items.length }) : t("已复制"));
      await load({ keepScroll: true });
      await refreshUser();
    } catch (err) {
      Toast.error(err.message);
      await load({ keepScroll: true });
    }
  }

  /** 空白处右键：新建文件夹 / 上传 / 刷新 */
  function openBlankMenu(x, y) {
    const where = state.searchMode
      ? t("搜索结果")
      : (state.breadcrumb[state.breadcrumb.length - 1]?.id == null
          ? t(state.breadcrumb[state.breadcrumb.length - 1]?.name || "我的文件")
          : state.breadcrumb[state.breadcrumb.length - 1]?.name) || t("我的文件");
    openMenu({
      x,
      y,
      header: { name: where, meta: state.searchMode ? t("新建会放到根目录") : t("当前目录") },
      items: [
        { label: "新建文件夹", icon: "i-folder", onClick: createFolder },
        { sep: true },
        { label: "上传文件", icon: "i-upload", onClick: () => fileInput.click() },
        { label: "刷新", icon: "i-refresh", onClick: () => load({ keepScroll: true }) },
      ],
    });
  }

  function openItemMenu(x, y, item) {
    const multi = state.selected.size > 1;
    const items = multi
      ? [
          {
            label: t("下载 {n} 项", { n: state.selected.size }),
            icon: "i-download",
            onClick: () => selectedItems().filter((s) => s.type === "file").forEach(downloadItem),
          },
          {
            label: t("分享 {n} 项", { n: state.selected.size }),
            icon: "i-link",
            onClick: () => shareItems(selectedItems()),
          },
          { label: "移动到…", icon: "i-folder", onClick: () => moveItems(selectedItems()) },
          {
            label: t("复制 {n} 项", { n: state.selected.size }),
            icon: "i-copy",
            onClick: () => copyItems(selectedItems()),
          },
          { sep: true },
          { label: t("删除 {n} 项", { n: state.selected.size }), icon: "i-trash", danger: true, onClick: () => deleteItems(selectedItems()) },
        ]
      : [
          ...(item.type === "folder"
            ? [{ label: "打开", icon: "i-folder", onClick: () => openItem(item) }]
            : canPreview(item)
            ? [
                { label: "预览", icon: "i-image", onClick: () => openViewer(item, { onDownload: downloadItem }) },
                { label: "下载", icon: "i-download", onClick: () => downloadItem(item) },
              ]
            : [{ label: "下载", icon: "i-download", onClick: () => downloadItem(item) }]),
          { label: "分享链接", icon: "i-link", onClick: () => shareItem(item) },
          { sep: true },
          { label: "重命名", icon: "i-file", onClick: () => renameItem(item) },
          { label: "移动到…", icon: "i-share", onClick: () => moveItems([item]) },
          { label: "复制", icon: "i-copy", onClick: () => copyItems([item]) },
          ...(item.type === "folder"
            ? [{ label: t("协作共享…"), icon: "i-users", onClick: () => openCollabMembers(item) }]
            : []),
          ...(item.type === "file"
            ? [
                { label: t("协作权限…"), icon: "i-users", onClick: () => openFileCollab(item) },
                { label: t("历史版本"), icon: "i-refresh", onClick: () => openVersions(item) },
              ]
            : []),
          { sep: true },
          { label: "删除", icon: "i-trash", danger: true, onClick: () => deleteItems([item]) },
        ];
    openMenu({
      x,
      y,
      header: { name: multi ? t("{n} 个项目", { n: state.selected.size }) : item.name, meta: multi ? t("批量操作") : metaOf(item) },
      items,
    });
  }

  async function openVersions(item) {
    await Dialog.custom({
      title: t("历史版本"),
      confirmText: t("关闭"),
      showCancel: false,
      html: H`<div data-versions class="muted">${t("加载中…")}</div>`,
      onMount(el) {
        const box = el.querySelector("[data-versions]");
        async function paintVersions() {
          try {
            const data = await api.get(`/api/nodes/${item.id}/versions`);
            const rows = data.items || [];
            if (!rows.length) {
              box.textContent = t("这个文件还没有历史版本");
              return;
            }
            box.innerHTML = H`<div style="max-height:52vh;overflow:auto">
              ${rows
                .map(
                  (v) => H`<div style="display:flex;align-items:center;gap:8px;padding:8px 2px;border-bottom:1px solid var(--line)">
                    <div style="flex:1;min-width:0">
                      <div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(v.name)}">${escapeHtml(v.name)}</div>
                      <div class="muted" style="font-size:12px">${formatTime(v.createdAt)} · ${formatBytes(v.size || 0)}</div>
                    </div>
                    <a class="btn btn--subtle btn--sm" href="/api/nodes/${item.id}/versions/${v.id}/download" download>${t("下载")}</a>
                    <button class="btn btn--subtle btn--sm" type="button" data-diff="${v.id}">${t("与当前对比")}</button>
                    <button class="btn btn--accent btn--sm" type="button" data-restore="${v.id}">${t("恢复")}</button>
                  </div>`
                )
                .join("")}
            </div>`;
          } catch (err) {
            box.textContent = err?.message || t("加载失败");
          }
        }
        box.addEventListener("click", async (event) => {
          const diffBtn = event.target.closest("[data-diff]");
          if (diffBtn && !diffBtn.disabled) {
            diffBtn.disabled = true;
            try {
              const diff = await api.get(
                `/api/nodes/${item.id}/versions/diff?from=${diffBtn.dataset.diff}&to=current`
              );
              const text = diff.unified || "";
              await Dialog.alert({
                title: t("版本对比"),
                message: H`<div style="max-height:55vh;overflow:auto"><pre style="white-space:pre-wrap;word-break:break-word;margin:0;font-size:12px">${escapeHtml(
                  text || t("没有差异")
                )}</pre></div>${diff.truncated ? H`<div class="muted" style="margin-top:6px">${t("内容过多，diff 已截断")}</div>` : ""}`,
              });
            } catch (err) {
              Toast.error(err?.message || t("对比失败"));
            } finally {
              diffBtn.disabled = false;
            }
            return;
          }
          const btn = event.target.closest("[data-restore]");
          if (!btn || btn.disabled) return;
          btn.disabled = true;
          try {
            await api.post(`/api/nodes/${item.id}/versions/${btn.dataset.restore}/restore`, {});
            Toast.success(t("已恢复历史版本"));
            // Dialog.custom 的 showCancel:false 不渲染 cancel 按钮，点 ok 才是关闭
            el.querySelector('[data-act="ok"]')?.click();
            window.dispatchEvent(new CustomEvent("files:changed"));
          } catch (err) {
            Toast.error(err?.message || t("恢复历史版本失败"));
            btn.disabled = false;
          }
        });
        paintVersions();
      },
    });
  }

  async function openCollab() {
    let data;
    let fileData = { incoming: [], outgoing: [] };
    try {
      [data, fileData] = await Promise.all([
        api.get("/api/collab/folders"),
        api.get("/api/collab/files").catch(() => ({ incoming: [], outgoing: [] })),
      ]);
    } catch (err) {
      Toast.error(err?.message || t("加载失败"));
      return;
    }
    const incoming = data.incoming || [];
    const outgoing = data.outgoing || [];
    const incomingFiles = fileData.incoming || [];
    await Dialog.custom({
      title: t("协作文件夹"),
      confirmText: t("关闭"),
      showCancel: false,
      html: H`<div data-collab-list>
        <div class="muted" style="margin-bottom:6px">${t("共享给我的")}</div>
        ${
          incoming.length
            ? incoming
                .map(
                  (f) => H`<div style="display:flex;align-items:center;gap:8px;padding:8px 2px;border-bottom:1px solid var(--line)">
                    <div style="flex:1;min-width:0">
                      <div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(f.name)}</div>
                      <div class="muted" style="font-size:12px">${escapeHtml(f.owner?.displayName || f.owner?.username || "")} · ${f.permission === "write" ? t("可写") : t("只读")}</div>
                    </div>
                    <button class="btn btn--accent btn--sm" type="button" data-collab-open="${f.folderId}">${t("打开")}</button>
                  </div>`
                )
                .join("")
            : H`<div class="muted" style="padding:6px 2px 12px">${t("还没有协作文件夹")}</div>`
        }
        <div class="muted" style="margin:12px 0 6px">${t("共享给我的文件")}</div>
        ${
          incomingFiles.length
            ? incomingFiles
                .map(
                  (f) => H`<div style="display:flex;align-items:center;gap:8px;padding:8px 2px;border-bottom:1px solid var(--line)">
                    <div style="flex:1;min-width:0">
                      <div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(f.name)}</div>
                      <div class="muted" style="font-size:12px">${escapeHtml(f.owner?.displayName || f.owner?.username || "")} · ${f.permission === "write" ? t("可写") : t("只读")}</div>
                    </div>
                    <a class="btn btn--subtle btn--sm" href="/api/collab/nodes/${f.nodeId}/download" download>${t("下载")}</a>
                  </div>`
                )
                .join("")
            : H`<div class="muted" style="padding:6px 2px 12px">${t("还没有单文件协作")}</div>`
        }
        <div class="muted" style="margin:12px 0 6px">${t("我共享出去的")}</div>
        ${
          outgoing.length
            ? outgoing
                .map(
                  (f) => H`<div style="display:flex;align-items:center;gap:8px;padding:8px 2px;border-bottom:1px solid var(--line)">
                    <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(f.name)}</span>
                    <span class="muted" style="font-size:12px">${t("{n} 位成员", { n: f.memberCount || 0 })}</span>
                  </div>`
                )
                .join("")
            : H`<div class="muted" style="padding:6px 2px">${t("在文件夹右键菜单里选择「协作共享…」邀请成员")}</div>`
        }
      </div>`,
      onMount(el) {
        el.querySelectorAll("[data-collab-open]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const folderId = Number(btn.dataset.collabOpen);
            const item = incoming.find((f) => Number(f.folderId) === folderId);
            el.querySelector('[data-act="cancel"]')?.click();
            void openCollabBrowse(folderId, item?.permission || "read");
          });
        });
      },
    });
  }

  async function openCollabBrowse(folderId, permission) {
    await Dialog.custom({
      title: t("协作文件夹"),
      confirmText: t("关闭"),
      showCancel: false,
      html: H`<div data-cb-path class="muted" style="margin-bottom:8px"></div>
        <div data-cb-list class="muted">${t("加载中…")}</div>`,
      onMount(el) {
        let parentId = null;
        let canWrite = permission === "owner" || permission === "write";
        const pathEl = el.querySelector("[data-cb-path]");
        const listEl = el.querySelector("[data-cb-list]");
        async function loadDir(pid = null) {
          parentId = pid;
          listEl.innerHTML = H`<div class="muted">${t("加载中…")}</div>`;
          try {
            const params = new URLSearchParams();
            if (pid !== null) params.set("parentId", String(pid));
            const data = await api.get(`/api/collab/${folderId}/nodes?${params.toString()}`);
            canWrite = Boolean(data.folder?.canWrite);
            const crumbs = data.breadcrumb || [];
            pathEl.innerHTML = H`${crumbs
              .map(
                (c, index) =>
                  H`<button class="link-btn" type="button" data-cb-go="${c.id}">${escapeHtml(c.name)}</button>${index < crumbs.length - 1 ? " / " : ""}`
              )
              .join("")}
              ${canWrite ? H`<input type="file" data-cb-upload hidden><button class="btn btn--subtle btn--sm" type="button" data-cb-pick style="margin-left:8px">${t("上传")}</button>` : ""}`;
            const uploadInput = pathEl.querySelector("[data-cb-upload]");
            pathEl.querySelector("[data-cb-pick]")?.addEventListener("click", () => uploadInput?.click());
            uploadInput?.addEventListener("change", async () => {
              const file = uploadInput.files?.[0];
              if (!file) return;
              const q = new URLSearchParams({ name: file.name });
              if (pid !== null) q.set("parentId", String(pid));
              try {
                const resp = await fetch(`/api/collab/${folderId}/nodes/upload?${q.toString()}`, {
                  method: "POST",
                  credentials: "same-origin",
                  headers: { "x-file-mime": file.type || "" },
                  body: file,
                });
                if (!resp.ok) throw new Error((await resp.json().catch(() => ({}))).detail || t("上传失败"));
                Toast.success(t("上传成功"));
                await loadDir(pid);
              } catch (err) {
                Toast.error(err?.message || t("上传失败"));
              } finally {
                uploadInput.value = "";
              }
            });
            pathEl.querySelectorAll("[data-cb-go]").forEach((btn) => {
              btn.addEventListener("click", () => {
                const target = Number(btn.dataset.cbGo);
                void loadDir(target === Number(data.folder?.id) ? null : target);
              });
            });
            const items = data.items || [];
            if (!items.length) {
              listEl.innerHTML = H`<div class="muted" style="padding:8px 2px">${t("这里还空空的")}</div>`;
              return;
            }
            listEl.innerHTML = items
              .map((item) => {
                const isFolder = item.type === "folder";
                const action = isFolder
                  ? H`<button class="btn btn--subtle btn--sm" type="button" data-cb-dir="${item.id}">${t("打开")}</button>`
                  : H`<a class="btn btn--subtle btn--sm" href="/api/collab/${folderId}/nodes/${item.id}/download" download>${t("下载")}</a>`;
                return H`<div style="display:flex;align-items:center;gap:8px;padding:7px 2px;border-bottom:1px solid var(--line)">
                  <svg class="icon icon--s"><use href="#${item.icon || (isFolder ? "i-folder" : "i-file")}"/></svg>
                  <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(item.name)}</span>
                  <span class="muted" style="font-size:12px">${isFolder ? t("{n} 项", { n: item.childCount ?? 0 }) : formatBytes(item.size || 0)}</span>
                  ${action}
                </div>`;
              })
              .join("");
            listEl.querySelectorAll("[data-cb-dir]").forEach((btn) => {
              btn.addEventListener("click", () => void loadDir(Number(btn.dataset.cbDir)));
            });
          } catch (err) {
            listEl.innerHTML = H`<div class="muted">${escapeHtml(err?.message || t("加载失败"))}</div>`;
          }
        }
        void loadDir(null);
      },
    });
  }

  async function openCollabMembers(folder) {
    await Dialog.custom({
      title: t("协作共享"),
      confirmText: t("关闭"),
      showCancel: false,
      html: H`<div data-cm-body class="muted">${t("加载中…")}</div>`,
      onMount(el) {
        const box = el.querySelector("[data-cm-body]");
        async function paint() {
          try {
            const data = await api.get(`/api/collab/${folder.id}/members`);
            box.innerHTML = H`<div class="row" style="gap:6px;margin-bottom:10px;flex-wrap:wrap">
                <span class="textbox" style="flex:1;min-width:140px"><input data-cm-user placeholder="${t("用户名或邮箱")}" maxlength="254"></span>
                <select data-cm-perm class="selectbox" style="width:auto"><option value="read">${t("只读")}</option><option value="write">${t("可写")}</option></select>
                <button class="btn btn--accent btn--sm" type="button" data-cm-add>${t("邀请成员")}</button>
              </div>
              <div class="muted" style="font-size:12px;margin-bottom:6px">${escapeHtml(data.owner?.displayName || data.owner?.username || "")} · ${t("所有者")}</div>
              ${(data.members || [])
                .map(
                  (m) => H`<div style="display:flex;align-items:center;gap:8px;padding:6px 2px;border-bottom:1px solid var(--line)">
                    <span style="flex:1">${escapeHtml(m.user?.displayName || m.user?.username || "")} <span class="muted">@${escapeHtml(m.user?.username || "")}</span></span>
                    <span class="muted" style="font-size:12px">${m.permission === "write" ? t("可写") : t("只读")}</span>
                    <button class="btn btn--subtle btn--sm" type="button" data-cm-remove="${m.userId}">${t("移除")}</button>
                  </div>`
                )
                .join("") || H`<div class="muted" style="padding:6px 2px">${t("还没有协作成员")}</div>`}`;
          } catch (err) {
            box.innerHTML = H`<div class="muted">${escapeHtml(err?.message || t("加载失败"))}</div>`;
            return;
          }
          box.querySelector("[data-cm-add]")?.addEventListener("click", async () => {
            const username = box.querySelector("[data-cm-user]")?.value.trim();
            const perm = box.querySelector("[data-cm-perm]")?.value || "read";
            if (!username) {
              Toast.error(t("请输入用户名或邮箱"));
              return;
            }
            try {
              await api.post(`/api/collab/${folder.id}/members`, { username, permission: perm });
              Toast.success(t("已邀请"));
              await paint();
            } catch (err) {
              Toast.error(err?.message || t("邀请失败"));
            }
          });
          box.querySelectorAll("[data-cm-remove]").forEach((btn) => {
            btn.addEventListener("click", async () => {
              try {
                await api.del(`/api/collab/${folder.id}/members/${btn.dataset.cmRemove}`);
                Toast.success(t("已移除"));
                await paint();
              } catch (err) {
                Toast.error(err?.message || t("移除失败"));
              }
            });
          });
        }
        void paint();
      },
    });
  }

  async function openFileCollab(item) {
    await Dialog.custom({
      title: t("文件协作"),
      confirmText: t("关闭"),
      showCancel: false,
      html: H`<div data-fp-body class="muted">${t("加载中…")}</div>`,
      onMount(el) {
        const box = el.querySelector("[data-fp-body]");
        async function paint() {
          try {
            const data = await api.get(`/api/collab/nodes/${item.id}/permissions`);
            box.innerHTML = H`<div class="row" style="gap:6px;margin-bottom:10px;flex-wrap:wrap">
                <span class="textbox" style="flex:1;min-width:140px"><input data-fp-user placeholder="${t("用户名或邮箱")}" maxlength="254"></span>
                <select data-fp-perm class="selectbox" style="width:auto"><option value="read">${t("只读")}</option><option value="write">${t("可写")}</option></select>
                <button class="btn btn--accent btn--sm" type="button" data-fp-add>${t("授权")}</button>
              </div>
              <div class="muted" style="font-size:12px;margin-bottom:6px">${escapeHtml(data.owner?.displayName || data.owner?.username || "")} · ${t("所有者")}</div>
              ${(data.members || [])
                .map(
                  (m) => H`<div style="display:flex;align-items:center;gap:8px;padding:6px 2px;border-bottom:1px solid var(--line)">
                    <span style="flex:1">${escapeHtml(m.user?.displayName || m.user?.username || "")} <span class="muted">@${escapeHtml(m.user?.username || "")}</span></span>
                    <span class="muted" style="font-size:12px">${m.permission === "write" ? t("可写") : t("只读")}</span>
                    <button class="btn btn--subtle btn--sm" type="button" data-fp-remove="${m.userId}">${t("移除")}</button>
                  </div>`
                )
                .join("") || H`<div class="muted" style="padding:6px 2px">${t("还没有单文件协作")}</div>`}`;
          } catch (err) {
            box.innerHTML = H`<div class="muted">${escapeHtml(err?.message || t("加载失败"))}</div>`;
            return;
          }
          box.querySelector("[data-fp-add]")?.addEventListener("click", async () => {
            const username = box.querySelector("[data-fp-user]")?.value.trim();
            const permission = box.querySelector("[data-fp-perm]")?.value || "read";
            if (!username) {
              Toast.error(t("请输入用户名或邮箱"));
              return;
            }
            try {
              await api.post(`/api/collab/nodes/${item.id}/permissions`, { username, permission });
              Toast.success(t("已邀请"));
              await paint();
            } catch (err) {
              Toast.error(err?.message || t("邀请失败"));
            }
          });
          box.querySelectorAll("[data-fp-remove]").forEach((btn) => {
            btn.addEventListener("click", async () => {
              try {
                await api.del(`/api/collab/nodes/${item.id}/permissions/${btn.dataset.fpRemove}`);
                Toast.success(t("已移除"));
                await paint();
              } catch (err) {
                Toast.error(err?.message || t("移除失败"));
              }
            });
          });
        }
        void paint();
      },
    });
  }

  async function createFolder() {
    const name = await Dialog.prompt({
      title: "新建文件夹",
      label: t("文件夹名称"),
      placeholder: "例如：2026 秋招资料",
      confirmText: "创建",
      validate: (text) => {
        const value = text.trim();
        if (!value) return t("请填写名称");
        if (value.length > 255) return t("名称过长");
        if (/[\\/:*?"<>|]/.test(value)) return t('文件名不能包含 : * ? " < > | 或斜杠');
        return null;
      },
    });
    if (!name) return;
    try {
      await api.post("/api/nodes/folder", { parentId: state.searchMode ? null : state.parentId, name: name.trim() });
      Toast.success("文件夹已创建");
      if (state.searchMode) {
        state.searchMode = false;
        state.keyword = "";
        searchEl.value = "";
      }
      await load({ keepScroll: true });
    } catch (err) {
      Toast.error(err.message);
    }
  }

  /* ------------------------------------------------------------------ */
  /* 上传                                                                */
  /* ------------------------------------------------------------------ */
  /** 上传队列是全局单例（ui/upload-queue.js）：切页、进设置都不影响后台继续传 */
  function uploadFiles(fileList, targetParent = state.parentId) {
    if (state.searchMode) {
      state.searchMode = false;
      state.keyword = "";
      searchEl.value = "";
    }
    enqueueUploadsQueue([...fileList].map((file) => ({ file, parentId: targetParent })));
  }

  function enqueueUploads(entries) {
    if (state.searchMode) {
      state.searchMode = false;
      state.keyword = "";
      searchEl.value = "";
    }
    enqueueUploadsQueue(entries);
  }

  /* ------------------------------------------------------------------ */
  /* 拖入文件 / 文件夹                                                    */
  /* ------------------------------------------------------------------ */
  /* 展开与建目录都在 ui/drop-tree.js（和快传取件码共用同一套行为） */

  /** 拖拽入口：平铺文件直接传，带目录的先建结构再按目标目录上传 */
  let dropBusy = false;
  async function uploadDropped(dataTransfer) {
    // 同一次拖拽被处理两遍（重复事件 / 手抖拖两次）会把目录和文件各建一份，这里闸住
    if (dropBusy) {
      Toast.info("上一批还在整理，稍等一下再拖进来");
      return;
    }
    dropBusy = true;
    try {
      await handleDropped(dataTransfer);
    } finally {
      dropBusy = false;
    }
  }

  async function handleDropped(dataTransfer) {
    let collected;
    try {
      collected = await collectDropped(dataTransfer);
    } catch {
      collected = {
        files: [...(dataTransfer.files || [])].map((file) => ({ file, relPath: "" })),
        dirs: [],
        truncated: false,
      };
    }

    const files = collected.files.filter((item) => item.file);
    if (!files.length && !collected.dirs.length) {
      Toast.warn(t("没有可上传的文件"));
      return;
    }
    if (collected.truncated) {
      Toast.warn(t("一次最多处理 {n} 个文件，超出的部分已忽略", { n: DROP_MAX_FILES }));
    }

    const rootParent = state.parentId;
    const nested = files.some((item) => item.relPath.includes("/")) || collected.dirs.length > 0;
    if (!nested) {
      enqueueUploads(files.map((item) => ({ file: item.file, parentId: rootParent })));
      return;
    }

    if (collected.dirs.length) {
      Toast.info(t("正在创建 {n} 个文件夹…", { n: collected.dirs.length }));
    }
    let ensure;
    try {
      ensure = await ensureDropTree(collected.dirs, rootParent);
    } catch (err) {
      Toast.error(t("文件夹创建失败：{msg}", { msg: err.message || t("请稍后重试") }));
      return;
    }

    const prepared = [];
    for (const item of files) {
      const dir = dirOf(item.relPath);
      prepared.push({ file: item.file, parentId: dir ? await ensure(dir) : rootParent });
    }
    if (!prepared.length) {
      Toast.success(t("已创建 {n} 个文件夹", { n: collected.dirs.length }));
      await load({ keepScroll: true });
      return;
    }
    enqueueUploads(prepared);
  }

  /* ------------------------------------------------------------------ */
  /* 排序 / 视图                                                         */
  /* ------------------------------------------------------------------ */
  function toggleSort(key) {
    if (state.sort === key) {
      state.order = state.order === "asc" ? "desc" : "asc";
    } else {
      state.sort = key;
      state.order = key === "name" ? "asc" : "desc";
    }
    load({ keepScroll: true });
  }

  function openSortMenu(anchor) {
    openMenu({
      anchor,
      align: "end",
      items: Object.entries(SORT_LABELS)
        .filter(([key]) => key !== "created")
        .map(([key, label]) => ({
          label: H`${label}${state.sort === key ? (state.order === "asc" ? " ↑" : " ↓") : ""}`,
          icon: state.sort === key ? "i-check" : undefined,
          onClick: () => toggleSort(key),
        })),
    });
  }

  /* ------------------------------------------------------------------ */
  /* 事件绑定                                                            */
  /* ------------------------------------------------------------------ */
  root.querySelector('[data-act="new-folder"]').addEventListener("click", createFolder);
  root.querySelector('[data-act="collab"]').addEventListener("click", () => void openCollab());
  root.querySelector('[data-act="refresh"]').addEventListener("click", () => load({ keepScroll: true }));
  root.querySelectorAll('[data-act="upload"]').forEach((btn) =>
    btn.addEventListener("click", () => fileInput.click())
  );
  fileInput.addEventListener("change", () => {
    uploadFiles(fileInput.files);
    fileInput.value = "";
  });

  root.querySelector('[data-act="sort"]').addEventListener("click", (event) =>
    openSortMenu(event.currentTarget)
  );

  root.querySelectorAll("[data-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.view = btn.dataset.view;
      renderViewToggle();
      render();
      api.patch("/api/me/settings", { viewMode: state.view }).catch(() => {});
      const user = store.get().user;
      if (user?.settings) user.settings.viewMode = state.view;
    });
  });

  root.querySelector('[data-act="sel-clear"]').addEventListener("click", () => {
    state.selected.clear();
    updateSelectionStyles();
  });
  root.querySelector('[data-act="sel-delete"]').addEventListener("click", () => deleteItems(selectedItems()));
  root.querySelector('[data-act="sel-move"]').addEventListener("click", () => moveItems(selectedItems()));
  root.querySelector('[data-act="sel-copy"]').addEventListener("click", () => copyItems(selectedItems()));
  root.querySelector('[data-act="sel-download"]').addEventListener("click", () =>
    selectedItems().filter((item) => item.type === "file").forEach(downloadItem)
  );
  root.querySelector('[data-act="sel-share"]').addEventListener("click", () => shareItems(selectedItems()));

  // 搜索（防抖）
  let searchTimer = 0;
  searchEl.addEventListener("input", () => {
    window.clearTimeout(searchTimer);
    searchTimer = window.setTimeout(() => {
      const keyword = searchEl.value.trim();
      if (!keyword) {
        if (state.searchMode) {
          state.searchMode = false;
          state.keyword = "";
          load();
        }
        return;
      }
      state.searchMode = true;
      state.keyword = keyword;
      load();
    }, 260);
  });
  searchEl.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      searchEl.value = "";
      searchEl.dispatchEvent(new Event("input"));
    }
  });

  // 点击空白处取消选择
  bodyEl.addEventListener("mousedown", (event) => {
    if (event.target === bodyEl || event.target.classList.contains("file-grid") || event.target.classList.contains("file-list")) {
      state.selected.clear();
      updateSelectionStyles();
    }
  });

  // 空白处右键：新建文件夹等（点在文件/按钮上时交给各自的菜单）
  bodyEl.addEventListener("contextmenu", (event) => {
    if (event.target.closest("[data-id], [data-more], button, a, input, label")) return;
    event.preventDefault();
    openBlankMenu(event.clientX, event.clientY);
  });

  // 拖拽上传
  let dragDepth = 0;
  const hasFiles = (event) => [...(event.dataTransfer?.types || [])].includes("Files");
  root.addEventListener(
    "dragenter",
    (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      dragDepth += 1;
      dropMask.classList.add("is-on");
    },
    on
  );
  root.addEventListener(
    "dragover",
    (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    },
    on
  );
  root.addEventListener(
    "dragleave",
    (event) => {
      if (!hasFiles(event)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) dropMask.classList.remove("is-on");
    },
    on
  );
  root.addEventListener(
    "drop",
    (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      dragDepth = 0;
      dropMask.classList.remove("is-on");
      uploadDropped(event.dataTransfer);
    },
    on
  );

  // 拖动移动：拖到别的文件夹上松手（鼠标直接拖；触屏长按 280ms 再拖）
  enableDragMove({
    root,
    scroller: bodyEl,
    signal: view.signal,
    getIds: (el) => {
      const id = Number(el.dataset.dragId);
      // 拖的这项目前在多选里 → 把整批带走；不在多选里 → 只拖它自己
      if (state.selected.has(id) && state.selected.size > 1) return [...state.selected];
      return [id];
    },
    // 目标是「当前所在目录」→ 不画高亮也不发请求
    isNoop: (id) => !state.searchMode && id === state.parentId,
    onDrop: onDropMove,
  });

  // 键盘
  const onKey = (event) => {
    if (view.signal.aborted || !document.body.contains(root)) return;
    // #view-root 常驻、切换视图只是清空 innerHTML，登出后这套 handler 还挂在 document 上：
    // 只判 root 是否在 DOM 里没用，得看这一次渲染的节点还在不在，
    // 否则「退出登录后按 Delete 还会弹出删除确认，点确认提示未登录」
    if (!bodyEl.isConnected) return;
    const tag = document.activeElement?.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA") return;

    if (event.key === "Escape") {
      state.selected.clear();
      updateSelectionStyles();
      return;
    }
    if ((event.key === "Delete" || event.key === "Backspace") && state.selected.size) {
      event.preventDefault();
      deleteItems(selectedItems());
      return;
    }
    if (event.key === "F2" && state.selected.size === 1) {
      event.preventDefault();
      const [item] = selectedItems();
      if (item) renameItem(item);
      return;
    }
    if (event.key === "Backspace" && !state.searchMode && state.parentId !== null) {
      state.parentId = state.breadcrumb[state.breadcrumb.length - 2]?.id ?? null;
      load();
      return;
    }
    if (event.key === "a" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      state.items.forEach((item) => state.selected.add(item.id));
      updateSelectionStyles();
    }
  };
  document.addEventListener("keydown", onKey, on);

  load();
}
