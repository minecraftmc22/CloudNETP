/**
 * 应用入口：装配、路由、导航、装饰
 */
import { api, ApiError, formatBytes } from "./api.js";
import { H } from "./i18n.js";
import { applyStatic, getLang, initI18n, setLang, t, watchI18n } from "./i18n.js";
import { appVersion, store } from "./store.js";
import {
  applyAppearance,
  applyCachedAppearance,
  dropCachedBackground,
  patchSettingsLocal,
  resolveTheme,
  watchSystemTheme,
} from "./theme.js";
import { startPetals, stopPetals } from "./petals.js";
import { Dialog } from "./ui/dialog.js";
import { avatarMarkup } from "./ui/avatar.js";
import { renderAnnounce } from "./ui/announce.js";
import { Toast } from "./ui/toast.js";
import { openMenu } from "./ui/menu.js";
import { initSelectUI } from "./ui/select.js";
import { initContextGuard } from "./ui/context.js";
import { reset as resetUploads } from "./ui/upload-queue.js";
import { installState, promptInstall, registerPwa } from "./pwa.js";
import { initLive2DMascot } from "./ui/live2d.js";
import { applyMascotLock, bindMascotActions } from "./ui/mascot-actions.js";
import { primeChatConfig, resetMascotChat, toggleMascotChat } from "./ui/mascot-chat.js";
import { autoLabelSwitches } from "./ui/a11y.js";
import { maybePromptInitialPassword } from "./ui/password-dialog.js";
import { checkForUpdates } from "./ui/update.js";
import { renderAppeal, rememberBanTicket, storedBanTicket } from "./views/appeal.js";
import { banNoticeOpen, hideBanNotice, showBanNotice } from "./ui/ban.js";
import { renderAuth } from "./views/auth.js";
import { renderAdminLogin, renderAdminMigration, renderAdminSetup } from "./views/admin-access.js";
import { renderAdmin } from "./views/admin.js";
import { disposeChatView, renderChat } from "./views/chat.js";
import { renderAbout } from "./views/about.js";
import { disposeFilesView, renderFiles } from "./views/files.js";
import { renderSettings } from "./views/settings.js";
import { renderFeedback } from "./views/feedback.js";
import { renderQuotaRequests } from "./views/quota.js";
import { renderTasks } from "./views/tasks.js";
import { renderFriends } from "./views/friends.js";
import { renderMascotPage, unmountMascotPage } from "./views/mascot.js";
import { renderNotices } from "./views/notices.js";
import { renderProfile } from "./views/profile.js";
import { showTutorial } from "./views/tutorial.js";
import { renderQuick } from "./views/quick.js";
import { renderShares } from "./views/shares.js";
import { disposeTrashView, renderTrash } from "./views/trash.js";
import {
  initNoticeBell,
  openNotices,
  refreshNoticeBadge,
  startNoticeWatch,
  stopNoticeWatch,
  syncNoticeScope,
} from "./ui/notice.js";
import { startNotifier, stopNotifier } from "./ui/notify.js";

/**
 * 管理后台独立端口的标记（服务端写进 <head> 与 <html>）：
 * - __CLOUDNETP_ADMIN__：当前就是后台端口 → 只留管理后台、强制进 #/admin
 * - __CLOUDNETP_NO_ADMIN__：前台已把后台分出去 → 导航不显示入口、#/admin 直接弹回
 * 两个都没有 = 单端口老部署，后台仍挂在主站上，行为完全不变。
 *
 * 后台端口不写进首页（匿名访客也能抓到，等于把端口告诉扫描器），
 * 只随管理员登录后的 user 载荷下发（见 user_service.user_payload 的 adminPort）。
 * <html> 上的 data 属性让 CSS 在内联脚本被拦掉时也能收起导航。
 */
const ROOT_DATA = document.documentElement.dataset;
const ADMIN_EDITION = Boolean(window.__CLOUDNETP_ADMIN__) || ROOT_DATA.adminEdition === "1";
const NO_ADMIN = Boolean(window.__CLOUDNETP_NO_ADMIN__) || ROOT_DATA.noAdmin === "1";
// 后台端口隐藏全局导航：只剩「管理后台」一项，和后台自己的分类栏重复（见 admin.css）
if (ADMIN_EDITION) document.documentElement.dataset.adminEdition = "1";

/** 管理员身份只在后台独立会话里生效；普通用户载荷只对站长带 adminHandoffAvailable */
function isAdminUser(user) {
  return Boolean(
    user && (user.adminMode || user.adminHandoffAvailable || user.role === 1 || user.isSuper)
  );
}

/** 当前页面是否处于管理后台上下文（后台端口或单端口的管理员视图） */
function isAdminContext() {
  return ADMIN_EDITION || document.documentElement.dataset.adminMode === "1";
}

/** 把普通用户 → 管理员 / 管理员的个人设置请求路由到正确接口 */
function patchSettingsEndpoint(patch) {
  if (isAdminContext()) {
    const mapped = {};
    for (const [key, value] of Object.entries(patch || {})) mapped[key] = value;
    // 管理后台个人设置只允许外观与看板娘字段；showMascot 映射到 mascot.show
    if ("showMascot" in mapped) {
      const current = store.get().admin?.admin?.settings?.mascot || {};
      mapped.mascot = { ...current, show: Boolean(mapped.showMascot) };
      delete mapped.showMascot;
    }
    return api.patch("/api/admin/me/settings", mapped);
  }
  return api.patch("/api/me/settings", patch);
}

/** 分离部署时的后台端口：只有站长登录后的 user 载荷里才有 */
function adminPort() {
  return Number(store.get().user?.adminPort) || 0;
}

/** 根据 admin-handoff 返回的地址信息拼出管理后台入口 URL（带一次性交接令牌） */
function adminHandoffUrl(data) {
  let base = "";
  if (data?.adminEntryUrl) {
    base = String(data.adminEntryUrl);
  } else if (data?.adminPort && String(data.adminPort) !== location.port) {
    const entry = String(data.entryPath || "").replace(/^\/+|\/+$/g, "");
    const path = entry ? `/${entry}/` : "/";
    base = `${location.protocol}//${location.hostname}:${data.adminPort}${path}`;
  }
  if (!base) return "";
  try {
    const url = new URL(base, location.href);
    if (data?.token) url.searchParams.set("handoff", data.token);
    url.hash = "#/admin";
    return url.toString();
  } catch {
    return "";
  }
}

/**
 * 站长从普通云盘进入管理后台：先向后端换取一次性交接令牌，再跳转。
 * 同主机分端口共享后台 Cookie；独立后台域名则用 URL 上的 handoff 令牌在后台域名换会话。
 */
async function openAdminFromMenu() {
  if (ADMIN_EDITION) return;
  if (!isAdminContext()) {
    try {
      const data = await api.post("/api/auth/admin-handoff");
      const target = adminHandoffUrl(data);
      if (target) {
        location.href = target;
        return;
      }
      // 单端口部署：响应已下发后台 Cookie，带交接令牌重新进入 #/admin 让应用切到管理员会话
      const same = new URL(location.href);
      if (data?.token) same.searchParams.set("handoff", data.token);
      same.hash = "#/admin";
      location.href = same.toString();
      return;
    } catch (err) {
      Toast.error(err?.message || t("管理后台暂时打不开，请检查服务器是否配置了 ADMIN_PORT"));
      return;
    }
  }
  location.hash = "#/admin";
}

/**
 * 后台端口「返回个人云盘」要去的地址：
 * - 服务端下发了网盘公开地址（SITE_URL / 后台 SEO 公开地址）→ 用它。后台绑定独立域名后
 *   页面自己推不出前台域名，只有配置知道；
 * - 没配 → 按当前主机 + 前台端口拼（同主机分端口的部署）。
 * 都拿不到（单端口老部署）返回空串。
 */
function driveUrl() {
  const info = currentDriveInfo();
  const user = store.get().user || {};
  const full = String(info.driveUrl || "").trim();
  if (full) {
    try {
      const url = new URL(full);
      if (url.protocol === "http:" || url.protocol === "https:") {
        return `${url.origin}${url.pathname.replace(/\/+$/, "")}/`;
      }
    } catch {
      /* 地址写坏了：按没配处理 */
    }
  }
  const port = Number(info.drivePort || user.drivePort) || 0;
  if (!port || String(port) === location.port) return "";
  return `${location.protocol}//${location.hostname}:${port}/`;
}

/** 后台端口的用户菜单「返回个人云盘」：跳回前台的文件页。 */
function openDriveFromMenu() {
  const base = driveUrl();
  if (!base) {
    Toast.error(t("个人云盘暂时打不开，请检查服务器是否配置了 SITE_URL"));
    return;
  }
  location.href = `${base}#/files`;
}

/** 当前是否后台上下文，取用后台/网盘对应的地址配置 */
function currentDriveInfo() {
  const user = store.get().user || {};
  const admin = store.get().admin || {};
  return {
    driveUrl: user.driveUrl || admin.driveUrl || "",
    drivePort: user.drivePort || admin.drivePort || 0,
  };
}

/**
 * 标签页里的站点名：后台填了 SEO 标题就用它，跟服务端注入的 <title> 保持一致。
 * 没填则退回站点名称。
 */
function siteTitle() {
  const meta = store.get().meta || {};
  return meta.seoTitle || meta.appName || "CloudNETP";
}

/**
 * 导航项：
 * - desktopOnly：桌面侧栏有，手机底部栏没有（分享 / 回收站已下沉到「我的文件」里的按钮）
 * - mobileOnly：只有手机底部栏有（云奈）
 * 判断交给 CSS 断点，切换窗口宽度时不用重画导航。
 */
const NAV_ITEMS = [
  { group: "空间" },
  { route: "files", label: "我的文件", icon: "i-folder" },
  { route: "shares", label: "我的分享", icon: "i-share", desktopOnly: true },
  { route: "quick", label: "快传", icon: "i-bolt", shortEn: "Quick" },
  { route: "trash", label: "回收站", icon: "i-trash", desktopOnly: true },
  { group: "互动" },
  { route: "chat", label: "聊天", icon: "i-chat", badge: true },
  { route: "friends", label: "好友", icon: "i-users", badge: true },
  { route: "mascot", label: "云奈", icon: "i-spark", mobileOnly: true },
  { group: "系统" },
  // 手机底部栏只放得下六个入口，个人主页在手机走右上角头像菜单
  { route: "tasks", label: "任务中心", icon: "i-star", desktopOnly: true },
  { route: "quota", label: "存储扩容", icon: "i-database", desktopOnly: true },
  { route: "profile", label: "个人主页", icon: "i-user", desktopOnly: true },
  { route: "settings", label: "设置", icon: "i-settings" },
  { route: "about", label: "关于", icon: "i-info", desktopOnly: true },
  { route: "admin", label: "管理后台", icon: "i-shield", adminOnly: true },
];

const TITLES = {
  files: "我的文件",
  shares: "我的分享",
  quick: "快传",
  trash: "回收站",
  chat: "聊天",
  friends: "好友",
  // 个人主页不在导航里，但要有标题才能被 #/profile/<id> 命中
  profile: "个人主页",
  mascot: "云奈",
  notices: "消息中心",
  settings: "设置",
  feedback: "意见反馈",
  tasks: "任务中心",
  quota: "存储扩容",
  about: "关于",
  admin: "管理后台",
  appeal: "账号申诉",
};

const MASCOT_LINES = [
  "今天也一起整理文件吧～",
  "拖文件进来就能上传哦",
  "别忘了清一清回收站呀",
  "换个主题色会更好看呢",
  "累了就休息一下吧",
];

const el = (id) => document.getElementById(id);

/**
 * 登录后要回到哪里：分享页右上角的「登录 / 注册」会带 ?next=<分享页地址>。
 * 只接受站内相对路径（挡掉 //evil.com、/\evil.com 这类跳转），并且只取一次，之后把参数从地址栏抹掉。
 */
function takeNextPath() {
  const raw = new URLSearchParams(location.search).get("next") || "";
  if (!raw.startsWith("/") || raw.startsWith("//") || raw.includes("\\")) return null;
  try {
    const url = new URL(location.href);
    url.searchParams.delete("next");
    url.searchParams.delete("mode");
    history.replaceState(null, "", url.pathname + url.search + url.hash);
  } catch {
    /* 地址栏改不动也不影响跳转 */
  }
  return raw;
}

/**
 * 第三方登录回跳标记：登录页点 Google / GitHub 按钮时写进 sessionStorage。
 * 只消费一次；超过 10 分钟视为陈旧标记（取消授权、关掉页签前的残留）。
 */
function takeOAuthLoginFlag() {
  try {
    const at = Number(sessionStorage.getItem("cn:oauth-login")) || 0;
    sessionStorage.removeItem("cn:oauth-login");
    return at > 0 && Date.now() - at < 10 * 60 * 1000;
  } catch {
    return false;
  }
}

function clearOAuthLoginFlag() {
  try {
    sessionStorage.removeItem("cn:oauth-login");
  } catch {
    /* storage 被禁用时没有标记可清 */
  }
}

/* ------------------------------------------------------------------ */
/* 启动                                                               */
/* ------------------------------------------------------------------ */
/** 第三方登录回调的失败码 → 文案（与 app/oauth_service.py 的 ERRORS 对应）。
 *  每一条都写静态字符串再 t()：`t(变量)` 扫不到，翻译会漏。 */
function oauthErrorText(code) {
  switch (code) {
    case "denied":
      return t("你取消了第三方授权");
    case "state":
      return t("授权状态已失效，请重新点击登录");
    case "exchange":
      return t("换取授权凭证失败，请稍后重试");
    case "profile":
      return t("读取第三方账号信息失败，请稍后重试");
    case "email_taken":
      return t("该邮箱已被其它账号绑定，请先用密码登录，再到「账号安全」里绑定");
    case "disabled":
      return t("该登录方式暂未开放");
    case "not_linked":
      return t("该第三方账号还没有绑定到你的账号");
    case "already_linked":
      return t("该第三方账号已绑定到其它账号");
    case "banned":
      return t("该账号已被封禁，无法登录");
    case "need_2fa":
      return t("该账号开启了两步验证，请改用密码登录");
    case "closed":
      return t("站点已关闭注册，请联系管理员");
    default:
      return t("第三方登录暂时不可用，请稍后重试");
  }
}

/** 消费 `?oauth_error=<code>`：提示一次就把参数抹掉，刷新不再重复弹。 */
function consumeOAuthError() {
  const params = new URLSearchParams(location.search);
  const code = params.get("oauth_error");
  if (!code) return;
  // 这次授权失败了，别让登录页留下的标记在下次打开主站时再弹一次
  clearOAuthLoginFlag();
  params.delete("oauth_error");
  const search = params.toString();
  history.replaceState(
    null,
    "",
    `${location.pathname}${search ? `?${search}` : ""}${location.hash}`
  );
  Toast.error(oauthErrorText(code));
}

async function boot() {
  initI18n();
  initSelectUI();
  initContextGuard();
  registerPwa();
  applyCachedAppearance();
  watchSystemTheme();
  // 先把版本填上：断网时 /api/meta 拿不到，页面 meta 里的版本就是缓存外壳的版本
  el("brand-version").textContent = `v${appVersion()}`;
  // 后台改完站点设置（公告 / 站名）会广播一次，这里跟着刷新，不用刷新页面
  window.addEventListener("meta:change", (event) => {
    renderAnnounce(el("announce"), event.detail?.meta?.announcement);
  });

  let meta = null;
  try {
    meta = await api.get("/api/meta");
    store.set({ meta });
    el("brand-name").textContent = meta.appName || "CloudNETP";
    el("brand-version").textContent = `v${appVersion()}`;
    document.title = meta.seoTitle || `${meta.appName || "CloudNETP"} · ${t("樱色云盘")}`;
    renderAnnounce(el("announce"), meta.announcement);
  } catch {
    /* 元信息失败不阻塞登录 */
  }

  // 第三方登录失败是 302 回到 /?oauth_error=<code>：提示一次，然后把参数抹掉，
  // 否则用户每刷新一次都会被同一条错误再轰一遍（绑定流程回到设置页也一样）。
  consumeOAuthError();

  // 管理后台端口 / 站长交接 / 单端口直接打开 #/admin：走后台独立认证流程
  const hasHandoff = new URLSearchParams(location.search).has("handoff");
  const wantAdmin =
    ADMIN_EDITION ||
    hasHandoff ||
    (!NO_ADMIN && location.hash.startsWith("#/admin"));
  if (wantAdmin) {
    try {
      await bootAdminFlow();
    } finally {
      el("boot").hidden = true;
    }
    return;
  }

  // 申诉页不依赖登录态：带上登录被拒时存下的票据就能看封禁详情
  if (location.hash.startsWith("#/appeal")) {
    showAppeal(null, storedBanTicket());
    el("boot").hidden = true;
    return;
  }

  try {
    const data = await api.get("/api/me");
    // 第三方登录回调落回主站：先消费标记；带 next 的登录仍优先回原页，不打断
    const oauthLogin = takeOAuthLoginFlag();
    // 已登录但带着 next（比如从分享页点登录又发现本来就没掉登录态），回原页
    const next = takeNextPath();
    if (next) {
      enterApp(data.user);
      location.replace(next);
      return;
    }
    if (oauthLogin && shouldAskAdminEntry(data.user)) {
      // 第三方登录的管理员也先在登录页里选进入位置，不先进网盘再弹框
      showAdminEntryChoice(el("auth-root"), (toAdmin) => {
        enterApp(data.user);
        if (toAdmin) openAdminFromMenu();
      });
      return;
    }
    enterApp(data.user);
  } catch (err) {
    if (err instanceof ApiError && err.status === 403 && err.payload?.detail?.code === "banned") {
      // 带着封禁会话刷新页面：直接进申诉页，别再弹一次登录
      showAppeal(err.payload.detail, err.payload.detail?.ticket);
    } else if (err instanceof ApiError && err.status === 401) {
      showAuth();
    } else {
      Toast.error(t("无法连接后端服务，请确认 uvicorn 已启动"));
      showAuth();
    }
  } finally {
    el("boot").hidden = true;
  }
}

/* ------------------------------------------------------------------ */
/* 管理后台独立认证与外壳                                              */
/* ------------------------------------------------------------------ */
function clearAdminScreen() {
  stopBanWatch();
  stopNoticeWatch();
  stopNotifier();
  hideBanNotice();
  disposeFilesView();
  disposeTrashView();
  disposeChatView();
  resetMascotChat();
  store.set({ user: null, admin: null });
  el("shell").hidden = true;
  el("mascot").classList.add("is-hidden");
}

function showAdminAuthRoot() {
  document.documentElement.dataset.adminMode = "1";
  if (ADMIN_EDITION) document.documentElement.dataset.adminEdition = "1";
  const root = el("auth-root");
  root.hidden = false;
  root.innerHTML = "";
  stopPetals();
  startPetals();
  document.title = `${t("管理后台")} · ${siteTitle()}`;
  return root;
}

function showAdminLoginScreen() {
  clearAdminScreen();
  const root = showAdminAuthRoot();
  renderAdminLogin(root, {
    onSuccess: (ctx) => enterAdminApp({ ...ctx, authenticated: true }),
    onMigration: () => void bootAdminFlow(),
  });
}

function showAdminSetupScreen() {
  clearAdminScreen();
  const root = showAdminAuthRoot();
  renderAdminSetup(root, {
    onSuccess: (ctx) => enterAdminApp({ ...ctx, authenticated: true }),
    onLogin: () => showAdminLoginScreen(),
  });
}

function showAdminMigrationScreen() {
  clearAdminScreen();
  const root = showAdminAuthRoot();
  renderAdminMigration(root, {
    onSuccess: (ctx) => enterAdminApp({ ...ctx, authenticated: true }),
    onLogin: () => void bootAdminFlow(),
  });
}

async function bootAdminFlow() {
  stopBanWatch();
  stopNoticeWatch();
  hideBanNotice();
  disposeFilesView();
  disposeTrashView();
  disposeChatView();
  resetMascotChat();
  store.set({ user: null, admin: null });
  el("shell").hidden = true;
  el("mascot").classList.add("is-hidden");
  document.documentElement.dataset.adminMode = "1";
  if (ADMIN_EDITION) document.documentElement.dataset.adminEdition = "1";

  // 跨域名交接：用 URL 上的一次性令牌在后台域名换取会话 Cookie
  const params = new URLSearchParams(location.search);
  const handoff = params.get("handoff");
  if (handoff) {
    try {
      await api.post("/api/admin/auth/handoff", { token: handoff });
    } catch (err) {
      Toast.error(err?.message || t("交接凭证无效或已过期，请重新登录"));
    }
    params.delete("handoff");
    const rest = params.toString();
    history.replaceState(
      null,
      "",
      `${location.pathname}${rest ? `?${rest}` : ""}${location.hash || "#/admin"}`
    );
  }

  let data;
  try {
    data = await api.get("/api/admin/auth/me");
  } catch {
    showAdminLoginScreen();
    return;
  }
  if (data?.setupRequired) {
    showAdminSetupScreen();
    return;
  }
  if (data?.migrationRequired) {
    showAdminMigrationScreen();
    return;
  }
  if (data?.authenticated) {
    enterAdminApp(data);
    return;
  }
  showAdminLoginScreen();
}

/** 进入管理后台外壳：把管理员载荷映射成外壳可用的 user 视图 */
function enterAdminApp(ctx) {
  const admin = ctx?.admin || {};
  const settings = admin.settings || {};
  // 后台卡片铺满整宽、右侧不留看板娘留白（0.8.2 起的约定），她的右下角
  // 悬浮位正好压在卡片保存按钮上 —— 后台默认收起，个人设置里可再打开
  const showMascot = settings.mascot?.show === true;
  const adminUser = {
    id: admin.id,
    username: admin.username,
    displayName: admin.displayName || admin.username,
    avatarUrl: admin.avatarUrl || null,
    bio: admin.bio || "",
    // 仅用于外壳显示角色文案；后台权限仍以服务端 permissions 为准
    role: admin.isSuper ? 1 : 0,
    isSuper: Boolean(admin.isSuper),
    adminMode: true,
    permissions: admin.permissions || {},
    settings: {
      ...settings,
      showMascot,
      showPetals: true,
      tutorialDone: true,
      navCollapsed: false,
      trashEnabled: false,
      webdavEnabled: false,
      viewMode: "grid",
      language: settings.language || "",
    },
    quotaBytes: 0,
    usedBytes: 0,
    banned: false,
    davReady: false,
    davServerEnabled: false,
    adminHandoffAvailable: Boolean(admin.isSuper),
    adminEntry: ctx?.entry?.path || "",
    adminEntryUrl: ctx?.entry?.entryUrl || "",
    adminPort: ctx?.adminPort || null,
    driveUrl: ctx?.driveUrl || "",
    drivePort: ctx?.drivePort || null,
    entry: ctx?.entry || {},
    createdAt: admin.createdAt,
    lastLoginAt: admin.lastLoginAt,
  };
  store.set({
    user: adminUser,
    admin: { ...(ctx || {}), admin, entry: ctx?.entry || {} },
    navCollapsed: false,
  });
  document.documentElement.dataset.adminMode = "1";
  if (!ADMIN_EDITION) document.documentElement.dataset.adminEdition = "1";
  hideBanNotice();
  if (adminUser.settings.language) {
    setLang(adminUser.settings.language, { persist: true, silent: true });
  }
  const root = el("auth-root");
  root.hidden = true;
  root.innerHTML = "";
  el("shell").hidden = false;
  renderAnnounce(el("announce"), store.get().meta?.announcement);
  applyAppearance(adminUser.settings);
  paintUserChip(adminUser);
  updateEmailTip(adminUser);
  applyNavState(false);
  renderNav();
  startNoticeWatch();
  if (!location.hash.startsWith("#/admin") && !location.hash.startsWith("#/notices")) {
    location.hash = "#/admin";
  }
  setupMascot(adminUser);
  route();
  scheduleMascotGuard();
  window.setTimeout(scheduleMascotGuard, 500);
  stopPetals();
  startPetals();
  updateThemeIcon();
  startBanWatch();
  void autoCheckUpdates(adminUser);
}

function showAuth() {
  if (isAdminContext()) {
    showAdminLoginScreen();
    return;
  }
  delete document.documentElement.dataset.adminMode;
  if (!ADMIN_EDITION) delete document.documentElement.dataset.adminEdition;
  // 登录页按站点默认外观上色（管理员在后台「默认外观」里改）；
  // 登录成功后 enterApp 会用本人设置覆盖，这里只影响未登录状态。
  const meta = store.get().meta || {};
  if (meta.defaultWallpaper || meta.defaultAccentColor) {
    const wallpaper = meta.defaultWallpaper || "sakura";
    // 站点默认的黑/白是纯色底：白配亮、黑配暗。登录页没有「跟随系统」的上下文，
    // 若按 2 渲染，暗色机器上默认白壁纸会被镜像成黑，和后台选的对不上。
    const defaultThemeMode = wallpaper === "black" ? 1 : wallpaper === "white" ? 0 : 2;
    applyAppearance({
      wallpaper,
      accentColor: meta.defaultAccentColor || "#c084fc",
      themeStyle: meta.defaultThemeStyle || "classic",
      themeMode: defaultThemeMode,
      fontScale: meta.defaultFontScale || 100,
    });
  }
  stopBanWatch();
  stopNoticeWatch();
  hideBanNotice();
  // 文件视图的 Delete 键监听挂在 document 上，不撤掉的话退出登录后还能触发删除
  disposeFilesView();
  disposeTrashView();
  disposeChatView();
  resetMascotChat();
  store.set({ user: null });
  if (location.hash.startsWith("#/appeal")) {
    // 离开申诉页时把 hash 抹掉，否则刷新又跳回去
    history.replaceState(null, "", location.pathname + location.search);
  }
  el("shell").hidden = true;
  el("mascot").classList.add("is-hidden");
  const root = el("auth-root");
  root.hidden = false;
  stopPetals();
  startPetals();
  renderAuth(root, {
    meta: store.get().meta || {},
    adminEdition: ADMIN_EDITION,
    onBanned: (detail) => {
      rememberBanTicket(detail?.ticket || "");
      showAppeal(detail, detail?.ticket || "");
    },
    onSuccess: (user, firstAdmin) => {
      // 从分享页点「登录 / 注册」过来的，登录完直接回那页分享（不插进入方式选择）
      const next = takeNextPath();
      if (next) {
        root.hidden = true;
        root.innerHTML = "";
        enterApp(user);
        location.replace(next);
        return;
      }
      if (firstAdmin) {
        root.hidden = true;
        root.innerHTML = "";
        enterApp(user);
        Dialog.alert({
          title: t("你是第一位用户"),
          message: t(
            "该账号已自动成为<strong>超级管理员</strong>：可以进入「管理后台」调整成员角色、配额与系统设置；普通管理员只能查看成员，不能增减管理员。"
          ),
        });
        return;
      }
      if (shouldAskAdminEntry(user)) {
        // 在登录页里先选去网盘还是管理后台，不再先进网盘再弹框
        showAdminEntryChoice(root, (toAdmin) => {
          root.hidden = true;
          root.innerHTML = "";
          enterApp(user);
          Toast.success(`欢迎回来，${user.username}`);
          if (toAdmin) openAdminFromMenu();
        });
        return;
      }
      root.hidden = true;
      root.innerHTML = "";
      enterApp(user);
      Toast.success(`欢迎回来，${user.username}`);
    },
  });
}

/** 管理员登录时在登录页里选进入位置：后台端口 / 被 next 带走 / 第一位管理员都不问。 */
function shouldAskAdminEntry(user) {
  return !ADMIN_EDITION && isAdminUser(user) && user.settings?.tutorialDone !== false;
}

/**
 * 登录页卡片位置渲染「进入网盘 / 进入管理后台」，选定后才进应用。
 * 不再用 Dialog 盖在网盘上：用户还没看到文件列表，先问清楚去哪。
 */
function showAdminEntryChoice(root, done) {
  root.hidden = false;
  root.innerHTML = H`
    <div class="auth-stage auth-stage--single">
      <div class="auth-card">
        <div class="auth-card__head">
          <div class="auth-card__logo"><img src="/assets/brand-avatar.png" alt="" width="46" height="46"></div>
          <div class="auth-card__title">${t("选择进入方式")}</div>
          <div class="auth-card__sub">${t("站长账号可以直接进入管理后台，也可以继续使用网盘。")}</div>
        </div>
        <div class="auth-entry">
          <button class="btn btn--accent btn--block" type="button" data-entry="admin">
            <svg class="icon icon--s"><use href="#i-shield"/></svg><span>${t("进入管理后台")}</span>
          </button>
          <button class="btn btn--subtle btn--block" type="button" data-entry="cloud">
            <svg class="icon icon--s"><use href="#i-folder"/></svg><span>${t("进入网盘")}</span>
          </button>
        </div>
      </div>
    </div>`;
  let picked = false;
  const pick = (toAdmin) => {
    if (picked) return;
    picked = true;
    done(toAdmin);
  };
  root.querySelector('[data-entry="admin"]')?.addEventListener("click", () => pick(true));
  root.querySelector('[data-entry="cloud"]')?.addEventListener("click", () => pick(false));
}

/**
 * 封禁申诉页：和登录页共用 auth-root，不显示应用外壳。
 * 身份来自票据（登录被拒）或封禁会话（在线弹窗点「去申诉」）。
 */
function showAppeal(detail, ticket) {
  stopBanWatch();
  stopNoticeWatch();
  hideBanNotice();
  disposeFilesView();
  disposeTrashView();
  disposeChatView();
  resetMascotChat();
  store.set({ user: null });
  el("shell").hidden = true;
  el("mascot").classList.add("is-hidden");
  const root = el("auth-root");
  root.hidden = false;
  stopPetals();
  startPetals();
  if (location.hash !== "#/appeal") history.replaceState(null, "", "#/appeal");
  document.title = `${t("账号申诉")} · ${siteTitle()}`;
  renderAppeal(root, {
    detail,
    ticket,
    onExit: () => {
      root.innerHTML = "";
      showAuth();
    },
  });
}

/** 被ban状态下的退出：正常登出接口会 403，这里走后端专门的清理接口 */
async function bannedLogout() {
  try {
    await api.post("/api/ban/logout");
  } catch {
    /* 清不掉也照常回登录页 */
  }
  stopPetals();
  dropCachedBackground();
  resetUploads();
  showAuth();
}

/* 封禁轮询：用户停在某个页面不动时，也要能收到「你已被封禁」 */
let banWatchTimer = null;

function stopBanWatch() {
  if (banWatchTimer) {
    window.clearInterval(banWatchTimer);
    banWatchTimer = null;
  }
}

async function banTick() {
  if (!store.get().user || isAdminContext() || document.visibilityState !== "visible") return;
  try {
    await api.get("/api/me");
  } catch {
    // 401 由 session:expired 处理；403 封禁由 api.js 广播 session:banned
  }
}

function startBanWatch() {
  stopBanWatch();
  banWatchTimer = window.setInterval(banTick, 25_000);
}

// 从后台切回来立刻查一次，别让人等满一个轮询周期
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && banWatchTimer) void banTick();
});

function enterApp(user) {
  // 后台端口只服务管理员：带着普通账号的会话打开它，直接退出去回登录页
  if (ADMIN_EDITION) {
    Toast.error(t("该账号不是管理员，无法使用管理后台"));
    forceLogout();
    return;
  }
  delete document.documentElement.dataset.adminMode;
  delete document.documentElement.dataset.adminEdition;
  hideBanNotice();
  store.set({ user, admin: null, navCollapsed: !!user.settings?.navCollapsed });
  // 账号里存的语言优先于本机设置（换设备也能跟上）
  if (user.settings?.language) {
    setLang(user.settings.language, { persist: true, silent: true });
  }
  el("auth-root").hidden = true;
  el("shell").hidden = false;
  // 登录进来再刷一次：公告可能是刚在后台改的
  renderAnnounce(el("announce"), store.get().meta?.announcement);

  applyAppearance(user.settings || {});
  paintUserChip(user);
  updateEmailTip(user);

  applyNavState(!!user.settings?.navCollapsed);
  renderNav();
  // 导航画完再启动角标轮询：好友项上的小数字要挂到刚生成的节点上
  startNoticeWatch();

  // 登录成功后如果地址栏还停在 #/login 这种非视图路由上，顺手归一化到 #/files，
  // 否则刷新页面时地址栏会一直留着一个不存在的路由。
  // 只取第一段：#/admin/reports 这类带子段的地址要保留子段。
  const hashRoute = location.hash.replace(/^#\/?/, "").split("/")[0];
  if (ADMIN_EDITION) {
    // 后台端口只放管理后台与消息中心；通知点进去要能看到待审队列
    if (!location.hash.startsWith("#/admin") && !location.hash.startsWith("#/notices")) {
      location.hash = "#/admin";
    }
  } else if (!location.hash || !location.hash.startsWith("#/") || !TITLES[hashRoute]) {
    location.hash = "#/files";
  }
  // 看板娘要先就位：云奈 页渲染时会把她的本体搬进页面里
  setupMascot(user);
  route();

  if (user.settings?.showPetals === false) stopPetals();
  else startPetals();

  updateThemeIcon();
  startBanWatch();
  // 消息提醒（站内卡片 + 桌面通知）：登录后才开始轮询
  startNotifier();
  void autoCheckUpdates(user);

  // 第三方自动建号的账号还没有可用的登录密码：先引导补设，
  // 否则「验证邮箱要密码、改密要旧密码」会变成死循环。
  if (user.passwordSet === false) {
    window.setTimeout(async () => {
      await maybePromptInitialPassword(user);
      if (!ADMIN_EDITION && user.settings?.tutorialDone === false) showTutorial();
    }, 700);
  } else if (!ADMIN_EDITION && user.settings?.tutorialDone === false) {
    // 新用户（注册/第三方登录时被置为 tutorialDone=false）自动过一遍新手教程；
    // 老用户是 null 不弹，想看走「设置 → 账号 → 新手教程」。
    // 后台端口不弹：教程讲的全是网盘界面的东西，那里根本没有。
    window.setTimeout(() => showTutorial(), 600);
  }
}

/**
 * 满足条件时在后台查一次新版本（管理员 + 系统设置开启），每天最多一次。
 * 只提示，不会改代码或重启；失败完全静默，不打扰使用。
 */
async function autoCheckUpdates(user) {
  if (user?.role !== 1 || !store.get().meta?.autoUpdateCheck) return;
  const now = Date.now();
  try {
    const last = Number(localStorage.getItem("cn:update-check-at")) || 0;
    if (now - last < 24 * 60 * 60 * 1000) return;
  } catch {
    return;
  }
  try {
    const data = await checkForUpdates(false);
    if (!data?.ok) return;
    // 只有检查成功才记时间；网络失败下次登录还能再试
    try {
      localStorage.setItem("cn:update-check-at", String(now));
    } catch {
      /* 忽略 */
    }
    if (!data.hasUpdate || !data.latest) return;
    let seen = "";
    try {
      seen = localStorage.getItem("cn:update-seen") || "";
    } catch {
      /* 忽略 */
    }
    if (seen === data.latest) return;
    try {
      localStorage.setItem("cn:update-seen", data.latest);
    } catch {
      /* 忽略 */
    }
    Toast.info(`发现新版本 v${data.latest}，可在「关于」页查看更新信息`);
  } catch {
    /* 网络不可达就静默跳过 */
  }
}

/* ------------------------------------------------------------------ */
/* 顶部用户区                                                         */
/* ------------------------------------------------------------------ */
function paintUserChip(user) {
  if (!user) return;
  const avatarEl = el("user-avatar");
  const nameEl = el("user-name");
  if (avatarEl) avatarEl.innerHTML = avatarMarkup(user);
  if (nameEl) nameEl.textContent = user.displayName || user.username;
  const chip = el("user-chip");
  if (chip) {
    chip.title = user.bio || `${user.displayName || user.username}（@${user.username}）`;
  }
}

/* ------------------------------------------------------------------ */
/* 导航                                                               */
/* ------------------------------------------------------------------ */
function renderNav() {
  const nav = el("nav");
  const { user, meta, route: current } = store.get();
  const quota = user?.quotaBytes || 0;
  const used = user?.usedBytes || 0;
  const pct = quota ? Math.min(100, Math.round((used / quota) * 100)) : 0;

  nav.innerHTML = H`
    ${NAV_ITEMS.map((item) => {
      // 后台端口只留「管理后台」一项，网盘那些入口在这里点了也没意义
      if (ADMIN_EDITION && !item.adminOnly) return "";
      // 管理员关闭自助扩容申请时，侧栏入口一并隐藏（页面内仍会给停用提示）
      if (item.route === "quota" && meta?.quotaRequestEnabled === false) return "";
      if (item.group) return H`<div class="nav__group">${t(item.group)}</div>`;
      // 前台把后台分出去了（NO_ADMIN）时只有站长仍能看到入口（点击后交接跳转）
      if (item.adminOnly && !isAdminUser(user)) return "";
      // 个人主页地址里带本人 id（#/profile/3），换成别的 id 就是去看别人；
      // 高亮只认「自己的那一页」，翻别人主页时侧栏不该亮着
      const href = item.route === "profile" && user ? `#/profile/${user.id}` : `#/${item.route}`;
      const active = item.route === "profile" ? Boolean(href) && location.hash === href : current === item.route;
      // 手机底部栏一格只有 ~60px：英文「Quick Transfer」整词放不下，
      // 底部标签换短词（侧栏 / 悬浮提示仍是全文）
      const navLabel = getLang() === "en-US" && item.shortEn ? item.shortEn : t(item.label);
      const cls = [
        "nav-item",
        active ? "is-active" : "",
        item.desktopOnly ? "nav-item--desktop" : "",
        item.mobileOnly ? "nav-item--mobile" : "",
      ]
        .filter(Boolean)
        .join(" ");
      return H`
        <a class="${cls}"
           href="${href}" data-route="${item.route}" data-tip="${t(item.label)}"
           aria-label="${navLabel}" ${active ? 'aria-current="page"' : ""}>
          <svg class="icon"><use href="#${item.icon}"/></svg>
          <span class="nav-item__label">${navLabel}</span>
          ${item.badge ? H`<span class="nav-item__badge" data-nav-badge hidden>0</span>` : ""}
        </a>`;
    }).join("")}
    <div class="nav__spacer"></div>
    <div class="nav__storage">
      <div class="nav__storage-title">
        <span>${t("存储空间")}</span>
        <span class="nav__storage-num">${pct}%</span>
      </div>
      <div class="progress"><div class="progress__bar" style="width:${pct}%"></div></div>
      <div class="nav__storage-title" style="margin:8px 0 0">
        <span class="nav__storage-num">${formatBytes(used)}</span>
        <span class="nav__storage-num">${formatBytes(quota)}</span>
      </div>
      <div class="nav__storage-links">
        <a class="nav__storage-link" href="#/tasks">${t("任务中心")}</a>
        ${meta?.quotaRequestEnabled === false ? "" : H`<a class="nav__storage-link" href="#/quota">${t("申请扩容")}</a>`}
      </div>
    </div>`;
}

function applyNavState(collapsed) {
  el("app-body").dataset.nav = collapsed ? "collapsed" : "expanded";
  store.set({ navCollapsed: collapsed });
  el("nav-toggle").title = collapsed ? t("展开导航") : t("折叠导航");
}

/** 只刷新侧栏底部的存储条数字：不重建导航节点，避免节点头像/角标闪一下 */
function paintNavQuota(user) {
  const nav = el("nav");
  if (!nav || !user) return;
  const quota = user.quotaBytes || 0;
  const used = user.usedBytes || 0;
  const pct = quota ? Math.min(100, Math.round((used / quota) * 100)) : 0;
  const nums = nav.querySelectorAll(".nav__storage .nav__storage-num");
  if (nums.length >= 3) {
    nums[0].textContent = `${pct}%`;
    nums[1].textContent = formatBytes(used);
    nums[2].textContent = formatBytes(quota);
  }
  const bar = nav.querySelector(".nav__storage .progress__bar");
  if (bar) bar.style.width = `${pct}%`;
}

let collapseTimer = 0;
function setupNavToggle() {
  el("nav-toggle").addEventListener("click", () => {
    const next = !store.get().navCollapsed;
    applyNavState(next);
    window.clearTimeout(collapseTimer);
    collapseTimer = window.setTimeout(() => {
      api.patch("/api/me/settings", { navCollapsed: next }).catch(() => {});
    }, 400);
  });
}

/* ------------------------------------------------------------------ */
/* 路由                                                               */
/* ------------------------------------------------------------------ */
const PLACEHOLDERS = {
  trash: {
    icon: "i-trash",
    title: "回收站是空的",
    desc: "删除的文件会先进入这里，可还原或彻底删除。",
  },
  admin: {
    icon: "i-shield",
    title: "管理后台",
    desc: "用户管理、配额调整、存储统计与系统设置将在 M7 阶段接入。",
  },
};

function renderPlaceholder(root, { icon, title, desc }) {
  root.innerHTML = H`
    <div class="view-head">
      <div class="view-title"><svg class="icon"><use href="#${icon}"/></svg>${t(title)}</div>
    </div>
    <div class="view-body">
      <div class="empty">
        <div class="empty__art"><svg class="icon"><use href="#${icon}"/></svg></div>
        <div class="empty__title">${t(title)}</div>
        <div class="empty__desc">${t(desc)}</div>
      </div>
    </div>`;
}

/** 路由可以带子段：#/admin/reports、#/settings/mascot —— 视图按需用它定位页签 */
function parseRoute() {
  const raw = location.hash.replace(/^#\/?/, "").split("?")[0];
  const [name, sub = ""] = raw.split("/");
  return TITLES[name] ? { name, sub } : { name: "files", sub: "" };
}

function currentRoute() {
  return parseRoute().name;
}

function route() {
  if (location.hash.startsWith("#/appeal")) {
    showAppeal(null, storedBanTicket());
    return;
  }
  if (location.hash.startsWith("#reset")) {
    showAuth();
    return;
  }
  // 单端口部署下手动进入 #/admin，但当前只有普通云盘会话：切到后台独立登录/交接流程
  if (
    location.hash.startsWith("#/admin") &&
    !ADMIN_EDITION &&
    !NO_ADMIN &&
    !store.get().admin
  ) {
    void bootAdminFlow();
    return;
  }
  const { user } = store.get();
  if (!user) return;
  // 从申诉页手动把地址改回应用内路由时，外壳还是隐藏状态，这里恢复回来
  if (el("shell").hidden) {
    el("shell").hidden = false;
    el("auth-root").hidden = true;
    el("auth-root").innerHTML = "";
    el("mascot").classList.toggle("is-hidden", user.settings?.showMascot === false);
    stopPetals();
    startPetals();
    startBanWatch();
  }
  const name = currentRoute();
  const { sub } = parseRoute();
  store.set({ route: name });

  if (isAdminContext()) {
    // 管理后台只有管理后台和消息中心；其它路由一律拉回 #/admin
    if (name !== "admin" && name !== "notices") {
      location.hash = "#/admin";
      return;
    }
  } else if (name === "admin" && NO_ADMIN) {
    // 分离部署的前台没有后台接口：站长点击入口后走交接跳转到后台端口/域名
    if (isAdminUser(user)) {
      void openAdminFromMenu();
      return;
    }
    location.hash = "#/files";
    return;
  } else if (name === "admin" && !isAdminUser(user)) {
    location.hash = "#/files";
    return;
  }

  const root = el("view-root");
  // 离开上一个视图前先解绑它挂在 window/document 上的监听（files:changed / 键盘等），
  // 否则切到「回收站」「我的文件」后旧监听仍在响应，会串改当前视图。
  disposeFilesView();
  disposeTrashView();
  disposeChatView();
  // 云奈 页把看板娘和对话框搬进了视图里，清空视图之前得先让她搬回右下角
  unmountMascotPage();
  root.innerHTML = "";

  if (name === "files") renderFiles(root, { user });
  else if (name === "shares") renderShares(root, { user });
  else if (name === "quick") renderQuick(root, { user });
  else if (name === "trash") renderTrash(root, { user });
  else if (name === "chat") renderChat(root, { sub });
  else if (name === "friends") renderFriends(root, { tab: sub });
  else if (name === "profile") renderProfile(root, { user, sub });
  else if (name === "mascot") renderMascotPage(root);
  else if (name === "notices") renderNotices(root, { user });
  else if (name === "settings") renderSettings(root, { tab: sub });
  else if (name === "feedback") renderFeedback(root);
  else if (name === "tasks") renderTasks(root);
  else if (name === "quota") renderQuotaRequests(root);
  else if (name === "about") renderAbout(root);
  else if (name === "admin") renderAdmin(root, { tab: sub });
  else renderPlaceholder(root, PLACEHOLDERS.admin);

  document.title = `${t(TITLES[name])} · ${siteTitle()}`;
  // 网盘 ↔ 管理后台页签切换时，铃铛角标要换成对应口径（user / admin）
  syncNoticeScope();
  scheduleMascotGuard();
  document.querySelectorAll(".nav-item").forEach((item) => {
    // 「个人主页」还带 id 子段：看别人的主页时不该亮成自己的
    const on =
      item.dataset.route === "profile"
        ? location.hash === `#/profile/${user.id}`
        : item.dataset.route === name;
    item.classList.toggle("is-active", on);
  });
}

/* ------------------------------------------------------------------ */
/* 主题切换                                                           */
/* ------------------------------------------------------------------ */
function updateThemeIcon() {
  const { user } = store.get();
  const mode = user?.settings?.themeMode ?? 2;
  const resolved = resolveTheme(mode);
  const use = el("theme-toggle").querySelector("use");
  use.setAttribute("href", resolved === "dark" ? "#i-sun" : "#i-moon");
  el("theme-toggle").title = resolved === "dark" ? t("切换到亮色") : t("切换到暗色");
}

function setupThemeToggle() {
  el("theme-toggle").addEventListener("click", () => {
    const resolved = resolveTheme(store.get().user?.settings?.themeMode ?? 2);
    const nextMode = resolved === "dark" ? 0 : 1;
    patchSettingsLocal({ themeMode: nextMode });
    updateThemeIcon();
    patchSettingsEndpoint({ themeMode: nextMode }).catch(() => {});
  });
}

/* ------------------------------------------------------------------ */
/* 用户菜单                                                           */
/* ------------------------------------------------------------------ */
/** 用户菜单里的「安装」入口：只在浏览器给出安装能力时出现 */
function installMenuItems() {
  const state = installState();
  if (state.canInstall) {
    return [
      {
        label: t("安装到桌面"),
        icon: "i-plus",
        onClick: async () => {
          const outcome = await promptInstall();
          if (outcome === "accepted") Toast.success(t("安装完成后会以独立窗口打开"));
        },
      },
    ];
  }
  if (state.iosManual) {
    return [
      {
        label: t("添加到主屏幕…"),
        icon: "i-plus",
        onClick: () =>
          Dialog.alert({
            title: t("添加到主屏幕"),
            message:
              t("在 Safari 底部工具栏点「分享」按钮，选择「添加到主屏幕」，就能像 App 一样全屏打开小云盘。"),
          }),
      },
    ];
  }
  return [];
}

function setupUserMenu() {
  const chip = el("user-chip");
  chip.addEventListener("click", () => {
    const { user } = store.get();
    if (!user) return;
    openMenu({
      anchor: chip,
      align: "end",
      header: {
        name: user.displayName || user.username,
        meta: [
          `@${user.username}`,
          `${formatBytes(user.usedBytes)} / ${formatBytes(user.quotaBytes)}`,
          user.adminMode
            ? user.isSuper
              ? t("超级管理员")
              : t("管理员")
            : user.role === 1
              ? t("管理员")
              : t("普通用户"),
          user.bio ? user.bio.slice(0, 40) : "",
        ]
          .filter(Boolean)
          .join(" · "),
      },
      items: isAdminContext()
        ? [
            { label: t("返回个人云盘"), icon: "i-cloud", onClick: openDriveFromMenu },
            { label: t("消息中心"), icon: "i-bell", onClick: openNotices },
            { label: t("个人设置"), icon: "i-user", onClick: () => (location.hash = "#/admin/personal") },
            ...(user.isSuper
              ? [{ label: t("管理员"), icon: "i-users", onClick: () => (location.hash = "#/admin/admins") }]
              : []),
            { sep: true },
            { label: t("退出登录"), icon: "i-logout", danger: true, onClick: logout },
          ]
        : [
            ...installMenuItems(),
            { label: t("个人主页"), icon: "i-user", onClick: () => (location.hash = `#/profile/${user.id}`) },
            { label: t("消息中心"), icon: "i-bell", onClick: openNotices },
            { label: t("设置"), icon: "i-settings", onClick: () => (location.hash = "#/settings") },
            ...(isAdminUser(user)
              ? [{ label: t("管理后台"), icon: "i-shield", onClick: openAdminFromMenu }]
              : []),
            { sep: true },
            { label: t("退出登录"), icon: "i-logout", danger: true, onClick: logout },
          ],
    });
  });
}

/**
 * 后台端口识别出非管理员会话时退回登录页。
 * 注意**不能**调 /api/auth/logout：同一个 host 上不同端口共用 cookie，
 * 真登出会把用户在主站的登录态一起踢掉。这里只换页面。
 */
function forceLogout() {
  showAuth();
}

async function logout() {
  const ok = await Dialog.confirm({
    title: t("退出登录"),
    message: t("确定要退出当前账号吗？"),
    confirmText: t("退出"),
  });
  if (!ok) return;
  const adminMode = isAdminContext();
  if (adminMode) {
    try {
      await api.post("/api/admin/auth/logout");
    } catch {
      /* 忽略 */
    }
    stopNotifier();
    resetUploads();
    showAdminLoginScreen();
    return;
  }
  try {
    await api.post("/api/auth/logout");
  } catch {
    /* 忽略 */
  }
  stopPetals();
  stopNotifier();
  dropCachedBackground();
  resetUploads();
  showAuth();
}

/* ------------------------------------------------------------------ */
/* 未绑定邮箱提醒（可永久关闭）                                        */
/* ------------------------------------------------------------------ */
const EMAIL_TIP_KEY = "cloudnetp.emailTipDismissed";

function emailTipDismissed() {
  try {
    return localStorage.getItem(EMAIL_TIP_KEY) === "1";
  } catch {
    return false;
  }
}

function updateEmailTip(user) {
  const tip = el("email-tip");
  if (!tip) return;
  tip.hidden = !(user?.needEmail && !emailTipDismissed());
}

function setupEmailTip() {
  const tip = el("email-tip");
  if (!tip) return;
  tip.querySelector("[data-email-go]").addEventListener("click", () => {
    location.hash = "#/settings";
  });
  tip.querySelector("[data-email-dismiss]").addEventListener("click", () => {
    try {
      localStorage.setItem(EMAIL_TIP_KEY, "1");
    } catch {
      /* 隐私模式下写不进去也没关系，本次会话仍然隐藏 */
    }
    tip.hidden = true;
    Toast.info(t("已关闭提醒，需要时可在设置里绑定邮箱"));
  });
}

/* ------------------------------------------------------------------ */
/* 看板娘（Live2D，没有模型时退回云朵 SVG）                            */
/* ------------------------------------------------------------------ */
let mascotTimer = 0;
let bubbleTimer = 0;
let mascotLive = null;

function saySomething() {
  const bubble = el("mascot-bubble");
  if (!bubble) return;
  bubble.textContent = t(MASCOT_LINES[(Math.random() * MASCOT_LINES.length) | 0]);
  bubble.classList.add("is-on");
  window.clearTimeout(bubbleTimer);
  bubbleTimer = window.setTimeout(() => bubble.classList.remove("is-on"), 5200);
}

/**
 * 看板娘遮挡保护：她压住内容区的主按钮 / 表单控件（.btn、输入框、下拉）
 * 时自动收起，挪开后恢复。后台卡片 0.8.2 起铺满整宽、右侧不留白
 * （admin.css「后台卡片铺满内容区」），所以后台默认不显示看板娘
 * （个人设置里可重新打开），前台则靠这条遮挡规则兜底；
 * 0.8.6 之前写在 :root 上的 --admin-mascot-gutter 没有 CSS 消费，已移除。
 */
const MASCOT_GUARD_SELECTOR =
  ".btn, input:not([type='checkbox']):not([type='radio']):not([type='range']), select, textarea, [role='button']";
// 打开模态弹层（文件选择器 / 对话框 / 预览器等）时它盖在页面上层，此时遮挡保护
// 既没必要也容易把底层页面控件误判成「被看板娘挡住」，先暂停，关闭后恢复判定。
const MASCOT_GUARD_MODAL_SELECTOR =
  ".picker-backdrop, .dialog-host.is-open, .viewer.is-open, .share-modal__backdrop, .share-preview-modal__backdrop, .ban-backdrop, .tutorial__backdrop";
let mascotGuardRaf = 0;
let mascotGuardHooked = false;
let mascotGuardObserver = null;

/** 遮挡判定每帧最多跑一次：拖动 / 缩放 / 视图重画都会连发 */
function scheduleMascotGuard() {
  if (mascotGuardRaf) return;
  mascotGuardRaf = window.requestAnimationFrame(() => {
    mascotGuardRaf = 0;
    syncMascotGuard();
  });
}

function syncMascotGuard() {
  const mascot = el("mascot");
  if (!mascot) return;
  if (
    mascot.classList.contains("is-hidden") ||
    mascot.classList.contains("is-embedded") || // 云奈 页里的看板娘站在自己的舞台内
    mascot.classList.contains("is-locked") || // 锁定 = 用户主动要她穿透悬浮，别再收
    window.innerWidth <= 720 // 手机上 CSS 直接 display:none
  ) {
    mascot.classList.remove("is-guarded");
    return;
  }
  if (document.querySelector(MASCOT_GUARD_MODAL_SELECTOR)) {
    mascot.classList.remove("is-guarded");
    return;
  }
  mascot.classList.toggle("is-guarded", mascotCoversControls(mascot));
}

/** 采样看板娘矩形内的点，看底下是不是真的会被挡住的主按钮 / 输入控件 */
function mascotCoversControls(mascot) {
  const rect = mascot.getBoundingClientRect();
  if (!rect.width || !rect.height) return false;
  // 步长封顶 28px：Live2D 看板娘高 320px 时按 height/6 会是 53px，32px 高的
  // 按钮可能正好落在两行采样点之间被漏掉（0.8.7 遮挡检测偶发漏判）。
  const stepX = Math.max(16, Math.min(28, rect.width / 5));
  const stepY = Math.max(16, Math.min(28, rect.height / 6));
  for (let x = rect.left + 6; x <= rect.right - 6; x += stepX) {
    for (let y = rect.top + 6; y <= rect.bottom - 6; y += stepY) {
      // 不能只看 elementsFromPoint 的第一个非看板娘元素：那经常是
      // .view-body / 卡片这类容器，真正被压住的 .btn 在更深的层里。
      // 必须把整栈走完，找到第一个可见、可点的主按钮/输入控件才算遮挡。
      for (const under of document.elementsFromPoint(x, y)) {
        if (under === mascot || mascot.contains(under)) continue;
        const hit = under.closest?.(MASCOT_GUARD_SELECTOR);
        if (!hit || mascot.contains(hit)) continue;
        // 设置页（尤其是外观页）本身就是让用户一边预览一边调设置的：这里不触发
        // 遮挡保护，否则一打开外观页就会因为右侧取色控件重叠而把看板娘整只藏掉。
        if (hit.closest(".settings")) continue;
        const cs = getComputedStyle(hit);
        // hover 才浮现的行内小按钮（tile__more / frow__more）平时是透明的，不算被挡
        if (cs.pointerEvents === "none" || cs.visibility === "hidden" || Number(cs.opacity) < 0.15) continue;
        return true;
      }
    }
  }
  return false;
}

function setupMascot(user) {
  const mascot = el("mascot");
  const enabled = user.settings?.showMascot !== false;
  mascot.classList.toggle("is-hidden", !enabled);
  applyMascotLock();

  if (!mascotLive) {
    mascotLive = initLive2DMascot({
      host: mascot,
      stage: el("mascot-stage"),
      pick: el("mascot-pick"),
      pickLabel: el("mascot-pick-label"),
      onPoke: () => saySomething(),
    });
  }

  bindMascotActions({
    onChat: () => toggleMascotChat(),
    onClose: () => hideMascot(),
  });
  if (!mascotGuardHooked) {
    mascotGuardHooked = true;
    window.addEventListener("pointerup", () => scheduleMascotGuard(), { passive: true });
    // 滚轮 / 滑杆改大小、设置页开关切换都会广播这个事件
    window.addEventListener("mascot:resize", scheduleMascotGuard);
    // 视图重画（打开任务编辑器、扩容表单提交后收起…）后重新判定一次
    if ("MutationObserver" in window) {
      mascotGuardObserver = new MutationObserver(scheduleMascotGuard);
      mascotGuardObserver.observe(document.body, { childList: true, subtree: true });
    }
  }
  scheduleMascotGuard();
  // 先问一次 AI 总开关：关掉时把「对话」按钮收起来（拉不到就按开启处理）
  primeChatConfig();

  mascotLive?.setActive(enabled);
  if (!enabled) return;

  window.clearTimeout(mascotTimer);
  mascotTimer = window.setTimeout(saySomething, 1400);
}

/** 看板娘操作条上的「关闭」：收起并记进用户设置，下次登录也不再冒出来 */
function hideMascot() {
  el("mascot")?.classList.add("is-hidden");
  scheduleMascotGuard();
  const user = store.get().user;
  if (user) {
    patchSettingsLocal({ showMascot: false });
    patchSettingsEndpoint({ showMascot: false }).catch(() => {
      Toast.warn(t("已经收起来了，但同步到服务器失败"));
    });
  }
  Toast.info(t("看板娘已收起，可在「设置 → 装饰」里重新打开"));
}

/* ------------------------------------------------------------------ */
/* 全局事件                                                           */
/* ------------------------------------------------------------------ */
// 语言切换：导航、静态壳、当前视图全部按新语言重画（视图模板里都走 t()/H）
watchI18n(() => {
  applyStatic();
  renderNav();
  // 导航重建后角标节点也换了，重新画一次数字
  if (store.get().user) void refreshNoticeBadge();
  const { user } = store.get();
  if (user) route();
});

window.addEventListener("session:banned", (event) => {
  const detail = event.detail;
  // 还没登录（登录页被拒）时由 auth.js 直接带去申诉页，这里只处理在线用户
  if (!store.get().user) return;
  stopBanWatch();
  if (banNoticeOpen()) return;
  showBanNotice(detail, {
    onAppeal: () => showAppeal(detail, detail?.ticket || ""),
    onLogout: () => void bannedLogout(),
  });
});

// 管理员解封：遮罩自己会撤掉，这里把整页重载成正常状态（会话还在就直接进网盘）
window.addEventListener("ban:lifted", () => {
  stopBanWatch();
  Toast.success(t("账号已解封，正在刷新页面…"));
  window.setTimeout(() => window.location.reload(), 800);
});

window.addEventListener("session:expired", () => {
  if (isAdminContext()) {
    if (store.get().admin || store.get().user) {
      Toast.warn(t("后台登录状态已失效，请重新登录"));
      showAdminLoginScreen();
    }
    return;
  }
  if (store.get().user) {
    Toast.warn(t("登录状态已失效，请重新登录"));
    showAuth();
  }
});

// 文件页改动配额后，刷新导航栏的存储条（只改数字，不重建导航）
window.addEventListener("user:refresh", (event) => {
  const user = event.detail;
  if (!user) return;
  store.set({ user });
  paintUserChip(user);
  updateEmailTip(user);
  paintNavQuota(user);
  void refreshNoticeBadge();
});

window.addEventListener("hashchange", () => {
  if (location.hash.startsWith("#/appeal")) {
    showAppeal(null, storedBanTicket());
    return;
  }
  route();
});
window.addEventListener("resize", () => {
  scheduleMascotGuard();
  const seg = document.querySelector(".segmented__thumb");
  if (seg) {
    const btn = seg.parentElement.querySelector(".segmented__btn.is-active");
    if (btn) {
      seg.style.width = `${btn.offsetWidth}px`;
      seg.style.transform = `translateX(${btn.offsetLeft - 3}px)`;
    }
  }
});

autoLabelSwitches();
setupNavToggle();
setupThemeToggle();
setupUserMenu();
setupEmailTip();
initNoticeBell();
boot();
