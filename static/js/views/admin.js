/**
 * 管理后台：概览 / 用户管理 / 审计日志 / 系统设置
 *
 * 只有 role === 1 的用户能进入（路由层已拦截，后端也会二次校验）。
 */
import { api, escapeHtml, formatBytes, formatTime, percent } from "../api.js";
import { H, setLang, t } from "../i18n.js";
import { store } from "../store.js";
import { avatarMarkup } from "../ui/avatar.js";
import { prepareAvatarFile } from "../ui/avatar-upload.js";
import { openAdminProfileDialog } from "../ui/admin-profile-dialog.js";
import { renderAdminAppearance } from "../ui/admin-appearance.js";
import { absTime } from "../ui/ban.js";
import { Dialog } from "../ui/dialog.js";
import { openMenu } from "../ui/menu.js";
import { copyText } from "../ui/share.js";
import { refreshNoticeBadge } from "../ui/notice.js";
import { bindScrollFade } from "../ui/scroll-fade.js";
import { Toast } from "../ui/toast.js";
import { passwordProblem } from "../password.js";
import { checkForUpdates, updateResultHtml, applyResultHtml } from "../ui/update.js";
import { ACCENT_PRESETS, applyAppearance, FONT_SCALES, THEMES, WALLPAPERS } from "../theme.js";

/** 审计动作的字典 key 带「审计动作:」前缀（避免和按钮文案撞义）。
 * 中文界面下 t() 查不到就原样返回 key，这里把前缀去掉，界面上不出现 key 本身。 */
function actionText(label) {
  const key = `审计动作:${label}`;
  const text = t(key);
  return text === key ? label : text;
}

/** 当前登录的后台管理员（独立管理员账号） */
function adminInfo() {
  return (store.get().admin && store.get().admin.admin) || {};
}
function currentAdmin() {
  return adminInfo().id ? adminInfo() : store.get().user || {};
}
function isSuperAdmin() {
  const admin = adminInfo();
  if (admin.id) return Boolean(admin.isSuper);
  return Boolean(store.get().user?.isSuper);
}
function adminCan(key) {
  const admin = adminInfo();
  if (!admin.id) return true;
  if (admin.isSuper) return true;
  return Boolean((admin.permissions || {})[key]);
}

const TABS = [
  { id: "overview", label: "概览", icon: "i-chart", perm: "overview.view" },
  { id: "users", label: "用户", icon: "i-user", perm: "users.view" },
  { id: "audit", label: "审核", icon: "i-shield", perm: "audit.view" },
  { id: "feedback", label: "意见反馈", icon: "i-mail", perm: "feedback.view" },
  { id: "quota", label: "扩容申请", icon: "i-database", perm: "audit.quota_requests" },
  { id: "tasks", label: "任务中心", icon: "i-star", perm: "tasks.view" },
  { id: "logs", label: "审计日志", icon: "i-clock", perm: "logs.view" },
  { id: "storage", label: "存储", icon: "i-database", perm: "storage.view" },
  { id: "mail", label: "邮箱服务", icon: "i-mail", superOnly: true },
  { id: "oauth", label: "第三方登录", icon: "i-key", superOnly: true },
  { id: "settings", label: "系统设置", icon: "i-settings", perm: "settings.site" },
  { id: "personal", label: "个人设置", icon: "i-user" },
  { id: "admins", label: "管理员", icon: "i-users", superOnly: true },
];

/** 旧深链/通知仍指向 reports/chat/appeals；统一收口到「审核」+ 子页签。 */
const TAB_ALIAS = {
  reports: { tab: "audit", section: "reports" },
  chat: { tab: "audit", section: "chat" },
  appeals: { tab: "audit", section: "appeals" },
  ai: { tab: "audit", section: "ai" },
};

/** 「审核」分组内部的子页签 */
const AUDIT_TABS = [
  { id: "reports", label: "举报审核", icon: "i-alert" },
  { id: "chat", label: "聊天举报", icon: "i-chat" },
  { id: "appeals", label: "申诉审核", icon: "i-shield" },
  { id: "ai", label: "AI 审核", icon: "i-spark" },
];

/** 任务中心子视图：支持 #/admin/tasks/submissions 与 ?view=submissions 深链 */
function adminTaskViewFromHash() {
  const raw = location.hash.replace(/^#\/?/, "");
  const [path, query = ""] = raw.split("?");
  const parts = path.split("/");
  if (parts[0] === "admin" && parts[1] === "tasks") {
    if (parts[2] === "submissions") return "submissions";
    if (new URLSearchParams(query).get("view") === "submissions") return "submissions";
  }
  return "list";
}

const PAGE_SIZE = 20;
const LOG_PAGE_SIZE = 30;
const GB = 1024 ** 3;
const MB = 1024 ** 2;

/** 系统设置页的二级分组：顶部标签只显示当前组的卡片（CSS 按 data-card 显隐） */
const SETTINGS_GROUPS = [
  { id: "site", label: "站点", icon: "i-cloud" },
  { id: "feature", label: "功能", icon: "i-bolt" },
  { id: "system", label: "系统", icon: "i-settings" },
];

const loading = () => H`<div class="admin-loading"><span class="spinner"></span></div>`;

const errorBlock = (msg) => H`
  <div class="empty">
    <div class="empty__art"><svg class="icon"><use href="#i-alert"/></svg></div>
    <div class="empty__title">加载失败</div>
    <div class="empty__desc">${escapeHtml(msg)}</div>
  </div>`;

function statCard(icon, label, value, sub) {
  return H`
    <div class="stat-card">
      <div class="stat-card__label"><svg class="icon"><use href="#${icon}"/></svg>${label}</div>
      <div class="stat-card__value">${value}</div>
      <div class="stat-card__sub">${sub || ""}</div>
    </div>`;
}

/** 数据库状态文案：dbMode=fallback 表示主库不可用，本地 SQLite 接管中 */
function dbLabel(database, dbMode) {
  if (dbMode === "fallback") {
    return database === "mysql" ? t("MySQL·降级中(SQLite接管)") : t("SQLite(容灾)");
  }
  return database === "mysql" ? "MySQL" : "SQLite";
}

function pagerHtml(page, total, pageSize) {
  const pages = Math.max(1, Math.ceil(total / pageSize));
  return H`
    <button type="button" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>上一页</button>
    <span>${t("第 {page} / {pages} 页 · 共 {total} 条", { page, pages, total })}</span>
    <button type="button" data-page="${page + 1}" ${page >= pages ? "disabled" : ""}>下一页</button>`;
}

/** 把审计 detail 压成一行摘要 */
function detailLine(raw) {
  if (!raw) return "";
  try {
    const data = JSON.parse(raw);
    if (data && typeof data === "object" && !Array.isArray(data)) {
      return Object.entries(data)
        .slice(0, 4)
        .map(([k, v]) => H`${k}=${typeof v === "object" ? JSON.stringify(v) : v}`)
        .join(" · ");
    }
    return String(data);
  } catch {
    return String(raw);
  }
}

/* ------------------------------------------------------------------ */
/* 数据库卡片：主库 / 次库选择、容灾状态、刷新配置、手动重连            */
/* ------------------------------------------------------------------ */
const DB_KIND_LABEL = { mysql: "MySQL", sqlite: "SQLite" };

function dbKind(kind) {
  return DB_KIND_LABEL[kind] || kind || "—";
}

/** 下拉里的数据库类型：MySQL 没配连接信息时不能选 */
function dbKindOptions(roles, kind) {
  return ["mysql", "sqlite"]
    .map((value) => {
      const off = value === "mysql" && !roles.mysqlConfigured ? " disabled" : "";
      const picked = kind === value ? " selected" : "";
      return H`<option value="${value}"${picked}${off}>${dbKind(value)}</option>`;
    })
    .join("");
}

function dbSecondaryOptions(roles, kind) {
  return [
    ["none", t("不使用")],
    ["mysql", "MySQL"],
    ["sqlite", "SQLite"],
  ]
    .map(([value, label]) => {
      const unconfigured = value === "mysql" && !roles.mysqlConfigured ? ' data-unconfigured="1"' : "";
      const off = unconfigured ? " disabled" : "";
      const picked = kind === value ? " selected" : "";
      return H`<option value="${value}"${picked}${off}${unconfigured}>${label}</option>`;
    })
    .join("");
}

function dbCardMarkup(db) {
  const head = `<div class="settings-card__head"><svg class="icon icon--s"><use href="#i-database"/></svg>${t("数据库")}</div>`;
  if (!db) {
    return H`<section class="settings-card" data-card="db">${head}
      <div class="admin-hint">数据库状态读取失败，点右上角刷新按钮重试</div>
    </section>`;
  }

  const p = db.primary || {};
  const f = db.fallback || {};
  const w = db.watchdog || {};
  const roles = db.roles || { primary: "sqlite", secondary: "none", mysqlConfigured: false };
  const active = db.active || { role: db.mode || "primary", kind: roles.primary };
  const reach = p.reachable
    ? H`<span class="db-state is-ok">可达</span><small>${p.latencyMs} ms</small>`
    : H`<span class="db-state is-bad">不可达</span><small>${t("超时 {s}s", { s: p.connectTimeout })}</small>`;
  const fallbackState = f.enabled
    ? `${t(f.mirrored ? "可信副本" : "尚未镜像过主库")}${f.dirty ? t(" · 有未回迁数据") : ""}`
    : t("未设置");
  const switched = db.switchedAt
    ? H`${formatTime(db.switchedAt)}${db.switchReason ? H` · ${escapeHtml(db.switchReason)}` : ""}`
    : t("进程启动后没有切换过");
  const held = w.held ? H`<span class="chip">已暂停自动回切</span>` : "";
  const activeChip = `${t(active.role === "fallback" ? "次库" : "主库")} · ${dbKind(active.kind)}`;
  const primarySqlite = roles.primary === "sqlite";
  // 换库/重连会整库迁移，只有超管能操作（后端同样校验）
  const canEdit = Boolean((store.get().user || {}).isSuper);
  const lock = canEdit ? "" : " disabled";

  return H`<section class="settings-card" data-card="db" data-role-primary="${roles.primary}" data-role-secondary="${roles.secondary}">${head}
    ${canEdit ? "" : H`<div class="admin-hint">${t("只有超级管理员能切换主库 / 次库或重连数据库；你可以查看当前状态。")}</div>`}
    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">当前服务库
          <span class="chip ${active.role === "fallback" ? "chip--warn" : "chip--accent"}">${escapeHtml(activeChip)}</span>
          ${held}
        </div>
        <div class="setting-row__desc">${t("最近切换：{when}", { when: switched })}</div>
      </div>
    </div>

    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">主库</div>
        <div class="setting-row__desc">${
          primarySqlite
            ? t("现在用本机的 SQLite 文件，单机部署够用；换成 MySQL 会把当前数据整体复制过去")
            : t("现在用 MySQL；换成 SQLite 会把当前数据复制到本机文件，之后不依赖数据库服务")
        }</div>
      </div>
      <span class="selectbox">
        <select data-db-role="primary"${lock}>${dbKindOptions(roles, roles.primary)}</select>
        <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
      </span>
    </div>

    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">次库</div>
        <div class="setting-row__desc">${
          f.enabled
            ? t("主库连不上时自动接管，平时定期把主库数据复制过来；恢复后先回迁再切回")
            : t("选「不使用」就只跑主库，没有容灾与自动回切")
        }</div>
      </div>
      <span class="selectbox">
        <select data-db-role="secondary"${lock}>${dbSecondaryOptions(roles, roles.secondary)}</select>
        <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
      </span>
    </div>

    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">${t("保存主库 / 次库")}${roles.source === "admin" ? H`<span class="chip">${t("已保存")}</span>` : ""}</div>
        <div class="setting-row__desc">${
          roles.mysqlConfigured
            ? t("换主库时会把当前库的数据整体复制到新库，旧库原样保留；目标库连不上会直接报错并保持现状")
            : t("还没配置 MySQL 连接信息（.env 的 DATABASE_URL 或 DB_HOST / DB_USER / DB_PASSWORD / DB_NAME），暂时只能选 SQLite")
        }</div>
      </div>
      <button class="btn btn--accent" type="button" data-db-act="roles"${lock}>保存并切换</button>
    </div>

    <div class="admin-facts">
      <div class="is-wide"><span>主库</span><b class="mono" title="${escapeHtml(p.url || "")}">${escapeHtml(p.path || p.url || "—")}</b></div>
      <div><span>探活</span>${reach}</div>
      <div><span>次库状态</span><b>${fallbackState}</b></div>
      <div class="is-wide"><span>次库</span><b class="mono" title="${escapeHtml(f.url || f.path || "—")}">${escapeHtml(f.enabled ? f.path || f.url : "—")}</b>${
        f.kind === "sqlite" ? H`<small>${formatBytes(f.bytes || 0)}</small>` : ""
      }</div>
      <div><span>自动容灾</span><b>${t(f.enabled ? "已开启" : "已关闭")}</b><small>${
        w.probeInterval > 0 ? t("探测 {s}s", { s: w.probeInterval }) : t("不自动探测")
      } · ${w.mirrorInterval > 0 ? t("镜像 {s}s", { s: w.mirrorInterval }) : t("不周期镜像")}</small></div>
      <div><span>看门狗</span><b>${t(w.running ? "运行中" : "未运行")}</b><small>${
        w.lastMirrorAt ? t("上次镜像 {when}", { when: formatTime(w.lastMirrorAt) }) : t("还没镜像过")
      }</small></div>
    </div>

    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">刷新配置</div>
        <div class="setting-row__desc">${t("重读 <code>.env</code> 里的数据库与容灾参数，重建连接池并重新探活，不用重启服务")}</div>
      </div>
      <button class="btn" type="button" data-db-act="refresh"${lock}>刷新配置</button>
    </div>

    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">重新连接主库</div>
        <div class="setting-row__desc">${t(
          "丢弃旧连接池重新握手；当前跑在次库时会先把本地数据回迁到主库，成功才切回"
        )}</div>
      </div>
      <button class="btn" type="button" data-db-act="primary"${lock}>${t(
        roles.primary === "mysql" ? "重新连接 MySQL" : "重新连接主库"
      )}</button>
    </div>

    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">切到次库</div>
        <div class="setting-row__desc">${
          f.enabled
            ? t("切过去之前会先镜像一份最新副本；切过来会暂停自动回切，直到你点上面的按钮")
            : t("还没有设置次库，先在上面选一个类型再切")
        }</div>
      </div>
      <button class="btn btn--subtle" type="button" data-db-act="fallback" ${f.enabled && canEdit ? "" : "disabled"}>切到次库</button>
    </div>

    <p class="admin-hint">连接串只显示到库名，密码在服务端已脱敏；换库、手动切换与刷新都会记进审计日志。</p>
  </section>`;
}

/* ------------------------------------------------------------------ */
/* 网易云卡片：扫码登录（Cookie 只留在服务端）                        */
/* ------------------------------------------------------------------ */
function neteaseCardMarkup(account) {
  const head = `<div class="settings-card__head"><svg class="icon icon--s"><use href="#i-music"/></svg>${t("网易云歌词")}</div>`;
  if (account?.loading) {
    return H`<section class="settings-card" data-card="netease">${head}
      <div class="admin-hint">${t("正在读取网易云状态…")}</div>
    </section>`;
  }
  if (!account) {
    return H`<section class="settings-card" data-card="netease">${head}
      <div class="admin-hint">${t("网易云状态读取失败，点右上角刷新按钮重试")}</div>
    </section>`;
  }

  const connected = !!account.connected;
  // 已登录且 Cookie 没报错时不再展示扫码入口；退出登录或失效后才重新出现
  const needsLogin = !connected || Boolean(account.error);
  const chip = connected
    ? H`<span class="chip chip--accent">${t("已连接")}</span>`
    : H`<span class="chip">${t("未连接")}</span>`;

  const sourceText =
    account.source === "admin"
      ? account.updatedAt
        ? t("Cookie 已由后台保存（服务端加密），{when}更新", {
            when: formatTime(account.updatedAt),
          })
        : t("Cookie 已由后台保存（服务端加密）")
      : account.source === "env"
        ? t("正在使用配置文件 .env 里的 NETEASE_COOKIE")
        : t("还没连接：扫码登录或直接填写 Cookie 后可以解锁逐字歌词与翻译");

  const avatar = account.avatarUrl
    ? avatarMarkup({
        displayName: account.nickname || "网易云",
        avatarUrl: String(account.avatarUrl).replace(/^http:/, "https:"),
      })
    : "";

  const accountLine = connected
    ? H`<span class="ng-user">
        ${avatar ? H`<span class="admin-avatar">${avatar}</span>` : ""}
        <span class="ng-user__text">
          <b>${escapeHtml(account.nickname || t("网易云账号"))}</b>
          <small>${account.userId ? `UID ${account.userId}` : ""}${account.vipType ? t(" · VIP") : ""}</small>
        </span>
        ${
          account.error
            ? H`<span class="chip chip--warn" title="${escapeHtml(account.error)}">${t("Cookie 可能已失效")}</span>`
            : ""
        }
      </span>`
    : "";

  const logoutRow =
    account.source === "admin"
      ? H`<div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("退出登录")}</div>
            <div class="setting-row__desc">${
              account.envConfigured
                ? t("清掉后台保存的 Cookie 后，会自动回退到 .env 里配的那个")
                : t("清掉后台保存的 Cookie 后，歌词退回逐行（没有翻译）")
            }</div>
          </div>
          <button class="btn btn--subtle" type="button" data-ng-act="logout">${t("退出登录")}</button>
        </div>`
      : "";

  return H`<section class="settings-card" data-card="netease">${head}
    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">${t("连接状态")}${chip}</div>
        <div class="setting-row__desc">${sourceText}</div>
      </div>
      ${accountLine}
    </div>

    ${
      needsLogin
        ? H`<div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">${t("扫码登录")}</div>
        <div class="setting-row__desc">${t("用网易云音乐 App 扫码，登录成功后服务端自动保存登录票据；逐字歌词与翻译需要登录态")}</div>
      </div>
      <button class="btn btn--accent" type="button" data-ng-act="login">${t("扫码登录")}</button>
    </div>`
        : ""
    }

    <details class="ng-cookie" data-ng-cookie-box>
      <summary>${t("直接填写 Cookie")}</summary>
      <div class="ng-cookie__body">
        <p class="ng-cookie__hint">${t(
          "在浏览器登录 music.163.com 后，打开开发者工具 → 网络 → 任意请求，复制 Cookie 请求头粘贴到这里；保存前会先验证，失败不会覆盖现有登录态。"
        )}</p>
        <span class="textbox textbox--area">
          <textarea data-ng-cookie rows="3" maxlength="4000"
            placeholder="MUSIC_U=...; __csrf=..."></textarea>
        </span>
        <div class="ng-cookie__foot">
          <span class="admin-count" data-ng-cookie-status></span>
          <button class="btn btn--accent" type="button" data-ng-act="save-cookie">${t("验证并保存")}</button>
        </div>
      </div>
    </details>
    ${logoutRow}

    <div class="ng-qr" data-ng-qr hidden>
      <img class="ng-qr__img" data-ng-qr-img alt="${t("网易云登录二维码")}">
      <div class="ng-qr__side">
        <div class="ng-qr__title">${t("用网易云音乐 App 扫一扫")}</div>
        <p class="ng-qr__hint">${t("打开 App 左上角菜单 → 扫一扫；扫码后请在手机上确认登录")}</p>
        <p class="ng-qr__status" data-ng-qr-status></p>
        <button class="btn btn--subtle" type="button" data-ng-act="cancel">${t("取消")}</button>
      </div>
    </div>

    <p class="admin-hint">${t("Cookie 只保存在服务端并加密存放：接口只回连接状态与昵称，浏览器拿不到；歌词请求由后端代发。")}</p>
  </section>`;
}

/* ------------------------------------------------------------------ */
/* 歌词来源卡片：网易云 / MC22 歌词库                                  */
/* ------------------------------------------------------------------ */
function lyricsCardMarkup(cfg) {
  const head = `<div class="settings-card__head"><svg class="icon icon--s"><use href="#i-music"/></svg>${t("歌词来源")}</div>`;
  if (!cfg) {
    return H`<section class="settings-card" data-card="lyrics">${head}
      <div class="admin-hint">${t("歌词配置读取失败，刷新页面重试")}</div>
    </section>`;
  }

  const on = new Set(cfg.providers || []);
  const sourceHint =
    cfg.providersSource === "admin"
      ? t("由后台保存，优先于 .env")
      : cfg.providersSource === "env"
        ? t("跟随 .env 的 {value}", { value: cfg.env?.providers || "—" })
        : t("未显式配置：配了歌词库密钥就两个都启用");

  const keyPlaceholder = cfg.hasKey
    ? cfg.keySource === "env"
      ? t("沿用 .env 的密钥 {mask}，留空不改", { mask: cfg.keyMask || "••••" })
      : t("已保存 {mask}，留空不改", { mask: cfg.keyMask || "••••" })
    : t("歌词库的 API 密钥");
  const cookiePlaceholder = cfg.hasCookie
    ? cfg.cookieSource === "env"
      ? t("沿用 .env 的 Cookie {mask}，留空不改", { mask: cfg.cookieMask || "••••" })
      : t("已保存 {mask}，留空不改", { mask: cfg.cookieMask || "••••" })
    : t("歌词库站点 Cookie（可选）");

  // 只有「后台保存过」的凭据才谈得上清除：.env 的清了也还在
  const clearKey = cfg.keySource === "admin"
    ? H`<label class="lyr-clear"><input type="checkbox" data-lyr-clear-key>${t("清除已保存的密钥")}</label>`
    : "";
  const clearCookie = cfg.cookieSource === "admin"
    ? H`<label class="lyr-clear"><input type="checkbox" data-lyr-clear-cookie>${t("清除已保存的 Cookie")}</label>`
    : "";

  // 按当前启用顺序渲染：从左到右就是自动匹配的优先级，保存时按 DOM 顺序收集
  const ALL = ["netease", "lyriclib"];
  const order = [...(cfg.providers || []), ...ALL.filter((id) => !on.has(id))];
  const label = { netease: t("网易云"), lyriclib: t("歌词库") };
  const chips = order
    .map(
      (id) =>
        `<button class="ai-chip ${on.has(id) ? "is-active" : ""}" type="button"
           data-lyr-prov="${id}" aria-pressed="${on.has(id) ? "true" : "false"}">${label[id] || id}</button>`
    )
    .join("");

  return H`<section class="settings-card" data-card="lyrics">${head}
    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">${t("启用的来源")}</div>
        <div class="setting-row__desc">${t("决定播放器「搜索指定」里出现哪些分类；从左到右就是自动匹配的优先级")}<br>${sourceHint}</div>
      </div>
      <div class="ai-chips">${chips}</div>
    </div>

    <div class="admin-form-grid">
      <label class="field field--wide">
        <span class="field__label">${t("歌词库地址")}</span>
        <span class="textbox"><input data-lyr-base spellcheck="false"
          placeholder="${escapeHtml(cfg.apiBase || "")}"
          value="${cfg.apiBaseSource === "admin" ? escapeHtml(cfg.apiBase) : ""}"></span>
      </label>
      <label class="field">
        <span class="field__label">${t("API 密钥")}</span>
        <span class="textbox"><input data-lyr-key type="password" autocomplete="off"
          placeholder="${escapeHtml(keyPlaceholder)}"></span>
        ${clearKey}
      </label>
      <label class="field">
        <span class="field__label">${t("站点 Cookie")}</span>
        <span class="textbox"><input data-lyr-cookie type="password" autocomplete="off"
          placeholder="${escapeHtml(cookiePlaceholder)}"></span>
        ${clearCookie}
      </label>
    </div>

    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">${t("测试连接")}</div>
        <div class="setting-row__desc">${t("用上面填的地址与密钥搜一首歌；测试不会保存")}</div>
      </div>
      <div class="ai-actions">
        <span class="ai-status" data-lyr-status></span>
        <button class="btn btn--subtle" type="button" data-lyr-test>${t("测试")}</button>
      </div>
    </div>

    <div class="admin-card__foot">
      <button class="btn btn--accent" type="button" data-lyr-save>${t("保存歌词设置")}</button>
    </div>
    <p class="admin-hint">${t("密钥与 Cookie 加密存在服务端，接口只回掩码；留空表示沿用 .env。保存后播放器重新打开歌词面板即可看到新的分类。")}</p>
  </section>`;
}

function securityCardMarkup(info) {
  const entry = info || {};
  const path = entry.path || "";
  const publicUrl = entry.publicUrl || "";
  const split = Boolean(entry.split);
  const canEditPath = split && Boolean(entry.canEditPath);
  const canEditPublic = split && Boolean(entry.canEditPublic);
  const canEditAny = canEditPath || canEditPublic;
  const preview = entry.entryUrl || `${location.origin}/${path ? `${path}/` : ""}`;
  const locks = [];
  if (entry.pathLocked) locks.push(t("入口路径由 .env 的 ADMIN_ENTRY_PATH 固定，界面修改无效。"));
  if (entry.publicLocked) locks.push(t("后台域名由 .env 的 ADMIN_PUBLIC_URL 固定，界面修改无效。"));
  return H`
    <section class="settings-card" data-card="security">
      <div class="settings-card__head">
        <svg class="icon icon--s"><use href="#i-shield"/></svg>${t("后台入口与域名")}
      </div>
      <p class="admin-hint">${t(
        "分离部署时，管理后台只在自定义路径开放；绑定域名后，前台的「管理后台」按钮会直接跳到该域名。修改后旧地址立即失效，请保存后用新地址访问。"
      )}</p>
      <div class="admin-form-grid">
        <label class="field">
          <span class="field__label">${t("绑定域名")}</span>
          <span class="textbox"><input data-key="adminPublicUrl" maxlength="300"
            value="${escapeHtml(publicUrl)}" placeholder="https://admin.example.com"
            ${canEditPublic ? "" : "disabled"}></span>
        </label>
        <label class="field">
          <span class="field__label">${t("入口路径")}</span>
          <span class="textbox"><input data-key="adminEntryPath" maxlength="300"
            value="${escapeHtml(path)}" placeholder="manage-9f3k/part-2"
            ${canEditPath ? "" : "disabled"}></span>
        </label>
        <label class="field field--wide">
          <span class="field__label">${t("当前入口")}</span>
          <span class="textbox"><input readonly value="${escapeHtml(preview)}"></span>
        </label>
      </div>
      <p class="admin-hint">${t(
        "入口路径可以用 / 分层，每段 1–32 位字母 / 数字 / 下划线 / 连字符，最多 6 段；也可以直接粘贴完整后台地址，保存时会自动拆成域名 + 路径。设置后只有这个完整路径能打开后台，旧路径与根路径立即 404。"
      )}</p>
      <p class="admin-hint">${t(
        "域名需要解析并反向代理到管理后台端口（ADMIN_PORT）；与主站不同域名时，后台需要单独登录一次（会话 Cookie 不跨域名）。"
      )}</p>
      <p class="admin-hint">${
        locks.length
          ? locks.join(" ")
          : entry.canEdit
            ? t("只有超级管理员能修改；忘记配置时可在 .env 设置 ADMIN_ENTRY_PATH / ADMIN_PUBLIC_URL 并重启恢复。")
            : t("只有超级管理员能修改后台入口与域名。")
      }</p>
      ${
        split
          ? H`<div class="admin-card__foot">
               <button class="btn" type="button" data-act="entry-random" ${canEditPath ? "" : "disabled"}>${t("随机生成")}</button>
               <button class="btn btn--accent" type="button" data-act="save-entry" ${canEditAny ? "" : "disabled"}>${t("保存入口设置")}</button>
               <span class="admin-count" data-entry-status></span>
             </div>`
          : H`<p class="admin-hint">${t(
              "当前是单端口部署，后台域名只在分离部署（ADMIN_PORT）时生效；单端口仍使用 #/admin。"
            )}</p>`
      }
    </section>`;
}

function captchaCardMarkup(info) {
  const cfg = info || {};
  const provider = cfg.provider || "builtin";
  const providers = [
    ["builtin", "内置图形验证码", "服务端生成点阵图形验证码，不依赖外部网络"],
    ["recaptcha_v2", "Google reCAPTCHA v2（复选框）", "访客勾选「我不是机器人」完成验证"],
    ["recaptcha_v3", "Google reCAPTCHA v3（分数）", "无感验证，按评分阈值判定是否通过"],
    ["turnstile", "Cloudflare Turnstile", "Cloudflare 提供的无感 / 交互式人机验证"],
  ];
  const field = (key, label, value, placeholder = "") => H`
    <label class="field">
      <span class="field__label">${t(label)}</span>
      <span class="textbox"><input data-captcha-key="${key}" maxlength="300" autocomplete="off"
        spellcheck="false" value="${escapeHtml(value || "")}" placeholder="${escapeHtml(placeholder)}"></span>
    </label>`;
  const secretField = (key, has, mask) => H`
    <label class="field">
      <span class="field__label">${t("密钥（Secret）")}</span>
      <span class="textbox"><input data-captcha-key="${key}" type="password" maxlength="300" autocomplete="new-password"
        placeholder="${has ? escapeHtml(t("已保存 {mask} · 留空不改", { mask: mask || "…" })) : escapeHtml(t("填写服务商后台的 Secret"))}"></span>
    </label>`;
  return H`
    <section class="settings-card" data-card="captcha">
      <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-shield"/></svg>${t("人机验证")}</div>
      <p class="admin-hint">${t("登录、注册、修改密码与两步验证共用这里选择的人机验证方式。站点密钥公开给前端；密钥加密保存在服务端，接口只回掩码，留空表示不修改。")}</p>
      ${
        !info
          ? H`<div class="admin-hint">${t("人机验证配置读取失败，刷新页面重试")}</div>`
          : H`
            <div class="admin-form-grid">
              <label class="field field--wide">
                <span class="field__label">${t("验证方式")}</span>
                <span class="selectbox">
                  <select data-captcha-key="provider">
                    ${providers
                      .map(
                        ([id, label]) =>
                          `<option value="${id}" ${provider === id ? "selected" : ""}>${t(label)}</option>`
                      )
                      .join("")}
                  </select>
                </span>
              </label>
            </div>
            ${providers
              .map(([id, label, desc]) => {
                if (id === "builtin") {
                  return H`<div data-captcha-panel="builtin" hidden>
                    <p class="admin-hint">${t(desc)}</p>
                  </div>`;
                }
                if (id === "recaptcha_v2") {
                  return H`<div data-captcha-panel="recaptcha_v2" hidden>
                    <p class="admin-hint">${t(desc)}</p>
                    <div class="admin-form-grid">
                      ${field("recaptchaV2SiteKey", "站点密钥（Site Key）", cfg.recaptchaV2SiteKey)}
                      ${secretField("recaptchaV2Secret", cfg.hasRecaptchaV2Secret, cfg.recaptchaV2SecretMask)}
                    </div>
                    <p class="admin-hint">${t("reCAPTCHA v2 与 v3 的密钥类型不同，请分别填写对应版本的密钥。")}</p>
                  </div>`;
                }
                if (id === "recaptcha_v3") {
                  return H`<div data-captcha-panel="recaptcha_v3" hidden>
                    <p class="admin-hint">${t(desc)}</p>
                    <div class="admin-form-grid">
                      ${field("recaptchaV3SiteKey", "站点密钥（Site Key）", cfg.recaptchaV3SiteKey)}
                      ${secretField("recaptchaV3Secret", cfg.hasRecaptchaV3Secret, cfg.recaptchaV3SecretMask)}
                      <label class="field">
                        <span class="field__label">${t("通过分数阈值")}</span>
                        <span class="textbox"><input data-captcha-key="recaptchaV3Score" data-kind="number" type="number"
                          min="0.1" max="1" step="0.05" value="${escapeHtml(cfg.recaptchaV3Score ?? 0.5)}"></span>
                      </label>
                    </div>
                    <p class="admin-hint">${t("分数范围 0.1–1.0，默认 0.5；低于阈值的请求会被判定为人机验证未通过。")}</p>
                  </div>`;
                }
                return H`<div data-captcha-panel="turnstile" hidden>
                  <p class="admin-hint">${t(desc)}</p>
                  <div class="admin-form-grid">
                    ${field("turnstileSiteKey", "站点密钥（Site Key）", cfg.turnstileSiteKey)}
                    ${secretField("turnstileSecret", cfg.hasTurnstileSecret, cfg.turnstileSecretMask)}
                  </div>
                </div>`;
              })
              .join("")}
            <div class="admin-card__foot">
              <button class="btn btn--accent" type="button" data-act="save-captcha">${t("保存人机验证设置")}</button>
              <span class="admin-count" data-captcha-status>${
                provider !== "builtin" && !cfg.ready ? t("配置不完整，当前仍使用内置图形验证码") : ""
              }</span>
            </div>`
      }
    </section>`;
}

function aiCardMarkup(cfg) {
  const head = `<div class="settings-card__head"><svg class="icon icon--s"><use href="#i-chat"/></svg>${t("看板娘 AI 默认接口")}</div>`;
  if (!cfg) {
    return H`<section class="settings-card" data-card="ai">${head}
      <div class="admin-hint">${t("AI 默认接口读取失败，刷新页面重试")}</div>
    </section>`;
  }

  const keyPlaceholder = cfg.hasKey
    ? cfg.keySource === "env"
      ? t("沿用 .env 的密钥 {mask}，留空不改", { mask: cfg.keyMask || "••••" })
      : t("已保存 {mask}，留空不改", { mask: cfg.keyMask || "••••" })
    : t("默认接口的 API 密钥");
  const basePlaceholder = cfg.env?.baseUrl
    ? t("跟随 .env：{value}", { value: cfg.env.baseUrl })
    : t("https://api.openai.com/v1");
  const clearKey =
    cfg.keySource === "admin"
      ? H`<label class="lyr-clear"><input type="checkbox" data-ai-admin-clear-key>${t("清除已保存的默认密钥")}</label>`
      : "";

  return H`<section class="settings-card" data-card="ai">${head}
    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">${t("AI 总开关")}<span class="chip ai-perms__flag">.env</span></div>
        <div class="setting-row__desc">${t(
          "由 .env 的 AI_ENABLED 控制，改完要重启服务；关掉后对话入口隐藏、接口直接拒绝"
        )}</div>
      </div>
      <span class="chip ${cfg.aiEnabled ? "chip--accent" : ""}">${cfg.aiEnabled ? t("已开启") : t("已关闭")}</span>
    </div>

    <div class="setting-row">
      <div class="setting-row__main">
        <div class="setting-row__label">${t("启用默认接口")}</div>
        <div class="setting-row__desc">${
          cfg.enabled
            ? t("已开启：没自己配接口的用户直接用这套默认值")
            : t("已关闭：用户需要自己填 API 才能对话")
        }</div>
      </div>
      <label class="switch">
        <input type="checkbox" data-ai-admin-enabled ${cfg.enabled ? "checked" : ""}>
        <span class="switch__track"><span class="switch__knob"></span></span>
      </label>
    </div>

    <div class="admin-form-grid">
      <label class="field field--wide">
        <span class="field__label">${t("API 地址")}</span>
        <span class="textbox"><input data-ai-admin-base spellcheck="false"
          placeholder="${escapeHtml(basePlaceholder)}"
          value="${cfg.baseUrlSource === "admin" ? escapeHtml(cfg.baseUrl) : ""}"></span>
      </label>
      <label class="field">
        <span class="field__label">${t("API 密钥")}</span>
        <span class="textbox"><input data-ai-admin-key type="password" autocomplete="off"
          placeholder="${escapeHtml(keyPlaceholder)}"></span>
        ${clearKey}
      </label>
      <label class="field">
        <span class="field__label">${t("模型名称")}</span>
        <span class="textbox"><input data-ai-admin-model spellcheck="false"
          placeholder="${escapeHtml(cfg.env?.model || "gpt-4o-mini")}"
          value="${cfg.modelSource === "admin" ? escapeHtml(cfg.model) : ""}"></span>
      </label>
      <label class="field">
        <span class="field__label">${t("协议")}</span>
        <span class="selectbox">
          <select data-ai-admin-protocol>
            <option value="auto" ${cfg.protocol === "auto" ? "selected" : ""}>${t("自动判断")}</option>
            <option value="openai" ${cfg.protocol === "openai" ? "selected" : ""}>OpenAI</option>
            <option value="anthropic" ${cfg.protocol === "anthropic" ? "selected" : ""}>Anthropic</option>
          </select>
          <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
        </span>
      </label>
    </div>

    <div class="setting-row setting-row--stack">
      <div class="setting-row__main">
        <div class="setting-row__label">${t("高级配置")}</div>
        <div class="setting-row__desc">${t("默认接口的模型能力；用户自己填的接口不受这里影响")}</div>
      </div>
      <div class="ai-switches">
        <label class="ai-line">
          <span class="switch">
            <input type="checkbox" data-ai-admin-flag="tools" ${cfg.tools ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </span>
          <span class="ai-line__text"><b>${t("工具调用")}</b><small>${t("允许 云奈 翻目录、搜文件、看容量")}</small></span>
        </label>
        <label class="ai-line">
          <span class="switch">
            <input type="checkbox" data-ai-admin-flag="vision" ${cfg.vision ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </span>
          <span class="ai-line__text"><b>${t("图片输入")}</b><small>${t("多模态模型才开；开了「查看文件内容」才能看网盘图片")}</small></span>
        </label>
        <label class="ai-line">
          <span class="switch">
            <input type="checkbox" data-ai-admin-flag="thinking" ${cfg.thinking ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </span>
          <span class="ai-line__text"><b>${t("思考模式")}</b><small>${t("推理模型才开，普通模型会报错")}</small></span>
        </label>
      </div>
    </div>

    <div class="admin-form-grid">
      <label class="field">
        <span class="field__label">${t("输入上限")}</span>
        <span class="textbox"><input type="number" min="0" max="2000000" step="1024"
          data-ai-admin-max-input value="${Number(cfg.maxInput) || 0}"></span>
        <span class="field__hint">${t("0 = 用服务商默认")}</span>
      </label>
      <label class="field">
        <span class="field__label">${t("输出上限")}</span>
        <span class="textbox"><input type="number" min="0" max="2000000" step="1024"
          data-ai-admin-max-output value="${Number(cfg.maxOutput) || 0}"></span>
        <span class="field__hint">${t("0 = 用服务商默认")}</span>
      </label>
    </div>

    <div class="admin-card__foot">
      <button class="btn btn--accent" type="button" data-ai-admin-save>${t("保存默认接口")}</button>
      <button class="btn btn--subtle" type="button" data-ai-admin-clear>${t("清空覆盖，回到 .env")}</button>
      <span class="ai-status" data-ai-admin-status></span>
    </div>
    <p class="admin-hint">${t(
      "地址与密钥只在这个卡片里可见；普通用户只会看到「已由管理员提供默认接口」，接口响应里不含地址与密钥。留空表示沿用 .env。"
    )}</p>
  </section>`;
}

export function renderAdmin(root, { tab } = {}) {
  // 旧深链 #/admin/reports|chat|appeals 继续可用：展开成 audit + 子页签
  const alias = TAB_ALIAS[tab] || null;
  const initialTab = alias ? alias.tab : tab;
  const visibleTabs = TABS.filter(
    (item) => (!item.superOnly || isSuperAdmin()) && (!item.perm || adminCan(item.perm))
  );
  const fallbackTab = visibleTabs[0]?.id || "personal";
  const resolvedTab = visibleTabs.some((x) => x.id === initialTab) ? initialTab : fallbackTab;
  const state = {
    // 消息中心的通知可以直达某个页签（#/admin/reports），未知值退回首个可用页签
    tab: resolvedTab,
    editingAdminId: null,
    admins: null,
    catalog: null,
    // 「审核」分组内部的当前子页签
    auditSection: alias?.section || "reports",
    // 系统设置页的二级分组：切走再回来保持上次的组
    settingsSection: "site",
    actions: null,
    users: { page: 1, query: "", filter: "all", total: 0 },
    reports: { page: 1, filter: "pending", total: 0 },
    chatReports: { page: 1, filter: "pending", total: 0 },
    appeals: { page: 1, filter: "pending", total: 0 },
    feedback: { page: 1, filter: "pending", total: 0 },
    quota: { page: 1, filter: "pending", total: 0 },
    // 待审核任务通知 / 磁贴直达「提交审核」子视图；旧链接 #/admin/tasks 仍是任务列表
    tasksView: resolvedTab === "tasks" ? adminTaskViewFromHash() : "list",
    taskSubs: { page: 1, filter: "pending", total: 0 },
    logs: { page: 1, query: "", action: "", userId: null, username: "", total: 0 },
  };

  root.innerHTML = H`
    <div class="view-head">
      <div class="view-title"><svg class="icon"><use href="#i-shield"/></svg>管理后台</div>
      <span class="view-sub" data-sub>站点运行状态</span>
      <div class="grow"></div>
      <button class="icon-btn" type="button" data-act="refresh" title="刷新当前页">
        <svg class="icon"><use href="#i-refresh"/></svg>
      </button>
    </div>
    <div class="admin-layout">
      <aside class="admin-side">
        <nav class="admin-nav" data-tabs aria-label="${t("管理后台")}">
          ${visibleTabs.map(
            (item) =>
              H`<button class="admin-nav__btn ${item.id === state.tab ? "is-active" : ""}" type="button" data-tab="${item.id}">
                 <svg class="icon"><use href="#${item.icon}"/></svg><span>${t(item.label)}</span>
               </button>`
          ).join("")}
        </nav>
      </aside>
      <div class="view-body admin-body" data-panel></div>
    </div>`;

  const panel = root.querySelector("[data-panel]");
  const subEl = root.querySelector("[data-sub]");
  const nav = root.querySelector("[data-tabs]");
  const navBtns = [...nav.querySelectorAll("[data-tab]")];
  // 窄屏分类栏横向滚动：两端渐隐提示还有更多分类（0.8.6 视觉修复 L3）
  bindScrollFade(nav.parentElement);
  let personalCleanup = null;

  /* 二级标签行吸顶时才铺玻璃底色（设置页 / 审核页共用）：
     面板本身是半透明的，未滚动时常驻实色底会变成一条突兀的深色带；
     滚动后卡片从下面经过，才需要底色把它们盖住。 */
  function syncSubTabStuck() {
    const tabs = panel.querySelector(".admin-subtabs");
    if (!tabs) return;
    // 标签行是面板的第一个子元素，滚动过 0 就是吸顶状态。
    // （用 rect 判断会踩到 .admin-body 的 2px padding，静止时也误判成吸顶）
    tabs.classList.toggle("is-stuck", panel.scrollTop > 0);
  }
  panel.addEventListener("scroll", syncSubTabStuck, { passive: true });

  function setSub(text) {
    subEl.textContent = text;
  }

  /* ---------------------------------------------------------------- */
  /* 概览                                                              */
  /* ---------------------------------------------------------------- */
  async function showOverview() {
    panel.innerHTML = loading();
    let data;
    try {
      data = await api.get("/api/admin/overview");
    } catch (err) {
      if (state.tab === "overview") panel.innerHTML = errorBlock(err.message);
      return;
    }
    // 用户可能在请求返回前就切走了，别把新标签页覆盖掉
    if (state.tab !== "overview") return;
    const { users: u, nodes: n, shares: s, storage: st, system } = data;
    // 配额是「每人一份」，全站已用除以单人上限没有意义（多账号时会超 100%）。
    // 真正的水位看已用最多的那个账号：topUsers 按 usedBytes 倒序，取第一条即可。
    const topUser = data.topUsers?.[0] || null;
    const quotaPct = topUser ? percent(topUser.usedBytes, topUser.quotaBytes || 1) : 0;
    const diskPct = percent(st.diskUsed, st.diskTotal || 1);
    setSub(`${system.appName} v${system.version} · ${dbLabel(system.database, system.dbMode)}`);

    panel.innerHTML = H`
      <div class="stat-grid">
        ${statCard(
          "i-user",
          t("用户"),
          `${u.total}`,
          t("今日活跃 {active} · 本周新增 {new}", { active: u.activeToday, new: u.newThisWeek }) +
            (u.banned ? t(" · 封禁 {n}", { n: u.banned }) : "")
        )}
        ${statCard(
          "i-folder",
          t("文件与目录"),
          `${n.files}`,
          t("文件夹 {folders} · 回收站 {items} 项（{size}）", {
            folders: n.folders,
            items: n.trashItems,
            size: formatBytes(n.trashBytes),
          })
        )}
        ${statCard(
          "i-cloud",
          t("逻辑占用"),
          formatBytes(u.usedBytes),
          t("全站合计 · 单账号配额上限 {quota}", { quota: formatBytes(u.quotaBytes) })
        )}
        ${statCard(
          "i-database",
          t("物理文件"),
          `${st.blobs}`,
          t("实际落盘 {disk} · 去重后节省 {saved}", {
            disk: formatBytes(st.blobBytes),
            saved: formatBytes(Math.max(0, u.usedBytes - st.blobBytes)),
          })
        )}
      </div>

      <section class="settings-card">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-cloud"/></svg>存储</div>
        <div class="admin-card__pad">
          <div class="row" style="justify-content:space-between">
            <span class="muted">${t("全站已用 {used} · 单账号上限 {quota}", { used: formatBytes(u.usedBytes), quota: formatBytes(u.quotaBytes) })}</span>
            <span class="muted" ${
              topUser ? `title="${escapeHtml(t("最满账号：{name}", { name: topUser.username }))}"` : ""
            }>${topUser ? t("最满账号 {pct}%", { pct: quotaPct }) : ""}</span>
          </div>
          <div class="progress" style="margin:8px 0 4px;height:6px">
            <div class="progress__bar" style="width:${quotaPct}%"></div>
          </div>
          <div class="admin-facts">
            <div><span>磁盘</span><b>${formatBytes(st.diskUsed)} / ${formatBytes(st.diskTotal)}</b><small>${diskPct}%</small></div>
            <div><span>分享链接</span><b>${t("{n} 个有效", { n: s.active })}</b><small>${t("共 {n} 个", { n: s.total })}</small></div>
            <div><span>存储目录</span><b class="mono">${escapeHtml(st.path)}</b></div>
            <div><span>回收站保留</span><b>${t("{n} 天", { n: system.trashRetentionDays })}</b></div>
          </div>
        </div>
      </section>

      <div class="admin-split">
        <section class="settings-card">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-clock"/></svg>最近操作</div>
          <div class="admin-feed">
            ${
              data.recentLogs.length
                ? data.recentLogs
                    .map(
                      (log) => H`
              <div class="admin-feed__row">
                <span class="admin-feed__dot ${log.tone === "info" ? "" : H`is-${log.tone}`}"></span>
                <span class="admin-feed__main"><b>${escapeHtml(log.username || t("系统"))}</b> · ${escapeHtml(
                        actionText(log.label)
                      )} ${escapeHtml(detailLine(log.detail))}</span>
                <span class="admin-feed__time">${formatTime(log.createdAt)}</span>
              </div>`
                    )
                    .join("")
                : H`<div class="admin-feed__row"><span class="admin-feed__main muted">还没有审计记录</span></div>`
            }
          </div>
        </section>

        <section class="settings-card">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-star"/></svg>占用排行</div>
          <div class="admin-rank">
            ${
              data.topUsers.length
                ? data.topUsers
                    .map(
                      (item, index) => H`
              <div class="admin-rank__row">
                <span class="admin-rank__idx">${index + 1}</span>
                <span class="admin-rank__name">${escapeHtml(item.username)}</span>
                <span class="admin-rank__num">${formatBytes(item.usedBytes)} / ${formatBytes(item.quotaBytes)}</span>
              </div>`
                    )
                    .join("")
                : H`<div class="admin-rank__row"><span></span><span class="muted">暂无数据</span><span></span></div>`
            }
          </div>
        </section>
      </div>`;
  }

  /* ---------------------------------------------------------------- */
  /* 用户                                                              */
  /* ---------------------------------------------------------------- */
  const USER_FILTERS = [
    { id: "all", label: "全部" },
    { id: "active", label: "正常" },
    { id: "banned", label: "已封禁" },
    { id: "admin", label: "关联管理员" },
  ];

  async function showUsers() {
    panel.innerHTML = H`
      <div class="admin-toolbar">
        <span class="searchbox">
          <span class="textbox">
            <svg class="icon icon--s"><use href="#i-search"/></svg>
            <input type="search" data-search placeholder="搜索用户名 / 用户 ID" autocomplete="off">
          </span>
        </span>
        <div class="admin-chips">
          ${USER_FILTERS.map(
            (f) =>
              H`<button class="admin-chip ${state.users.filter === f.id ? "is-active" : ""}" type="button" data-filter="${f.id}">${t(f.label)}</button>`
          ).join("")}
        </div>
        <div class="grow"></div>
        <span class="admin-count" data-count></span>
      </div>
      ${
        true
          ? ""
          : ""
      }
      <div data-table>${loading()}</div>
      <div class="admin-pager" data-pager></div>`;

    const tableEl = panel.querySelector("[data-table]");
    const pagerEl = panel.querySelector("[data-pager]");
    const countEl = panel.querySelector("[data-count]");
    const searchEl = panel.querySelector("[data-search]");
    searchEl.value = state.users.query;

    let timer = 0;
    searchEl.addEventListener("input", () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        state.users.query = searchEl.value.trim();
        state.users.page = 1;
        loadUsers();
      }, 280);
    });

    panel.querySelectorAll("[data-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.users.filter = btn.dataset.filter;
        state.users.page = 1;
        panel.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("is-active", b === btn));
        loadUsers();
      });
    });

    let usersLoadSeq = 0;
    async function loadUsers() {
      const seq = ++usersLoadSeq;
      tableEl.innerHTML = loading();
      const params = new URLSearchParams({
        page: String(state.users.page),
        pageSize: String(PAGE_SIZE),
        state: state.users.filter,
      });
      if (state.users.query) params.set("query", state.users.query);

      let data;
      try {
        data = await api.get(`/api/admin/users?${params}`);
      } catch (err) {
        if (seq !== usersLoadSeq) return;
        tableEl.innerHTML = errorBlock(err.message);
        pagerEl.innerHTML = "";
        return;
      }
      if (seq !== usersLoadSeq) return;
      state.users.total = data.total;
      countEl.textContent = t("{n} 个账号", { n: data.total });
      setSub(
        `${t("{n} 个账号", { n: data.total })} · ${
          state.users.filter === "all"
            ? t("全部状态")
            : t(USER_FILTERS.find((f) => f.id === state.users.filter)?.label || "")
        }`
      );

      if (!data.items.length) {
        tableEl.innerHTML = H`
          <div class="empty">
            <div class="empty__art"><svg class="icon"><use href="#i-user"/></svg></div>
            <div class="empty__title">没有匹配的用户</div>
            <div class="empty__desc">换个关键词，或把筛选切回「全部」。</div>
          </div>`;
        pagerEl.innerHTML = "";
        return;
      }

      tableEl.innerHTML = H`
        <div class="admin-table">
          <div class="admin-row admin-row--head">
            <span>用户</span><span>空间</span><span>文件</span><span>最近登录</span><span>状态</span><span></span>
          </div>
          ${data.items.map(userRowHtml).join("")}
        </div>`;

      tableEl.querySelectorAll(".admin-row[data-id]").forEach((row) => {
        const user = data.items.find((item) => item.id === Number(row.dataset.id));
        if (!user) return;
        row.querySelector("[data-menu]")?.addEventListener("click", (event) => {
          event.stopPropagation();
          openUserMenu(event.currentTarget, user, loadUsers);
        });
        row.addEventListener("dblclick", () => openUserLogs(user));
      });

      pagerEl.innerHTML = pagerHtml(state.users.page, data.total, PAGE_SIZE);
      pagerEl.querySelectorAll("[data-page]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const page = Number(btn.dataset.page);
          if (!page || page === state.users.page) return;
          state.users.page = page;
          loadUsers();
        });
      });
    }

    loadUsers();
  }

  function userRowHtml(user) {
    const pct = percent(user.usedBytes, user.quotaBytes || 1);
    // 普通用户与后台管理员账号已分离，用户列表不再展示后台角色徽章
    const roleChip = "";
    const banTip = user.banned
      ? [user.banReason || t("未填写原因"), user.banUntil ? t("解封时间：{when}", { when: absTime(user.banUntil) }) : t("永久封禁")].join(" · ")
      : "";
    const status = user.banned
      ? H`<span class="admin-badge is-banned" title="${escapeHtml(banTip)}">${t("已封禁")}</span>`
      : H`<span class="admin-badge is-ok">${t("正常")}</span>`;
    // 封禁时勾了「连头像/昵称一起封」，列表里标一下，省得管理员以为没生效
    const profileBan = [
      user.avatarBanned ? H`<span class="admin-badge is-banned">${t("头像已隐藏")}</span>` : "",
      user.nameBanned ? H`<span class="admin-badge is-banned">${t("昵称已隐藏")}</span>` : "",
    ].join("");
    // 名称优先用昵称（display_name），登录名只在两者不同时作为次要标识
    const shownName = user.displayName || user.username;
    const alias = shownName !== user.username ? H`@${user.username} · ` : "";
    return H`
      <div class="admin-row" data-id="${user.id}">
        <div class="admin-user">
          <span class="admin-avatar">${avatarMarkup({ displayName: shownName, username: user.username, avatarUrl: user.avatarUrl })}</span>
          <div style="min-width:0">
            <div class="admin-user__name" title="${escapeHtml(shownName)}">${escapeHtml(shownName)} ${roleChip}</div>
            <div class="admin-user__meta">${escapeHtml(alias)}#${user.id} · ${
              user.createdAt ? t("注册于 {when}", { when: formatTime(user.createdAt) }) : "—"
            }</div>
          </div>
        </div>
        <div class="admin-space">
          <div class="admin-space__num">${formatBytes(user.usedBytes)} / ${formatBytes(user.quotaBytes)}</div>
          <div class="progress"><div class="progress__bar" style="width:${pct}%"></div></div>
        </div>
        <div class="admin-cell">${t("{n} 个", { n: user.fileCount })}${
          user.trashCount ? t(" · 回收站 {n}", { n: user.trashCount }) : ""
        }</div>
        <div class="admin-cell">${formatTime(user.lastLoginAt)}</div>
        <div>${status}${profileBan}</div>
        <div class="admin-actions" style="text-align:right">
          <button class="icon-btn" type="button" data-menu title="更多操作">
            <svg class="icon"><use href="#i-menu"/></svg>
          </button>
        </div>
      </div>`;
  }

  function openUserLogs(user) {
    state.logs = { page: 1, query: "", action: "", userId: user.id, username: user.username, total: 0 };
    switchTab("logs");
  }

  function openUserMenu(anchor, user, reload) {
    const canEdit = adminCan("users.edit");
    const canBan = adminCan("users.ban");
    const canPassword = adminCan("users.password");
    const canDelete = adminCan("users.delete");
    const items = [
      ...(adminCan("logs.view") ? [{ label: t("查看审计日志"), icon: "i-clock", onClick: () => openUserLogs(user) }] : []),
      {
        label: t("修改用户资料"),
        icon: "i-user",
        disabled: !canEdit,
        onClick: () => editProfile(user, reload),
      },
      {
        label: t("调整配额"),
        icon: "i-cloud",
        disabled: !canEdit,
        onClick: () => changeQuota(user, reload),
      },
      {
        label: t("重置密码"),
        icon: "i-key",
        disabled: !canPassword,
        onClick: () => resetPassword(user),
      },
      { sep: true },
    ];
    if (user.banned) {
      items.push({
        label: t("修改封禁"),
        icon: "i-alert",
        disabled: !canBan,
        onClick: () => setBanned(user, reload, { reban: true }),
      });
    }
    items.push(
      { sep: true },
      {
        label: t(user.banned ? "解封账号" : "封禁账号"),
        icon: "i-alert",
        danger: !user.banned,
        disabled: !canBan,
        onClick: () => setBanned(user, reload),
      },
      { sep: true },
      {
        label: t("删除用户"),
        icon: "i-trash",
        danger: true,
        disabled: !canDelete,
        onClick: () => deleteUser(user, reload),
      }
    );

    openMenu({
      anchor,
      align: "end",
      header: {
        name: user.displayName || user.username,
        meta: H`@${user.username} · #${user.id} · ${t("普通用户")} · ${formatBytes(user.usedBytes)}`,
      },
      items,
    });
  }

  async function editProfile(user, reload) {
    await openAdminProfileDialog(user, { reload });
  }

  async function changeQuota(user, reload) {
    const baseBytes = user.baseQuotaBytes ?? user.quotaBytes ?? 0;
    const bonusBytes = user.bonusQuotaBytes ?? 0;
    const current = baseBytes / GB;
    const bonusNote =
      bonusBytes > 0
        ? t("另有任务奖励空间 {bonus} 不计入基础配额，修改基础配额不会影响任务奖励。", {
            bonus: formatBytes(bonusBytes),
          })
        : "";
    const result = await Dialog.form({
      title: t("调整配额 · {name}", { name: user.username }),
      message: t("当前已用 {used}。配额低于已用空间时，该用户将无法继续上传。", {
        used: formatBytes(user.usedBytes),
      }) + (bonusNote ? ` ${bonusNote}` : ""),
      confirmText: "保存",
      fields: [
        {
          name: "gb",
          label: "基础配额（GB）",
          type: "number",
          value: String(Math.round(current * 100) / 100),
          validate: (value) => {
            const num = Number(value);
            if (!value.trim() || !Number.isFinite(num) || num <= 0) return "请输入大于 0 的数字";
            if (num > 102400) return "配额不能超过 102400 GB";
            return null;
          },
        },
      ],
    });
    if (!result) return;
    try {
      await api.patch(`/api/admin/users/${user.id}`, {
        quotaBytes: Math.round(Number(result.gb) * GB),
      });
      Toast.success(t("已将 {name} 的基础配额调整为 {gb} GB", { name: user.username, gb: result.gb }));
      reload();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async function resetPassword(user) {
    const ok = await Dialog.confirm({
      title: "重置密码",
      message: t("将为 {name} 生成一个新的随机密码，该用户所有已登录设备会立即失效。", {
        name: `<b>${escapeHtml(user.username)}</b>`,
      }),
      confirmText: "生成新密码",
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await api.post(`/api/admin/users/${user.id}/password`);
      const copy = await Dialog.confirm({
        title: "新密码（仅显示这一次）",
        message: `${t("请通过安全渠道转交给 {name}，关闭后无法再次查看：", {
          name: `<b>${escapeHtml(res.username)}</b>`,
        })}
          <div class="code-display">${escapeHtml(res.password)}</div>
          <div class="dialog__hint">${t("数据库里仍只保存哈希，忘记只能重新生成")}</div>`,
        confirmText: "复制密码",
        cancelText: "关闭",
      });
      if (copy) {
        const done = await copyText(res.password);
        done ? Toast.success("密码已复制") : Toast.error("复制失败，请手动选中");
      }
    } catch (err) {
      Toast.error(err.message);
    }
  }

  const BAN_DAYS = [
    { value: "1", label: "1 天" },
    { value: "3", label: "3 天" },
    { value: "7", label: "7 天" },
    { value: "30", label: "30 天" },
    { value: "0", label: "永久封禁" },
  ];

  async function setBanned(user, reload, { reban = false } = {}) {
    const ban = reban || !user.banned;
    if (!ban) {
      const ok = await Dialog.confirm({
        title: t("解封账号"),
        message: t("{name} 将恢复登录权限，封禁原因与到期时间会一起清空。", {
          name: `<b>${escapeHtml(user.username)}</b>`,
        }),
        confirmText: t("解封"),
      });
      if (!ok) return;
      try {
        await api.patch(`/api/admin/users/${user.id}`, { banned: false });
        Toast.success(t("账号已解封"));
        reload();
      } catch (err) {
        Toast.error(err.message);
      }
      return;
    }

    const values = await Dialog.form({
      title: t(reban ? "修改封禁 · {name}" : "封禁账号 · {name}", { name: user.username }),
      message: t(
        "封禁后 {name} 无法继续使用网盘：在线的会立刻看到封禁说明，不在线的下次登录会被带到申诉页。文件不会被删除，解封后恢复。",
        { name: `<b>${escapeHtml(user.username)}</b>` }
      ),
      confirmText: t("封禁"),
      danger: true,
      fields: [
        {
          name: "reason",
          label: t("封禁原因"),
          placeholder: t("会展示给用户，例如：传播违规内容"),
          value: reban ? user.banReason || "" : "",
          maxlength: 200,
          validate: (v) => (String(v || "").trim().length < 2 ? t("写一句原因吧，用户要看到") : null),
        },
        {
          name: "days",
          type: "select",
          label: t("封禁时长"),
          value: reban ? "0" : "7",
          options: BAN_DAYS,
        },
        {
          name: "avatarBanned",
          type: "checkbox",
          label: t("同时封禁头像（解封后恢复原头像）"),
          value: reban ? Boolean(user.avatarBanned) : false,
        },
        {
          name: "nameBanned",
          type: "checkbox",
          label: t("同时封禁昵称（解封后恢复原昵称）"),
          value: reban ? Boolean(user.nameBanned) : false,
        },
      ],
    });
    if (!values) return;
    try {
      await api.patch(`/api/admin/users/${user.id}`, {
        banned: true,
        banReason: values.reason.trim(),
        banDays: Number(values.days),
        avatarBanned: Boolean(values.avatarBanned),
        nameBanned: Boolean(values.nameBanned),
      });
      Toast.success(t("账号已封禁"));
      reload();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async function deleteUser(user, reload) {
    const ok = await Dialog.confirm({
      title: t("删除用户 · {name}", { name: user.username }),
      message: t(
        "将永久删除该账号及其 {files} 个文件（{size}）、{shares} 个分享链接、{trash} 个回收站条目。此操作{irreversible}，审计日志会保留。",
        {
          files: `<b>${user.fileCount}</b>`,
          size: formatBytes(user.usedBytes),
          shares: user.shareCount,
          trash: user.trashCount,
          irreversible: t("不可恢复"),
        }
      ),
      confirmText: "永久删除",
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await api.del(`/api/admin/users/${user.id}`);
      Toast.success(t("已删除 {name}（清理 {n} 个节点）", { name: user.username, n: res.nodes }));
      reload();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  /* ---------------------------------------------------------------- */
  /* 举报审核                                                          */
  /* ---------------------------------------------------------------- */
  const REPORT_FILTERS = [
    { id: "pending", label: "待处理" },
    { id: "approved", label: "已通过" },
    { id: "rejected", label: "已驳回" },
    { id: "all", label: "全部" },
  ];

  const REPORT_STATUS_BADGE = {
    pending: H`<span class="admin-badge is-warn">待处理</span>`,
    approved: H`<span class="admin-badge is-banned">已拉黑</span>`,
    rejected: H`<span class="admin-badge is-ok">已驳回</span>`,
  };

  // 举报内容预览用的类型名与图标
  const PREVIEW_LABEL = {
    image: "图片",
    video: "视频",
    audio: "音频",
    pdf: "PDF",
    text: "文本",
    markdown: "Markdown",
    docx: "Word 文档",
    doc: "Word 文档",
    odoc: "Word 文档",
    rtf: "RTF 文档",
    sheet: "表格",
    osheet: "表格",
    slide: "演示文稿",
    ppt: "演示文稿",
    oslide: "演示文稿",
    toolarge: "大文件",
    none: "其他文件",
  };

  const svgIcon = (name) => H`<svg class="icon"><use href="#${name}"/></svg>`;

  async function showReports(host = panel) {
    const panel = host;
    panel.innerHTML = H`
      <div class="admin-toolbar">
        <div class="admin-chips">
          ${REPORT_FILTERS.map(
            (f) =>
              H`<button class="admin-chip ${state.reports.filter === f.id ? "is-active" : ""}" type="button" data-filter="${f.id}">${t(f.label)}</button>`
          ).join("")}
        </div>
        <div class="grow"></div>
        <span class="admin-count" data-count></span>
      </div>
      <div data-table>${loading()}</div>
      <div class="admin-pager" data-pager></div>`;

    const tableEl = panel.querySelector("[data-table]");
    const pagerEl = panel.querySelector("[data-pager]");
    const countEl = panel.querySelector("[data-count]");

    panel.querySelectorAll("[data-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.reports.filter = btn.dataset.filter;
        state.reports.page = 1;
        panel.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("is-active", b === btn));
        loadReports();
      });
    });

    let reportsLoadSeq = 0;
    async function loadReports() {
      const seq = ++reportsLoadSeq;
      tableEl.innerHTML = loading();
      const params = new URLSearchParams({
        page: String(state.reports.page),
        pageSize: String(PAGE_SIZE),
        status: state.reports.filter,
      });
      let data;
      try {
        data = await api.get(`/api/admin/reports?${params}`);
      } catch (err) {
        if (seq === reportsLoadSeq && state.auditSection === "reports" && panel.isConnected) {
          tableEl.innerHTML = errorBlock(err.message);
          pagerEl.innerHTML = "";
        }
        return;
      }
      // 用户可能在请求返回前切走了子页签，别把新页面的节点覆盖掉
      if (seq !== reportsLoadSeq || state.auditSection !== "reports" || !panel.isConnected) return;
      state.reports.total = data.total;
      countEl.textContent = t("{n} 条举报", { n: data.total });
      setSub(
        `${t("{n} 条举报", { n: data.total })} · ${t(
          REPORT_FILTERS.find((f) => f.id === state.reports.filter)?.label || "全部"
        )}`
      );

      if (!data.items.length) {
        tableEl.innerHTML = H`
          <div class="empty">
            <div class="empty__art"><svg class="icon"><use href="#i-alert"/></svg></div>
            <div class="empty__title">没有举报记录</div>
            <div class="empty__desc">分享页被举报后会出现在这里等待审核。</div>
          </div>`;
        pagerEl.innerHTML = "";
        return;
      }

      tableEl.innerHTML = H`
        <div class="admin-table">
          <div class="admin-row admin-row--head admin-row--report">
            <span>被举报文件</span><span>哈希值</span><span>举报理由 / 举报人</span><span>时间</span><span>状态</span>
          </div>
          ${data.items.map(reportRowHtml).join("")}
        </div>`;

      tableEl.querySelectorAll(".admin-row[data-id]").forEach((row) => {
        const report = data.items.find((item) => item.id === Number(row.dataset.id));
        if (!report) return;
        row.querySelector("[data-copy-hash]")?.addEventListener("click", async (event) => {
          event.stopPropagation();
          const done = await copyText(report.blobSha256 || "");
          done ? Toast.success("哈希已复制") : Toast.error("复制失败，请手动选中");
        });
        // 点缩略图直接看原图，不要再弹出详情
        row.querySelector(".admin-thumb")?.addEventListener("click", (event) => event.stopPropagation());
        row.querySelector("[data-approve]")?.addEventListener("click", (event) => {
          event.stopPropagation();
          approveReport(report, loadReports);
        });
        row.querySelector("[data-reject]")?.addEventListener("click", (event) => {
          event.stopPropagation();
          rejectReport(report, loadReports);
        });
        row.querySelector("[data-unblock]")?.addEventListener("click", (event) => {
          event.stopPropagation();
          unblockHash(report, loadReports);
        });
        row.addEventListener("click", () => showReportDetail(report));
      });

      pagerEl.innerHTML = pagerHtml(state.reports.page, data.total, PAGE_SIZE);
      pagerEl.querySelectorAll("[data-page]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const page = Number(btn.dataset.page);
          if (!page || page === state.reports.page) return;
          state.reports.page = page;
          loadReports();
        });
      });
    }

    loadReports();
  }

  /* ---------------------------------------------------------------- */
  /* 聊天举报                                                          */
  /* ---------------------------------------------------------------- */
  async function showChatReports(host = panel) {
    const panel = host;
    const FILTERS = [
      { id: "pending", label: "待处理" },
      { id: "approved", label: "已下架" },
      { id: "rejected", label: "已驳回" },
      { id: "all", label: "全部" },
    ];
    panel.innerHTML = H`
      <div class="admin-toolbar">
        <div class="admin-chips">
          ${FILTERS.map(
            (f) =>
              H`<button class="admin-chip ${state.chatReports.filter === f.id ? "is-active" : ""}" type="button" data-filter="${f.id}">${t(f.label)}</button>`
          ).join("")}
        </div>
        <div class="grow"></div>
        <span class="admin-count" data-count></span>
      </div>
      <div class="admin-hint">${t("通过会清空这条消息的内容并通知发送者；驳回会把结果告诉举报人。撤回后的消息也留着举报时的原文快照。")}</div>
      <div data-table>${loading()}</div>
      <div class="admin-pager" data-pager></div>`;

    const tableEl = panel.querySelector("[data-table]");
    const pagerEl = panel.querySelector("[data-pager]");
    const countEl = panel.querySelector("[data-count]");

    panel.querySelectorAll("[data-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.chatReports.filter = btn.dataset.filter;
        state.chatReports.page = 1;
        panel.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("is-active", b === btn));
        load();
      });
    });

    async function handle(report, approve) {
      const ok = await Dialog.confirm({
        title: approve ? t("下架这条消息") : t("驳回这条举报"),
        message: approve
          ? t("消息内容会被清空，对方会看到「已撤回」，发送者与举报人都会收到通知。")
          : t("消息保留，举报人会收到「未发现问题」的通知。"),
        confirmText: approve ? t("下架") : t("驳回"),
        danger: approve,
      });
      if (!ok) return;
      try {
        await api.post(`/api/admin/chat-reports/${report.id}/${approve ? "approve" : "reject"}`, {
          reason: "",
        });
        Toast.success(approve ? t("已下架") : t("已驳回"));
        load();
        void refreshNoticeBadge();
      } catch (err) {
        Toast.error(err?.message || t("操作失败"));
      }
    }

    const STATUS = {
      pending: H`<span class="admin-badge is-warn">待处理</span>`,
      approved: H`<span class="admin-badge is-banned">已下架</span>`,
      rejected: H`<span class="admin-badge">已驳回</span>`,
    };

    function rowHtml(item) {
      return H`
        <div class="admin-row admin-row--creport" data-id="${item.id}">
          <span class="admin-user">
            <span class="admin-user__avatar"><svg class="icon"><use href="#i-chat"/></svg></span>
            <span class="admin-user__main">
              <span class="admin-user__name">${escapeHtml(item.target?.displayName || "")} <span class="muted">· ${escapeHtml(item.conversationTitle || "")}</span></span>
              <span class="admin-user__meta">${escapeHtml(item.snapshot || "")}</span>
            </span>
          </span>
          <span class="muted">${escapeHtml(item.reporter?.displayName || "")}</span>
          <span class="admin-reason">${escapeHtml(item.reason || "")}</span>
          <span class="muted">${formatTime(item.createdAt)}</span>
          <span>${STATUS[item.status] || item.status}</span>
          <span class="admin-row__ops">
            ${
              item.status === "pending"
                ? H`<button class="icon-btn" type="button" data-approve title="${t("下架")}">
                     <svg class="icon"><use href="#i-check"/></svg></button>
                   <button class="icon-btn" type="button" data-reject title="${t("驳回")}">
                     <svg class="icon"><use href="#i-close"/></svg></button>`
                : ""
            }
          </span>
        </div>`;
    }

    let chatReportsLoadSeq = 0;
    async function load() {
      const seq = ++chatReportsLoadSeq;
      tableEl.innerHTML = loading();
      const params = new URLSearchParams({
        page: String(state.chatReports.page),
        pageSize: String(PAGE_SIZE),
        status: state.chatReports.filter,
      });
      let data;
      try {
        data = await api.get(`/api/admin/chat-reports?${params}`);
      } catch (err) {
        if (seq !== chatReportsLoadSeq) return;
        tableEl.innerHTML = errorBlock(err.message);
        pagerEl.innerHTML = "";
        return;
      }
      if (seq !== chatReportsLoadSeq || state.auditSection !== "chat" || !panel.isConnected) return;
      state.chatReports.total = data.total;
      countEl.textContent = t("{n} 条举报", { n: data.total });
      setSub(
        `${t("{n} 条聊天举报", { n: data.total })} · ${t(
          FILTERS.find((f) => f.id === state.chatReports.filter)?.label || "全部"
        )}`
      );

      if (!data.items.length) {
        tableEl.innerHTML = H`
          <div class="empty">
            <div class="empty__art"><svg class="icon"><use href="#i-chat"/></svg></div>
            <div class="empty__title">${t("没有聊天举报")}</div>
            <div class="empty__desc">${t("用户在聊天里举报消息后会出现在这里等待审核。")}</div>
          </div>`;
        pagerEl.innerHTML = "";
        return;
      }

      tableEl.innerHTML = H`
        <div class="admin-table">
          <div class="admin-row admin-row--head admin-row--creport">
            <span>被举报消息</span><span>举报人</span><span>理由</span><span>时间</span>
            <span>状态</span><span></span>
          </div>
          ${data.items.map(rowHtml).join("")}
        </div>`;

      tableEl.querySelectorAll(".admin-row[data-id]").forEach((row) => {
        const report = data.items.find((item) => item.id === Number(row.dataset.id));
        if (!report) return;
        row.querySelector("[data-approve]")?.addEventListener("click", () => void handle(report, true));
        row.querySelector("[data-reject]")?.addEventListener("click", () => void handle(report, false));
      });

      pagerEl.innerHTML = pagerHtml(state.chatReports.page, data.total, PAGE_SIZE);
      pagerEl.querySelectorAll("[data-page]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const page = Number(btn.dataset.page);
          if (!page || page === state.chatReports.page) return;
          state.chatReports.page = page;
          load();
        });
      });
    }

    load();
  }

  function reportRowHtml(report) {
    const iconName = report.icon || (report.isFolder ? "i-folder" : "i-file");
    const previewHref = report.nodeId
      ? H`/api/admin/reports/${report.id}/preview?nodeId=${report.nodeId}`
      : H`/api/admin/reports/${report.id}/preview`;
    // 图片直接给缩略图，审核时一眼能看出内容；点开就是原图
    const visual =
      report.previewKind === "image"
        ? H`<a class="admin-thumb" href="${previewHref}" target="_blank" rel="noopener" title="查看原图">
             <img src="/api/admin/reports/${report.id}/thumb?w=96${
            report.nodeId ? H`&nodeId=${report.nodeId}` : ""
          }" alt="" loading="lazy">
           </a>`
        : H`<span class="admin-fileicon" data-kind="${iconName.replace(/^i-/, "")}">${svgIcon(iconName)}</span>`;
    const kindLabel = t(PREVIEW_LABEL[report.previewKind] || "文件");
    // 单文件能看到确切大小；文件夹/合集只报总量，点开才看清单
    const metaLine = report.blobSha256
      ? H`${kindLabel} · ${formatBytes(report.size)}`
      : t("合集 · 共 {size}", { size: formatBytes(report.size) });
    const hash = report.blobSha256
      ? H`<div class="report-hash" data-copy-hash title="点击复制完整哈希">${escapeHtml(
          report.blobSha256.slice(0, 16)
        )}…${escapeHtml(report.blobSha256.slice(-8))}</div>
         <div class="admin-user__meta">${t("{n} 处引用", { n: report.refCount })}</div>`
      : H`<div class="admin-user__meta">合集分享不记单个哈希</div>
         <div class="admin-user__meta">${t("共 {size}", { size: formatBytes(report.size) })}</div>`;
    const reason = report.reason
      ? H`<div class="report-reason" title="${escapeHtml(report.reason)}">${escapeHtml(report.reason)}</div>`
      : H`<div class="report-reason muted">未填写理由</div>`;
    const reporter = `${escapeHtml(report.reporter || t("匿名"))}${
      report.reporterIp ? H` · ${escapeHtml(report.reporterIp)}` : ""
    }`;
    const isQuick = report.source === "quick";
    const sourceLabel = isQuick ? t("取件码") : t("链接");
    const shareState = report.shareActive
      ? H`<span class="admin-badge is-warn">${t("{label}仍有效", { label: sourceLabel })}</span>`
      : H`<span class="admin-badge">${t("{label}已失效", { label: sourceLabel })}</span>`;
    const actions = [];
    if (report.status === "pending") {
      actions.push(
        H`<button class="btn btn--danger btn--sm" type="button" data-approve>通过并拉黑</button>`,
        H`<button class="btn btn--sm" type="button" data-reject>驳回</button>`
      );
    } else if (report.status === "approved" && report.blocked && report.blobSha256) {
      actions.push(H`<button class="btn btn--sm" type="button" data-unblock>解除拉黑</button>`);
    }
    return H`
      <div class="admin-row admin-row--report" data-id="${report.id}">
        <div class="admin-user">
          ${visual}
          <div style="min-width:0">
            <div class="admin-user__name" title="${escapeHtml(report.firstName)}">${escapeHtml(report.firstName)}</div>
            <div class="admin-user__meta">${metaLine} · ${shareState}</div>
          </div>
        </div>
        <div>${hash}</div>
        <div style="min-width:0">
          ${reason}
          <div class="admin-user__meta">${reporter}</div>
        </div>
        <div class="admin-cell">${formatTime(report.createdAt)}</div>
        <div class="report-actions">
          ${REPORT_STATUS_BADGE[report.status] || ""}
          ${actions.join("")}
        </div>
      </div>`;
  }

  async function approveReport(report, reload) {
    const detail = report.isFolder
      ? H`审核通过后该分享链接会立即失效（文件夹分享不涉及文件哈希）。`
      : `${t("审核通过后：")}
        <div class="dialog__hint">${t("· 哈希 {hash} 会被拉黑", {
          hash: `<span class="code-display" style="display:inline;padding:2px 8px">${escapeHtml(
            report.blobSha256 || ""
          )}</span>`,
        })}</div>
        <div class="dialog__hint">${t("· 该文件的所有分享链接立即失效，且不能再被分享、转存")}</div>
        <div class="dialog__hint">${t("· 文件本体不删除，分享者自己的网盘仍可查看和下载")}</div>`;
    const ok = await Dialog.confirm({
      title: "确认举报通过？",
      message: t("「{name}」{detail}", { name: `<b>${escapeHtml(report.firstName)}</b>`, detail }),
      confirmText: "通过举报并拉黑",
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await api.post(`/api/admin/reports/${report.id}/approve`);
      Toast.success(res.blocked ? "已拉黑该文件哈希" : "已通过，分享已失效");
      reload();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async function rejectReport(report, reload) {
    const ok = await Dialog.confirm({
      title: "驳回举报",
      message: t("将把「{name}」的举报标记为已驳回，分享不受影响。", {
        name: `<b>${escapeHtml(report.firstName)}</b>`,
      }),
      confirmText: "驳回举报",
    });
    if (!ok) return;
    try {
      await api.post(`/api/admin/reports/${report.id}/reject`);
      Toast.success("已驳回该举报");
      reload();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async function unblockHash(report, reload) {
    const ok = await Dialog.confirm({
      title: "解除拉黑",
      message: t("解除后哈希 {hash} 对应的文件可以重新被分享。", {
        hash: `<b>${escapeHtml(report.blobSha256 || "")}</b>`,
      }),
      confirmText: "解除拉黑",
      danger: true,
    });
    if (!ok) return;
    try {
      await api.post(`/api/admin/blacklist/${report.blobSha256}/unblock`);
      Toast.success("已解除拉黑");
      reload();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async function showReportDetail(report) {
    let files = null;
    try {
      files = await api.get(`/api/admin/reports/${report.id}/files`);
    } catch (err) {
      Toast.error(err.message);
      return;
    }
    const items = files.items || [];
    const fileRows = items.length
      ? items
          .map((f) => {
            const iconName = f.icon || "i-file";
            const visual =
              f.previewKind === "image" && !f.missing
                ? H`<img class="report-file__thumb" src="/api/admin/reports/${report.id}/thumb?nodeId=${f.nodeId}&w=120" alt="" loading="lazy">`
                : H`<span class="admin-fileicon" data-kind="${iconName.replace(/^i-/, "")}">${svgIcon(
                    iconName
                  )}</span>`;
            const open = f.missing
              ? H`<span class="admin-user__meta">内容已删除</span>`
              : H`<a class="btn btn--subtle btn--sm" href="/api/admin/reports/${report.id}/preview?nodeId=${
                  f.nodeId
                }" target="_blank" rel="noopener">打开</a>`;
            return H`
              <div class="report-file">
                ${visual}
                <div class="report-file__main">
                  <div class="report-file__name" title="${escapeHtml(f.label || f.name)}">${escapeHtml(
              f.label || f.name
            )}</div>
                  <div class="admin-user__meta">${t(PREVIEW_LABEL[f.previewKind] || "文件")} · ${formatBytes(
              f.size
            )}</div>
                </div>
                ${open}
              </div>`;
          })
          .join("")
      : H`<div class="admin-user__meta">这个分享里的内容已经被删除了。</div>`;

    await Dialog.alert({
      title: t("举报详情 · {name}", { name: escapeHtml(report.firstName) }),
      message: H`
        <div class="dialog__hint">${
          report.source === "quick"
            ? t("快传取件码 {code}（{state}）", {
                code: escapeHtml(report.code || ""),
                state: t(report.shareActive ? "仍有效" : "已失效"),
              })
            : t("分享链接 /s/{token}（{state}）", {
                token: escapeHtml(report.token),
                state: t(report.shareActive ? "仍有效" : "已失效"),
              })
        }</div>
        ${
          report.blobSha256
            ? H`<div class="dialog__hint">${t("哈希值：{hash}", {
                hash: `<span class="code-display code-display--hash">${escapeHtml(report.blobSha256)}</span>`,
              })}</div>`
            : H`<div class="dialog__hint">类型：文件夹 / 合集分享</div>`
        }
        <div class="dialog__hint">${t("举报理由：{reason}", { reason: escapeHtml(report.reason || t("未填写")) })}</div>
        <div class="dialog__hint">${t("举报人：{who}", { who: escapeHtml(report.reporter || t("匿名")) })}${
        report.reporterIp ? H` · IP ${escapeHtml(report.reporterIp)}` : ""
      }</div>
        <div class="dialog__hint">${t("时间：{when}", { when: formatTime(report.createdAt) })}${
        report.handledAt
          ? H` · ${t("处理：{who} {when}", {
              who: escapeHtml(report.handledBy || "—"),
              when: formatTime(report.handledAt),
            })}`
          : ""
      }</div>
        <div class="report-detail__head">
          ${t("被举报内容 · {summary}", {
            summary: items.length
              ? t("{n} 个文件 · {size}", {
                  n: items.length,
                  size: formatBytes(items.reduce((sum, f) => sum + (f.size || 0), 0)),
                })
              : t("无"),
          })}
        </div>
        <div class="report-files">${fileRows}</div>`,
      confirmText: "关闭",
    });
  }

  /* ---------------------------------------------------------------- */
  /* 审计日志                                                          */
  /* ---------------------------------------------------------------- */
  async function ensureActions() {
    if (state.actions) return state.actions;
    try {
      const data = await api.get("/api/admin/logs/actions");
      state.actions = data.items || [];
    } catch {
      state.actions = [];
    }
    return state.actions;
  }

  /* ---------------------------------------------------------------- */
  /* 意见反馈                                                          */
  /* ---------------------------------------------------------------- */
  const FEEDBACK_FILTERS = [
    { id: "pending", label: "待处理" },
    { id: "resolved", label: "已处理" },
    { id: "all", label: "全部" },
  ];

  async function showFeedback() {
    panel.innerHTML = H`
      <div class="admin-toolbar">
        <div class="admin-chips">
          ${FEEDBACK_FILTERS.map(
            (f) =>
              H`<button class="admin-chip ${state.feedback.filter === f.id ? "is-active" : ""}" type="button" data-filter="${f.id}">${t(f.label)}</button>`
          ).join("")}
        </div>
        <div class="grow"></div>
        <span class="admin-count" data-count></span>
      </div>
      <div data-list>${loading()}</div>
      <div class="admin-pager" data-pager></div>`;

    const listEl = panel.querySelector("[data-list]");
    const countEl = panel.querySelector("[data-count]");
    const pagerEl = panel.querySelector("[data-pager]");

    panel.querySelectorAll("[data-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.feedback.filter = btn.dataset.filter;
        state.feedback.page = 1;
        panel.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("is-active", b === btn));
        loadFeedback();
      });
    });

    let feedbackLoadSeq = 0;
    async function loadFeedback() {
      const seq = ++feedbackLoadSeq;
      listEl.innerHTML = loading();
      const params = new URLSearchParams({
        status: state.feedback.filter,
        page: String(state.feedback.page),
        pageSize: String(PAGE_SIZE),
      });
      let data;
      try {
        data = await api.get(`/api/admin/feedback?${params}`);
      } catch (err) {
        if (seq === feedbackLoadSeq && state.tab === "feedback") {
          listEl.innerHTML = errorBlock(err.message);
          pagerEl.innerHTML = "";
        }
        return;
      }
      if (seq !== feedbackLoadSeq || state.tab !== "feedback") return;
      countEl.textContent = t("{n} 条反馈", { n: data.total });
      setSub(
        `${t("{n} 条反馈", { n: data.total })} · ${t(
          FEEDBACK_FILTERS.find((f) => f.id === state.feedback.filter)?.label || "全部"
        )}`
      );

      if (!data.items.length) {
        listEl.innerHTML = H`
          <div class="empty">
            <div class="empty__art"><svg class="icon"><use href="#i-mail"/></svg></div>
            <div class="empty__title">暂无反馈</div>
            <div class="empty__desc">用户从「意见反馈」页提交后会出现在这里。</div>
          </div>`;
        pagerEl.innerHTML = "";
        return;
      }

      listEl.innerHTML = H`<div class="feedback-list admin-feedback">${data.items
        .map(
          (item) => H`
          <article class="fb-item" data-fb="${item.id}">
            <div class="fb-item__top">
              <span class="fb-tag fb-tag--${escapeHtml(item.kind)}">${escapeHtml(t(item.kindLabel))}</span>
              <span class="fb-status ${item.status ? "is-done" : "is-pending"}">${escapeHtml(t(item.statusLabel))}</span>
              <span class="fb-item__user">${escapeHtml(item.displayName || item.username || t("未知用户"))}${
                item.displayName && item.displayName !== item.username
                  ? H` <span class="muted">@${escapeHtml(item.username)}</span>`
                  : ""
              }</span>
              <span class="fb-item__time">${escapeHtml(formatTime(item.createdAt))}</span>
            </div>
            ${item.title ? H`<div class="fb-item__title">${escapeHtml(item.title)}</div>` : ""}
            <p class="fb-item__content">${escapeHtml(item.content)}</p>
            ${
              item.contact
                ? H`<div class="fb-item__meta">${t("联系方式：{value}", {
                    value: escapeHtml(item.contact),
                  })}</div>`
                : ""
            }
            <div class="fb-item__actions">
              ${
                item.status
                  ? H`<button class="btn btn--subtle btn--sm" type="button" data-reopen>重新打开</button>`
                  : H`<button class="btn btn--accent btn--sm" type="button" data-resolve>标记已处理</button>`
              }
              <button class="btn btn--subtle btn--sm" type="button" data-delete>删除</button>
            </div>
          </article>`
        )
        .join("")}</div>`;

      listEl.querySelectorAll("[data-fb]").forEach((card) => {
        const id = Number(card.dataset.fb);
        const item = data.items.find((entry) => entry.id === id);
        if (!item) return;

        card.querySelector("[data-resolve]")?.addEventListener("click", () => updateFeedback(item, 1));
        card.querySelector("[data-reopen]")?.addEventListener("click", () => updateFeedback(item, 0));
        card.querySelector("[data-delete]")?.addEventListener("click", async () => {
          const ok = await Dialog.confirm({
            title: "删除这条反馈",
            message: t("来自 {who} 的反馈将被永久删除，不可恢复。", {
              who: `<b>${escapeHtml(item.displayName || item.username || t("用户"))}</b>`,
            }),
            confirmText: "删除",
            danger: true,
          });
          if (!ok) return;
          try {
            await api.del(`/api/admin/feedback/${item.id}`);
            Toast.success("反馈已删除");
            loadFeedback();
          } catch (err) {
            Toast.error(err.message);
          }
        });
      });

      pagerEl.innerHTML = pagerHtml(state.feedback.page, data.total, PAGE_SIZE);
      pagerEl.querySelectorAll("[data-page]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const page = Number(btn.dataset.page);
          if (!page || page === state.feedback.page) return;
          state.feedback.page = page;
          loadFeedback();
        });
      });
    }

    async function updateFeedback(item, status) {
      try {
        await api.patch(`/api/admin/feedback/${item.id}`, { status });
        Toast.success(status ? "已标记为已处理" : "已重新打开");
        loadFeedback();
      } catch (err) {
        Toast.error(err.message);
      }
    }

    loadFeedback();
  }

  /* ---------------------------------------------------------------- */
  /* 扩容申请                                                          */
  /* ---------------------------------------------------------------- */
  const QUOTA_FILTERS = [
    { id: "pending", label: "待审核" },
    { id: "approved", label: "已通过" },
    { id: "rejected", label: "已拒绝" },
    { id: "all", label: "全部" },
  ];
  const QUOTA_STATUS = {
    pending: { label: "待审核", cls: "is-pending" },
    approved: { label: "已通过", cls: "is-approved" },
    rejected: { label: "已拒绝", cls: "is-rejected" },
  };

  async function showQuotaRequests() {
    panel.innerHTML = H`
      <div class="admin-toolbar">
        <div class="admin-chips">
          ${QUOTA_FILTERS.map(
            (f) =>
              H`<button class="admin-chip ${state.quota.filter === f.id ? "is-active" : ""}" type="button" data-filter="${f.id}">${t(f.label)}</button>`
          ).join("")}
        </div>
        <div class="grow"></div>
        <span class="admin-count" data-count></span>
      </div>
      <div data-list>${loading()}</div>
      <div class="admin-pager" data-pager></div>`;

    const listEl = panel.querySelector("[data-list]");
    const countEl = panel.querySelector("[data-count]");
    const pagerEl = panel.querySelector("[data-pager]");

    panel.querySelectorAll("[data-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.quota.filter = btn.dataset.filter;
        state.quota.page = 1;
        panel.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("is-active", b === btn));
        loadQuota();
      });
    });

    // 筛选 / 翻页的回包序号：慢的旧请求不能覆盖新筛选下的列表
    let quotaLoadSeq = 0;
    async function loadQuota() {
      const seq = ++quotaLoadSeq;
      listEl.innerHTML = loading();
      const params = new URLSearchParams({
        status: state.quota.filter,
        page: String(state.quota.page),
        pageSize: String(PAGE_SIZE),
      });
      let data;
      try {
        data = await api.get(`/api/admin/quota-requests?${params}`);
      } catch (err) {
        if (seq !== quotaLoadSeq || state.tab !== "quota") return;
        listEl.innerHTML = errorBlock(err.message);
        pagerEl.innerHTML = "";
        return;
      }
      if (seq !== quotaLoadSeq || state.tab !== "quota") return;
      countEl.textContent = t("{n} 条申请", { n: data.total });
      setSub(
        `${t("{n} 条申请", { n: data.total })} · ${t(
          QUOTA_FILTERS.find((f) => f.id === state.quota.filter)?.label || "全部"
        )}`
      );
      if (!data.items.length) {
        listEl.innerHTML = H`
          <div class="empty">
            <div class="empty__art"><svg class="icon"><use href="#i-database"/></svg></div>
            <div class="empty__title">暂无扩容申请</div>
            <div class="empty__desc">用户在「存储扩容」页提交后会出现在这里。</div>
          </div>`;
        pagerEl.innerHTML = "";
        return;
      }
      listEl.innerHTML = H`<div class="feedback-list admin-feedback">${data.items
        .map((item) => {
          const st = QUOTA_STATUS[item.status] || QUOTA_STATUS.pending;
          return H`
          <article class="fb-item" data-qr="${item.id}">
            <div class="fb-item__top">
              <span class="fb-item__user">${escapeHtml(item.displayName || item.username || t("未知用户"))}${
                item.displayName && item.displayName !== item.username
                  ? H` <span class="muted">@${escapeHtml(item.username)}</span>`
                  : ""
              }</span>
              <span class="fb-tag">${t("申请增加 {amount}", { amount: formatBytes(item.requestedBytes) })}</span>
              <span class="task-status ${st.cls}">${t(st.label)}</span>
              <span class="fb-item__time">${escapeHtml(formatTime(item.createdAt))}</span>
            </div>
            <p class="fb-item__content">${escapeHtml(item.reason)}</p>
            <div class="fb-item__meta">${t("当前已用 {used} / 有效配额 {quota}", {
              used: formatBytes(item.usedBytes || 0),
              quota: formatBytes(item.quotaBytes || 0),
            })}</div>
            ${item.approvedBytes != null
              ? H`<div class="fb-item__meta">${t("批准增加：{amount}", { amount: formatBytes(item.approvedBytes) })}</div>`
              : ""}
            ${item.reply ? H`<div class="fb-item__meta">${t("管理员回复：{reply}", { reply: escapeHtml(item.reply) })}</div>` : ""}
            ${item.status === "pending"
              ? H`<div class="fb-item__actions">
                  <button class="btn btn--accent btn--sm" type="button" data-quota-approve>${t("通过")}</button>
                  <button class="btn btn--subtle btn--sm" type="button" data-quota-reject>${t("拒绝")}</button>
                </div>`
              : ""}
          </article>`;
        })
        .join("")}</div>`;

      listEl.querySelectorAll("[data-qr]").forEach((card) => {
        const id = Number(card.dataset.qr);
        const item = data.items.find((entry) => entry.id === id);
        if (!item) return;
        card.querySelector("[data-quota-approve]")?.addEventListener("click", () => reviewQuota(item, true));
        card.querySelector("[data-quota-reject]")?.addEventListener("click", () => reviewQuota(item, false));
      });
      pagerEl.innerHTML = pagerHtml(state.quota.page, data.total, PAGE_SIZE);
      pagerEl.querySelectorAll("[data-page]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const page = Number(btn.dataset.page);
          if (!page || page === state.quota.page) return;
          state.quota.page = page;
          loadQuota();
        });
      });
    }

    async function reviewQuota(item, approve) {
      const who = escapeHtml(item.displayName || item.username || t("用户"));
      let payload;
      if (approve) {
        const requestedGb = Math.round((item.requestedBytes / GB) * 100) / 100;
        const result = await Dialog.form({
          title: t("通过扩容申请 · {name}", { name: who }),
          message: t("当前已用 {used}，有效配额 {quota}。可以修改批准增加的容量。", {
            used: formatBytes(item.usedBytes || 0),
            quota: formatBytes(item.quotaBytes || 0),
          }),
          confirmText: t("通过并增加配额"),
          fields: [
            {
              name: "gb",
              label: t("批准增加（GB）"),
              type: "number",
              value: String(requestedGb),
              validate: (value) => {
                const num = Number(value);
                if (!String(value).trim() || !Number.isFinite(num) || num <= 0) return t("请输入大于 0 的数字");
                if (num < 1) return t("批准额度至少为 1 GB");
                if (num > 102400) return t("配额不能超过 102400 GB");
                return null;
              },
            },
            { name: "reply", label: t("管理员回复（选填）"), type: "textarea", rows: 3, maxlength: 500, value: "" },
          ],
        });
        if (!result) return;
        payload = {
          approve: true,
          approvedBytes: Math.round(Number(result.gb) * GB),
          reply: result.reply || "",
        };
      } else {
        const result = await Dialog.form({
          title: t("拒绝扩容申请 · {name}", { name: who }),
          confirmText: t("确认拒绝"),
          danger: true,
          fields: [
            { name: "reply", label: t("拒绝原因（选填）"), type: "textarea", rows: 3, maxlength: 500, value: "" },
          ],
        });
        if (!result) return;
        payload = { approve: false, reply: result.reply || "" };
      }
      try {
        await api.post(`/api/admin/quota-requests/${item.id}/review`, payload);
        Toast.success(approve ? t("已通过扩容申请") : t("已拒绝扩容申请"));
        void refreshNoticeBadge();
        loadQuota();
      } catch (err) {
        Toast.error(err.message);
      }
    }

    loadQuota();
  }

  /* ---------------------------------------------------------------- */
  /* 任务中心                                                          */
  /* ---------------------------------------------------------------- */
  const TASK_VIEWS = [
    { id: "list", label: "任务列表" },
    { id: "submissions", label: "提交审核" },
  ];
  const TASK_SUB_FILTERS = [
    { id: "pending", label: "待审核" },
    { id: "completed", label: "已通过" },
    { id: "rejected", label: "未通过" },
    { id: "all", label: "全部" },
  ];
  const TASK_TYPE_LABELS = {
    checkin: "每日签到",
    upload: "上传文件",
    share: "分享文件",
    profile: "完善资料",
    reading: "阅读确认",
    manual: "管理员审核",
    simple: "一键完成",
  };
  const TASK_REPEAT_LABELS = {
    once: "一次性",
    daily: "每日可做",
    weekly: "每周可做",
    unlimited: "可重复",
  };
  const TASK_SUB_STATUS = {
    pending: { label: "待审核", cls: "is-pending" },
    completed: { label: "已通过", cls: "is-approved" },
    rejected: { label: "未通过", cls: "is-rejected" },
  };
  const PROFILE_LABELS = {
    email: "绑定邮箱",
    avatar: "设置头像",
    bio: "填写简介",
    password: "设置登录密码",
    two_factor: "开启两步验证",
  };

  function toLocalInput(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function taskConditionText(task) {
    const cond = task.condition || {};
    if (task.taskType === "upload") {
      return cond.metric === "bytes"
        ? t("累计上传 {size}", { size: formatBytes(cond.target || 0) })
        : t("上传 {n} 个文件", { n: cond.target || 0 });
    }
    if (task.taskType === "share") {
      return cond.action === "save"
        ? t("转存他人分享 {n} 次", { n: cond.target || 0 })
        : t("创建分享 {n} 次", { n: cond.target || 0 });
    }
    if (task.taskType === "profile") {
      const names = (cond.items || []).map((key) => t(PROFILE_LABELS[key] || key)).join(t("、"));
      return t("完成资料项：{items}", { items: names });
    }
    return t("按任务说明完成");
  }

  function taskFormHtml(task, open) {
    const current = task || {};
    const type = current.taskType || "simple";
    const cond = current.condition || {};
    const repeat = current.repeatType || "once";
    const rewardGb = task ? Math.round((task.rewardBytes / GB) * 100) / 100 : 1;
    const expireDays = task?.rewardExpireDays ?? 0;
    const stats = task?.stats || {};
    const locked = Boolean(task && Number(stats.total || 0) > 0);
    const uploadMetric = type === "upload" ? cond.metric || "count" : "count";
    const uploadTarget =
      type === "upload"
        ? uploadMetric === "bytes"
          ? Math.round((Number(cond.target || 10 * MB) / MB) * 100) / 100
          : Number(cond.target || 10)
        : 10;
    const shareAction = type === "share" ? cond.action || "create" : "create";
    const shareTarget = type === "share" ? Number(cond.target || 1) : 1;
    const profileItems = type === "profile" ? cond.items || [] : [];
    const option = (value, label, selected) =>
      `<option value="${escapeHtml(value)}" ${value === selected ? "selected" : ""}>${escapeHtml(t(label))}</option>`;
    return H`
      <section class="settings-card" data-task-editor ${open ? "" : "hidden"}>
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-star"/></svg>${task ? t("编辑任务") : t("新建任务")}</div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">${t("任务标题")}</span>
            <span class="textbox"><input data-task-field="title" maxlength="120" value="${escapeHtml(current.title || "")}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("任务类型")}</span>
            <select class="selectbox" data-task-field="taskType" ${locked ? "disabled" : ""}>
              ${Object.entries(TASK_TYPE_LABELS).map(([value, label]) => option(value, label, type)).join("")}
            </select>
            ${locked ? H`<span class="field__hint">${t("任务已有记录，任务类型与重复周期不可修改")}</span>` : ""}
          </label>
          <label class="field">
            <span class="field__label">${t("奖励容量（GB）")}</span>
            <span class="textbox admin-unit">
              <input type="number" min="0.01" step="0.01" data-task-field="rewardGb" value="${rewardGb}">
              <span class="admin-unit__suffix">GB</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">${t("奖励时效（天，0=永久）")}</span>
            <span class="textbox admin-unit">
              <input type="number" min="0" max="3650" step="1" data-task-field="rewardExpireDays" value="${expireDays}">
              <span class="admin-unit__suffix">${t("天")}</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">${t("重复周期")}</span>
            <select class="selectbox" data-task-field="repeatType" ${locked ? "disabled" : ""}>
              ${Object.entries(TASK_REPEAT_LABELS).map(([value, label]) => option(value, label, repeat)).join("")}
            </select>
          </label>
          <label class="field">
            <span class="field__label">${t("排序（小的在前）")}</span>
            <span class="textbox"><input type="number" step="1" data-task-field="sortOrder" value="${current.sortOrder ?? 0}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("开始时间（选填）")}</span>
            <span class="textbox"><input type="datetime-local" data-task-field="startsAt" value="${toLocalInput(current.startsAt)}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("结束时间（选填）")}</span>
            <span class="textbox"><input type="datetime-local" data-task-field="endsAt" value="${toLocalInput(current.endsAt)}"></span>
          </label>
          <label class="field" style="grid-column:1/-1">
            <span class="field__label">${t("任务内容 / 说明")}</span>
            <textarea class="feedback-textarea" data-task-field="description" rows="4" maxlength="4000"
              placeholder="${t("用户在任务卡片里看到的具体要求或阅读内容")}">${escapeHtml(current.description || "")}</textarea>
          </label>
        </div>
        {/* 条件分组统一放在一个预留高度的容器里：切换任务类型时显隐分组
            不会把下方的「启用任务 / 保存」顶得上下跳（0.8.6 视觉修复 M4） */}
        <div class="admin-cond-zone" data-cond-zone>
          <div class="admin-form-grid" data-cond-group="upload" ${type === "upload" ? "" : "hidden"}>
            <label class="field">
              <span class="field__label">${t("上传条件")}</span>
              <select class="selectbox" data-cond="metric">
                ${option("count", "上传文件数", uploadMetric)}
                ${option("bytes", "累计上传大小（MB）", uploadMetric)}
              </select>
            </label>
            <label class="field">
              <span class="field__label" data-cond-target-label>${uploadMetric === "bytes" ? t("目标大小（MB）") : t("目标文件数")}</span>
              <span class="textbox"><input type="number" min="1" step="1" data-cond="targetNum" value="${uploadTarget}"></span>
            </label>
          </div>
          <div class="admin-form-grid" data-cond-group="share" ${type === "share" ? "" : "hidden"}>
            <label class="field">
              <span class="field__label">${t("分享行为")}</span>
              <select class="selectbox" data-cond="action">
                ${option("create", "创建分享", shareAction)}
                ${option("save", "转存他人分享", shareAction)}
              </select>
            </label>
            <label class="field">
              <span class="field__label">${t("目标次数")}</span>
              <span class="textbox"><input type="number" min="1" step="1" data-cond="targetNum" value="${shareTarget}"></span>
            </label>
          </div>
          <div class="admin-form-grid" data-cond-group="profile" ${type === "profile" ? "" : "hidden"}>
            <div class="field" style="grid-column:1/-1">
              <span class="field__label">${t("需要完成的资料项")}</span>
              <div class="task-checks">
                ${Object.entries(PROFILE_LABELS)
                  .map(
                    ([key, label]) =>
                      H`<label class="task-check">
                        <input type="checkbox" data-cond="profileItem" value="${key}" ${profileItems.includes(key) ? "checked" : ""}>
                        <span>${escapeHtml(t(label))}</span>
                      </label>`
                  )
                  .join("")}
              </div>
            </div>
          </div>
          <p class="admin-cond-hint" data-cond-none hidden>${t("这类任务没有额外完成条件，用户直接点击完成即可")}</p>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("启用任务")}</div>
            <div class="setting-row__desc">${t("停用后用户看不到该任务，已发放的奖励不受影响")}</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-task-field="enabled" ${task ? (task.enabled ? "checked" : "") : "checked"}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="admin-card__foot">
          <button class="btn btn--subtle" type="button" data-task-cancel>${t("取消")}</button>
          <button class="btn btn--accent" type="button" data-task-save>${t("保存任务")}</button>
        </div>
      </section>`;
  }

  function collectTaskForm(editor) {
    const val = (name) => editor.querySelector(`[data-task-field="${name}"]`)?.value ?? "";
    const title = val("title").trim();
    if (!title) throw new Error(t("请填写任务标题"));
    const taskType = val("taskType");
    const condition = {};
    if (taskType === "upload") {
      const group = editor.querySelector('[data-cond-group="upload"]');
      const metric = group.querySelector('[data-cond="metric"]').value;
      const raw = Number(group.querySelector('[data-cond="targetNum"]').value);
      if (!Number.isFinite(raw) || raw <= 0) throw new Error(t("请填写大于 0 的目标值"));
      condition.metric = metric;
      condition.target = metric === "bytes" ? Math.round(raw * MB) : Math.round(raw);
    } else if (taskType === "share") {
      const group = editor.querySelector('[data-cond-group="share"]');
      const action = group.querySelector('[data-cond="action"]').value;
      const raw = Number(group.querySelector('[data-cond="targetNum"]').value);
      if (!Number.isFinite(raw) || raw <= 0) throw new Error(t("请填写大于 0 的目标次数"));
      condition.action = action;
      condition.target = Math.round(raw);
    } else if (taskType === "profile") {
      const items = [...editor.querySelectorAll('[data-cond="profileItem"]:checked')].map((x) => x.value);
      if (!items.length) throw new Error(t("至少选择一个资料项"));
      condition.items = items;
    }
    const gb = Number(val("rewardGb"));
    if (!Number.isFinite(gb) || gb <= 0) throw new Error(t("请输入大于 0 的奖励容量"));
    const expireDays = Number(val("rewardExpireDays") || 0);
    if (!Number.isInteger(expireDays) || expireDays < 0 || expireDays > 3650) {
      throw new Error(t("奖励时效须在 0–3650 天之间"));
    }
    const startsAt = val("startsAt") ? new Date(val("startsAt")).toISOString() : null;
    const endsAt = val("endsAt") ? new Date(val("endsAt")).toISOString() : null;
    if (startsAt && endsAt && new Date(endsAt) <= new Date(startsAt)) {
      throw new Error(t("结束时间必须晚于开始时间"));
    }
    return {
      title,
      description: val("description").trim(),
      taskType,
      condition,
      rewardBytes: Math.round(gb * GB),
      rewardExpireDays: expireDays,
      repeatType: val("repeatType"),
      startsAt,
      endsAt,
      enabled: Boolean(editor.querySelector('[data-task-field="enabled"]')?.checked),
      sortOrder: Math.round(Number(val("sortOrder") || 0)) || 0,
    };
  }

  async function showTasks() {
    panel.innerHTML = H`
      <div class="admin-toolbar">
        <div class="admin-chips">
          ${TASK_VIEWS.map(
            (v) =>
              H`<button class="admin-chip ${state.tasksView === v.id ? "is-active" : ""}" type="button" data-task-view="${v.id}">${t(v.label)}</button>`
          ).join("")}
        </div>
        <div class="grow"></div>
      </div>
      <div data-body>${loading()}</div>`;

    const bodyEl = panel.querySelector("[data-body]");
    const canManageTasks = adminCan("tasks.manage");
    let taskItems = [];
    let editing = null;
    let formOpen = false;

    panel.querySelectorAll("[data-task-view]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.tasksView = btn.dataset.taskView;
        panel.querySelectorAll("[data-task-view]").forEach((b) => b.classList.toggle("is-active", b === btn));
        const targetHash =
          state.tasksView === "submissions" ? "#/admin/tasks/submissions" : "#/admin/tasks";
        if (location.hash !== targetHash) {
          history.replaceState(null, "", `${location.pathname}${location.search}${targetHash}`);
        }
        if (state.tasksView === "submissions") loadSubmissions();
        else loadTasks();
      });
    });

    function rowHtml(task) {
      const stats = task.stats || { total: 0, completed: 0, pending: 0, rejected: 0 };
      const valid = task.rewardExpireDays > 0 ? t("限 {days} 天", { days: task.rewardExpireDays }) : t("永久");
      const windowText =
        task.startsAt || task.endsAt
          ? `${task.startsAt ? t("开始：{time}", { time: formatTime(task.startsAt) }) : ""} ${
              task.endsAt ? t("截止：{time}", { time: formatTime(task.endsAt) }) : ""
            }`.trim()
          : t("长期有效");
      return H`<article class="fb-item" data-task="${task.id}">
        <div class="fb-item__top">
          <span class="fb-item__title">${escapeHtml(task.title)}</span>
          <span class="fb-tag">${escapeHtml(t(TASK_TYPE_LABELS[task.taskType] || task.taskType))}</span>
          <span class="task-status ${task.enabled ? "is-approved" : "is-rejected"}">${task.enabled ? t("启用中") : t("已停用")}</span>
          <span class="fb-item__time">${escapeHtml(windowText)}</span>
        </div>
        ${task.description ? H`<p class="fb-item__content">${escapeHtml(task.description)}</p>` : ""}
        <div class="fb-item__meta">${t("奖励 {amount}（{valid}） · {repeat} · 已完成 {done} 次", {
          amount: formatBytes(task.rewardBytes || 0),
          valid,
          repeat: t(TASK_REPEAT_LABELS[task.repeatType] || task.repeatType),
          done: stats.completed || 0,
        })}${stats.pending ? ` · ${t("待审核 {n} 次", { n: stats.pending })}` : ""}</div>
        <div class="fb-item__meta">${t("条件：{cond}", { cond: taskConditionText(task) })}</div>
        ${canManageTasks
          ? H`<div class="fb-item__actions">
              <button class="btn btn--subtle btn--sm" type="button" data-task-edit>${t("编辑")}</button>
              <button class="btn btn--subtle btn--sm" type="button" data-task-toggle>${task.enabled ? t("停用") : t("启用")}</button>
              <button class="btn btn--subtle btn--sm" type="button" data-task-del>${t("删除")}</button>
            </div>`
          : ""}
      </article>`;
    }

    function paintTaskList() {
      bodyEl.innerHTML = H`
        <div class="admin-toolbar">
          ${canManageTasks
            ? H`<button class="btn btn--accent btn--sm" type="button" data-task-new>${t("新建任务")}</button>`
            : ""}
          <div class="grow"></div>
          <span class="admin-count">${t("共 {n} 个任务", { n: taskItems.length })}</span>
        </div>
        ${canManageTasks ? taskFormHtml(editing, formOpen) : ""}
        <div class="feedback-list admin-feedback">
          ${taskItems.length
            ? taskItems.map(rowHtml).join("")
            : H`<div class="empty">
                <div class="empty__art"><svg class="icon"><use href="#i-star"/></svg></div>
                <div class="empty__title">${t("还没有配置任务")}</div>
                <div class="empty__desc">${t("点击「新建任务」配置签到、上传、分享、资料、阅读或人工审核任务")}</div>
              </div>`}
        </div>`;
      setSub(t("{n} 个任务", { n: taskItems.length }));
      const editor = bodyEl.querySelector("[data-task-editor]");
      if (editor && formOpen) {
        const typeSel = editor.querySelector('[data-task-field="taskType"]');
        const uploadGroup = editor.querySelector('[data-cond-group="upload"]');
        const shareGroup = editor.querySelector('[data-cond-group="share"]');
        const uploadMetricSel = uploadGroup.querySelector('[data-cond="metric"]');
        const uploadTargetInput = uploadGroup.querySelector('[data-cond="targetNum"]');
        const shareTargetInput = shareGroup.querySelector('[data-cond="targetNum"]');
        const targetLabel = editor.querySelector("[data-cond-target-label]");
        const condNone = editor.querySelector("[data-cond-none]");
        const syncCond = () => {
          const type = typeSel.value;
          editor.querySelectorAll("[data-cond-group]").forEach((group) => {
            group.hidden = group.dataset.condGroup !== type;
          });
          // 签到 / 阅读 / 审核 / 一键完成没有条件分组，预留位上放一行说明
          if (condNone) condNone.hidden = ["upload", "share", "profile"].includes(type);
        };
        typeSel.addEventListener("change", () => {
          syncCond();
          const type = typeSel.value;
          // 切换任务类型时，条件目标使用新类型的默认值，避免残留旧类型数字/字节
          if (type === "upload") {
            uploadMetricSel.value = "count";
            uploadTargetInput.value = "10";
            if (targetLabel) targetLabel.textContent = t("目标文件数");
          } else if (type === "share") {
            shareGroup.querySelector('[data-cond="action"]').value = "create";
            shareTargetInput.value = "1";
          }
        });
        syncCond();
        uploadMetricSel?.addEventListener("change", (event) => {
          const metric = event.target.value;
          if (targetLabel) targetLabel.textContent = metric === "bytes" ? t("目标大小（MB）") : t("目标文件数");
          // bytes 的输入单位是 MB，count 是文件个数，语义不同：切换时重置为合理默认值
          if (uploadTargetInput) uploadTargetInput.value = "10";
        });
        editor.querySelector("[data-task-cancel]")?.addEventListener("click", () => {
          formOpen = false;
          editing = null;
          paintTaskList();
        });
        editor.querySelector("[data-task-save]")?.addEventListener("click", async () => {
          let payload;
          try {
            payload = collectTaskForm(editor);
          } catch (err) {
            Toast.error(err.message);
            return;
          }
          const btn = editor.querySelector("[data-task-save]");
          btn.disabled = true;
          try {
            if (editing) await api.patch(`/api/admin/tasks/${editing.id}`, payload);
            else await api.post("/api/admin/tasks", payload);
            Toast.success(editing ? t("任务已更新") : t("任务已创建"));
            formOpen = false;
            editing = null;
            await loadTasks();
          } catch (err) {
            Toast.error(err.message);
            btn.disabled = false;
          }
        });
      }

      bodyEl.querySelector("[data-task-new]")?.addEventListener("click", () => {
        editing = null;
        formOpen = true;
        paintTaskList();
      });

      bodyEl.querySelectorAll("[data-task]").forEach((card) => {
        const id = Number(card.dataset.task);
        const task = taskItems.find((entry) => entry.id === id);
        if (!task) return;
        card.querySelector("[data-task-edit]")?.addEventListener("click", () => {
          editing = task;
          formOpen = true;
          paintTaskList();
        });
        card.querySelector("[data-task-toggle]")?.addEventListener("click", async () => {
          try {
            await api.patch(`/api/admin/tasks/${task.id}`, { enabled: !task.enabled });
            Toast.success(task.enabled ? t("任务已停用") : t("任务已启用"));
            await loadTasks();
          } catch (err) {
            Toast.error(err.message);
          }
        });
        card.querySelector("[data-task-del]")?.addEventListener("click", async () => {
          const ok = await Dialog.confirm({
            title: t("删除任务"),
            message: t("将删除任务「{title}」及其未完成记录；已发放的存储奖励不会被回收。", {
              title: `<b>${escapeHtml(task.title)}</b>`,
            }),
            confirmText: t("删除"),
            danger: true,
          });
          if (!ok) return;
          try {
            await api.del(`/api/admin/tasks/${task.id}`);
            Toast.success(t("任务已删除"));
            await loadTasks();
          } catch (err) {
            Toast.error(err.message);
          }
        });
      });
    }

    async function loadTasks() {
      bodyEl.innerHTML = loading();
      try {
        const data = await api.get("/api/admin/tasks");
        if (state.tab !== "tasks" || state.tasksView !== "list") return;
        taskItems = data.items || [];
        editing = null;
        formOpen = false;
        paintTaskList();
      } catch (err) {
        if (state.tab === "tasks") bodyEl.innerHTML = errorBlock(err.message);
      }
    }

    async function loadSubmissions() {
      bodyEl.innerHTML = H`
        <div class="admin-toolbar">
          <div class="admin-chips">
            ${TASK_SUB_FILTERS.map(
              (f) =>
                H`<button class="admin-chip ${state.taskSubs.filter === f.id ? "is-active" : ""}" type="button" data-sub-filter="${f.id}">${t(f.label)}</button>`
            ).join("")}
          </div>
          <div class="grow"></div>
          <span class="admin-count" data-sub-count></span>
        </div>
        <div data-sub-list>${loading()}</div>
        <div class="admin-pager" data-sub-pager></div>`;
      const listEl = bodyEl.querySelector("[data-sub-list]");
      const subCountEl = bodyEl.querySelector("[data-sub-count]");
      const pagerEl = bodyEl.querySelector("[data-sub-pager]");

      bodyEl.querySelectorAll("[data-sub-filter]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.taskSubs.filter = btn.dataset.subFilter;
          state.taskSubs.page = 1;
          bodyEl.querySelectorAll("[data-sub-filter]").forEach((b) => b.classList.toggle("is-active", b === btn));
          fetchSubs();
        });
      });

      // 筛选 / 翻页的回包序号：慢的旧请求不能覆盖新筛选下的列表
      let subLoadSeq = 0;
      async function fetchSubs() {
        const seq = ++subLoadSeq;
        listEl.innerHTML = loading();
        const params = new URLSearchParams({
          status: state.taskSubs.filter,
          page: String(state.taskSubs.page),
          pageSize: String(PAGE_SIZE),
        });
        let data;
        try {
          data = await api.get(`/api/admin/task-submissions?${params}`);
        } catch (err) {
          if (seq !== subLoadSeq || state.tab !== "tasks" || state.tasksView !== "submissions") return;
          listEl.innerHTML = errorBlock(err.message);
          pagerEl.innerHTML = "";
          return;
        }
        if (seq !== subLoadSeq || state.tab !== "tasks" || state.tasksView !== "submissions") return;
        subCountEl.textContent = t("{n} 条提交", { n: data.total });
        setSub(
          `${t("{n} 条提交", { n: data.total })} · ${t(
            TASK_SUB_FILTERS.find((f) => f.id === state.taskSubs.filter)?.label || "全部"
          )}`
        );
        if (!data.items.length) {
          listEl.innerHTML = H`
            <div class="empty">
              <div class="empty__art"><svg class="icon"><use href="#i-star"/></svg></div>
              <div class="empty__title">${t("暂无任务提交")}</div>
              <div class="empty__desc">${t("用户提交管理员审核任务后会出现在这里")}</div>
            </div>`;
          pagerEl.innerHTML = "";
          return;
        }
        listEl.innerHTML = H`<div class="feedback-list admin-feedback">${data.items
          .map((item) => {
            const st = TASK_SUB_STATUS[item.status] || TASK_SUB_STATUS.pending;
            const valid = item.rewardExpireDays > 0 ? t("限 {days} 天", { days: item.rewardExpireDays }) : t("永久");
            return H`<article class="fb-item" data-sub="${item.id}">
              <div class="fb-item__top">
                <span class="fb-item__user">${escapeHtml(item.displayName || item.username || t("未知用户"))}</span>
                <span class="fb-tag">${escapeHtml(item.taskTitle)}</span>
                <span class="task-status ${st.cls}">${t(st.label)}</span>
                <span class="fb-item__time">${escapeHtml(formatTime(item.createdAt))}</span>
              </div>
              <p class="fb-item__content">${escapeHtml(item.proofText || "")}</p>
              <div class="fb-item__meta">${t("奖励 {amount}（{valid}）", { amount: formatBytes(item.rewardBytes || 0), valid })}</div>
              ${item.reply ? H`<div class="fb-item__meta">${t("管理员回复：{reply}", { reply: escapeHtml(item.reply) })}</div>` : ""}
              ${item.status === "pending" && canManageTasks
                ? H`<div class="fb-item__actions">
                    <button class="btn btn--accent btn--sm" type="button" data-sub-approve>${t("通过并发放")}</button>
                    <button class="btn btn--subtle btn--sm" type="button" data-sub-reject>${t("驳回")}</button>
                  </div>`
                : ""}
            </article>`;
          })
          .join("")}</div>`;
        listEl.querySelectorAll("[data-sub]").forEach((card) => {
          const id = Number(card.dataset.sub);
          const item = data.items.find((entry) => entry.id === id);
          if (!item) return;
          card.querySelector("[data-sub-approve]")?.addEventListener("click", () => reviewSub(item, true));
          card.querySelector("[data-sub-reject]")?.addEventListener("click", () => reviewSub(item, false));
        });
        pagerEl.innerHTML = pagerHtml(state.taskSubs.page, data.total, PAGE_SIZE);
        pagerEl.querySelectorAll("[data-page]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const page = Number(btn.dataset.page);
            if (!page || page === state.taskSubs.page) return;
            state.taskSubs.page = page;
            fetchSubs();
          });
        });
      }

      async function reviewSub(item, approve) {
        const who = escapeHtml(item.displayName || item.username || t("用户"));
        const result = await Dialog.form({
          title: approve ? t("通过任务提交 · {name}", { name: who }) : t("驳回任务提交 · {name}", { name: who }),
          message: approve
            ? t("将向该用户发放任务奖励：{amount}（{valid}）。", {
                amount: formatBytes(item.rewardBytes || 0),
                valid: item.rewardExpireDays > 0 ? t("限 {days} 天", { days: item.rewardExpireDays }) : t("永久"),
              })
            : t("驳回后用户可以修改说明重新提交。"),
          confirmText: approve ? t("通过并发放") : t("确认驳回"),
          danger: !approve,
          fields: [
            { name: "reply", label: t("管理员回复（选填）"), type: "textarea", rows: 3, maxlength: 500, value: "" },
          ],
        });
        if (!result) return;
        try {
          await api.post(`/api/admin/task-submissions/${item.id}/review`, {
            approve,
            reply: result.reply || "",
          });
          Toast.success(approve ? t("已通过并发放奖励") : t("已驳回任务提交"));
          void refreshNoticeBadge();
          fetchSubs();
        } catch (err) {
          Toast.error(err.message);
        }
      }

      fetchSubs();
    }

    if (state.tasksView === "submissions") loadSubmissions();
    else loadTasks();
  }

  const APPEAL_FILTERS = [
    { id: "pending", label: "待审核" },
    { id: "approved", label: "已通过" },
    { id: "rejected", label: "已驳回" },
    { id: "all", label: "全部" },
  ];

  const APPEAL_STATUS = {
    pending: { label: "审核中", tone: "warn" },
    approved: { label: "已通过", tone: "ok" },
    rejected: { label: "未通过", tone: "banned" },
  };

  /** 申诉附件：图片缩略图 / 视频内嵌播放 / 其它按文件下载 */
  function appealFileMarkup(file) {
    const url = String(file.url || `/api/appeal/attachment/${file.id}`);
    const name = escapeHtml(file.name || "");
    if (file.kind === "image") {
      return H`<a class="appeal-file appeal-file--image" href="${url}" target="_blank" rel="noopener" title="${name}">
        <img class="appeal-file__img" src="${url}" alt="${name}" loading="lazy">
        <span class="appeal-file__name">${name}</span>
      </a>`;
    }
    if (file.kind === "video") {
      return H`<div class="appeal-file appeal-file--video">
        <video class="appeal-file__video" src="${url}" controls preload="metadata"></video>
        <a class="appeal-file__name" href="${url}" target="_blank" rel="noopener">${name}</a>
      </div>`;
    }
    return H`<a class="appeal-file appeal-file--doc" href="${url}" download>
      <svg class="icon icon--s"><use href="#i-file"/></svg>
      <span class="appeal-file__name">${name}</span>
      <span class="appeal-file__size">${formatBytes(file.size)}</span>
    </a>`;
  }

  async function showAppeals(host = panel) {
    const panel = host;
    panel.innerHTML = H`
      <div class="admin-toolbar">
        <div class="admin-chips">
          ${APPEAL_FILTERS.map(
            (f) =>
              H`<button class="admin-chip ${state.appeals.filter === f.id ? "is-active" : ""}" type="button" data-filter="${f.id}">${t(f.label)}</button>`
          ).join("")}
        </div>
        <div class="grow"></div>
        <span class="admin-count" data-count></span>
      </div>
      <div data-list>${loading()}</div>
      <div class="admin-pager" data-pager></div>`;

    const listEl = panel.querySelector("[data-list]");
    const countEl = panel.querySelector("[data-count]");
    const pagerEl = panel.querySelector("[data-pager]");

    panel.querySelectorAll("[data-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.appeals.filter = btn.dataset.filter;
        state.appeals.page = 1;
        panel.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("is-active", b === btn));
        loadAppeals();
      });
    });

    let appealsLoadSeq = 0;
    async function loadAppeals() {
      const seq = ++appealsLoadSeq;
      listEl.innerHTML = loading();
      const params = new URLSearchParams({
        status: state.appeals.filter,
        page: String(state.appeals.page),
        pageSize: String(PAGE_SIZE),
      });
      let data;
      try {
        data = await api.get(`/api/admin/appeals?${params}`);
      } catch (err) {
        if (seq === appealsLoadSeq && state.auditSection === "appeals" && panel.isConnected) {
          listEl.innerHTML = errorBlock(err.message);
          pagerEl.innerHTML = "";
        }
        return;
      }
      if (seq !== appealsLoadSeq || state.auditSection !== "appeals" || !panel.isConnected) return;
      countEl.textContent = t("{n} 条申诉", { n: data.total });
      setSub(
        `${t("{n} 条申诉", { n: data.total })} · ${t(
          APPEAL_FILTERS.find((f) => f.id === state.appeals.filter)?.label || "全部"
        )}`
      );

      if (!data.items.length) {
        listEl.innerHTML = H`
          <div class="empty">
            <div class="empty__art"><svg class="icon"><use href="#i-shield"/></svg></div>
            <div class="empty__title">${t("没有待处理的申诉")}</div>
            <div class="empty__desc">${t("用户在封禁页提交申诉后会出现在这里。")}</div>
          </div>`;
        pagerEl.innerHTML = "";
        return;
      }

      listEl.innerHTML = H`<div class="appeal-list">${data.items
        .map((item) => {
          const meta = APPEAL_STATUS[item.status] || APPEAL_STATUS.pending;
          const banReason = item.banReason || item.currentBan?.reason || t("未填写原因");
          const until = item.banUntil || item.currentBan?.banUntil;
          return H`
          <article class="appeal-item" data-appeal="${item.id}">
            <div class="appeal-item__top">
              <span class="admin-badge is-${meta.tone}">${t(meta.label)}</span>
              <span class="appeal-item__user">
                ${escapeHtml(item.displayName || item.username)}
                <span class="muted">@${escapeHtml(item.username)} #${item.userId}</span>
                ${item.isSuper ? H`<span class="admin-badge is-super">${t("超级管理员")}</span>` : item.role === 1 ? H`<span class="admin-badge is-ok">${t("管理员")}</span>` : ""}
                ${
                  item.aiAudit
                    ? H`<span class="admin-badge is-ai">${t("AI 审核")} · ${t((AI_VERDICT[item.aiAudit.verdict] || AI_VERDICT.uncertain).label)}</span>`
                    : ""
                }
              </span>
              <span class="appeal-item__time">${escapeHtml(absTime(item.createdAt))}</span>
            </div>
            <div class="appeal-item__ban">
              <span>${t("封禁原因：{text}", { text: escapeHtml(banReason) })}</span>
              <span>${until ? t("解封时间：{when}", { when: escapeHtml(absTime(until)) }) : t("永久封禁")}</span>
              ${item.banned ? "" : H`<span class="appeal-item__done">${t("账号已解封")}</span>`}
            </div>
            <p class="appeal-item__msg">${escapeHtml(item.message)}</p>
            ${
              item.attachments?.length
                ? H`<div class="appeal-item__files">${item.attachments
                    .map(appealFileMarkup)
                    .join("")}</div>`
                : ""
            }
            ${
              item.reply
                ? H`<div class="appeal-item__reply">${t("管理员回复：{text}", {
                    text: escapeHtml(item.reply),
                  })}</div>`
                : ""
            }
            ${
              item.status === "pending"
                ? H`<div class="appeal-item__actions">
                    <button class="btn btn--accent btn--sm" type="button" data-approve>${t("通过并解封")}</button>
                    <button class="btn btn--subtle btn--sm" type="button" data-reject>${t("驳回")}</button>
                    ${item.aiAudit ? H`<button class="btn btn--subtle btn--sm" type="button" data-ai-view>${t("查看 AI 回答/思考")}</button>` : ""}
                    <button class="btn btn--subtle btn--sm" type="button" data-reaudit>${t("重审")}</button>
                    <button class="btn btn--subtle btn--sm" type="button" data-logs>${t("查看该用户日志")}</button>
                  </div>`
                : H`<div class="appeal-item__actions">
                    ${item.aiAudit ? H`<button class="btn btn--subtle btn--sm" type="button" data-ai-view>${t("查看 AI 回答/思考")}</button>` : ""}
                    <button class="btn btn--subtle btn--sm" type="button" data-reaudit>${t("重审")}</button>
                    <button class="btn btn--subtle btn--sm" type="button" data-logs>${t("查看该用户日志")}</button>
                  </div>`
            }
          </article>`;
        })
        .join("")}</div>`;

      data.items.forEach((item) => {
        const card = listEl.querySelector(`[data-appeal="${item.id}"]`);
        if (!card) return;
        card.querySelector("[data-logs]")?.addEventListener("click", () => {
          state.logs = {
            page: 1,
            query: "",
            action: "",
            userId: item.userId,
            username: item.username,
            total: 0,
          };
          switchTab("logs");
        });
        card.querySelector("[data-approve]")?.addEventListener("click", () => review(item, true));
        card.querySelector("[data-reject]")?.addEventListener("click", () => review(item, false));
        card.querySelector("[data-ai-view]")?.addEventListener("click", () => showAiAnswer(item));
        card.querySelector("[data-reaudit]")?.addEventListener("click", () => reaudit(item));
      });

      pagerEl.innerHTML = pagerHtml(state.appeals.page, data.total, PAGE_SIZE);
      pagerEl.querySelectorAll("[data-page]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const page = Number(btn.dataset.page);
          if (!page || page === state.appeals.page) return;
          state.appeals.page = page;
          loadAppeals();
        });
      });
    }

    function showAiAnswer(item) {
      const ai = item.aiAudit;
      if (!ai) return;
      const meta = AI_VERDICT[ai.verdict] || AI_VERDICT.uncertain;
      const banText =
        ai.banDays === 0
          ? t("永久封禁")
          : ai.banDays != null
            ? t("{n} 天", { n: ai.banDays })
            : t("保持现有封禁时间");
      Dialog.alert({
        title: t("AI 审核结果"),
        message: H`
          <div class="ai-answer">
            <p><b>${t("结论")}：</b>${t(meta.label)} · ${Number(ai.confidence || 0)}%</p>
            <p><b>${t("判断依据")}：</b>${escapeHtml(ai.reason || "")}</p>
            <p><b>${t("给用户的回复")}：</b>${escapeHtml(ai.userReply || "")}</p>
            <p><b>${t("建议封禁")}：</b>${banText}</p>
            <p><b>${t("模型")}：</b>${escapeHtml(ai.model || "")}</p>
            <details>
              <summary>${t("查看 AI 思考/原始输出")}</summary>
              <pre style="white-space:pre-wrap">${escapeHtml(ai.raw || ai.reason || "")}</pre>
            </details>
          </div>`,
        confirmText: t("关闭"),
      });
    }

    async function reaudit(item) {
      const ok = await Dialog.confirm({
        title: t("重新 AI 审核"),
        message: t("会用当前申诉材料重新调用 AI 审核并覆盖之前的 AI 结论；不会自动处置，仍需你决定是否通过或驳回。"),
        confirmText: t("重审"),
        cancelText: t("取消"),
      });
      if (!ok) return;
      try {
        await api.post(`/api/admin/appeals/${item.id}/ai-reaudit`, {});
        Toast.success(t("已重新 AI 审核"));
        loadAppeals();
      } catch (err) {
        Toast.error(err.message || t("重审失败"));
      }
    }

    async function review(item, approve) {
      let reply = "";
      if (approve) {
        const ok = await Dialog.confirm({
          title: t("通过申诉并解封"),
          message: t("将立即解除 {name} 的封禁，并清空封禁原因与到期时间。", {
            name: `<b>${escapeHtml(item.username)}</b>`,
          }),
          confirmText: t("通过并解封"),
        });
        if (!ok) return;
      } else {
        reply = await Dialog.prompt({
          title: t("驳回申诉"),
          message: t("账号会继续保持封禁状态；说明会显示在用户的申诉页。"),
          label: t("给用户的说明"),
          placeholder: t("例如：证据不足 / 请补充说明文件来源"),
          confirmText: t("驳回"),
        });
        if (reply === null) return;
      }
      try {
        await api.post(`/api/admin/appeals/${item.id}/review`, { approve, reply });
        Toast.success(approve ? t("已通过申诉并解封") : t("已驳回这条申诉"));
        loadAppeals();
      } catch (err) {
        Toast.error(err.message);
      }
    }

    loadAppeals();
  }

  async function showLogs() {
    const actions = await ensureActions();
    panel.innerHTML = H`
      <div class="admin-toolbar">
        <span class="selectbox">
          <select data-action>
            <option value="">${t("全部操作")}</option>
            ${actions
              .map(
                (item) =>
                  H`<option value="${escapeHtml(item.action)}" ${
                    state.logs.action === item.action ? "selected" : ""
                  }>${escapeHtml(t("{name}（{n}）", { name: actionText(item.label), n: item.count }))}</option>`
              )
              .join("")}
          </select>
          <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
        </span>
        <span class="searchbox">
          <span class="textbox">
            <svg class="icon icon--s"><use href="#i-search"/></svg>
            <input type="search" data-search placeholder="${t("搜索用户 / 详情 / 操作名")}" value="${escapeHtml(state.logs.query)}">
          </span>
        </span>
        <span class="admin-filter-note" data-note ${state.logs.userId ? "" : "hidden"}>
          ${t("只看 #{id} {name}", {
            id: state.logs.userId ?? "",
            name: escapeHtml(state.logs.username || ""),
          })}
          <button type="button" data-clear-note title="${t("清除用户筛选")}">
            <svg class="icon"><use href="#i-close"/></svg>
          </button>
        </span>
        <div class="grow"></div>
        <span class="admin-count" data-count></span>
      </div>
      <div data-list>${loading()}</div>
      <div class="admin-pager" data-pager></div>`;

    const listEl = panel.querySelector("[data-list]");
    const pagerEl = panel.querySelector("[data-pager]");
    const countEl = panel.querySelector("[data-count]");
    const searchEl = panel.querySelector("[data-search]");
    const actionEl = panel.querySelector("[data-action]");

    let timer = 0;
    searchEl.addEventListener("input", () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        state.logs.query = searchEl.value.trim();
        state.logs.page = 1;
        loadLogs();
      }, 280);
    });

    actionEl.addEventListener("change", () => {
      state.logs.action = actionEl.value;
      state.logs.page = 1;
      loadLogs();
    });

    panel.querySelector("[data-clear-note]")?.addEventListener("click", () => {
      state.logs.userId = null;
      state.logs.username = "";
      state.logs.page = 1;
      panel.querySelector("[data-note]").hidden = true;
      loadLogs();
    });

    let logsLoadSeq = 0;
    async function loadLogs() {
      const seq = ++logsLoadSeq;
      listEl.innerHTML = loading();
      const params = new URLSearchParams({
        page: String(state.logs.page),
        pageSize: String(LOG_PAGE_SIZE),
      });
      if (state.logs.action) params.set("action", state.logs.action);
      if (state.logs.query) params.set("query", state.logs.query);
      if (state.logs.userId) params.set("userId", String(state.logs.userId));

      let data;
      try {
        data = await api.get(`/api/admin/logs?${params}`);
      } catch (err) {
        if (seq !== logsLoadSeq) return;
        listEl.innerHTML = errorBlock(err.message);
        pagerEl.innerHTML = "";
        return;
      }
      if (seq !== logsLoadSeq) return;
      countEl.textContent = t("{n} 条记录", { n: data.total });
      setSub(t("{n} 条审计记录", { n: data.total }));

      if (!data.items.length) {
        listEl.innerHTML = H`
          <div class="empty">
            <div class="empty__art"><svg class="icon"><use href="#i-clock"/></svg></div>
            <div class="empty__title">没有匹配的记录</div>
            <div class="empty__desc">调整筛选条件，或换个关键词试试。</div>
          </div>`;
        pagerEl.innerHTML = "";
        return;
      }

      listEl.innerHTML = H`
        <div class="log-list">
          ${data.items
            .map(
              (log) => H`
            <div class="log-row" data-id="${log.id}">
              <span class="log-dot ${log.tone === "info" ? "" : H`is-${log.tone}`}"></span>
              <div class="log-main">
                <div class="log-title">
                  ${escapeHtml(actionText(log.label))}
                  <span class="log-title__who">${escapeHtml(log.username || t("系统"))}${log.userId ? H` #${log.userId}` : ""}</span>
                </div>
                <div class="log-detail">${escapeHtml(detailLine(log.detail) || "—")}</div>
              </div>
              <span class="log-ip">${escapeHtml(log.ip || "—")}</span>
              <span class="log-time" title="${escapeHtml(log.createdAt || "")}">${formatTime(log.createdAt)}</span>
            </div>`
            )
            .join("")}
        </div>`;

      listEl.querySelectorAll(".log-row").forEach((row) => {
        const log = data.items.find((item) => item.id === Number(row.dataset.id));
        if (log) row.addEventListener("click", () => showLogDetail(log));
      });

      pagerEl.innerHTML = pagerHtml(state.logs.page, data.total, LOG_PAGE_SIZE);
      pagerEl.querySelectorAll("[data-page]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const page = Number(btn.dataset.page);
          if (!page || page === state.logs.page) return;
          state.logs.page = page;
          loadLogs();
        });
      });
    }

    loadLogs();
  }

  function showLogDetail(log) {
    let detail = "";
    if (log.detail) {
      try {
        detail = `<pre class="admin-json">${escapeHtml(JSON.stringify(JSON.parse(log.detail), null, 2))}</pre>`;
      } catch {
        detail = `<pre class="admin-json">${escapeHtml(log.detail)}</pre>`;
      }
    }
    Dialog.alert({
      title: `${actionText(log.label)} · ${log.username || t("系统")}`,
      message: H`
        <div class="dialog__hint">#${log.id} · ${escapeHtml(log.createdAt || "")} · IP ${escapeHtml(log.ip || "—")}</div>
        ${detail || H`<div class="dialog__hint" style="margin-top:8px">这条记录没有附加信息</div>`}`,
      confirmText: "关闭",
    });
  }

  /* ---------------------------------------------------------------- */
  /* 存储空间                                                          */
  /* ---------------------------------------------------------------- */
  async function showStorage() {
    panel.innerHTML = loading();
    let st = {};
    let qk = {};
    let cfg = {};

    try {
      const data = await api.get("/api/admin/storage");
      st = data.storage || {};
      qk = data.quick || {};
      cfg = data.cleanup || {};
    } catch (err) {
      if (state.tab === "storage") panel.innerHTML = errorBlock(err.message);
      return;
    }
    // 用户可能在请求返回前就切走了，别把新标签页覆盖掉
    if (state.tab !== "storage") return;
    setSub(t("存储占用、无人引用文件与自动清理"));
    paint();

    function paint() {
      const diskPct = percent(st.diskUsed, st.diskTotal || 1);
      const unref = st.unreferenced || { count: 0, bytes: 0, blocked: 0 };
      const lastRun = cfg.lastRun ? formatTime(cfg.lastRun) : "";
      const lastResult = cfg.lastResult || null;
      const lastOrphans = lastResult?.orphans?.removed || 0;
      const lastQuick = lastResult?.quick?.files || 0;
      const hours = Array.from({ length: 24 }, (_, i) => i);

      panel.innerHTML = H`
        <div class="stat-grid">
          ${statCard(
            "i-database",
            t("物理文件"),
            `${st.blobs ?? 0}`,
            t("实际落盘 {size}", { size: formatBytes(st.blobBytes || 0) })
          )}
          ${statCard(
            "i-cloud",
            t("磁盘占用"),
            formatBytes(st.diskUsed || 0),
            t("共 {total} · 已用 {pct}%", {
              total: formatBytes(st.diskTotal || 0),
              pct: diskPct,
            })
          )}
          ${statCard(
            "i-trash",
            t("无人引用"),
            `${unref.count || 0}`,
            t("可释放 {size}", { size: formatBytes(unref.bytes || 0) })
          )}
          ${statCard(
            "i-bolt",
            t("快传文件"),
            `${st.quickFiles ?? 0}`,
            t("{codes} 个取件码 · {alive} 个有效", { codes: qk.codes ?? 0, alive: qk.alive ?? 0 })
          )}
        </div>

        <section class="settings-card">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-cloud"/></svg>${t("存储空间")}</div>
          <div class="admin-card__pad">
            <div class="row" style="justify-content:space-between">
              <span class="muted">${t("逻辑占用 {used} · 回收站 {n} 项（{size}）", {
                used: formatBytes(st.fileBytes || 0),
                n: st.trashItems || 0,
                size: formatBytes(st.trashBytes || 0),
              })}</span>
              <span class="muted">${t("去重后节省 {size}", {
                size: formatBytes(Math.max(0, (st.fileBytes || 0) - (st.blobBytes || 0))),
              })}</span>
            </div>
            <div class="progress" style="margin:8px 0 4px;height:6px">
              <div class="progress__bar" style="width:${diskPct}%"></div>
            </div>
            <div class="admin-facts">
              <div><span>磁盘</span><b>${formatBytes(st.diskUsed || 0)} / ${formatBytes(st.diskTotal || 0)}</b><small>${diskPct}%</small></div>
              <div><span>物理文件</span><b>${t("{n} 个", { n: st.blobs || 0 })}</b><small>${formatBytes(st.blobBytes || 0)}</small></div>
              <div><span>快传占用</span><b>${formatBytes(st.quickBytes || 0)}</b><small>${t("{n} 个文件", { n: st.quickFiles || 0 })}</small></div>
              <div><span>存储目录</span><b class="mono">${escapeHtml(st.path || "—")}</b></div>
            </div>
          </div>
        </section>

        <section class="settings-card" data-card="cleanup">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-clock"/></svg>${t("自动清理")}</div>
          <div class="setting-row">
            <div class="setting-row__main">
              <div class="setting-row__label">${t("启用自动清理")}</div>
              <div class="setting-row__desc">${t("每天到点自动回收一次，跑完记在下面的「上次运行」里；关掉后仍可随时手动执行")}</div>
            </div>
            <label class="switch">
              <input type="checkbox" data-cleanup-enabled ${cfg.enabled ? "checked" : ""}>
              <span class="switch__track"><span class="switch__knob"></span></span>
            </label>
          </div>
          <div class="admin-form-grid">
            <label class="field">
              <span class="field__label">${t("每天执行时间")}</span>
              <span class="selectbox">
                <select data-cleanup-hour>
                  ${hours
                    .map(
                      (h) =>
                        H`<option value="${h}" ${h === (cfg.hour ?? 4) ? "selected" : ""}>${String(h).padStart(2, "0")}:00</option>`
                    )
                    .join("")}
                </select>
                <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
              </span>
            </label>
          </div>
          <div class="setting-row">
            <div class="setting-row__main">
              <div class="setting-row__label">${t("清理无人引用的文件")}</div>
              <div class="setting-row__desc">${t("删掉 blobs 表里没有任何文件引用的记录与磁盘文件，被举报拉黑的原件会保留")}</div>
            </div>
            <label class="switch">
              <input type="checkbox" data-cleanup-orphans ${cfg.orphans ? "checked" : ""}>
              <span class="switch__track"><span class="switch__knob"></span></span>
            </label>
          </div>
          <div class="setting-row">
            <div class="setting-row__main">
              <div class="setting-row__label">${t("清理失效的快传文件")}</div>
              <div class="setting-row__desc">${t("回收过期 / 撤销超过保留期的取件码文件，只动快传自己存的副本")}</div>
            </div>
            <label class="switch">
              <input type="checkbox" data-cleanup-quick ${cfg.quick ? "checked" : ""}>
              <span class="switch__track"><span class="switch__knob"></span></span>
            </label>
          </div>
          <div class="admin-hint">
            ${
              lastRun
                ? t("上次运行：{time}，回收无人引用文件 {o} 个、快传文件 {q} 个。", {
                    time: lastRun,
                    o: lastOrphans,
                    q: lastQuick,
                  })
                : t("还没有运行过自动清理。")
            }
            ${
              cfg.enabled
                ? t("当前每天 {hour}:00 执行。", { hour: String(cfg.hour ?? 4).padStart(2, "0") })
                : t("自动清理未启用，下面的时间与项目只在点「立即执行一次」时生效。")
            }
          </div>
          <div class="admin-card__foot">
            <button class="btn" type="button" data-act="cleanup-run">${t("立即执行一次")}</button>
            <button class="btn btn--accent" type="button" data-act="cleanup-save">${t("保存清理设置")}</button>
          </div>
        </section>

        <section class="settings-card">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-trash"/></svg>${t("手动清理")}</div>
          <div class="setting-row">
            <div class="setting-row__main">
              <div class="setting-row__label">${t("清理无人引用的文件")}</div>
              <div class="setting-row__desc">${t("没有任何文件指向的物理文件，永远用不上却占着磁盘；当前 {n} 个，约 {size}", {
                n: unref.count || 0,
                size: formatBytes(unref.bytes || 0),
              })}${
                unref.trashKept
                  ? ` · ${t("另有 {n} 个只在回收站里，受保护不清理", { n: unref.trashKept })}`
                  : ""
              }</div>
            </div>
            <button class="btn" type="button" data-act="orphan-gc">${t("扫描并清理")}</button>
          </div>
          <div class="setting-row">
            <div class="setting-row__main">
              <div class="setting-row__label">${t("清理失效的快传文件")}</div>
              <div class="setting-row__desc">${t("按快传的保留天数立即回收，物理文件一并删除；用户网盘里的文件不受影响")}</div>
            </div>
            <button class="btn" type="button" data-act="quick-cleanup">${t("立即清理")}</button>
          </div>
          <div class="admin-hint">${t("最近 1 小时内新写入的文件不参与「无人引用」清理，避免误删正在上传的内容；自动清理使用 24 小时保护期。回收站里的文件（含其他账号的）始终算作被引用，一律不参与清理。")}</div>
        </section>`;

      bind();
    }

    function bind() {
      panel
        .querySelector('[data-act="cleanup-save"]')
        ?.addEventListener("click", (event) => saveCleanup(event.currentTarget));
      panel.querySelector('[data-act="cleanup-run"]')?.addEventListener("click", runCleanup);
      panel.querySelector('[data-act="orphan-gc"]')?.addEventListener("click", orphanGc);
      panel.querySelector('[data-act="quick-cleanup"]')?.addEventListener("click", quickCleanup);
    }

    function cleanupPayload() {
      const hour = Number(panel.querySelector("[data-cleanup-hour]")?.value);
      return {
        enabled: Boolean(panel.querySelector("[data-cleanup-enabled]")?.checked),
        hour: Number.isFinite(hour) ? hour : 4,
        orphans: Boolean(panel.querySelector("[data-cleanup-orphans]")?.checked),
        quick: Boolean(panel.querySelector("[data-cleanup-quick]")?.checked),
      };
    }

    async function saveCleanup(btn) {
      btn.disabled = true;
      try {
        const res = await api.put("/api/admin/storage/cleanup", cleanupPayload());
        cfg = res.cleanup || cfg;
        Toast.success(t("清理设置已保存"));
        if (state.tab === "storage") paint();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
      }
    }

    async function runCleanup(event) {
      const btn = event.currentTarget;
      btn.disabled = true;
      try {
        // 先存下表单里的安排：避免「改了时间没保存就执行」的预期落差
        await api.put("/api/admin/storage/cleanup", cleanupPayload());
        const res = await api.post("/api/admin/storage/cleanup/run", {});
        const result = res.result || {};
        const orphans = result.orphans || {};
        const quick = result.quick || {};
        Toast.success(
          t("清理完成：无人引用 {o} 个（{osize}），快传 {q} 个文件（{qsize}）", {
            o: orphans.removed || 0,
            osize: formatBytes(orphans.freedBytes || 0),
            q: quick.files || 0,
            qsize: formatBytes(quick.bytes || 0),
          })
        );
        cfg = res.cleanup || cfg;
        st = res.storage || st;
        qk = res.quick || qk;
        if (state.tab === "storage") paint();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
      }
    }

    async function orphanGc(event) {
      const btn = event.currentTarget;
      btn.disabled = true;
      try {
        const scan = await api.post("/api/admin/storage/orphans", { apply: false });
        const cand = scan.result || {};
        if (!cand.candidates) {
          await Dialog.alert({
            title: t("扫描完成"),
            message: t("没有发现无人引用的文件。"),
          });
          return;
        }
        const ok = await Dialog.confirm({
          title: t("清理无人引用的文件"),
          message: t(
            "将删除 <b>{n}</b> 个没有任何文件引用的物理文件，释放约 <b>{size}</b>。此操作不可撤销，但不会影响任何账号里能看到的文件（含回收站）。",
            { n: cand.candidates, size: formatBytes(cand.candidatesBytes || 0) }
          ),
          confirmText: t("确认清理"),
          danger: true,
        });
        if (!ok) return;
        const res = await api.post("/api/admin/storage/orphans", { apply: true });
        const done = res.result || {};
        Toast.success(
          t("已清理 {n} 个文件，释放 {size}", {
            n: done.removed || 0,
            size: formatBytes(done.freedBytes || 0),
          })
        );
        st = res.storage || st;
        if (state.tab === "storage") paint();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
      }
    }

    async function quickCleanup(event) {
      const btn = event.currentTarget;
      const ok = await Dialog.confirm({
        title: t("清理失效的快传文件"),
        message: t("将删除超过保留期的取件码记录与它们的物理文件；用户网盘里的文件不受影响。"),
        confirmText: t("立即清理"),
        danger: true,
      });
      if (!ok) return;
      btn.disabled = true;
      try {
        const res = await api.post("/api/admin/quick/cleanup", {});
        const cleaned = res.cleaned || {};
        Toast.success(
          t("已清理 {codes} 个取件码、{files} 个文件，释放 {size}", {
            codes: cleaned.codes || 0,
            files: cleaned.files || 0,
            size: formatBytes(cleaned.bytes || 0),
          })
        );
        qk = res.quick || qk;
        const fresh = await api.get("/api/admin/storage");
        st = fresh.storage || st;
        cfg = fresh.cleanup || cfg;
        if (state.tab === "storage") paint();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
      }
    }
  }

  /* ---------------------------------------------------------------- */
  /* 系统设置                                                          */
  /* ---------------------------------------------------------------- */
  async function showSettings() {
    panel.innerHTML = loading();
    let settings;
    let dbInfo = null;
    let lyrCfg = null;
    let aiCfg = null;
    let quickInfo = null;
    let secInfo = null;
    let captchaInfo = null;
    // 网易云状态可能要去网易云核对 Cookie（慢/不可达），先占位、拿到再涂，别拖住整页
    const ngAccount = { loading: true };
    try {
      const [data, dbData, lyrData, aiData, quickData, secData, captchaData] = await Promise.all([
        api.get("/api/admin/settings"),
        // 数据库卡片单独取：这一项失败不该让整个设置页白屏
        isSuperAdmin() ? api.get("/api/admin/db").catch(() => null) : Promise.resolve(null),
        isSuperAdmin() ? api.get("/api/admin/lyrics").catch(() => null) : Promise.resolve(null),
        isSuperAdmin() ? api.get("/api/admin/ai").catch(() => null) : Promise.resolve(null),
        api.get("/api/admin/quick").catch(() => null),
        isSuperAdmin() ? api.get("/api/admin/security").catch(() => null) : Promise.resolve(null),
        isSuperAdmin() ? api.get("/api/admin/captcha").catch(() => null) : Promise.resolve(null),
      ]);
      settings = data.settings;
      dbInfo = dbData?.db || null;
      lyrCfg = lyrData?.config || null;
      aiCfg = aiData?.config || null;
      quickInfo = quickData?.quick || null;
      secInfo = secData?.entry || null;
      captchaInfo = captchaData?.captcha || null;
    } catch (err) {
      if (state.tab === "settings") panel.innerHTML = errorBlock(err.message);
      return;
    }
    // 请求期间已经切到别的页签：旧回包不能覆盖当前页面
    if (state.tab !== "settings") return;
    setSub(t("站点信息、数据库与维护"));

    panel.innerHTML = H`
      <div class="admin-subtabs" data-settings-tabs>
        ${SETTINGS_GROUPS.map(
          (group) =>
            H`<button class="admin-subtab ${group.id === state.settingsSection ? "is-active" : ""}"
                 type="button" data-settings-section="${group.id}">
               <svg class="icon"><use href="#${group.icon}"/></svg>${t(group.label)}
             </button>`
        ).join("")}
      </div>

      <section class="settings-card" data-card="site">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-cloud"/></svg>站点</div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">站点名称</span>
            <span class="textbox"><input data-key="siteName" maxlength="64" value="${escapeHtml(settings.siteName)}"></span>
          </label>
          <label class="field">
            <span class="field__label">公告</span>
            <span class="textbox"><input data-key="siteAnnouncement" maxlength="500" placeholder="留空表示不显示" value="${escapeHtml(settings.siteAnnouncement)}"></span>
          </label>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">开放注册</div>
            <div class="setting-row__desc">关闭后只有管理员能创建账号，已登录用户不受影响</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-key="allowRegister" ${settings.allowRegister ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">启用 WebDAV</div>
            <div class="setting-row__desc">关掉后所有账号的 /dav 都不可用（返回 404）；用户也能在自己的设置里单独关掉。对应 .env 的 WEBDAV_ENABLED，这里保存的值优先</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-key="webdavEnabled" ${settings.webdavEnabled ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="admin-card__foot">
          <button class="btn btn--accent" type="button" data-save="site">保存站点设置</button>
        </div>
      </section>

      <section class="settings-card" data-card="appearance">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-palette"/></svg>${t("默认外观")}</div>
        <p class="admin-hint">${t("没在自己设置里选过壁纸 / 主题色的用户，会看到这里的站点默认；他们自己选过之后就以本人的为准。")}</p>
        <div class="setting-row setting-row--stack">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("默认壁纸")}</div>
            <div class="setting-row__desc">${t("登录页与未自定义用户的云母底层")}</div>
          </div>
          <div class="wallpaper-row">
            ${WALLPAPERS.map(
              (w) =>
                H`<button class="wallpaper-opt wp-${w.id} ${w.id === settings.defaultWallpaper ? "is-active" : ""}"
                   type="button" data-wallpaper="${w.id}" title="${t(w.name)}"></button>`
            ).join("")}
          </div>
        </div>
        <div class="setting-row setting-row--stack">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("默认主题色")}</div>
            <div class="setting-row__desc">${t("按钮、图标、高亮用的主色")}</div>
          </div>
          <div class="swatch-row">
            ${ACCENT_PRESETS.map(
              (c) =>
                H`<button class="swatch ${c.value.toLowerCase() === String(settings.defaultAccentColor).toLowerCase() ? "is-active" : ""}"
                   type="button" data-color="${c.value}" title="${t(c.name)}" style="background:${c.value}"></button>`
            ).join("")}
            <label class="swatch swatch--pick ${ACCENT_PRESETS.some((c) => c.value.toLowerCase() === String(settings.defaultAccentColor).toLowerCase()) ? "" : "is-active"}"
                   title="${t("自定义颜色")}" style="background:${escapeHtml(settings.defaultAccentColor)}">
              <input type="color" value="${escapeHtml(settings.defaultAccentColor)}" data-appearance-pick aria-label="${t("自定义默认主题色")}">
            </label>
          </div>
        </div>
        <div class="setting-row setting-row--stack">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("默认主题风格")}</div>
            <div class="setting-row__desc">${t("经典是出厂观感；Material You 偏圆润、Emil 偏克制锐利")}</div>
          </div>
          <div class="segmented segmented--wide" data-style-seg>
            <div class="segmented__thumb" data-style-thumb></div>
            ${THEMES.map(
              (th) =>
                H`<button class="segmented__btn ${th.id === settings.defaultThemeStyle ? "is-active" : ""}" type="button" data-style-id="${th.id}">${t(th.name)}</button>`
            ).join("")}
          </div>
        </div>
        <div class="setting-row setting-row--stack">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("默认字体大小")}</div>
            <div class="setting-row__desc">${t("只缩放界面文字，不改变间距与布局；对没自己调过字号的用户生效")}</div>
          </div>
          <div class="segmented segmented--wide" data-font-seg>
            <div class="segmented__thumb" data-font-thumb></div>
            ${FONT_SCALES.map(
              (f) =>
                H`<button class="segmented__btn ${f.value === (settings.defaultFontScale || 100) ? "is-active" : ""}" type="button" data-font-scale="${f.value}">${t(f.label)}</button>`
            ).join("")}
          </div>
        </div>
        <input type="hidden" data-key="defaultWallpaper" value="${escapeHtml(settings.defaultWallpaper)}">
        <input type="hidden" data-key="defaultAccentColor" value="${escapeHtml(settings.defaultAccentColor)}">
        <input type="hidden" data-key="defaultThemeStyle" value="${escapeHtml(settings.defaultThemeStyle)}">
        <input type="hidden" data-key="defaultFontScale" data-kind="number" value="${escapeHtml(settings.defaultFontScale || 100)}">
        <div class="admin-card__foot">
          <button class="btn btn--accent" type="button" data-save="appearance">${t("保存默认外观")}</button>
        </div>
      </section>

      <section class="settings-card" data-card="seo">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-search"/></svg>搜索引擎优化（SEO）</div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">允许搜索引擎收录</div>
            <div class="setting-row__desc">关闭时首页输出 noindex，robots.txt 整站禁止抓取；分享页与取件页任何时候都不会被收录</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-key="seoIndex" ${settings.seoIndex ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">SEO 标题</span>
            <span class="textbox"><input data-key="seoTitle" maxlength="120" placeholder="${t("留空用「站点名称 · 樱色云盘」")}" value="${escapeHtml(settings.seoTitle || "")}"></span>
          </label>
          <label class="field">
            <span class="field__label">关键词</span>
            <span class="textbox"><input data-key="seoKeywords" maxlength="200" placeholder="${t("网盘, 私有云, 文件分享")}" value="${escapeHtml(settings.seoKeywords || "")}"></span>
          </label>
          <label class="field field--wide">
            <span class="field__label">站点描述</span>
            <div class="textarea">
              <textarea data-key="seoDescription" rows="3" maxlength="300"
                        placeholder="${t("搜索结果里标题下面那两行，建议 80 字以内")}">${escapeHtml(settings.seoDescription || "")}</textarea>
            </div>
          </label>
          <label class="field">
            <span class="field__label">分享图地址</span>
            <span class="textbox"><input data-key="seoImage" maxlength="500" placeholder="https://…/cover.png" value="${escapeHtml(settings.seoImage || "")}"></span>
          </label>
          <label class="field">
            <span class="field__label">公开地址</span>
            <span class="textbox"><input data-key="seoBaseUrl" maxlength="200" placeholder="https://pan.example.com" value="${escapeHtml(settings.seoBaseUrl || "")}"></span>
          </label>
        </div>
        <div class="admin-hint">
          ${t("分享图建议 1200×630，用作微信 / Telegram 等链接预览的封面。公开地址用于 canonical 与站点地图，留空则按访问域名推断（反向代理后可能不准）。")}
        </div>
        <div class="seo-preview">
          <div class="seo-preview__head">
            <span class="seo-preview__label">${t("搜索结果预览")}</span>
            <span class="seo-preview__tag" data-seo-tag hidden>${t("不收录")}</span>
          </div>
          <div class="seo-preview__url" data-seo-url></div>
          <div class="seo-preview__title" data-seo-title></div>
          <div class="seo-preview__desc" data-seo-desc></div>
        </div>
        <div class="admin-card__foot">
          <button class="btn" type="button" data-act="seo-robots">robots.txt</button>
          <button class="btn" type="button" data-act="seo-sitemap">sitemap.xml</button>
          <button class="btn btn--accent" type="button" data-save="seo">保存 SEO 设置</button>
        </div>
      </section>

      <section class="settings-card" data-card="contact">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-mail"/></svg>找回密码兜底联系</div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">什么时候会用到</div>
            <div class="setting-row__desc">用户既没绑邮箱、邮箱又收不到信时，登录页的「忘记密码」会把这两个联系方式显示出来</div>
          </div>
        </div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">管理员邮箱</span>
            <span class="textbox"><input data-key="contactEmail" maxlength="254" placeholder="you@example.com" value="${escapeHtml(settings.contactEmail || "")}"></span>
          </label>
          <label class="field">
            <span class="field__label">管理员 QQ</span>
            <span class="textbox"><input data-key="contactQq" maxlength="32" placeholder="选填" value="${escapeHtml(settings.contactQq || "")}"></span>
          </label>
        </div>
        <div class="admin-card__foot">
          <button class="btn btn--accent" type="button" data-save="contact">保存联系方式</button>
        </div>
      </section>

      <section class="settings-card" data-card="limits">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-upload"/></svg>配额与上传</div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">新用户默认配额</span>
            <span class="textbox admin-unit">
              <input data-key="defaultQuotaBytes" data-kind="number" data-multiplier="${GB}" type="number" min="1" step="1"
                     value="${Math.round((settings.defaultQuotaBytes / GB) * 100) / 100}">
              <span class="admin-unit__suffix">GB</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">单文件上限</span>
            <span class="textbox admin-unit">
              <input data-key="maxFileSizeBytes" data-kind="number" data-multiplier="${MB}" type="number" min="1" step="1"
                     value="${Math.round((settings.maxFileSizeBytes / MB) * 100) / 100}">
              <span class="admin-unit__suffix">MB</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">分片大小</span>
            <span class="textbox admin-unit">
              <input data-key="chunkSizeBytes" data-kind="number" data-multiplier="${MB}" type="number" min="1" max="32" step="1"
                     value="${Math.round((settings.chunkSizeBytes / MB) * 100) / 100}">
              <span class="admin-unit__suffix">MB</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">回收站保留天数</span>
            <span class="textbox admin-unit">
              <input data-key="trashRetentionDays" data-kind="number" data-multiplier="1" type="number" min="0" max="3650" step="1"
                     value="${settings.trashRetentionDays}">
              <span class="admin-unit__suffix">天</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">单次申请扩容上限</span>
            <span class="textbox admin-unit">
              <input data-key="quotaRequestMaxGb" data-kind="number" data-multiplier="1" type="number" min="1" max="102400" step="1"
                     value="${settings.quotaRequestMaxGb ?? 100}">
              <span class="admin-unit__suffix">GB</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">每日申请次数上限</span>
            <span class="textbox admin-unit">
              <input data-key="quotaRequestPerDay" data-kind="number" data-multiplier="1" type="number" min="1" max="50" step="1"
                     value="${settings.quotaRequestPerDay ?? 3}">
              <span class="admin-unit__suffix">次</span>
            </span>
          </label>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">开放用户自助申请扩容</div>
            <div class="setting-row__desc">开启后用户可在「存储扩容」页提交申请，由管理员在「扩容申请」页审核；通过后永久增加其基础配额</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-key="quotaRequestEnabled" ${settings.quotaRequestEnabled ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="admin-hint">分片大小只影响新上传；回收站填 0 表示不自动清理（仍可手动清空）。</div>
        <div class="admin-card__foot">
          <button class="btn btn--accent" type="button" data-save="limits">保存限制</button>
        </div>
      </section>

      <section class="settings-card" data-card="chat">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-chat"/></svg>聊天</div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">每人表情包上限</span>
            <span class="textbox admin-unit">
              <input data-key="stickerMaxPerUser" data-kind="number" data-multiplier="1" type="number" min="1" max="2000" step="1"
                     value="${settings.stickerMaxPerUser}">
              <span class="admin-unit__suffix">张</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">单张表情大小上限</span>
            <span class="textbox admin-unit">
              <input data-key="stickerMaxMb" data-kind="number" data-multiplier="1" type="number" min="1" max="20" step="1"
                     value="${settings.stickerMaxMb ?? 2}">
              <span class="admin-unit__suffix">MB</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">单张动图表情大小上限</span>
            <span class="textbox admin-unit">
              <input data-key="stickerGifMaxMb" data-kind="number" data-multiplier="1" type="number" min="1" max="30" step="1"
                     value="${settings.stickerGifMaxMb ?? 6}">
              <span class="admin-unit__suffix">MB</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">撤回时限</span>
            <span class="textbox admin-unit">
              <input data-key="chatRecallMinutes" data-kind="number" data-multiplier="1" type="number" min="0" max="1440" step="1"
                     value="${settings.chatRecallMinutes}">
              <span class="admin-unit__suffix">分钟</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">群成员上限</span>
            <span class="textbox admin-unit">
              <input data-key="chatGroupMaxMembers" data-kind="number" data-multiplier="1" type="number" min="2" max="2000" step="1"
                     value="${settings.chatGroupMaxMembers}">
              <span class="admin-unit__suffix">人</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">每群文件空间</span>
            <span class="textbox admin-unit">
              <input data-key="groupFileQuotaGb" data-kind="number" data-multiplier="1" type="number" min="1" max="1024" step="1"
                     value="${settings.groupFileQuotaGb ?? 10}">
              <span class="admin-unit__suffix">GB</span>
            </span>
          </label>
        </div>
        <div class="admin-hint">撤回时限填 0 表示不限制；表情包上限只影响新增，已经存下的不会自动删。单张大小对动图（GIF / 动图 WebP）单独放宽——动图不做转码、原样保存，浏览器里会动。群文件空间按群单独计算，不占成员的个人配额，存在 storage/groups，改小之后已经上传的文件不会被删，只是不能再传。</div>
        <div class="admin-card__foot">
          <button class="btn btn--accent" type="button" data-save="chat">保存聊天设置</button>
        </div>
      </section>

      <section class="settings-card" data-card="appeal">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-shield"/></svg>${t("申诉")}</div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">${t("每人 24 小时最多申诉次数")}</span>
            <span class="textbox admin-unit">
              <input data-key="appealPerDay" data-kind="number" data-multiplier="1" type="number" min="1" max="50" step="1"
                     value="${Number(settings.appealPerDay ?? 3)}">
              <span class="admin-unit__suffix">${t("次")}</span>
            </span>
          </label>
        </div>
        <div class="admin-hint">${t(
          "防止同一账号反复刷申诉；管理员账号的申诉也计入该账号的次数，但审核仍只有超管能处理。修改后立即生效。"
        )}</div>
        <div class="appeal-attach-settings__title">${t("申诉附件")}</div>
        <div class="admin-hint">${t(
          "被禁用户在申诉页可以附材料，每条最多 5 个。上传前先按哈希对比网盘：已有同一份文件就直接引用，不重复占盘；被举报封禁的文件不许上传。三类各自有开关与单文件上限，关闭后申诉页不显示对应入口。"
        )}</div>
        ${[
          {
            kind: "image",
            flag: "appealAttachImage",
            size: "appealAttachImageMb",
            label: t("允许上传图片"),
            desc: t("jpg / png / gif / webp 等按图片在线预览"),
            fallback: 10,
          },
          {
            kind: "video",
            flag: "appealAttachVideo",
            size: "appealAttachVideoMb",
            label: t("允许上传视频"),
            desc: t("mp4 / webm / mov 等可在审核页直接播放"),
            fallback: 100,
          },
          {
            kind: "file",
            flag: "appealAttachFile",
            size: "appealAttachFileMb",
            label: t("允许上传文件"),
            desc: t("其它格式按文件下载，不会在浏览器里执行"),
            fallback: 50,
          },
        ]
          .map(
            (row) => H`
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${row.label}</div>
            <div class="setting-row__desc">${row.desc}</div>
          </div>
          <div class="appeal-attach-settings__side">
            <span class="textbox admin-unit appeal-attach-settings__size">
              <input data-key="${row.size}" data-kind="number" data-multiplier="1" type="number" min="1" max="1024" step="1"
                     value="${Number(settings[row.size] ?? row.fallback)}">
              <span class="admin-unit__suffix">MB</span>
            </span>
            <label class="switch">
              <input type="checkbox" data-key="${row.flag}" ${settings[row.flag] ? "checked" : ""}>
              <span class="switch__track"><span class="switch__knob"></span></span>
            </label>
          </div>
        </div>`
          )
          .join("")}
        <div class="admin-card__foot">
          <button class="btn btn--accent" type="button" data-save="appeal">${t("保存申诉设置")}</button>
        </div>
      </section>

      <section class="settings-card" data-card="quick">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-bolt"/></svg>快传取件码</div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">最长有效期</span>
            <span class="textbox admin-unit">
              <input data-key="quickMaxDays" data-kind="number" data-multiplier="1" type="number" min="1" max="365" step="1"
                     value="${settings.quickMaxDays ?? 30}">
              <span class="admin-unit__suffix">天</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">单个文件下载次数上限</span>
            <span class="textbox admin-unit">
              <input data-key="quickMaxUses" data-kind="number" data-multiplier="1" type="number" min="0" max="10000" step="1"
                     value="${settings.quickMaxUses ?? 0}">
              <span class="admin-unit__suffix">次（0 = 不限）</span>
            </span>
          </label>
          <label class="field">
            <span class="field__label">过期后文件保留</span>
            <span class="textbox admin-unit">
              <input data-key="quickRetentionDays" data-kind="number" data-multiplier="1" type="number" min="0" max="365" step="1"
                     value="${settings.quickRetentionDays ?? 7}">
              <span class="admin-unit__suffix">天</span>
            </span>
          </label>
        </div>
        <div class="admin-hint">
          ${t("取件码里每个文件可以单独设有效期与次数，超过上面的上限会按上限算。快传上传的文件不计入用户配额，过期或撤销后超过保留天数由清理任务回收（只删快传文件，不动用户网盘里的文件）。")}
          ${
            quickInfo
              ? t("当前有 {codes} 个取件码（{alive} 个有效）、{files} 个快传文件占 {size}。", {
                  codes: `<b>${quickInfo.codes}</b>`,
                  alive: `<b>${quickInfo.alive}</b>`,
                  files: `<b>${quickInfo.files}</b>`,
                  size: `<b>${formatBytes(quickInfo.bytes)}</b>`,
                })
              : ""
          }
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">生成后自动复制分享文案</div>
            <div class="setting-row__desc">生成取件码时把下面这段文案直接送进剪贴板，粘到聊天窗口就能发出去；关掉后仍可在取件码卡片里手动复制</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-key="quickAutoCopy" ${settings.quickAutoCopy ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="admin-form-grid">
          <label class="field field--wide">
            <span class="field__label">取件码分享文案</span>
            <div class="textarea admin-template">
              <textarea data-key="quickCopyTemplate" rows="4" maxlength="1000" spellcheck="false"
                        placeholder="${t("留空则使用默认文案")}">${escapeHtml(settings.quickCopyTemplate || "")}</textarea>
            </div>
          </label>
        </div>
        <div class="admin-hint">
          ${t("占位符：{site} 站点名、{file} 文件名（多个文件显示「N 个项目」）、{code} 取件码、{link} 取件页完整地址。改完保存后，用户下次生成取件码时生效。")}
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">清理过期的快传文件</div>
            <div class="setting-row__desc">按上面的保留天数立即回收，物理文件一并删除；不影响「我的文件」里的任何内容</div>
          </div>
          <button class="btn" type="button" data-act="quick-cleanup">立即清理</button>
        </div>
        <div class="admin-card__foot">
          <button class="btn btn--accent" type="button" data-save="quick">保存快传设置</button>
        </div>
      </section>

      <section class="settings-card" data-card="update">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-refresh"/></svg>版本更新</div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">自动检查更新</div>
            <div class="setting-row__desc">管理员登录后台时每天最多检查一次 GitHub main 分支；只提示，不改代码</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-key="autoUpdateCheck" ${settings.autoUpdateCheck ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">自动更新</div>
            <div class="setting-row__desc">发现新版本自动拉取并重启服务；仅在 main 分支且工作区干净时执行。调度方式二选一：填了「每天更新时刻」就每天到点执行，否则按「更新间隔」定时执行；改动保存后一分钟内生效，无需重启</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-key="autoUpdate" ${settings.autoUpdate ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">更新间隔（小时）</div>
            <div class="setting-row__desc">「每天更新时刻」留空时按这个间隔定时检查并更新，1 ~ 168 小时</div>
          </div>
          <span class="textbox"><input type="number" min="1" max="168" step="1" data-key="autoUpdateIntervalHours" data-kind="number" value="${settings.autoUpdateIntervalHours ?? 6}"></span>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">每天更新时刻</div>
            <div class="setting-row__desc">每天到这个时刻自动更新（服务器本地时间），如 03:30；留空则按上面的间隔调度</div>
          </div>
          <span class="textbox"><input type="text" maxlength="5" placeholder="03:30" data-key="autoUpdateTime" value="${escapeHtml(settings.autoUpdateTime || "")}"></span>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">启动时自动检查更新</div>
            <div class="setting-row__desc">服务每次启动 45 秒后检查一次 GitHub 新版本，结果写进日志并缓存给「检查更新」按钮；只检查，不更新</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-key="startupUpdateCheck" ${settings.startupUpdateCheck ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">手动更新</div>
            <div class="setting-row__desc">立即执行 git fetch + fast-forward 并重启；有未提交改动会拒绝。私有仓库需要 UPDATE_TOKEN 或可用的 git 凭据</div>
          </div>
          <button class="btn" type="button" data-act="check-update">检查更新</button>
          <button class="btn" type="button" data-act="apply-update">立即更新</button>
        </div>
        <p class="admin-hint" data-update-result hidden></p>
        <div class="admin-card__foot">
          <button class="btn btn--accent" type="button" data-save="update">保存更新设置</button>
        </div>
      </section>

      ${dbCardMarkup(dbInfo)}

      ${neteaseCardMarkup(ngAccount)}

      ${lyricsCardMarkup(lyrCfg)}

      ${aiCardMarkup(aiCfg)}

      <section class="settings-card" data-card="maintenance">
        <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-database"/></svg>维护</div>
        ${adminCan("logs.purge") ? H`<div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">清理审计日志</div>
            <div class="setting-row__desc">删除指定天数之前的记录，当前记录数不会立即变化</div>
          </div>
          <button class="btn" type="button" data-act="purge-logs">清理</button>
        </div>` : ""}
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">孤儿文件扫描</div>
            <div class="setting-row__desc">对比磁盘 blob 与数据库记录，清理上传中断留下的残骸</div>
          </div>
          <button class="btn" type="button" data-act="blob-gc">扫描</button>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">运行环境</div>
            <div class="setting-row__desc mono">${escapeHtml(settings.runtime.storagePath)}</div>
          </div>
          <span class="chip">${dbLabel(settings.runtime.database, settings.runtime.dbMode)} · v${escapeHtml(
      settings.runtime.version
    )}</span>
        </div>
      </section>

      ${securityCardMarkup(secInfo)}
      ${isSuperAdmin() ? captchaCardMarkup(captchaInfo) : ""}`;
    panel.dataset.super = isSuperAdmin() ? "1" : "0";
    syncSubTabStuck();

    /* --- 系统设置二级标签页：站点 / 功能 / 系统 ---
       只切 panel 上的 data-settings-group，卡片显隐交给 CSS：
       db/netease/lyrics/ai 卡片会 outerHTML 重绘，用属性选择器不会丢状态 */
    const subtabs = panel.querySelector("[data-settings-tabs]");
    function applySettingsGroup(id, { scroll = false } = {}) {
      const next = SETTINGS_GROUPS.some((group) => group.id === id) ? id : "site";
      state.settingsSection = next;
      panel.dataset.settingsGroup = next;
      subtabs.querySelectorAll("[data-settings-section]").forEach((btn) => {
        btn.classList.toggle("is-active", btn.dataset.settingsSection === next);
      });
      if (scroll) panel.scrollTop = 0;
    }
    subtabs.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-settings-section]");
      if (btn) applySettingsGroup(btn.dataset.settingsSection, { scroll: true });
    });
    applySettingsGroup(state.settingsSection);

    (function bindSecurityCard() {
      const card = panel.querySelector('[data-card="security"]');
      if (!card) return;
      const status = card.querySelector("[data-entry-status]");
      const pathInput = card.querySelector('[data-key="adminEntryPath"]');
      const publicInput = card.querySelector('[data-key="adminPublicUrl"]');
      // 记住进入页面时的域名：粘贴完整后台地址时，只有管理员没改过这个框，
      // 才让服务端从 URL 里拆出域名；手改过就以手改的为准。
      const initialPublic = (publicInput?.value || "").trim();
      card.querySelector('[data-act="entry-random"]')?.addEventListener("click", () => {
        if (pathInput) pathInput.value = `manage-${Math.random().toString(36).slice(2, 10)}`;
      });
      card.querySelector('[data-act="save-entry"]')?.addEventListener("click", async (event) => {
        const btn = event.currentTarget;
        const payload = {};
        const pathValue = pathInput && !pathInput.disabled ? pathInput.value.trim() : "";
        if (pathInput && !pathInput.disabled) payload.path = pathValue;
        if (publicInput && !publicInput.disabled) {
          const pub = publicInput.value.trim();
          const pastedUrl = /^https?:\/\//i.test(pathValue);
          if (!(pastedUrl && pub === initialPublic)) payload.publicUrl = pub;
        }
        if (!Object.keys(payload).length) return;
        btn.disabled = true;
        try {
          const data = await api.put("/api/admin/security", payload);
          const entry = data.entry || {};
          Toast.success(t("入口设置已更新"));
          if (!entry.split) {
            if (status) status.textContent = t("当前单端口部署，设置未生效");
            await showSettings();
            return;
          }
          const target = entry.entryUrl
            ? `${entry.entryUrl}#/admin`
            : `/${entry.path ? `${entry.path}/` : ""}#/admin`;
          let sameHost = false;
          try {
            sameHost = new URL(target, location.href).host === location.host;
          } catch {
            sameHost = false;
          }
          if (sameHost) {
            location.href = target;
            return;
          }
          const go = await Dialog.confirm({
            title: t("后台入口已更新"),
            message: t("是否现在打开新的后台地址？{url}", { url: target }),
            confirmText: t("打开"),
            cancelText: t("稍后"),
          });
          if (go) {
            location.href = target;
            return;
          }
          await showSettings();
        } catch (err) {
          Toast.error(err.message || t("保存失败"));
        } finally {
          btn.disabled = false;
        }
      });
    })();

    (isSuperAdmin() ? api.get("/api/admin/netease") : Promise.reject(new Error("forbidden")))
      .then((d) => {
        if (state.tab === "settings" && document.contains(panel)) {
          paintNeteaseCard(d.account);
        }
      })
      .catch(() => {
        if (state.tab === "settings" && document.contains(panel)) {
          paintNeteaseCard(null);
        }
      });

    (function bindCaptchaCard() {
      const card = panel.querySelector('[data-card="captcha"]');
      if (!card) return;
      const sel = card.querySelector('[data-captcha-key="provider"]');
      const status = card.querySelector("[data-captcha-status]");
      const paint = () => {
        if (!sel) return;
        card.querySelectorAll("[data-captcha-panel]").forEach((pane) => {
          pane.hidden = pane.dataset.captchaPanel !== sel.value;
        });
      };
      sel?.addEventListener("change", paint);
      paint();
      card.querySelector('[data-act="save-captcha"]')?.addEventListener("click", async (event) => {
        const btn = event.currentTarget;
        const provider = sel?.value || "builtin";
        const payload = { provider };
        const pane = card.querySelector(`[data-captcha-panel="${provider}"]`);
        if (pane) {
          pane.querySelectorAll("[data-captcha-key]").forEach((input) => {
            const key = input.dataset.captchaKey;
            if (!key || key === "provider") return;
            if (input.dataset.kind === "number") {
              payload[key] = Number(input.value);
              return;
            }
            const value = input.value.trim();
            // Secret 留空表示沿用已保存的密钥；站点密钥空串表示清空该服务商配置
            if (key.endsWith("Secret") && (!value || value === "__keep__")) return;
            payload[key] = value;
          });
        }
        btn.disabled = true;
        if (status) status.textContent = t("正在保存…");
        try {
          await api.put("/api/admin/captcha", payload);
          Toast.success(t("人机验证设置已保存"));
          await showSettings();
        } catch (err) {
          if (status) status.textContent = err?.message || t("保存失败");
          Toast.error(err?.message || t("保存失败"));
        } finally {
          btn.disabled = false;
        }
      });
    })();

    panel.querySelectorAll("[data-save]").forEach((btn) => {
      btn.addEventListener("click", () => saveCard(btn));
    });

    /* --- 默认外观：点缩略图 / 色块 / 风格页签把值写进隐藏 input，保存走统一的 collectCard --- */
    (function bindAppearanceCard() {
      const card = panel.querySelector('[data-card="appearance"]');
      if (!card) return;
      const wpInput = card.querySelector('[data-key="defaultWallpaper"]');
      const acInput = card.querySelector('[data-key="defaultAccentColor"]');
      const stInput = card.querySelector('[data-key="defaultThemeStyle"]');
      card.querySelectorAll(".wallpaper-opt").forEach((btn) => {
        btn.addEventListener("click", () => {
          card.querySelectorAll(".wallpaper-opt").forEach((b) => b.classList.toggle("is-active", b === btn));
          wpInput.value = btn.dataset.wallpaper;
        });
      });
      const styleBtns = [...card.querySelectorAll("[data-style-id]")];
      const styleThumb = card.querySelector("[data-style-thumb]");
      const layoutStyleThumb = () => {
        const active = styleBtns.find((b) => b.classList.contains("is-active"));
        if (!active || !styleThumb) return;
        styleThumb.style.width = `${active.offsetWidth}px`;
        styleThumb.style.transform = `translateX(${active.offsetLeft - 3}px)`;
      };
      styleBtns.forEach((btn) => {
        btn.addEventListener("click", () => {
          styleBtns.forEach((b) => b.classList.toggle("is-active", b === btn));
          stInput.value = btn.dataset.styleId;
          layoutStyleThumb();
        });
      });
      layoutStyleThumb();

      // 默认字号：小 / 标准 / 大 / 特大（值写进隐藏 input，保存走统一 collectCard）
      const fsInput = card.querySelector('[data-key="defaultFontScale"]');
      const fontBtns = [...card.querySelectorAll("[data-font-scale]")];
      const fontThumb = card.querySelector("[data-font-thumb]");
      const layoutFontThumb = () => {
        const active = fontBtns.find((b) => b.classList.contains("is-active"));
        if (!active || !fontThumb) return;
        fontThumb.style.width = `${active.offsetWidth}px`;
        fontThumb.style.transform = `translateX(${active.offsetLeft - fontThumb.offsetLeft}px)`;
      };
      fontBtns.forEach((btn) => {
        btn.addEventListener("click", () => {
          fontBtns.forEach((b) => b.classList.toggle("is-active", b === btn));
          if (fsInput) fsInput.value = btn.dataset.fontScale;
          layoutFontThumb();
        });
      });
      layoutFontThumb();
      card.querySelectorAll(".swatch[data-color]").forEach((btn) => {
        btn.addEventListener("click", () => {
          card.querySelectorAll(".swatch").forEach((b) => b.classList.toggle("is-active", b === btn));
          acInput.value = btn.dataset.color.toLowerCase();
        });
      });
      card.querySelector("[data-appearance-pick]")?.addEventListener("input", (e) => {
        acInput.value = e.target.value.toLowerCase();
        card.querySelectorAll(".swatch").forEach((b) => b.classList.toggle("is-active", b.dataset.color === acInput.value));
        e.target.closest(".swatch").classList.add("is-active");
      });
    })();

    /* --- SEO：搜索结果预览（只读回显，不触发保存） --- */
    (function bindSeoCard() {
      const card = panel.querySelector('[data-card="seo"]');
      if (!card) return;
      const read = (key) => card.querySelector(`[data-key="${key}"]`);
      const urlEl = card.querySelector("[data-seo-url]");
      const titleEl = card.querySelector("[data-seo-title]");
      const descEl = card.querySelector("[data-seo-desc]");
      const tagEl = card.querySelector("[data-seo-tag]");

      const paint = () => {
        const base = (read("seoBaseUrl")?.value || "").trim().replace(/\/+$/, "");
        const title = (read("seoTitle")?.value || "").trim();
        const desc = (read("seoDescription")?.value || "").trim();
        urlEl.textContent = `${base || window.location.origin}/`;
        titleEl.textContent = title || `${settings.siteName || "CloudNETP"} · ${t("樱色云盘")}`;
        descEl.textContent = desc || t("没填描述时，搜索结果里只有标题和链接");
        if (tagEl) tagEl.hidden = Boolean(read("seoIndex")?.checked);
      };

      card.querySelectorAll("[data-key]").forEach((el) => {
        el.addEventListener("input", paint);
        el.addEventListener("change", paint);
      });
      card.querySelector('[data-act="seo-robots"]')?.addEventListener("click", () => {
        window.open("/robots.txt", "_blank", "noopener");
      });
      card.querySelector('[data-act="seo-sitemap"]')?.addEventListener("click", () => {
        window.open("/sitemap.xml", "_blank", "noopener");
      });
      paint();
    })();

    /* --- 快传：立即清理过期文件 --- */
    panel.querySelector('[data-act="quick-cleanup"]')?.addEventListener("click", async (event) => {
      const btn = event.currentTarget;
      const ok = await Dialog.confirm({
        title: t("清理过期的快传文件"),
        message: t("将删除超过保留期的取件码记录与它们的物理文件；用户网盘里的文件不受影响。"),
        confirmText: t("立即清理"),
        danger: true,
      });
      if (!ok) return;
      btn.disabled = true;
      try {
        const res = await api.post("/api/admin/quick/cleanup", {});
        const cleaned = res.cleaned || {};
        Toast.success(
          t("已清理 {codes} 个取件码、{files} 个文件，释放 {size}", {
            codes: cleaned.codes || 0,
            files: cleaned.files || 0,
            size: formatBytes(cleaned.bytes || 0),
          })
        );
        await showSettings();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    /* --- 数据库卡片：刷新配置 / 手动重连 --- */
    function paintDbCard(db) {
      const card = panel.querySelector('[data-card="db"]');
      if (!card) return;
      card.outerHTML = dbCardMarkup(db);
      bindDbCard();
    }

    function bindDbCard() {
      const card = panel.querySelector('[data-card="db"]');
      if (!card) return;

      // 按钮在请求期间可能随卡片一起被重绘，所以要先把引用和文案存下来
      async function run(button, task) {
        const label = button.textContent;
        button.disabled = true;
        button.textContent = t("处理中…");
        try {
          await task();
        } catch (err) {
          Toast.error(err.message || "操作失败");
        } finally {
          button.disabled = false;
          button.textContent = label;
        }
      }

      /* --- 主库 / 次库下拉：两边都选 MySQL 等于同一个库备份自己，这种组合直接挡掉 --- */
      const primarySel = card.querySelector('[data-db-role="primary"]');
      const secondarySel = card.querySelector('[data-db-role="secondary"]');
      function syncRoleSelects() {
        if (!primarySel || !secondarySel) return;
        const primary = primarySel.value;
        for (const value of ["mysql", "sqlite"]) {
          const option = secondarySel.querySelector(`option[value="${value}"]`);
          if (!option) continue;
          // SQLite + SQLite 是两个不同文件，可以互为备份；MySQL 只有一个库，撞上就没意义
          const blocked = (value === "mysql" && primary === "mysql") || option.dataset.unconfigured === "1";
          option.disabled = blocked;
          if (blocked && secondarySel.value === value) secondarySel.value = "none";
        }
      }
      primarySel?.addEventListener("change", syncRoleSelects);
      secondarySel?.addEventListener("change", syncRoleSelects);
      syncRoleSelects();

      card.querySelector('[data-db-act="roles"]')?.addEventListener("click", async (event) => {
        const button = event.currentTarget;
        const primary = primarySel?.value || "sqlite";
        const secondary = secondarySel?.value || "none";
        const changed = primary !== card.dataset.rolePrimary || secondary !== card.dataset.roleSecondary;
        const ok = await Dialog.confirm({
          title: "保存主库 / 次库",
          message: t(
            "主库：{primary}<br>次库：{secondary}<br><br>换主库时会把当前库的数据整体复制到新库（旧库原样保留），文件本体不受影响。<br>目标库连不上会直接报错，当前库保持不变。",
            { primary: dbKind(primary), secondary: secondary === "none" ? t("不使用") : dbKind(secondary) }
          ),
          confirmText: "保存并切换",
          danger: changed,
        });
        if (!ok) return;
        run(button, async () => {
          const data = await api.post("/api/admin/db/roles", { primary, secondary });
          paintDbCard(data.db);
          const moved = data.result?.migratedRows || 0;
          Toast.success(
            t("主库已切到 {kind}{moved}", {
              kind: dbKind(data.result?.primary || primary),
              moved: moved ? t("，迁移 {n} 行", { n: moved }) : "",
            })
          );
        });
      });

      card.querySelector('[data-db-act="refresh"]')?.addEventListener("click", (event) => {
        const button = event.currentTarget;
        run(button, async () => {
          const data = await api.post("/api/admin/db/refresh", {});
          const changed = Object.keys(data.result?.changes || {});
          paintDbCard(data.db);
          if (changed.length) {
            const extra = data.result?.urlChanged ? t("（连接串已更换）") : "";
            Toast.success(t("配置已刷新：{items}{extra}", { items: changed.join("、"), extra }));
          } else {
            Toast.info("配置已刷新，没有变化");
          }
        });
      });

      card.querySelector('[data-db-act="primary"]')?.addEventListener("click", async (event) => {
        const button = event.currentTarget;
        const ok = await Dialog.confirm({
          title: "重新连接主库",
          message: t(
            "会丢弃当前连接池重新握手。<br>如果服务正跑在次库上，会先把次库的数据回迁到主库，回迁成功才切回；主库连不上则保持现状并报错。"
          ),
          confirmText: "重连",
        });
        if (!ok) return;
        run(button, async () => {
          const data = await api.post("/api/admin/db/reconnect", { target: "primary" });
          const rows = data.result?.migratedRows || 0;
          paintDbCard(data.db);
          Toast.success(t("已连上主库{moved}", { moved: rows ? t("，回迁 {n} 行", { n: rows }) : "" }));
        });
      });

      card.querySelector('[data-db-act="fallback"]')?.addEventListener("click", async (event) => {
        const button = event.currentTarget;
        const ok = await Dialog.confirm({
          title: "切到次库",
          message: t(
            "会先镜像一份主库的最新副本，然后切到次库服务。<br>切过去后自动回切会暂停，直到你点「重新连接主库」或重启服务。"
          ),
          confirmText: "切到次库",
          danger: true,
        });
        if (!ok) return;
        run(button, async () => {
          const data = await api.post("/api/admin/db/reconnect", { target: "fallback" });
          const rows = data.result?.mirroredRows || 0;
          paintDbCard(data.db);
          Toast.success(t("已切到次库{moved}", { moved: rows ? t("，镜像 {n} 行", { n: rows }) : "" }));
        });
      });
    }

    bindDbCard();

    /* --- 网易云卡片：扫码登录 / 退出（Cookie 全程只在服务端） --- */
    function paintNeteaseCard(account) {
      const card = panel.querySelector('[data-card="netease"]');
      if (!card) return;
      card.outerHTML = neteaseCardMarkup(account);
      bindNeteaseCard();
    }

    function bindNeteaseCard() {
      const card = panel.querySelector('[data-card="netease"]');
      if (!card) return;

      const qrBox = card.querySelector("[data-ng-qr]");
      const qrImg = card.querySelector("[data-ng-qr-img]");
      const qrStatus = card.querySelector("[data-ng-qr-status]");
      let timer = 0;
      let session = "";

      const setQrStatus = (text) => {
        if (qrStatus) qrStatus.textContent = text;
      };
      const stopQr = () => {
        window.clearTimeout(timer);
        timer = 0;
        session = "";
        if (qrBox) qrBox.hidden = true;
      };

      async function poll() {
        if (!session) return;
        // 卡片被重绘/切页后就不再轮询，避免打到已经不存在的节点
        if (!document.contains(card)) {
          stopQr();
          return;
        }
        try {
          const data = await api.get(`/api/admin/netease/qr/${encodeURIComponent(session)}`);
          if (!session) return;
          if (data.code === 801) {
            setQrStatus(t("等待扫码…"));
          } else if (data.code === 802) {
            setQrStatus(t("已扫码，请在手机上确认"));
          } else if (data.code === 803) {
            stopQr();
            Toast.success(t("网易云已连接"));
            paintNeteaseCard(data.account);
            return;
          } else if (data.code === 800) {
            stopQr();
            Toast.warn(t("二维码已过期，请重新获取"));
            return;
          }
          timer = window.setTimeout(poll, 2000);
        } catch (err) {
          stopQr();
          Toast.error(err.message || "扫码状态查询失败");
        }
      }

      card.querySelector('[data-ng-act="login"]')?.addEventListener("click", async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
          const data = await api.post("/api/admin/netease/qr", {});
          if (!document.contains(card)) return;
          session = data.session;
          if (qrBox) qrBox.hidden = false;
          if (qrImg) qrImg.src = `/api/admin/netease/qr/${encodeURIComponent(session)}.svg`;
          setQrStatus(t("等待扫码…"));
          window.clearTimeout(timer);
          timer = window.setTimeout(poll, 1200);
          qrBox?.scrollIntoView({ block: "nearest", behavior: "smooth" });
        } catch (err) {
          Toast.error(err.message || "二维码获取失败");
        } finally {
          button.disabled = false;
        }
      });

      card.querySelector('[data-ng-act="cancel"]')?.addEventListener("click", stopQr);

      const cookieBox = card.querySelector("[data-ng-cookie]");
      const cookieStatus = card.querySelector("[data-ng-cookie-status]");
      card
        .querySelector('[data-ng-act="save-cookie"]')
        ?.addEventListener("click", async (event) => {
          const button = event.currentTarget;
          const value = (cookieBox?.value || "").trim();
          if (!value) {
            Toast.warn(t("先粘贴 Cookie 再保存"));
            cookieBox?.focus();
            return;
          }
          button.disabled = true;
          if (cookieStatus) cookieStatus.textContent = t("正在验证…");
          try {
            const data = await api.put("/api/admin/netease/cookie", { cookie: value });
            if (cookieBox) cookieBox.value = "";
            Toast.success(t("网易云已连接"));
            paintNeteaseCard(data.account);
          } catch (err) {
            if (cookieStatus) cookieStatus.textContent = err.message || t("保存失败");
            Toast.error(err.message || t("保存失败"));
          } finally {
            // 卡片保存成功后会被重绘，旧节点已经不在文档里，这里只是兜住失败路径
            if (document.contains(button)) button.disabled = false;
          }
        });

      card.querySelector('[data-ng-act="logout"]')?.addEventListener("click", async () => {
        const ok = await Dialog.confirm({
          title: t("退出网易云账号"),
          message: t(
            "会清掉后台保存的登录票据，歌词随后退回逐行（没有逐字与翻译）。<br>需要时重新扫码即可。"
          ),
          confirmText: t("退出登录"),
          danger: true,
        });
        if (!ok) return;
        stopQr();
        try {
          const data = await api.del("/api/admin/netease", {});
          Toast.success(t("已退出网易云账号"));
          paintNeteaseCard(data.account);
        } catch (err) {
          Toast.error(err.message || "退出失败");
        }
      });
    }

    bindNeteaseCard();

    /* --- 歌词来源卡片：来源开关 / 地址密钥 / 测试 / 保存 --- */
    function paintLyricsCard(config) {
      const card = panel.querySelector('[data-card="lyrics"]');
      if (!card) return;
      card.outerHTML = lyricsCardMarkup(config);
      bindLyricsCard();
    }

    function bindLyricsCard() {
      const card = panel.querySelector('[data-card="lyrics"]');
      if (!card || !card.querySelector("[data-lyr-save]")) return;

      const status = card.querySelector("[data-lyr-status]");
      const setStatus = (text, state = "") => {
        if (!status) return;
        status.textContent = text || "";
        if (state) status.dataset.state = state;
        else status.removeAttribute("data-state");
      };

      card.querySelectorAll("[data-lyr-prov]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const on = btn.classList.toggle("is-active");
          btn.setAttribute("aria-pressed", on ? "true" : "false");
        });
      });

      card.querySelector("[data-lyr-test]")?.addEventListener("click", async (event) => {
        // currentTarget 在 await 之后会丢，先把按钮存下来
        const button = event.currentTarget;
        const label = button.textContent;
        button.disabled = true;
        button.textContent = t("测试中…");
        setStatus("");
        try {
          const data = await api.post("/api/admin/lyrics/test", {
            apiBase: card.querySelector("[data-lyr-base]")?.value.trim() || "",
            apiKey: card.querySelector("[data-lyr-key]")?.value.trim() || "",
            apiCookie: card.querySelector("[data-lyr-cookie]")?.value.trim() || "",
          });
          setStatus(
            t("连接正常 · {ms}ms · {n} 条结果", { ms: data.elapsedMs, n: data.total }),
            "ok"
          );
          const first = data.items?.[0];
          if (first) {
            Toast.success(
              t("测试成功：{title}{artist}", {
                title: first.title,
                artist: first.artist ? ` — ${first.artist}` : "",
              })
            );
          } else {
            Toast.info(t("连接正常，但没搜到结果"));
          }
        } catch (err) {
          setStatus(err.message || t("连接失败"), "bad");
          Toast.error(err.message || t("连接失败"));
        } finally {
          button.disabled = false;
          button.textContent = label;
        }
      });

      card.querySelector("[data-lyr-save]")?.addEventListener("click", async (event) => {
        const button = event.currentTarget;
        const providers = [...card.querySelectorAll("[data-lyr-prov]")]
          .filter((b) => b.classList.contains("is-active"))
          .map((b) => b.dataset.lyrProv);
        if (!providers.length) {
          Toast.error(t("至少启用一个来源"));
          return;
        }
        const payload = {
          providers,
          apiBase: card.querySelector("[data-lyr-base]")?.value.trim() || "",
          apiKey: card.querySelector("[data-lyr-key]")?.value.trim() || "",
          apiCookie: card.querySelector("[data-lyr-cookie]")?.value.trim() || "",
          clearKey: !!card.querySelector("[data-lyr-clear-key]")?.checked,
          clearCookie: !!card.querySelector("[data-lyr-clear-cookie]")?.checked,
        };
        button.disabled = true;
        try {
          const data = await api.put("/api/admin/lyrics", payload);
          Toast.success(t("歌词设置已保存，播放器重新打开歌词面板即可看到新分类"));
          paintLyricsCard(data.config);
        } catch (err) {
          Toast.error(err.message || t("保存失败"));
        } finally {
          button.disabled = false;
        }
      });
    }

    /* --- AI 默认接口卡片：保存 / 清空覆盖 --- */
    function bindAiCard() {
      const card = panel.querySelector('[data-card="ai"]');
      if (!card || !card.querySelector("[data-ai-admin-save]")) return;

      const status = card.querySelector("[data-ai-admin-status]");
      const setStatus = (text, state = "") => {
        if (!status) return;
        status.textContent = text || "";
        if (state) status.dataset.state = state;
        else status.removeAttribute("data-state");
      };

      function collect() {
        const payload = {
          enabled: Boolean(card.querySelector("[data-ai-admin-enabled]")?.checked),
          // 空串 = 该字段回落到 .env（与歌词卡片同一个约定）
          baseUrl: card.querySelector("[data-ai-admin-base]")?.value.trim() || "",
          model: card.querySelector("[data-ai-admin-model]")?.value.trim() || "",
          protocol: card.querySelector("[data-ai-admin-protocol]")?.value || "auto",
          vision: Boolean(card.querySelector('[data-ai-admin-flag="vision"]')?.checked),
          thinking: Boolean(card.querySelector('[data-ai-admin-flag="thinking"]')?.checked),
          tools: Boolean(card.querySelector('[data-ai-admin-flag="tools"]')?.checked),
          maxInput: Math.max(0, Number(card.querySelector("[data-ai-admin-max-input]")?.value) || 0),
          maxOutput: Math.max(0, Number(card.querySelector("[data-ai-admin-max-output]")?.value) || 0),
        };
        const key = card.querySelector("[data-ai-admin-key]")?.value.trim() || "";
        if (card.querySelector("[data-ai-admin-clear-key]")?.checked) payload.key = "";
        else if (key) payload.key = key;
        return payload;
      }

      card.querySelector("[data-ai-admin-save]")?.addEventListener("click", async (event) => {
        const button = event.currentTarget;
        const label = button.textContent;
        button.disabled = true;
        button.textContent = t("保存中…");
        setStatus("");
        try {
          const data = await api.put("/api/admin/ai", collect());
          card.outerHTML = aiCardMarkup(data.config);
          bindAiCard();
          Toast.success(t("默认接口已保存"));
        } catch (err) {
          setStatus(err.message || t("保存失败"), "bad");
          Toast.error(err.message || t("保存失败"));
        } finally {
          button.disabled = false;
          button.textContent = label;
        }
      });

      card.querySelector("[data-ai-admin-clear]")?.addEventListener("click", async (event) => {
        const ok = await Dialog.confirm({
          title: t("清空后台覆盖"),
          message: t("清空后默认接口会完全跟随 .env，后台保存过的地址、密钥与模型都会丢弃。"),
          confirmText: t("清空覆盖"),
          danger: true,
        });
        if (!ok) return;
        const button = event.currentTarget;
        button.disabled = true;
        setStatus("");
        try {
          const data = await api.del("/api/admin/ai", {});
          card.outerHTML = aiCardMarkup(data.config);
          bindAiCard();
          Toast.success(t("已回到 .env 的默认接口"));
        } catch (err) {
          setStatus(err.message || t("清空失败"), "bad");
          Toast.error(err.message || t("清空失败"));
        } finally {
          button.disabled = false;
        }
      });
    }

    bindLyricsCard();
    bindAiCard();

    panel.querySelector('[data-act="purge-logs"]')?.addEventListener("click", purgeLogs);
    panel.querySelector('[data-act="blob-gc"]')?.addEventListener("click", blobGc);

    const updateBtn = panel.querySelector('[data-act="check-update"]');
    const updateResult = panel.querySelector("[data-update-result]");
    updateBtn?.addEventListener("click", async () => {
      updateBtn.disabled = true;
      if (updateResult) {
        updateResult.hidden = false;
        updateResult.innerHTML = H`<span class="update-state">${t("正在检查 GitHub…")}</span>`;
      }
      try {
        const data = await checkForUpdates(true);
        if (updateResult) updateResult.innerHTML = updateResultHtml(data);
      } catch (err) {
        if (updateResult) {
          updateResult.innerHTML = H`<span class="update-state is-error">${t("检查失败：{msg}", {
            msg: escapeHtml(err.message || t("网络不可达")),
          })}</span>`;
        }
      } finally {
        updateBtn.disabled = false;
      }
    });

    const applyBtn = panel.querySelector('[data-act="apply-update"]');
    applyBtn?.addEventListener("click", async () => {
      const ok = await Dialog.confirm({
        title: "立即更新",
        message: t(
          "将从 GitHub 拉取 main 分支并重启服务，期间会短暂断线。<br>要求当前在 <b>main</b> 分支且工作区没有未提交改动；重启后页面会自动重连。"
        ),
        confirmText: "开始更新",
        danger: true,
      });
      if (!ok) return;
      applyBtn.disabled = true;
      if (updateBtn) updateBtn.disabled = true;
      if (updateResult) {
        updateResult.hidden = false;
        updateResult.innerHTML = H`<span class="update-state">${t("正在拉取并合并…")}</span>`;
      }
      try {
        const data = await api.post("/api/admin/update/apply", { restart: true });
        if (updateResult) updateResult.innerHTML = applyResultHtml(data);
        if (data.ok && data.updated) {
          Toast.info("更新完成，服务正在重启…");
          window.setTimeout(() => location.reload(), 9000);
        }
      } catch (err) {
        if (updateResult) {
          updateResult.innerHTML = H`<span class="update-state is-error">${t("更新失败：{msg}", {
            msg: escapeHtml(err.message || t("网络不可达")),
          })}</span>`;
        }
      } finally {
        applyBtn.disabled = false;
        if (updateBtn) updateBtn.disabled = false;
      }
    });

    async function saveCard(btn) {
      const card = btn.closest("[data-card]");
      let payload;
      try {
        payload = collectCard(card);
      } catch (err) {
        Toast.error(err.message);
        return;
      }
      if (payload.siteName !== undefined && !payload.siteName.trim()) {
        Toast.error("站点名称不能为空");
        return;
      }
      btn.disabled = true;
      try {
        const res = await api.patch("/api/admin/settings", payload);
        Toast.success("设置已保存");
        if (
          payload.siteName !== undefined ||
          payload.siteAnnouncement !== undefined ||
          payload.allowRegister !== undefined ||
          payload.seoTitle !== undefined
        ) {
          await refreshMeta();
        }
        if (payload.autoUpdateCheck !== undefined) await refreshMeta();
        if (payload.quotaRequestEnabled !== undefined) await refreshMeta();
        void res;
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
      }
    }

    async function purgeLogs() {
      const days = await Dialog.prompt({
        title: "清理审计日志",
        message: t("将删除指定天数之前的全部记录，此操作不可撤销。"),
        label: "保留最近多少天",
        value: "90",
        confirmText: "开始清理",
        validate: (value) => {
          const num = Number(value);
          if (!Number.isInteger(num) || num < 1) return "请输入大于 0 的整数";
          if (num > 3650) return "最多保留 3650 天";
          return null;
        },
      });
      if (days === null) return;
      try {
        const res = await api.post("/api/admin/logs/purge", { days: Number(days) });
        Toast.success(t("已清理 {n} 条记录", { n: res.removed }));
        state.actions = null;
      } catch (err) {
        Toast.error(err.message);
      }
    }

    async function blobGc() {
      try {
        const scan = await api.post("/api/admin/maintenance/blob-gc", { apply: false });
        if (!scan.orphans) {
          await Dialog.alert({
            title: "扫描完成",
            message: t("数据库登记 {known} 个 blob，磁盘 {disk} 个文件，没有发现孤儿文件。", {
              known: scan.knownBlobs,
              disk: scan.diskFiles,
            }),
          });
          return;
        }
        const ok = await Dialog.confirm({
          title: "发现孤儿文件",
          message: `${t("磁盘上有 {n} 个未被数据库引用的文件（{size}），其中 {safe} 个放置超过 1 小时，可以安全删除。", {
            n: `<b>${scan.orphans}</b>`,
            size: formatBytes(scan.orphanBytes),
            safe: `<b>${scan.removable}</b>`,
          })}<br>${t("另有 {n} 个超过 6 小时的临时上传文件会被一并清理。", { n: scan.tmpStale })}`,
          confirmText: "确认清理",
          danger: true,
        });
        if (!ok) return;
        const res = await api.post("/api/admin/maintenance/blob-gc", { apply: true });
        Toast.success(t("已清理 {n} 个文件，释放 {size}", { n: res.removed, size: formatBytes(res.freedBytes) }));
      } catch (err) {
        Toast.error(err.message);
      }
    }
  }

  function collectCard(card) {
    const payload = {};
    card.querySelectorAll("[data-key]").forEach((input) => {
      const key = input.dataset.key;
      if (input.type === "checkbox") {
        payload[key] = input.checked;
        return;
      }
      if (input.dataset.kind === "number") {
        const raw = input.value.trim();
        const num = Number(raw);
        if (!raw || !Number.isFinite(num) || num < 0) {
          throw new Error("请填写有效的非负数字");
        }
        payload[key] = Math.round(num * Number(input.dataset.multiplier || 1));
        return;
      }
      payload[key] = input.value.trim();
    });
    // 分片大小后端有 64 KiB ~ 32 MiB 的硬限制，这里先挡一道
    if (payload.chunkSizeBytes !== undefined && (payload.chunkSizeBytes < 64 * 1024 || payload.chunkSizeBytes > 32 * MB)) {
      throw new Error("分片大小需在 1 ~ 32 MB 之间");
    }
    return payload;
  }

  async function refreshMeta() {
    try {
      const meta = await api.get("/api/meta");
      store.set({ meta });
      const name = meta.appName || "CloudNETP";
      const brand = document.getElementById("brand-name");
      if (brand) brand.textContent = name;
      const version = document.getElementById("brand-version");
      if (version) version.textContent = `v${meta.version}`;
      document.title = `${t("管理后台")} · ${name}`;
      // 主界面那边挂着同一条公告，改完立刻同步（不用刷新）
      window.dispatchEvent(new CustomEvent("meta:change", { detail: { meta } }));
    } catch {
      /* 同步失败不影响设置已保存 */
    }
  }

  /* ---------------------------------------------------------------- */
  /* 邮箱服务                                                          */
  /* ---------------------------------------------------------------- */
  async function showMail() {
    panel.innerHTML = loading();
    let cfg = null;
    try {
      const data = await api.get("/api/admin/mail");
      cfg = data?.config || null;
    } catch (err) {
      if (state.tab === "mail") panel.innerHTML = errorBlock(err.message);
      return;
    }
    if (state.tab !== "mail") return;
    setSub(t("验证码邮件的发件通道"));
    panel.innerHTML = H`${mailCardMarkup(cfg)}`;
    bindMailCard();
  }

  /** 整卡重绘 + 重绑：保存后掩码与「来源」文案会变 */
  function paintMailCard(config) {
    const card = panel.querySelector('[data-card="mail"]');
    if (!card) return;
    card.outerHTML = mailCardMarkup(config);
    bindMailCard();
  }

  function mailCardMarkup(cfg) {
    const head = `<div class="settings-card__head"><svg class="icon icon--s"><use href="#i-mail"/></svg>${t(
      "邮箱服务"
    )}</div>`;
    if (!cfg) {
      return H`<section class="settings-card" data-card="mail">${head}
        <div class="admin-hint">${t("邮箱配置读取失败，刷新页面重试")}</div>
      </section>`;
    }

    const bm = cfg.billionmail || {};
    const smtp = cfg.smtp || {};
    const env = cfg.env || {};
    const provider = cfg.provider === "smtp" ? "smtp" : "billionmail";
    // 只有「后台保存过」的值才回填输入框；来自 .env / 默认值的一律走 placeholder
    const val = (text, source) => (source === "admin" ? escapeHtml(text || "") : "");

    const bmKeyPlaceholder = bm.hasKey
      ? bm.keySource === "env"
        ? t("沿用 .env 的密钥 {mask}，留空不改", { mask: bm.keyMask || "••••" })
        : t("已保存 {mask}，留空不改", { mask: bm.keyMask || "••••" })
      : t("BillionMail 后台「API」里生成的 Key");
    const passPlaceholder = smtp.hasPassword
      ? smtp.passwordSource === "env"
        ? t("沿用 .env 的密码 {mask}，留空不改", { mask: smtp.passwordMask || "••••" })
        : t("已保存 {mask}，留空不改", { mask: smtp.passwordMask || "••••" })
      : t("邮箱授权码（多数邮箱不能用登录密码）");

    const chip = (id, label) => `<button class="ai-chip ${
      provider === id ? "is-active" : ""
    }" type="button" data-mail-provider="${id}" aria-pressed="${
      provider === id
    }">${t(label)}</button>`;

    return H`<section class="settings-card" data-card="mail">
      ${head}

      <div class="setting-row">
        <div class="setting-row__main">
          <div class="setting-row__label">${t("启用邮箱服务")}</div>
          <div class="setting-row__desc">${t(
            "关闭后「获取验证码」直接返回未配置，注册与绑定邮箱都走不通"
          )}</div>
        </div>
        <div class="ai-actions">
          <span class="ai-status" data-state="${cfg.ready ? "ok" : "bad"}">${
      cfg.ready ? t("已就绪") : t("未配置")
    }</span>
          <label class="switch">
            <input type="checkbox" data-mail-enabled ${cfg.enabled ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
      </div>

      <div class="setting-row">
        <div class="setting-row__main">
          <div class="setting-row__label">${t("发件通道")}</div>
          <div class="setting-row__desc">${t(
            "BillionMail 走它自己的发信 API；SMTP 直接连邮箱服务器"
          )}</div>
        </div>
        <div class="ai-chips">${chip("billionmail", "BillionMail")}${chip("smtp", "SMTP")}</div>
      </div>

      <div class="admin-form-grid">
        <label class="field">
          <span class="field__label">${t("验证码重发间隔（秒）")}</span>
          <span class="textbox"><input type="number" min="10" max="600" data-mail-resend
            placeholder="${cfg.codeResendSeconds || 60}"
            value="${cfg.codeResendSecondsSource === "admin" ? cfg.codeResendSeconds : ""}"></span>
          <span class="field__hint">${t(
            "同一邮箱两次发码的最小间隔，注册、绑定邮箱、改密码、登录验证都按它算"
          )}</span>
        </label>
      </div>

      <div class="admin-form-grid">
        <label class="field">
          <span class="field__label">${t("发件人名称")}</span>
          <span class="textbox"><input data-mail-from-name maxlength="80" spellcheck="false"
            placeholder="${escapeHtml(cfg.fromName || "")}"
            value="${val(cfg.fromName, cfg.fromNameSource)}"></span>
        </label>
        <label class="field">
          <span class="field__label">${t("发件地址")}</span>
          <span class="textbox"><input data-mail-from-addr maxlength="254" spellcheck="false"
            placeholder="${escapeHtml(cfg.fromAddr || env.fromAddr || "no-reply@example.com")}"
            value="${val(cfg.fromAddr, cfg.fromAddrSource)}"></span>
        </label>
      </div>

      <div data-mail-group="billionmail" ${provider === "billionmail" ? "" : "hidden"}>
        <div class="admin-form-grid">
          <label class="field field--wide">
            <span class="field__label">${t("BillionMail 地址")}</span>
            <span class="textbox"><input data-mail-bm-base spellcheck="false"
              placeholder="${escapeHtml(
                env.bmBase ? t("跟随 .env：{value}", { value: env.bmBase }) : "https://mail.example.com"
              )}" value="${val(bm.base, bm.baseSource)}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("调用方式")}</span>
            <span class="selectbox">
              <select data-mail-bm-mode>
                <option value="template" ${bm.mode === "template" ? "selected" : ""}>${t(
      "模板 API（主题在 BillionMail 后台）"
    )}</option>
                <option value="direct" ${bm.mode === "direct" ? "selected" : ""}>${t(
      "直传 subject + html"
    )}</option>
              </select>
              <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
            </span>
          </label>
          <label class="field">
            <span class="field__label">${t("模板接口路径")}</span>
            <span class="textbox"><input data-mail-bm-template-path spellcheck="false"
              placeholder="${escapeHtml(bm.templatePath || "/api/batch_mail/api/send")}"
              value="${val(bm.templatePath, bm.templatePathSource)}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("直传接口路径")}</span>
            <span class="textbox"><input data-mail-bm-direct-path spellcheck="false"
              placeholder="${escapeHtml(bm.directPath || "/api/send")}"
              value="${val(bm.directPath, bm.directPathSource)}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("API Key")}</span>
            <span class="textbox">
              <input data-mail-bm-key type="password" autocomplete="off" maxlength="500"
                placeholder="${escapeHtml(bmKeyPlaceholder)}">
              <button class="pwd-eye" type="button" data-eye aria-label="${t(
                "显示密码"
              )}" title="${t("显示密码")}" aria-pressed="false">
                <svg class="icon"><use href="#i-eye"/></svg>
              </button>
            </span>
            ${
              bm.keySource === "admin"
                ? H`<label class="lyr-clear"><input type="checkbox" data-mail-clear-bm-key>${t(
                    "清除已保存的 API Key"
                  )}</label>`
                : ""
            }
          </label>
          <label class="field">
            <span class="field__label">${t("addresser 覆盖")}</span>
            <span class="textbox"><input data-mail-bm-addresser maxlength="254" spellcheck="false"
              placeholder="${t("留空则用发件地址")}" value="${escapeHtml(bm.addresser || "")}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("验证码变量名")}</span>
            <span class="textbox"><input data-mail-bm-code-var maxlength="40" spellcheck="false"
              placeholder="${escapeHtml(bm.codeVar || "code")}" value="${escapeHtml(
      bm.codeVar || ""
    )}"></span>
          </label>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("验证码邮件模板")}</div>
            <div class="setting-row__desc">${t(
              "下载一份现成 HTML，粘到 BillionMail 后台「API」的模板里就能用；改过变量名要重新下载"
            )}</div>
          </div>
          <div class="ai-actions">
            <button class="btn btn--subtle" type="button" data-mail-template>${t("下载模板")}</button>
          </div>
        </div>
        <p class="admin-hint">${t(
          "模板模式下主题、正文和发件人都由 BillionMail 后台的「API」模板决定，这里只传验证码变量（模板里写 {{.API.code}}）；想自己控制主题就切到「直传」。"
        )}</p>
      </div>

      <div data-mail-group="smtp" ${provider === "smtp" ? "" : "hidden"}>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">${t("SMTP 主机")}</span>
            <span class="textbox"><input data-mail-smtp-host spellcheck="false"
              placeholder="${escapeHtml(env.smtpHost || "smtp.example.com")}"
              value="${val(smtp.host, smtp.hostSource)}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("端口")}</span>
            <span class="textbox"><input data-mail-smtp-port type="number" min="1" max="65535"
              placeholder="${smtp.port || 465}" value="${smtp.portSource === "admin" ? smtp.port : ""}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("账号")}</span>
            <span class="textbox"><input data-mail-smtp-user spellcheck="false" maxlength="254"
              placeholder="${escapeHtml(env.smtpUser || "no-reply@example.com")}"
              value="${val(smtp.user, smtp.userSource)}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("密码 / 授权码")}</span>
            <span class="textbox">
              <input data-mail-smtp-pass type="password" autocomplete="off" maxlength="500"
                placeholder="${escapeHtml(passPlaceholder)}">
              <button class="pwd-eye" type="button" data-eye aria-label="${t(
                "显示密码"
              )}" title="${t("显示密码")}" aria-pressed="false">
                <svg class="icon"><use href="#i-eye"/></svg>
              </button>
            </span>
            ${
              smtp.passwordSource === "admin"
                ? H`<label class="lyr-clear"><input type="checkbox" data-mail-clear-smtp-pass>${t(
                    "清除已保存的密码"
                  )}</label>`
                : ""
            }
          </label>
          <label class="field">
            <span class="field__label">${t("加密方式")}</span>
            <span class="selectbox">
              <select data-mail-smtp-security>
                <option value="ssl" ${smtp.security === "ssl" ? "selected" : ""}>${t("SSL（465）")}</option>
                <option value="starttls" ${smtp.security === "starttls" ? "selected" : ""}>${t(
      "STARTTLS（587）"
    )}</option>
                <option value="none" ${smtp.security === "none" ? "selected" : ""}>${t(
      "不加密（仅内网中继）"
    )}</option>
              </select>
              <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
            </span>
          </label>
        </div>
        <p class="admin-hint">${t(
          "465 是隐式 SSL，587 是明文起手再 STARTTLS，两者不能互换；25 端口的明文只建议内网中继使用。"
        )}</p>
      </div>

      <div class="admin-form-grid">
        <label class="field field--wide">
          <span class="field__label">${t("测试收件地址")}</span>
          <span class="textbox"><input data-mail-test-to type="email" maxlength="254"
            placeholder="${t("留空则发给发件地址")}"
            value="${escapeHtml(cfg.fromAddr || env.fromAddr || "")}"></span>
        </label>
      </div>
      <div class="setting-row">
        <div class="setting-row__main">
          <div class="setting-row__label">${t("发送测试邮件")}</div>
          <div class="setting-row__desc">${t(
            "用上面填的值发一封；测试不会保存配置"
          )}</div>
        </div>
        <div class="ai-actions">
          <span class="ai-status" data-mail-status></span>
          <button class="btn btn--subtle" type="button" data-mail-test>${t("发送测试")}</button>
        </div>
      </div>

      <div class="admin-card__foot">
        <button class="btn btn--accent" type="button" data-mail-save>${t("保存邮箱设置")}</button>
        <button class="btn btn--subtle" type="button" data-mail-reset>${t("恢复 .env 配置")}</button>
      </div>
      <p class="admin-hint">${t(
        "API Key 与 SMTP 密码加密存在服务端，接口只回掩码；留空表示沿用 .env。保存后「绑定邮箱」立刻能收到验证码。"
      )}</p>
    </section>`;
  }

  function bindMailCard() {
    const card = panel.querySelector('[data-card="mail"]');
    if (!card || !card.querySelector("[data-mail-save]")) return;

    const status = card.querySelector("[data-mail-status]");
    const setStatus = (text, state = "") => {
      if (!status) return;
      status.textContent = text || "";
      if (state) status.dataset.state = state;
      else status.removeAttribute("data-state");
    };

    // 通道切换只改 hidden 与胶囊态，不重建 DOM —— 否则正在输入的内容全丢
    card.querySelectorAll("[data-mail-provider]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.dataset.mailProvider;
        card.querySelectorAll("[data-mail-provider]").forEach((other) => {
          const on = other === btn;
          other.classList.toggle("is-active", on);
          other.setAttribute("aria-pressed", on ? "true" : "false");
        });
        card.querySelectorAll("[data-mail-group]").forEach((group) => {
          group.hidden = group.dataset.mailGroup !== id;
        });
      });
    });

    // 密码显隐：后台页没有全局 data-eye 绑定，这里自己接一份
    card.querySelectorAll("[data-eye]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const input = btn.closest(".textbox")?.querySelector("input");
        if (!input) return;
        const show = input.type === "password";
        input.type = show ? "text" : "password";
        btn.classList.toggle("is-on", show);
        btn.setAttribute("aria-pressed", show ? "true" : "false");
        const label = t(show ? "隐藏密码" : "显示密码");
        btn.title = label;
        btn.setAttribute("aria-label", label);
        btn.querySelector("use")?.setAttribute("href", show ? "#i-eye-off" : "#i-eye");
        input.focus({ preventScroll: true });
      });
    });

    const pick = (selector) => card.querySelector(selector);
    const text = (selector) => pick(selector)?.value.trim() || "";
    // 端口留空 = 不改（后端按 465 默认），别传 0 去撞 ge=1
    const port = () => {
      const raw = text("[data-mail-smtp-port]");
      const number = Number(raw);
      return raw && Number.isFinite(number) ? number : null;
    };
    // 重发间隔同理：留空 = 继续用当前生效值（默认 60 秒）
    const resend = () => {
      const raw = text("[data-mail-resend]");
      const number = Number(raw);
      return raw && Number.isFinite(number) ? number : null;
    };

    function collect() {
      return {
        enabled: Boolean(pick("[data-mail-enabled]")?.checked),
        provider:
          card.querySelector("[data-mail-provider].is-active")?.dataset.mailProvider || "billionmail",
        fromName: text("[data-mail-from-name]"),
        fromAddr: text("[data-mail-from-addr]"),
        bmBase: text("[data-mail-bm-base]"),
        bmTemplatePath: text("[data-mail-bm-template-path]"),
        bmDirectPath: text("[data-mail-bm-direct-path]"),
        bmMode: pick("[data-mail-bm-mode]")?.value || "template",
        bmKey: text("[data-mail-bm-key]"),
        bmAddresser: text("[data-mail-bm-addresser]"),
        bmCodeVar: text("[data-mail-bm-code-var]"),
        smtpHost: text("[data-mail-smtp-host]"),
        smtpPort: port(),
        smtpUser: text("[data-mail-smtp-user]"),
        smtpPass: text("[data-mail-smtp-pass]"),
        smtpSecurity: pick("[data-mail-smtp-security]")?.value || "ssl",
        codeResendSeconds: resend(),
        clearBmKey: Boolean(pick("[data-mail-clear-bm-key]")?.checked),
        clearSmtpPass: Boolean(pick("[data-mail-clear-smtp-pass]")?.checked),
      };
    }

    // 下载 BillionMail 模板：变量位跟着「验证码变量名」走，没保存的值也算
    pick("[data-mail-template]")?.addEventListener("click", async (event) => {
      event.preventDefault();
      const btn = event.currentTarget;
      const codeVar = text("[data-mail-bm-code-var]") || "code";
      if (!/^[A-Za-z_][A-Za-z0-9_]{0,39}$/.test(codeVar)) {
        Toast.error(t("变量名只能包含字母、数字和下划线，且不能以数字开头"));
        return;
      }
      btn.disabled = true;
      try {
        const res = await fetch(`/api/admin/mail/template?codeVar=${encodeURIComponent(codeVar)}`, {
          credentials: "same-origin",
        });
        if (!res.ok) {
          const data = await res.json().catch(() => null);
          throw new Error(typeof data?.detail === "string" ? data.detail : t("下载失败"));
        }
        const url = URL.createObjectURL(await res.blob());
        const link = document.createElement("a");
        link.href = url;
        link.download = "cloudnetp-billionmail-template.html";
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 2000);
        Toast.success(t("模板已下载"));
      } catch (err) {
        Toast.error(err.message || t("下载失败"));
      } finally {
        btn.disabled = false;
      }
    });

    pick("[data-mail-test]")?.addEventListener("click", async (event) => {
      // currentTarget 在 await 之后会丢，先把按钮存下来
      const button = event.currentTarget;
      const label = button.textContent;
      const to = text("[data-mail-test-to]");
      button.disabled = true;
      button.textContent = t("发送中…");
      setStatus("");
      try {
        const data = await api.post("/api/admin/mail/test", { to, ...collect() });
        setStatus(
          t("{provider} · 用时 {ms}ms", { provider: data.provider, ms: data.elapsedMs }),
          "ok"
        );
        Toast.success(t("测试邮件已发出，请检查收件箱"));
      } catch (err) {
        setStatus(err.message || t("发送失败"), "bad");
        Toast.error(err.message || t("发送失败"));
      } finally {
        button.disabled = false;
        button.textContent = label;
      }
    });

    pick("[data-mail-save]")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const data = await api.put("/api/admin/mail", collect());
        Toast.success(t("邮箱设置已保存"));
        paintMailCard(data.config);
      } catch (err) {
        Toast.error(err.message || t("保存失败"));
      } finally {
        button.disabled = false;
      }
    });

    pick("[data-mail-reset]")?.addEventListener("click", async () => {
      const ok = await Dialog.confirm({
        title: t("恢复 .env 配置"),
        message: t("会清掉后台保存的邮箱配置，之后按 .env 的 MAIL_* 发信。"),
        confirmText: t("恢复"),
        danger: true,
      });
      if (!ok) return;
      try {
        const data = await api.del("/api/admin/mail", {});
        Toast.success(t("已恢复为 .env 配置"));
        paintMailCard(data.config);
      } catch (err) {
        Toast.error(err.message || t("操作失败"));
      }
    });
  }

  /* ---------------------------------------------------------------- */
  /* 第三方登录                                                        */
  /* ---------------------------------------------------------------- */
  async function showOAuth() {
    panel.innerHTML = loading();
    let cfg = null;
    try {
      const data = await api.get("/api/admin/oauth");
      cfg = data?.config || null;
    } catch (err) {
      if (state.tab === "oauth") panel.innerHTML = errorBlock(err.message);
      return;
    }
    if (state.tab !== "oauth") return;
    setSub(t("Google / GitHub 授权登录"));
    panel.innerHTML = H`${oauthCardMarkup(cfg)}`;
    bindOAuthCard();
  }

  /** 整卡重绘 + 重绑：保存后掩码与「来源」文案会变 */
  function paintOAuthCard(config) {
    const card = panel.querySelector('[data-card="oauth"]');
    if (!card) return;
    card.outerHTML = oauthCardMarkup(config);
    bindOAuthCard();
  }

  function oauthProviderMarkup(cfg, provider) {
    const p = cfg.providers[provider] || {};
    const label =
      provider === "google" ? "Google" : provider === "microsoft" ? "Microsoft" : "GitHub";
    // 回调地址：配了 SITE_URL 就是固定值（服务端算好的）；没配则真实流程跟随
    // 访问域名，展示值也用浏览器当前 origin 拼出来，别再用绑死的 HOST:PORT
    const callbackDisplay = cfg.siteUrlFixed
      ? p.callbackUrl || ""
      : `${location.origin}${p.callbackPath || ""}`;
    // 只有「后台保存过」的值才回填输入框；来自 .env / 默认值的一律走 placeholder
    const idValue = p.clientIdSource === "admin" ? escapeHtml(p.clientId || "") : "";
    const secretPlaceholder = p.hasSecret
      ? p.secretSource === "env"
        ? t("沿用 .env 的密钥 {mask}，留空不改", { mask: p.secretMask || "••••" })
        : t("已保存 {mask}，留空不改", { mask: p.secretMask || "••••" })
      : t("在 {provider} 后台创建应用后生成的 Secret", { provider: label });

    return H`<div class="setting-row">
        <div class="setting-row__main">
          <div class="setting-row__label">${t("启用 {provider} 登录", { provider: label })}</div>
          <div class="setting-row__desc">${t(
            "开关打开且凭据齐全时，登录页才会显示对应的按钮"
          )}</div>
        </div>
        <div class="ai-actions">
          <span class="ai-status" data-state="${p.ready ? "ok" : "bad"}">${
      p.ready ? t("已就绪") : t("未配置")
    }</span>
          <label class="switch">
            <input type="checkbox" data-oauth-enabled="${provider}" ${p.enabled ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
      </div>
      <div class="admin-form-grid">
        <label class="field">
          <span class="field__label">Client ID</span>
          <span class="textbox"><input data-oauth-id="${provider}" spellcheck="false" maxlength="200"
            placeholder="${escapeHtml(
              p.clientId ||
                (provider === "microsoft"
                  ? "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
                  : provider === "google"
                    ? "xxxxxxxx.apps.googleusercontent.com"
                    : "Iv1.xxxxxxxxxxxxxxxx")
            )}"
            value="${idValue}"></span>
        </label>
        <label class="field">
          <span class="field__label">Client Secret</span>
          <span class="textbox">
            <input data-oauth-secret="${provider}" type="password" autocomplete="off" maxlength="500"
              placeholder="${escapeHtml(secretPlaceholder)}">
            <button class="pwd-eye" type="button" data-eye aria-label="${t(
              "显示密码"
            )}" title="${t("显示密码")}" aria-pressed="false">
              <svg class="icon"><use href="#i-eye"/></svg>
            </button>
          </span>
          ${
            p.secretSource === "admin"
              ? H`<label class="lyr-clear"><input type="checkbox" data-oauth-clear-secret="${provider}">${t(
                  "清除已保存的 Secret"
                )}</label>`
              : ""
          }
        </label>
        <label class="field field--wide">
          <span class="field__label">${t("回调地址（Redirect URI）")}</span>
          <span class="textbox">
            <input readonly spellcheck="false" value="${escapeHtml(callbackDisplay)}"
              data-oauth-callback="${provider}">
            <button class="pwd-eye" type="button" data-oauth-copy="${provider}"
              title="${t("复制")}" aria-label="${t("复制")}">
              <svg class="icon"><use href="#i-doc"/></svg>
            </button>
          </span>
          <span class="field__hint">${t("在 {provider} 后台的应用设置里填成完全一致的一串", {
            provider: label,
          })}${cfg.siteUrlFixed ? "" : ` · ${t("跟随当前访问的域名")}`}</span>
        </label>
      </div>`;
  }

  function oauthCardMarkup(cfg) {
    const head = `<div class="settings-card__head"><svg class="icon icon--s"><use href="#i-key"/></svg>${t(
      "第三方登录"
    )}</div>`;
    if (!cfg) {
      return H`<section class="settings-card" data-card="oauth">${head}
        <div class="admin-hint">${t("第三方登录配置读取失败，刷新页面重试")}</div>
      </section>`;
    }
    // 代理现值只回掩码，输入框永远从空开始；留空提交 = 不改
    const proxyPlaceholder = cfg.hasProxy
      ? cfg.proxySource === "env"
        ? t("沿用 .env 的代理 {mask}，留空不改", { mask: cfg.proxyMask || "••••" })
        : t("已保存 {mask}，留空不改", { mask: cfg.proxyMask || "••••" })
      : t("留空 = 直连；也可在 .env 里写 OAUTH_PROXY");
    return H`<section class="settings-card" data-card="oauth">
      ${head}
      ${oauthProviderMarkup(cfg, "google")}
      ${oauthProviderMarkup(cfg, "github")}
      ${oauthProviderMarkup(cfg, "microsoft")}
      <div class="admin-form-grid">
        <label class="field field--wide">
          <span class="field__label">${t("出站代理（服务器访问 Google / GitHub / Microsoft 用）")}</span>
          <span class="textbox">
            <input data-oauth-proxy type="password" autocomplete="off" maxlength="300"
              placeholder="${escapeHtml(proxyPlaceholder)}">
            <button class="pwd-eye" type="button" data-eye aria-label="${t(
              "显示密码"
            )}" title="${t("显示密码")}" aria-pressed="false">
              <svg class="icon"><use href="#i-eye"/></svg>
            </button>
          </span>
          ${
            cfg.hasProxy
              ? H`<label class="lyr-clear"><input type="checkbox" data-oauth-clear-proxy>${t(
                  "清除已保存的代理"
                )}</label>`
              : ""
          }
          <span class="field__hint">${t(
            "服务器直连不上 Google / GitHub 时填，如 http://127.0.0.1:7890；浏览器开得了授权页不代表服务器出得了网"
          )}</span>
          <span class="field__hint">${t(
            "仅支持 http(s) 代理；Docker 部署别写 127.0.0.1（容器里指向容器自己），要用宿主机 IP 或 host.docker.internal"
          )}</span>
        </label>
      </div>
      <div class="setting-row">
        <div class="setting-row__main">
          <div class="setting-row__label">${t("首次登录自动注册")}</div>
          <div class="setting-row__desc">${t(
            "关闭后，新来的第三方用户会看到「站点已关闭注册」；已绑定的账号不受影响"
          )}</div>
        </div>
        <div class="ai-actions">
          <label class="switch">
            <input type="checkbox" data-oauth-autoreg ${cfg.autoRegister ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
      </div>
      <div class="admin-card__foot">
        <button class="btn btn--accent" type="button" data-oauth-save>${t("保存第三方登录设置")}</button>
        <button class="btn" type="button" data-oauth-test>${t("测试连接")}</button>
        <button class="btn btn--subtle" type="button" data-oauth-reset>${t("恢复 .env 配置")}</button>
      </div>
      <div data-oauth-test-result hidden></div>
      <p class="admin-hint">${t(
        "Client Secret 加密存在服务端，接口只回掩码；留空表示沿用 .env。绑定信息存在 users 表，与站内账号一一对应。"
      )}</p>
    </section>`;
  }

  /** 「测试连接」的结果块：每个 provider 一行，失败把服务端给的原始原因亮出来 */
  function oauthTestResultMarkup(data) {
    const rows = Object.entries(data.results || {}).map(([provider, result]) => {
      const label =
      provider === "google" ? "Google" : provider === "microsoft" ? "Microsoft" : "GitHub";
      const state = result.ok ? "ok" : "bad";
      return H`<div class="setting-row">
        <div class="setting-row__main">
          <div class="setting-row__label">${label} · ${
        result.ok ? t("连通正常") : t("连接失败")
      }</div>
          <div class="setting-row__desc">${escapeHtml(result.message || "")}${
        result.hint ? ` · ${escapeHtml(result.hint)}` : ""
      }${
        result.detail
          ? H`<span class="oauth-test__detail">${escapeHtml(result.detail)}</span>`
          : ""
      }</div>
        </div>
        <div class="ai-actions"><span class="ai-status" data-state="${state}">${
        result.ok ? t("正常") : t("失败")
      }</span></div>
      </div>`;
    });
    return H`<section class="settings-card"><div class="settings-card__head">
      <svg class="icon icon--s"><use href="#i-bolt"/></svg>${t("连接测试结果")}${
      data.proxy ? ` · ${t("经代理 {proxy}", { proxy: data.proxy })}` : ` · ${t("未走出站代理（服务器直连）")}`
    }</div>${rows}</section>`;
  }

  function bindOAuthCard() {
    const card = panel.querySelector('[data-card="oauth"]');
    if (!card || !card.querySelector("[data-oauth-save]")) return;
    const pick = (sel) => card.querySelector(sel);
    const text = (sel) => (pick(sel)?.value || "").trim();

    // 密码显隐：后台页没有全局 data-eye 绑定，这里自己接一份
    card.querySelectorAll("[data-eye]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const input = btn.closest(".textbox")?.querySelector("input");
        if (!input) return;
        const show = input.type === "password";
        input.type = show ? "text" : "password";
        btn.classList.toggle("is-on", show);
        btn.setAttribute("aria-pressed", show ? "true" : "false");
      });
    });

    // 复制回调地址：去 {provider} 后台粘贴的地方最容易抄错
    card.querySelectorAll("[data-oauth-copy]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const input = card.querySelector(
          `[data-oauth-callback="${btn.dataset.oauthCopy}"]`
        );
        if (input?.value) await copyText(input.value);
      });
    });

    const collect = () => ({
      googleEnabled: Boolean(pick('[data-oauth-enabled="google"]')?.checked),
      googleClientId: text('[data-oauth-id="google"]'),
      googleClientSecret: text('[data-oauth-secret="google"]'),
      githubEnabled: Boolean(pick('[data-oauth-enabled="github"]')?.checked),
      githubClientId: text('[data-oauth-id="github"]'),
      githubClientSecret: text('[data-oauth-secret="github"]'),
      microsoftEnabled: Boolean(pick('[data-oauth-enabled="microsoft"]')?.checked),
      microsoftClientId: text('[data-oauth-id="microsoft"]'),
      microsoftClientSecret: text('[data-oauth-secret="microsoft"]'),
      autoRegister: Boolean(pick("[data-oauth-autoreg]")?.checked),
      proxy: text("[data-oauth-proxy]"),
      clearProxy: Boolean(pick("[data-oauth-clear-proxy]")?.checked),
      clearGoogleSecret: Boolean(pick('[data-oauth-clear-secret="google"]')?.checked),
      clearGithubSecret: Boolean(pick('[data-oauth-clear-secret="github"]')?.checked),
      clearMicrosoftSecret: Boolean(pick('[data-oauth-clear-secret="microsoft"]')?.checked),
    });

    pick("[data-oauth-save]")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const data = await api.put("/api/admin/oauth", collect());
        Toast.success(t("第三方登录设置已保存"));
        paintOAuthCard(data.config);
      } catch (err) {
        Toast.error(err.message || t("保存失败"));
      } finally {
        button.disabled = false;
      }
    });

    pick("[data-oauth-test]")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      button.textContent = t("正在测试…");
      const box = card.querySelector("[data-oauth-test-result]");
      try {
        const data = await api.post("/api/admin/oauth/test", {});
        box.innerHTML = oauthTestResultMarkup(data);
        box.hidden = false;
        box.scrollIntoView({ block: "nearest", behavior: "smooth" });
        const allOk = Object.values(data.results || {}).every((r) => r.ok);
        if (allOk) Toast.success(t("第三方登录连接测试通过"));
        else Toast.error(t("有登录方式连不通，看下方原因"));
      } catch (err) {
        Toast.error(err.message || t("测试失败"));
      } finally {
        button.disabled = false;
        button.textContent = t("测试连接");
      }
    });

    pick("[data-oauth-reset]")?.addEventListener("click", async () => {
      const ok = await Dialog.confirm({
        title: t("恢复 .env 配置"),
        message: t("会清掉后台保存的第三方登录配置，之后按 .env 的 GOOGLE_* / GITHUB_* 生效。"),
        confirmText: t("恢复"),
        danger: true,
      });
      if (!ok) return;
      try {
        const data = await api.del("/api/admin/oauth", {});
        Toast.success(t("已恢复为 .env 配置"));
        paintOAuthCard(data.config);
      } catch (err) {
        Toast.error(err.message || t("操作失败"));
      }
    });
  }

  /* ---------------------------------------------------------------- */
  /* 切换                                                              */
  /* ---------------------------------------------------------------- */
  /* ---------------------------------------------------------------- */
  /* 审核：举报 / 聊天 / 申诉 / AI 审核                                  */
  /* ---------------------------------------------------------------- */
  function showAudit(section = state.auditSection) {
    const auditPerms = {
      reports: "audit.reports",
      chat: "audit.chat_reports",
      appeals: "audit.appeals",
      ai: "audit.ai",
    };
    const auditTabs = AUDIT_TABS.filter((item) => adminCan(auditPerms[item.id]));
    if (!auditTabs.length) {
      panel.innerHTML = errorBlock(t("当前管理员没有可用的审核权限"));
      return;
    }
    const next = auditTabs.some((item) => item.id === section) ? section : auditTabs[0].id;
    state.auditSection = next;
    panel.innerHTML = H`
      <div class="admin-subtabs admin-audit-tabs" data-audit-tabs>
        ${auditTabs.map(
          (item) =>
            H`<button class="admin-subtab ${item.id === next ? "is-active" : ""}" type="button"
                 data-audit-section="${item.id}">
               <svg class="icon"><use href="#${item.icon}"/></svg>${t(item.label)}
             </button>`
        ).join("")}
      </div>
      <div class="admin-audit-body" data-audit-body></div>`;
    syncSubTabStuck();

    const host = panel.querySelector("[data-audit-body]");
    const tabsEl = panel.querySelector("[data-audit-tabs]");

    const render = (name) => {
      const target = auditTabs.some((item) => item.id === name) ? name : auditTabs[0].id;
      state.auditSection = target;
      tabsEl.querySelectorAll("[data-audit-section]").forEach((btn) => {
        btn.classList.toggle("is-active", btn.dataset.auditSection === target);
      });
      host.innerHTML = "";
      if (target === "reports") showReports(host);
      else if (target === "chat") showChatReports(host);
      else if (target === "appeals") showAppeals(host);
      else showAiAudit(host, render);
    };

    tabsEl.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-audit-section]");
      if (btn) render(btn.dataset.auditSection);
    });
    render(next);
  }

  const AI_VERDICT = {
    approve: { label: "建议通过", cls: "is-ok" },
    reject: { label: "建议驳回", cls: "is-danger" },
    uncertain: { label: "不确定", cls: "is-warn" },
  };

  function aiVerdictChip(ai) {
    const meta = AI_VERDICT[ai?.verdict] || AI_VERDICT.uncertain;
    return H`<span class="admin-badge ${meta.cls}">${t(meta.label)} · ${Number(ai?.confidence || 0)}%</span>`;
  }

  function aiAuditConfigMarkup(cfg) {
    const total = Math.max(5, Number(cfg.autoIntervalSeconds || 300));
    const unit = total >= 3600 && total % 3600 === 0
      ? "hours"
      : total >= 60 && total % 60 === 0
        ? "minutes"
        : "seconds";
    const amount = unit === "hours" ? total / 3600 : unit === "minutes" ? total / 60 : total;
    return H`
      <section class="settings-card" data-ai-audit-card>
        <div class="settings-card__head">
          <svg class="icon icon--s"><use href="#i-spark"/></svg>${t("AI 审核设置")}
          <span class="admin-badge ${cfg.ready ? "is-ok" : "is-warn"}">${cfg.ready ? t("已配置") : t("未配置")}</span>
          ${cfg.autoEnabled ? H`<span class="admin-badge is-warn">${t("自动处置已开启")}</span>` : ""}
        </div>
        <p class="admin-hint">${t(
          "只有超级管理员可以修改这套独立配置；审核材料会发送到这里的接口，请只填写可信的模型服务。"
        )}</p>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("启用 AI 审核")}</div>
            <div class="setting-row__desc">${t("关闭后仍保留配置，但「AI 审核」按钮与自动处置都不可用。")}</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-ai-audit-flag="enabled" ${cfg.enabled ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">API 地址</span>
            <span class="textbox"><input data-ai-audit="baseUrl" maxlength="500"
              value="${escapeHtml(cfg.baseUrl || "")}" placeholder="https://api.openai.com/v1"></span>
          </label>
          <label class="field">
            <span class="field__label">API 密钥</span>
            <span class="textbox"><input data-ai-audit="key" type="password" maxlength="500"
              placeholder="${cfg.hasKey ? t("已保存 {key}，留空不改", { key: cfg.keyMask }) : t("填 API Key")}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("模型")}</span>
            <span class="textbox"><input data-ai-audit="model" maxlength="120"
              value="${escapeHtml(cfg.model || "")}" placeholder="gpt-4o-mini"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("协议")}</span>
            <span class="selectbox">
              <select data-ai-audit="protocol">
                ${["auto", "openai", "anthropic"].map(
                  (p) =>
                    H`<option value="${p}" ${cfg.protocol === p ? "selected" : ""}>${
                      p === "auto" ? t("自动识别") : p
                    }</option>`
                ).join("")}
              </select>
              <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
            </span>
          </label>
          <label class="field">
            <span class="field__label">${t("最大输出 token")}</span>
            <span class="textbox"><input data-ai-audit="maxOutput" type="number" min="100" max="4000"
              value="${Number(cfg.maxOutput || 600)}"></span>
          </label>
        </div>
        <label class="field">
          <span class="field__label">${t("系统提示词")}</span>
          <span class="textarea"><textarea data-ai-audit="systemPrompt" rows="5" maxlength="8000"
            placeholder="${t("留空使用内置审核规则（要求模型只输出 JSON）")}">${escapeHtml(cfg.systemPrompt || "")}</textarea></span>
        </label>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("自动处置")}</div>
            <div class="setting-row__desc">${t(
              "开启后后台会定时审核新的待处理项；已有明确结论且达到阈值的也会直接处置，不需要再点采纳。只有结论明确且置信度达到阈值才直接通过/驳回。申诉只会自动驳回：解封与管理员账号的申诉一律人工处理，自动驳回也不会加长封禁时间。"
            )}</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-ai-audit-flag="autoEnabled" ${cfg.autoEnabled ? "checked" : ""}>
            <span class="switch__track"><span class="switch__knob"></span></span>
          </label>
        </div>
        <div class="admin-form-grid">
          <label class="field">
            <span class="field__label">${t("最低置信度")}</span>
            <span class="textbox"><input data-ai-audit="autoMinConfidence" type="number" min="0" max="100"
              value="${Number(cfg.autoMinConfidence ?? 90)}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("检查间隔")}</span>
            <span class="textbox"><input data-ai-audit="autoIntervalValue" type="number" min="1" max="604800"
              value="${amount}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("间隔单位")}</span>
            <span class="selectbox">
              <select data-ai-audit="autoIntervalUnit">
                <option value="seconds" ${unit === "seconds" ? "selected" : ""}>${t("秒")}</option>
                <option value="minutes" ${unit === "minutes" ? "selected" : ""}>${t("分钟")}</option>
                <option value="hours" ${unit === "hours" ? "selected" : ""}>${t("小时")}</option>
              </select>
              <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
            </span>
          </label>
        </div>
        <p class="admin-hint">${t("自动处置按这个间隔执行，最短 5 秒；保存后热生效。")}</p>
        <p class="admin-hint">${t(
          "自动处置会直接修改举报/申诉状态，请先确认提示词与阈值。建议先只给建议，观察一段时间再开启。"
        )}</p>
        <div class="admin-card__foot">
          <button class="btn" type="button" data-ai-audit-act="default-prompt">${t("填入默认提示词")}</button>
          <button class="btn" type="button" data-ai-audit-act="test">${t("测试连接")}</button>
          <button class="btn btn--accent" type="button" data-ai-audit-act="save">${t("保存设置")}</button>
          <button class="btn btn--subtle" type="button" data-ai-audit-act="clear">${t("清除配置")}</button>
          <span class="admin-count" data-ai-audit-status></span>
        </div>
      </section>`;
  }

  function aiAuditRowMarkup(item, cfg) {
    const ai = item.ai;
    const kindLabel = { report: "分享举报", chat: "聊天举报", appeal: "申诉" }[item.kind] || item.kind;
    const canApply = Boolean(ai && ai.verdict !== "uncertain" && !item.applyBlocked && !ai.applied);
    const banDays = item.kind === "appeal" ? ai?.banDays : null;
    const banText =
      banDays === 0
        ? t("建议永久封禁")
        : banDays != null
          ? t("建议封禁 {n} 天", { n: banDays })
          : "";
    const autoThreshold = Number(cfg?.autoMinConfidence ?? 90);
    const belowAuto = Boolean(
      cfg?.autoEnabled &&
        ai &&
        ai.verdict !== "uncertain" &&
        !ai.applied &&
        Number(ai.confidence || 0) < autoThreshold
    );
    // 申诉解封不自动执行：这条即使置信度够也留在队列里等人工
    const manualAppeal = Boolean(
      item.kind === "appeal" && ai && ai.verdict === "approve" && !ai.applied
    );
    return H`
      <div class="ai-audit-row" data-ai-kind="${item.kind}" data-ai-id="${item.id}">
        <div class="ai-audit-row__main">
          <div class="ai-audit-row__title">
            <span class="chip">${t(kindLabel)}</span><span>${escapeHtml(item.title || "")}</span>
          </div>
          <div class="ai-audit-row__summary">${escapeHtml(item.summary || "")}</div>
          <div class="ai-audit-row__meta">${escapeHtml(item.detail || "")} · ${formatTime(item.createdAt)}</div>
        </div>
        <div class="ai-audit-row__ai">
          ${
            ai
              ? H`<div class="ai-audit-row__verdict">${aiVerdictChip(ai)}${
                  ai.applied ? H`<span class="admin-badge is-ok">${t("已处置")}</span>` : ""
                }${banText ? H`<span class="admin-badge is-warn">${banText}</span>` : ""}</div>
                 <div class="ai-audit-row__reason">${escapeHtml(ai.reason || "")}</div>
                 ${
                   ai.userReply
                     ? H`<div class="ai-audit-row__reply"><b>${t("给用户")}</b>${escapeHtml(ai.userReply)}</div>`
                     : ""
                 }`
              : H`<span class="muted">${t("未审核")}</span>`
          }
          ${item.applyBlocked ? H`<div class="ai-audit-row__blocked">${escapeHtml(t(item.applyBlocked))}</div>` : ""}
          ${
            belowAuto
              ? H`<div class="ai-audit-row__hint">${t(
                  "未自动处理：置信度 {n}% 低于自动处置阈值 {min}%",
                  { n: Number(ai.confidence || 0), min: autoThreshold }
                )}</div>`
              : ""
          }
          ${
            manualAppeal
              ? H`<div class="ai-audit-row__hint">${t("解封要人工确认：自动处置只自动驳回申诉")}</div>`
              : ""
          }
        </div>
        <div class="ai-audit-row__ops">
          <button class="btn btn--subtle btn--sm" type="button" data-ai-run>${
            ai ? t("重新审核") : t("AI 审核")
          }</button>
          ${
            canApply
              ? H`<button class="btn btn--accent btn--sm" type="button" data-ai-apply>${t("采纳并处理")}</button>`
              : ""
          }
          <button class="btn btn--subtle btn--sm" type="button" data-ai-goto>${t("去原列表")}</button>
        </div>
      </div>`;
  }

  function bindAiAuditConfig(host, cfg, reload) {
    const card = host.querySelector("[data-ai-audit-card]");
    if (!card) return;
    const status = card.querySelector("[data-ai-audit-status]");
    const collect = () => {
      const field = (name) => card.querySelector(`[data-ai-audit="${name}"]`);
      const value = (name) => (field(name)?.value || "").trim();
      const payload = {
        enabled: Boolean(card.querySelector('[data-ai-audit-flag="enabled"]')?.checked),
        baseUrl: value("baseUrl"),
        model: value("model"),
        protocol: value("protocol"),
        systemPrompt: value("systemPrompt"),
        maxOutput: Number(value("maxOutput") || 600),
        autoEnabled: Boolean(card.querySelector('[data-ai-audit-flag="autoEnabled"]')?.checked),
        autoMinConfidence: Number(value("autoMinConfidence") || 90),
        autoIntervalSeconds: Math.max(
          5,
          Math.round(
            Number(value("autoIntervalValue") || 5) *
              ({ seconds: 1, minutes: 60, hours: 3600 }[value("autoIntervalUnit")] || 60)
          )
        ),
      };
      const key = value("key");
      if (key) payload.key = key;
      return payload;
    };
    card.querySelector('[data-ai-audit-act="default-prompt"]')?.addEventListener("click", () => {
      const area = card.querySelector('[data-ai-audit="systemPrompt"]');
      if (area) area.value = cfg.defaultPrompt || "";
    });
    card.querySelector('[data-ai-audit-act="save"]')?.addEventListener("click", async (event) => {
      const btn = event.currentTarget;
      btn.disabled = true;
      try {
        await api.put("/api/admin/ai-audit/config", collect());
        Toast.success(t("AI 审核设置已保存"));
        await reload();
      } catch (err) {
        Toast.error(err.message || t("保存失败"));
      } finally {
        btn.disabled = false;
      }
    });
    card.querySelector('[data-ai-audit-act="test"]')?.addEventListener("click", async (event) => {
      const btn = event.currentTarget;
      btn.disabled = true;
      if (status) status.textContent = t("正在测试…");
      try {
        const data = await api.post("/api/admin/ai-audit/test", collect());
        if (status) {
          status.textContent = t("连接正常 · {ms} ms · {model}", {
            ms: data.latency,
            model: data.model,
          });
        }
      } catch (err) {
        if (status) status.textContent = err.message || t("测试失败");
        Toast.error(err.message || t("测试失败"));
      } finally {
        btn.disabled = false;
      }
    });
    card.querySelector('[data-ai-audit-act="clear"]')?.addEventListener("click", async () => {
      const ok = await Dialog.confirm({
        title: t("清除 AI 审核配置"),
        message: t("会删除地址、密钥、模型与提示词，之后 AI 审核不可用。"),
        confirmText: t("清除"),
        danger: true,
      });
      if (!ok) return;
      try {
        await api.del("/api/admin/ai-audit/config", {});
        Toast.success(t("已清除 AI 审核配置"));
        await reload();
      } catch (err) {
        Toast.error(err.message || t("操作失败"));
      }
    });
  }

  function bindAiAuditQueue(host, data, reload, goTo, cfg) {
    const listEl = host.querySelector("[data-ai-audit-list]");
    if (!listEl) return;
    const rows = [...(data.items || [])];
    let filter = "all";
    const filters = [...host.querySelectorAll("[data-ai-filter]")];

    const paint = () => {
      const visible = rows.filter((item) => filter === "all" || item.kind === filter);
      listEl.innerHTML = visible.length
        ? visible.map((item) => aiAuditRowMarkup(item, cfg)).join("")
        : H`<div class="empty"><div class="empty__title">${t("没有待审核的内容")}</div>
            <div class="empty__desc">${t("新举报 / 申诉提交后会出现在这里。")}</div></div>`;
      filters.forEach((btn) => btn.classList.toggle("is-active", btn.dataset.aiFilter === filter));
    };

    const syncQueue = (next) => {
      rows.splice(0, rows.length, ...(next.items || []));
      const counts = next.counts || {};
      const total = host.querySelector("[data-ai-audit-count]");
      if (total) total.textContent = String(counts.all || 0);
      filters.forEach((btn) => {
        const badge = btn.querySelector("[data-ai-count]");
        if (badge) badge.textContent = String(counts[btn.dataset.aiFilter] || 0);
      });
      paint();
    };

    // 自动处置在后台跑，队列自己轮询刷新，不用管理员手动点刷新
    host._aiQueueTimer = window.setInterval(async () => {
      if (!host.isConnected || state.auditSection !== "ai") {
        window.clearInterval(host._aiQueueTimer);
        host._aiQueueTimer = 0;
        return;
      }
      try {
        syncQueue(await api.get("/api/admin/ai-audit/queue?limit=30"));
      } catch {
        /* 轮询失败保持当前列表 */
      }
    }, 8000);

    filters.forEach((btn) => {
      btn.addEventListener("click", () => {
        filter = btn.dataset.aiFilter || "all";
        paint();
      });
    });

    host.querySelector('[data-ai-audit-act="batch"]')?.addEventListener("click", async (event) => {
      const btn = event.currentTarget;
      btn.disabled = true;
      btn.textContent = t("正在批量审核…");
      try {
        const data = await api.post(
          `/api/admin/ai-audit/batch?kind=${encodeURIComponent(filter)}&limit=10`,
          {}
        );
        if (data.ran) {
          Toast.success(
            t("已审核 {n} 条", { n: data.ran }) +
              (data.failed ? `，${t("失败 {n} 条", { n: data.failed })}` : "")
          );
        } else {
          Toast.info(t("没有新的待审内容"));
        }
        await reload();
      } catch (err) {
        Toast.error(err.message || t("批量审核失败"));
        btn.disabled = false;
        btn.textContent = t("一键 AI 审核");
      }
    });

    const rowOf = (el) => {
      const row = el.closest("[data-ai-kind]");
      if (!row) return null;
      return rows.find(
        (item) => item.kind === row.dataset.aiKind && String(item.id) === row.dataset.aiId
      );
    };

    listEl.addEventListener("click", async (event) => {
      const item = rowOf(event.target);
      if (!item) return;
      if (event.target.closest("[data-ai-run]")) {
        const btn = event.target.closest("[data-ai-run]");
        btn.disabled = true;
        btn.textContent = t("审核中…");
        try {
          item.ai = await api.post("/api/admin/ai-audit/run", {
            kind: item.kind,
            id: item.id,
          });
          Toast.success(t("AI 审核完成"));
          paint();
        } catch (err) {
          Toast.error(err.message || t("AI 审核失败"));
          btn.disabled = false;
          btn.textContent = t("AI 审核");
        }
        return;
      }
      if (event.target.closest("[data-ai-apply]")) {
        const meta = AI_VERDICT[item.ai?.verdict] || AI_VERDICT.uncertain;
        const approve = item.ai?.verdict === "approve";
        const banText =
          item.kind === "appeal" && item.ai?.banDays != null
            ? item.ai.banDays === 0
              ? t("建议永久封禁")
              : t("建议封禁 {n} 天", { n: item.ai.banDays })
            : "";
        const ok = await Dialog.confirm({
          title: t("采纳 AI 建议"),
          message: `${t(meta.label)}（${Number(item.ai?.confidence || 0)}%）\n\n${t("管理员依据：{text}", {
            text: escapeHtml(item.ai?.reason || ""),
          })}\n\n${t("给用户的回复：{text}", {
            text: escapeHtml(item.ai?.userReply || ""),
          })}${banText ? `\n${banText}` : ""}\n\n${t("确认按这个结论处理？")}`,
          confirmText: approve ? t("确认通过") : t("确认驳回"),
          danger: approve && item.kind !== "appeal",
        });
        if (!ok) return;
        try {
          await api.post("/api/admin/ai-audit/apply", {
            kind: item.kind,
            id: item.id,
            reply: String(item.ai?.userReply || "").slice(0, 200),
          });
          Toast.success(t("已处理"));
          // 重新拉队列：列表、待审总数与各类型计数一起刷新
          await reload();
        } catch (err) {
          Toast.error(err.message || t("处理失败"));
        }
        return;
      }
      if (event.target.closest("[data-ai-goto]")) {
        goTo(item.kind === "report" ? "reports" : item.kind === "chat" ? "chat" : "appeals");
      }
    });
    paint();
  }

  async function showAiAudit(host, goTo) {
    if (host._aiQueueTimer) {
      window.clearInterval(host._aiQueueTimer);
      host._aiQueueTimer = 0;
    }
    host.innerHTML = loading();
    let cfg;
    let data;
    try {
      const [configRes, queueRes] = await Promise.all([
        api.get("/api/admin/ai-audit/config"),
        api.get("/api/admin/ai-audit/queue?limit=30"),
      ]);
      cfg = configRes.config;
      data = queueRes;
    } catch (err) {
      if (state.auditSection === "ai" && host.isConnected) host.innerHTML = errorBlock(err.message);
      return;
    }
    if (state.auditSection !== "ai" || !host.isConnected) return;
    setSub(t("AI 辅助审核：建议 / 一键采纳 / 自动处置"));
    const reload = async () => {
      if (state.auditSection === "ai") await showAiAudit(host, goTo);
    };
    host.innerHTML = H`
      ${aiAuditConfigMarkup(cfg)}
      <section class="settings-card" data-ai-audit-queue>
        <div class="settings-card__head">
          <svg class="icon icon--s"><use href="#i-alert"/></svg>${t("待审核")}
          <span class="admin-badge" data-ai-audit-count>${data.counts.all || 0}</span>
        </div>
        <div class="admin-toolbar">
          <div class="admin-chips" data-ai-audit-filter>
            ${[
              ["all", "全部"],
              ["report", "分享举报"],
              ["chat", "聊天举报"],
              ["appeal", "申诉"],
            ].map(
              ([id, label]) =>
                H`<button class="admin-chip ${id === "all" ? "is-active" : ""}" type="button"
                     data-ai-filter="${id}">${t(label)} <b data-ai-count="${id}">${data.counts[id] || 0}</b></button>`
            ).join("")}
          </div>
          <div class="grow"></div>
          <button class="btn btn--accent btn--sm" type="button" data-ai-audit-act="batch">${t("一键 AI 审核")}</button>
          <button class="btn btn--subtle btn--sm" type="button" data-ai-audit-act="refresh">${t("刷新")}</button>
        </div>
        <div class="ai-audit-list" data-ai-audit-list></div>
      </section>`;
    bindAiAuditConfig(host, cfg, reload);
    bindAiAuditQueue(host, data, reload, goTo, cfg);
    host.querySelector('[data-ai-audit-act="refresh"]')?.addEventListener("click", reload);
  }

  /* ---------------------------------------------------------------- */
  /* 个人设置：只改当前管理员的外观 + 看板娘（独立 admin_settings）      */
  /* ---------------------------------------------------------------- */
  async function showPersonal() {
    personalCleanup?.();
    personalCleanup = null;
    panel.innerHTML = loading();
    let settings = {};
    let aiCfg = null;
    try {
      const [sData, aiData] = await Promise.all([
        api.get("/api/admin/me/settings"),
        api.get("/api/admin/me/ai/config").catch(() => null),
      ]);
      settings = sData.settings || {};
      aiCfg = aiData?.config || null;
    } catch (err) {
      if (state.tab === "personal") panel.innerHTML = errorBlock(err.message);
      return;
    }
    if (state.tab !== "personal") return;
    setSub(t("当前管理员专属的个人资料、外观与看板娘偏好，不影响其他管理员"));
    const admin = currentAdmin();
    panel.innerHTML = H`
      <div class="settings admin-personal-settings">
        <section class="settings-card" data-card="personal-profile">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-user"/></svg>${t("个人资料")}</div>
          <div class="settings-card__body">
            <div class="profile">
              <button class="profile__avatar" type="button" data-admin-avatar-pick title="${t("更换头像")}">
                <span class="profile__avatar-inner" data-admin-avatar>${avatarMarkup(admin)}</span>
                <span class="profile__avatar-mask">
                  <svg class="icon icon--s"><use href="#i-image"/></svg>
                  <span>${t("更换")}</span>
                </span>
                <span class="profile__spinner" data-admin-avatar-busy hidden><span class="spinner"></span></span>
              </button>
              <div class="profile__fields">
                <label class="field">
                  <span class="field__label">${t("昵称")}</span>
                  <span class="textbox">
                    <input type="text" data-admin-field="displayName" maxlength="32" autocomplete="nickname"
                           value="${escapeHtml(admin.displayName || admin.username || "")}">
                  </span>
                </label>
                <label class="field">
                  <span class="field__label">${t("简介")}</span>
                  <span class="textbox">
                    <input type="text" data-admin-field="bio" maxlength="200" autocomplete="off"
                           placeholder="${t("一句话介绍自己（最多 200 字）")}"
                           value="${escapeHtml(admin.bio || "")}">
                  </span>
                </label>
                <div class="profile__foot">
                  <span class="muted">${t("登录名 <b>{name}</b> 不可修改 · 角色：{role}", {
                    name: escapeHtml(admin.username || "—"),
                    role: isSuperAdmin() ? t("超级管理员") : t("管理员"),
                  })}</span>
                  <span style="flex:1"></span>
                  <button class="btn btn--subtle" type="button" data-admin-avatar-clear
                          ${admin.avatarUrl ? "" : "hidden"}>${t("移除头像")}</button>
                  <button class="btn btn--accent" type="button" data-admin-profile-save>${t("保存资料")}</button>
                </div>
              </div>
              <input type="file" accept="image/*" hidden data-admin-avatar-input>
            </div>
            <div class="setting-row">
              <div class="setting-row__main">
                <div class="setting-row__label">${t("登录密码")}</div>
                <div class="setting-row__desc">${t("修改后其它设备上的后台登录状态会立即失效")}</div>
              </div>
              <button class="btn" type="button" data-admin-password>${t("修改密码")}</button>
            </div>
          </div>
        </section>

        <div data-admin-appearance></div>

        <section class="settings-card" data-card="personal-mascot">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-chat"/></svg>${t("看板娘设置")}</div>
          <div class="settings-card__body">
            <div class="setting-row">
              <div class="setting-row__main">
                <div class="setting-row__label">${t("显示看板娘")}</div>
                <div class="setting-row__desc">${t("后台卡片铺满整宽，看板娘默认收起以免挡住保存按钮；打开后只影响当前管理员的后台界面")}</div>
              </div>
              <label class="switch">
                <input type="checkbox" data-pf="showMascot" ${settings.mascot?.show === true ? "checked" : ""}>
                <span class="switch__track"><span class="switch__knob"></span></span>
              </label>
            </div>
            ${
              aiCfg
                ? H`<div class="admin-form-grid">
                    <label class="field field--wide">
                      <span class="field__label">${t("API 地址")}</span>
                      <span class="textbox"><input data-ai-cfg="baseUrl" spellcheck="false"
                        value="${escapeHtml(aiCfg.baseUrl || "")}" placeholder="https://api.openai.com/v1"></span>
                    </label>
                    <label class="field">
                      <span class="field__label">${t("模型名称")}</span>
                      <span class="textbox"><input data-ai-cfg="model" spellcheck="false"
                        value="${escapeHtml(aiCfg.model || "")}" placeholder="gpt-4o-mini"></span>
                    </label>
                    <label class="field">
                      <span class="field__label">${t("API 密钥")}</span>
                      <span class="textbox"><input data-ai-cfg="key" type="password" autocomplete="off"
                        placeholder="${aiCfg.hasKey ? t("已保存，留空不改") : t("sk-...")}"></span>
                    </label>
                  </div>
                  <div class="setting-row">
                    <div class="setting-row__main">
                      <div class="setting-row__label">${t("工具调用")}</div>
                      <div class="setting-row__desc">${t("允许看板娘在权限范围内操作后台功能；未授权功能会自动隐藏并拒绝调用")}</div>
                    </div>
                    <label class="switch">
                      <input type="checkbox" data-ai-cfg="tools" ${aiCfg.tools !== false ? "checked" : ""}>
                      <span class="switch__track"><span class="switch__knob"></span></span>
                    </label>
                  </div>
                  <div class="admin-card__foot">
                    <button class="btn" type="button" data-pf-save-ai>${t("保存看板娘 AI 配置")}</button>
                    <span class="admin-count" data-pf-ai-status></span>
                  </div>`
                : H`<div class="admin-hint">${t("看板娘 AI 配置读取失败，刷新页面重试")}</div>`
            }
          </div>
        </section>
      </div>`;

    const appearanceController = new AbortController();
    const appearanceCleanup = renderAdminAppearance(panel.querySelector("[data-admin-appearance]"), {
      settings,
      signal: appearanceController.signal,
    });
    personalCleanup = () => {
      appearanceController.abort();
      appearanceCleanup?.();
    };

    /* --- 个人资料：头像 / 昵称 / 简介 / 修改密码 --- */
    function applyAdminProfile(next) {
      if (!next) return;
      const ctx = store.get().admin || {};
      const prevUser = store.get().user || {};
      const userNext = {
        ...prevUser,
        username: next.username || prevUser.username,
        displayName: next.displayName || next.username || prevUser.displayName,
        bio: next.bio || "",
        avatarUrl: next.avatarUrl || null,
      };
      store.set({
        admin: { ...ctx, admin: { ...(ctx.admin || {}), ...next } },
        user: userNext,
      });
      const avatarBox = panel.querySelector("[data-admin-avatar]");
      if (avatarBox) avatarBox.innerHTML = avatarMarkup(userNext);
      const clearBtn = panel.querySelector("[data-admin-avatar-clear]");
      if (clearBtn) clearBtn.hidden = !next.avatarUrl;
      const nameInput = panel.querySelector('[data-admin-field="displayName"]');
      if (nameInput) nameInput.value = next.displayName || next.username || "";
      const bioInput = panel.querySelector('[data-admin-field="bio"]');
      if (bioInput) bioInput.value = next.bio || "";
      const topAvatar = document.getElementById("user-avatar");
      if (topAvatar) topAvatar.innerHTML = avatarMarkup(userNext);
      const topName = document.getElementById("user-name");
      if (topName) topName.textContent = userNext.displayName || userNext.username || "";
    }

    const profileAvatarInput = panel.querySelector("[data-admin-avatar-input]");
    const profileAvatarBusy = panel.querySelector("[data-admin-avatar-busy]");
    const profileClearBtn = panel.querySelector("[data-admin-avatar-clear]");
    profileClearBtn?.addEventListener("click", async () => {
      const ok = await Dialog.confirm({
        title: t("移除头像"),
        message: t("移除后会显示昵称首字，随时可以重新上传。"),
        confirmText: t("移除"),
        danger: true,
      });
      if (!ok) return;
      try {
        const res = await api.del("/api/admin/me/avatar");
        applyAdminProfile(res.admin);
        Toast.success(t("头像已移除"));
      } catch (err) {
        Toast.error(err?.message || t("移除失败"));
      }
    });
    panel.querySelector("[data-admin-avatar-pick]")?.addEventListener("click", () => profileAvatarInput?.click());
    profileAvatarInput?.addEventListener("change", async () => {
      const file = profileAvatarInput.files?.[0];
      profileAvatarInput.value = "";
      if (!file) return;
      if (profileAvatarBusy) profileAvatarBusy.hidden = false;
      try {
        const blob = await prepareAvatarFile(file);
        const res = await api.raw("/api/admin/me/avatar", blob, "PUT");
        applyAdminProfile(res.admin);
        Toast.success(t("头像已更新"));
      } catch (err) {
        Toast.error(err?.message || t("头像上传失败"));
      } finally {
        if (profileAvatarBusy) profileAvatarBusy.hidden = true;
      }
    });
    panel.querySelector("[data-admin-profile-save]")?.addEventListener("click", async (event) => {
      const btn = event.currentTarget;
      const nameEl = panel.querySelector('[data-admin-field="displayName"]');
      const bioEl = panel.querySelector('[data-admin-field="bio"]');
      const name = nameEl?.value.trim() || "";
      if (!name) {
        Toast.error(t("昵称不能为空"));
        nameEl?.focus();
        return;
      }
      btn.disabled = true;
      try {
        const res = await api.patch("/api/admin/me/profile", {
          displayName: name,
          bio: bioEl?.value.trim() || "",
        });
        applyAdminProfile(res.admin);
        Toast.success(t("资料已保存"));
      } catch (err) {
        Toast.error(err?.message || t("保存失败"));
      } finally {
        btn.disabled = false;
      }
    });
    panel.querySelector('[data-admin-field="displayName"]')?.addEventListener("keydown", (event) => {
      if (event.key === "Enter") panel.querySelector("[data-admin-profile-save]")?.click();
    });
    panel.querySelector("[data-admin-password]")?.addEventListener("click", async () => {
      const html = H`
        <div class="password-dialog">
          <label class="field">
            <span class="field__label">${t("当前密码")}</span>
            <span class="textbox"><input type="password" name="oldPassword" autocomplete="current-password" maxlength="128"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("新密码")}</span>
            <span class="textbox"><input type="password" name="newPassword" autocomplete="new-password" maxlength="128"
              placeholder="${t("至少 8 位，含数字和小写字母")}"></span>
          </label>
          <label class="field">
            <span class="field__label">${t("确认新密码")}</span>
            <span class="textbox"><input type="password" name="confirmPassword" autocomplete="new-password" maxlength="128"
              placeholder="${t("再输入一次")}"></span>
          </label>
        </div>`;
      await Dialog.custom({
        title: t("修改密码"),
        html,
        confirmText: t("保存"),
        cancelText: t("取消"),
        onMount(el) {
          el.querySelector('input[name="oldPassword"]')?.focus();
        },
        async onSubmit(el) {
          const oldPassword = el.querySelector('input[name="oldPassword"]')?.value || "";
          const newPassword = el.querySelector('input[name="newPassword"]')?.value || "";
          const confirmPassword = el.querySelector('input[name="confirmPassword"]')?.value || "";
          if (!oldPassword) {
            Toast.error(t("请输入当前密码"));
            return false;
          }
          const problem = passwordProblem(newPassword);
          if (problem) {
            Toast.error(problem);
            return false;
          }
          if (newPassword !== confirmPassword) {
            Toast.error(t("两次输入的新密码不一致"));
            return false;
          }
          try {
            await api.put("/api/admin/auth/password", { oldPassword, newPassword });
            Toast.success(t("密码已更新，其它设备需要重新登录"));
            return true;
          } catch (err) {
            Toast.error(err?.message || t("保存失败"));
            return false;
          }
        },
      });
    });

    panel.querySelector("[data-pf-save-ai]")?.addEventListener("click", async (event) => {
      const btn = event.currentTarget;
      const status = panel.querySelector("[data-pf-ai-status]");
      const text = (key) => panel.querySelector(`[data-ai-cfg="${key}"]`)?.value.trim() || "";
      const key = text("key");
      const payload = {
        baseUrl: text("baseUrl"),
        model: text("model"),
        tools: Boolean(panel.querySelector('[data-ai-cfg="tools"]')?.checked),
        key: key || "__keep__",
      };
      btn.disabled = true;
      status.textContent = t("正在保存…");
      try {
        const res = await api.put("/api/admin/me/ai/config", payload);
        status.textContent = res?.config?.ready ? t("已就绪") : t("已保存");
        const keyInput = panel.querySelector('[data-ai-cfg="key"]');
        if (keyInput) keyInput.value = "";
        Toast.success(t("看板娘配置已保存"));
      } catch (err) {
        status.textContent = err?.message || t("保存失败");
        Toast.error(err?.message || t("保存失败"));
      } finally {
        btn.disabled = false;
      }
    });

    panel.querySelector('[data-pf="showMascot"]')?.addEventListener("change", async (event) => {
      const checked = Boolean(event.target.checked);
      try {
        const res = await api.patch("/api/admin/me/settings", {
          mascot: { ...(settings.mascot || {}), show: checked },
        });
        settings = res.settings || settings;
        const ctx = store.get().admin || {};
        if (ctx.admin) ctx.admin.settings = settings;
        const user = store.get().user;
        if (user) user.settings = { ...user.settings, showMascot: checked };
        store.set({ user: { ...(user || {}) }, admin: { ...ctx } });
        document.getElementById("mascot")?.classList.toggle("is-hidden", !checked);
        // 通知遮挡保护重新判定：打开后如果正好压住主按钮，guard 会再收起并提示
        window.dispatchEvent(new CustomEvent("mascot:resize"));
        window.setTimeout(() => {
          if (checked && document.getElementById("mascot")?.classList.contains("is-guarded")) {
            Toast.info(t("看板娘正好压住了页面按钮，已自动避开；拖动她的位置或换个页面就能看到"));
          }
        }, 120);
        Toast.success(checked ? t("已显示看板娘") : t("已隐藏看板娘"));
      } catch (err) {
        event.target.checked = !checked;
        Toast.error(err?.message || t("保存失败"));
      }
    });
  }

  /* ---------------------------------------------------------------- */
  /* 管理员账号与权限管理（超级管理员专属）                              */
  /* ---------------------------------------------------------------- */
  async function showAdmins() {
    panel.innerHTML = loading();
    let data = null;
    try {
      data = await api.get("/api/admin/admins");
    } catch (err) {
      if (state.tab === "admins") panel.innerHTML = errorBlock(err.message);
      return;
    }
    if (state.tab !== "admins") return;
    const items = data.items || [];
    const catalog = data.catalog || { items: [], defaults: [], superOnly: [] };
    setSub(t("管理员账号与逐项权限覆盖"));

    const editing = items.find((a) => a.id === state.editingAdminId);
    const editor = editing && !editing.isSuper
      ? H`<section class="settings-card" data-card="admin-permissions">
          <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-lock"/></svg>${t("配置 {name} 的后台权限", { name: editing.username })}</div>
          <p class="admin-hint">${t("勾选为该管理员实际拥有的权限；与默认不同的项会作为个人覆盖保存，保存后立即生效并写入审计日志。")}</p>
          <div class="admin-perm-grid">
            ${(catalog.items || []).map((item) => {
              const isSuperOnly = Boolean(item.superOnly);
              const checked = isSuperOnly ? false : Boolean(editing.permissions?.[item.key]);
              const overridden = Object.prototype.hasOwnProperty.call(editing.permissionOverrides || {}, item.key);
              return H`<label class="admin-perm-item ${isSuperOnly ? "is-locked" : ""}">
                <input type="checkbox" data-perm-key="${item.key}" ${checked ? "checked" : ""} ${isSuperOnly ? "disabled" : ""}>
                <span class="admin-perm-item__text">
                  <b>${t(item.label)}</b>
                  <small>${item.key} · ${isSuperOnly ? t("超管专属") : item.default ? t("默认开启") : t("默认关闭")}${overridden ? ` · ${t("已覆盖")}` : ""}</small>
                </span>
              </label>`;
            }).join("")}
          </div>
          <div class="admin-card__foot">
            <button class="btn btn--accent" type="button" data-perm-save>${t("保存权限")}</button>
            <button class="btn btn--subtle" type="button" data-perm-cancel>${t("取消")}</button>
          </div>
        </section>`
      : "";

    panel.innerHTML = H`
      <div class="admin-toolbar">
        <span class="admin-count">${t("共 {n} 个管理员账号", { n: items.length })}</span>
        <div class="grow"></div>
        <button class="btn btn--accent" type="button" data-admin-new>${t("新建管理员")}</button>
      </div>
      <div class="admin-hint">${t("后台管理员账号独立于普通用户账号；站长（超级管理员）可配置每个普通管理员的逐项权限，超管专属权限不可下放。至少保留一名启用的超级管理员。")}</div>
      ${editor}
      <div class="admin-table admin-admins">
        ${items.map((a) => {
          const enabledSupers = items.filter((x) => x.isSuper && !x.disabled).length;
          const meId = Number(adminInfo().id || 0);
          const lastSuper = a.isSuper && !a.disabled && enabledSupers <= 1;
          const isSelf = a.id === meId;
          const superBlocked = a.isSuper && lastSuper;
          const disableBlocked = !a.disabled && (isSelf || (a.isSuper && enabledSupers <= 1) || (!a.isSuper && enabledSupers <= 0));
          const deleteBlocked = isSelf || lastSuper;
          const superTitle = superBlocked ? t("至少需要保留一名启用的超级管理员") : "";
          const disableTitle = disableBlocked
            ? (isSelf ? t("不能禁用当前登录的管理员账号") : t("至少需要保留一名启用的超级管理员"))
            : "";
          const deleteTitle = isSelf ? t("不能删除当前登录的管理员账号") : (lastSuper ? t("至少需要保留一名启用的超级管理员") : "");
          return H`
          <div class="admin-row admin-row--admin" data-admin-id="${a.id}">
            <div class="admin-user">
              <span class="admin-avatar">${avatarMarkup({ displayName: a.displayName || a.username, username: a.username, avatarUrl: a.avatarUrl })}</span>
              <div style="min-width:0">
                <div class="admin-user__name" title="${escapeHtml(a.displayName || a.username)}">${escapeHtml(a.displayName || a.username)}
                  ${a.isSuper ? H`<span class="admin-badge is-super">${t("超级管理员")}</span>` : H`<span class="admin-badge is-ok">${t("管理员")}</span>`}
                  ${a.disabled ? H`<span class="admin-badge is-banned">${t("已禁用")}</span>` : ""}
                </div>
                <div class="admin-user__meta">@${escapeHtml(a.username)} · #${a.id}${a.legacyUserId ? ` · ${t("旧用户 #{id}", { id: a.legacyUserId })}` : ""} · ${a.lastLoginAt ? t("最近登录 {when}", { when: formatTime(a.lastLoginAt) }) : t("从未登录")}</div>
              </div>
            </div>
            <div class="admin-actions">
              ${!a.isSuper ? H`<button class="btn btn--subtle btn--sm" type="button" data-admin-perms>${t("配置权限")}</button>` : ""}
              <button class="btn btn--subtle btn--sm" type="button" data-admin-super ${superBlocked ? "disabled" : ""} title="${escapeHtml(superTitle)}">${a.isSuper ? t("取消超管") : t("设为超管")}</button>
              <button class="btn btn--subtle btn--sm" type="button" data-admin-toggle-disabled ${disableBlocked ? "disabled" : ""} title="${escapeHtml(disableTitle)}">${a.disabled ? t("启用") : t("禁用")}</button>
              <button class="btn btn--subtle btn--sm" type="button" data-admin-password>${t("重置密码")}</button>
              <button class="btn btn--subtle btn--sm" type="button" data-admin-delete ${deleteBlocked ? "disabled" : ""} title="${escapeHtml(deleteTitle)}">${t("删除")}</button>
            </div>
          </div>`;
        }).join("")}
      </div>`;

    const reload = () => showAdmins();
    panel.querySelector("[data-admin-new]")?.addEventListener("click", async () => {
      const result = await Dialog.form({
        title: t("新建管理员"),
        message: t("创建独立的后台管理员账号；与普通云盘用户名无关。"),
        confirmText: t("创建"),
        fields: [
          { name: "username", label: t("管理员用户名"), placeholder: t("4-32 位") },
          { name: "password", label: t("密码"), type: "password", placeholder: t("至少 8 位，含数字和小写字母") },
          { name: "isSuper", label: t("设为超级管理员"), type: "checkbox", value: false },
        ],
      });
      if (!result) return;
      try {
        await api.post("/api/admin/admins", {
          username: String(result.username || "").trim(),
          password: String(result.password || ""),
          isSuper: Boolean(result.isSuper),
        });
        Toast.success(t("管理员已创建"));
        reload();
      } catch (err) {
        Toast.error(err?.message || t("创建失败"));
      }
    });

    panel.querySelector("[data-perm-cancel]")?.addEventListener("click", () => {
      state.editingAdminId = null;
      showAdmins();
    });
    panel.querySelector("[data-perm-save]")?.addEventListener("click", async (event) => {
      if (!editing) return;
      const btn = event.currentTarget;
      const overrides = {};
      panel.querySelectorAll("[data-perm-key]").forEach((input) => {
        const key = input.dataset.permKey;
        const item = (catalog.items || []).find((x) => x.key === key);
        if (!item || item.superOnly) return;
        const checked = Boolean(input.checked);
        if (checked !== Boolean(item.default)) overrides[key] = checked;
      });
      btn.disabled = true;
      try {
        await api.put(`/api/admin/admins/${editing.id}/permissions`, { overrides });
        Toast.success(t("权限已保存并立即生效"));
        state.editingAdminId = null;
        reload();
      } catch (err) {
        Toast.error(err?.message || t("保存失败"));
      } finally {
        btn.disabled = false;
      }
    });

    panel.querySelectorAll(".admin-row--admin").forEach((row) => {
      const admin = items.find((a) => a.id === Number(row.dataset.adminId));
      if (!admin) return;
      row.querySelector("[data-admin-perms]")?.addEventListener("click", () => {
        state.editingAdminId = admin.id;
        showAdmins();
      });
      row.querySelector("[data-admin-super]")?.addEventListener("click", async () => {
        const next = !admin.isSuper;
        const ok = await Dialog.confirm({
          title: next ? t("设为超级管理员") : t("取消超级管理员"),
          message: next
            ? t("{name} 将获得全部后台权限（含管理员管理与超管专属设置）。", { name: admin.username })
            : t("{name} 将退回普通管理员，仍需保留至少一名启用的超级管理员。", { name: admin.username }),
          confirmText: next ? t("设为超管") : t("取消超管"),
          danger: !next,
        });
        if (!ok) return;
        try {
          await api.patch(`/api/admin/admins/${admin.id}`, { isSuper: next });
          Toast.success(t("已更新"));
          reload();
        } catch (err) {
          Toast.error(err?.message || t("操作失败"));
        }
      });
      row.querySelector("[data-admin-toggle-disabled]")?.addEventListener("click", async () => {
        const next = !admin.disabled;
        const ok = await Dialog.confirm({
          title: next ? t("禁用管理员") : t("启用管理员"),
          message: next
            ? t("禁用后 {name} 的现有后台会话立即失效，且无法再登录。", { name: admin.username })
            : t("启用后 {name} 可以重新登录管理后台。", { name: admin.username }),
          confirmText: next ? t("禁用") : t("启用"),
          danger: next,
        });
        if (!ok) return;
        try {
          await api.patch(`/api/admin/admins/${admin.id}`, { disabled: next });
          Toast.success(t("已更新"));
          reload();
        } catch (err) {
          Toast.error(err?.message || t("操作失败"));
        }
      });
      row.querySelector("[data-admin-password]")?.addEventListener("click", async () => {
        const password = await Dialog.prompt({
          title: t("重置管理员密码"),
          message: t("重置后 {name} 的所有后台会话会立即失效。", { name: admin.username }),
          label: t("新密码"),
          type: "password",
          confirmText: t("重置"),
        });
        if (password === null) return;
        try {
          await api.put(`/api/admin/admins/${admin.id}/password`, { password });
          Toast.success(t("管理员密码已重置"));
        } catch (err) {
          Toast.error(err?.message || t("重置失败"));
        }
      });
      row.querySelector("[data-admin-delete]")?.addEventListener("click", async () => {
        const ok = await Dialog.confirm({
          title: t("删除管理员"),
          message: t("将删除后台管理员账号 {name}；其关联的普通云盘账号不受影响。", { name: admin.username }),
          confirmText: t("删除"),
          danger: true,
        });
        if (!ok) return;
        try {
          await api.del(`/api/admin/admins/${admin.id}`);
          Toast.success(t("管理员已删除"));
          reload();
        } catch (err) {
          Toast.error(err?.message || t("删除失败"));
        }
      });
    });
  }

  function switchTab(name) {
    if (name !== "personal") {
      personalCleanup?.();
      personalCleanup = null;
    }
    state.tab = name;
    // 给面板留个页签标记：设置页的卡片要按阅读宽度收窄（见 admin.css 的 [data-tab="settings"]），
    // 只在系统设置这一页生效，用户/日志那些表格仍旧铺满
    panel.dataset.tab = name;
    navBtns.forEach((btn) => btn.classList.toggle("is-active", btn.dataset.tab === name));
    // 窄屏分类栏是横向滚动的：把刚选中的项带到中间，保证整块可见
    // （nearest 会被容器左右 padding 卡住，边缘还差几像素）
    const active = navBtns.find((btn) => btn.dataset.tab === name);
    const side = nav.parentElement;
    if (active && side && (side.scrollWidth > side.clientWidth + 1 || side.scrollHeight > side.clientHeight + 1)) {
      active.scrollIntoView({
        block: "nearest",
        inline: side.scrollWidth > side.clientWidth + 1 ? "center" : "nearest",
      });
    }
    if (name === "overview") showOverview();
    else if (name === "users") showUsers();
    else if (name === "audit") showAudit(state.auditSection);
    else if (name === "feedback") showFeedback();
    else if (name === "quota") showQuotaRequests();
    else if (name === "tasks") showTasks();
    else if (name === "logs") showLogs();
    else if (name === "storage") showStorage();
    else if (name === "mail") showMail();
    else if (name === "oauth") showOAuth();
    else if (name === "personal") showPersonal();
    else if (name === "admins") showAdmins();
    else if (name === "settings") showSettings();
  }

  navBtns.forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));
  root.querySelector('[data-act="refresh"]').addEventListener("click", () => {
    state.actions = null;
    switchTab(state.tab);
  });

  switchTab(state.tab);
}
