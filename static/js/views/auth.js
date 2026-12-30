/**
 * 登录 / 注册 / 找回密码
 *
 * 认证相关的判定全部在服务端：
 * - 图形验证码由服务端生成，前端只拿 SVG 和 captchaId
 * - 登录失败 2 次后服务端返回 needCaptcha，前端据此把验证码框露出来
 * - 用户名是否可用、密码强度只是即时反馈，最终以提交时的服务端校验为准
 */
import { api, ApiError, escapeHtml } from "../api.js";
import { H, LANGS, getLang, setLang, t } from "../i18n.js";
import { PASSWORD_MAX, passwordProblem, strengthOf } from "../password.js";
import { renderAnnounce } from "../ui/announce.js";
import { sendCode } from "../ui/email-code.js";
import { bindCaptcha } from "../ui/captcha.js";
import {
  describeError as describeWebauthnError,
  getAssertion,
  supported as webauthnSupported,
} from "../ui/webauthn.js";

// 注意是函数：模块加载时语言还没初始化，模板必须在渲染时现算
// 勾选状态放在模块作用域：登录页切语言会整块重绘，勾过的不该被清掉
let agreeChecked = false;
/** 上一次渲染挂在 window 上的监听收尾器（#auth-root 常驻，innerHTML 清空不会撤监听） */
let authViewAbort = null;

const template = () => H`
  <div class="auth-stage">
    <div class="auth-lang">
      ${LANGS.map(
        (l) =>
          `<button class="auth-lang__btn ${l.id === getLang() ? "is-active" : ""}"
                   type="button" data-auth-lang="${l.id}" title="${l.label}">${l.short}</button>`
      ).join("")}
    </div>
    <div class="auth-art">
      <div class="auth-art__figure">
        <img src="/assets/brand-avatar-256.png" alt="" width="256" height="256" draggable="false">
      </div>
      <span class="auth-art__eyebrow">
        <svg class="icon icon--s"><use href="#i-star"/></svg>
        私有部署 · 文件留在自己手里
      </span>
      <h1 class="auth-art__title">把文件收进<br>属于你的樱花云</h1>
      <p class="auth-art__desc">
        多用户独立空间、分片断点续传、在线预览、分享链接与 WebDAV 挂载，
        全部跑在你自己的一台机器上。没有广告，没有限速。
      </p>
      <div class="auth-art__points">
        <span class="chip chip--accent"><svg class="icon icon--s"><use href="#i-upload"/></svg>断点续传</span>
        <span class="chip"><svg class="icon icon--s"><use href="#i-image"/></svg>在线预览</span>
        <span class="chip"><svg class="icon icon--s"><use href="#i-link"/></svg>分享链接</span>
        <span class="chip"><svg class="icon icon--s"><use href="#i-shield"/></svg>独立空间</span>
      </div>
    </div>

    <div class="auth-card">
      <div class="auth-card__head">
        <div class="auth-card__logo"><img src="/assets/brand-avatar.png" alt="" width="46" height="46"></div>
        <div class="auth-card__title" data-title>欢迎回来</div>
        <div class="auth-card__sub" data-sub>登录后继续管理你的文件</div>
      </div>

      <div class="announce announce--card" data-auth-announce hidden></div>

      <div class="segmented" data-segmented>
        <div class="segmented__thumb" data-thumb></div>
        <button class="segmented__btn is-active" type="button" data-mode="login">登录</button>
        <button class="segmented__btn" type="button" data-mode="register">注册</button>
      </div>

      <form class="auth-form" data-form novalidate>
        <!-- 注册拆成两步：先账号、再密码，卡片不用再拉成一长条 -->
        <div class="auth-step" data-reg-step="1">
          <div class="auth-row">
            <label class="field">
              <span class="field__label" data-account-label>用户名</span>
              <span class="textbox">
                <svg class="icon"><use href="#i-user"/></svg>
                <input name="account" type="text" autocomplete="username" placeholder="用户名" spellcheck="false" maxlength="254">
              </span>
              <span class="field__hint" data-account-hint hidden></span>
            </label>

            <label class="field" data-f-email hidden>
              <span class="field__label">邮箱 <span class="field__opt" data-email-opt>可选</span></span>
              <span class="textbox">
                <svg class="icon"><use href="#i-mail"/></svg>
                <input name="email" type="email" autocomplete="email" placeholder="you@example.com" maxlength="254">
              </span>
            </label>
          </div>

          <div class="field" data-f-emailcode hidden>
            <span class="field__label">邮箱验证码</span>
            <div class="code-row">
              <span class="textbox">
                <svg class="icon"><use href="#i-shield"/></svg>
                <input name="emailcode" type="text" inputmode="numeric" autocomplete="one-time-code"
                       placeholder="6 位数字" maxlength="6" spellcheck="false">
              </span>
              <button class="btn" type="button" data-act="send-code"
                      data-idle-label="发送验证码">发送验证码</button>
            </div>
            <span class="field__hint">验证码发送到上面填的邮箱，注册时需要它证明邮箱是你的</span>
          </div>

          <div class="announce announce--card" data-mail-warn hidden></div>
        </div>

        <div class="auth-step" data-reg-step="2" hidden>
          <div class="auth-row">
            <label class="field" data-f-password>
              <span class="field__label">密码</span>
              <span class="textbox">
                <svg class="icon"><use href="#i-shield"/></svg>
                <input name="password" type="password" autocomplete="current-password" maxlength="${PASSWORD_MAX}" placeholder="至少 8 位">
                <button class="pwd-eye" type="button" data-eye aria-label="显示密码" title="显示密码" aria-pressed="false">
                  <svg class="icon"><use href="#i-eye"/></svg>
                </button>
              </span>
            </label>

            <label class="field" data-f-confirm hidden>
              <span class="field__label">确认密码</span>
              <span class="textbox">
                <svg class="icon"><use href="#i-check"/></svg>
                <input name="confirm" type="password" autocomplete="new-password" placeholder="再输入一次">
                <button class="pwd-eye" type="button" data-eye aria-label="显示密码" title="显示密码" aria-pressed="false">
                  <svg class="icon"><use href="#i-eye"/></svg>
                </button>
              </span>
              <span class="field__error" data-confirm-err hidden></span>
            </label>
          </div>

          <div class="pwd" data-strength hidden>
            <div class="pwd__bar">
              <span class="pwd__cell" data-cell="0"></span>
              <span class="pwd__cell" data-cell="1"></span>
              <span class="pwd__cell" data-cell="2"></span>
              <span class="pwd__cell" data-cell="3"></span>
            </div>
            <span class="pwd__label" data-strength-label>密码强度</span>
            <ul class="pwd__rules">
              <li data-rule="len"><svg class="icon icon--s"><use href="#i-check"/></svg>至少 8 位</li>
              <li data-rule="digit"><svg class="icon icon--s"><use href="#i-check"/></svg>包含数字</li>
              <li data-rule="lower"><svg class="icon icon--s"><use href="#i-check"/></svg>包含小写字母</li>
              <li data-rule="ascii"><svg class="icon icon--s"><use href="#i-check"/></svg>仅英文/数字/符号</li>
            </ul>
          </div>
        </div>

        <div class="field" data-f-captcha hidden>
          <span class="field__label">验证码</span>
          <div class="captcha">
            <span class="textbox">
              <svg class="icon"><use href="#i-shield"/></svg>
              <input name="captcha" type="text" autocomplete="off" placeholder="输入右侧字符" maxlength="8" spellcheck="false">
            </span>
            <button class="captcha__img" type="button" data-captcha-refresh title="点击换一张">
              <img data-captcha-img alt="验证码">
            </button>
          </div>
        </div>

        <div class="auth-agree" data-agree-row>
          <label class="auth-agree__pick">
            <input type="checkbox" data-agree ${agreeChecked ? "checked" : ""}>
            <span class="auth-agree__box"><svg class="icon"><use href="#i-check"/></svg></span>
            <span>${t("已阅读并同意")}</span>
          </label>
          <a class="auth-agree__link" href="/terms" target="_blank" rel="noopener">${t("《用户协议》")}</a>
          <span>${t("和")}</span>
          <a class="auth-agree__link" href="/privacy" target="_blank" rel="noopener">${t("《隐私政策》")}</a>
        </div>

        <div class="auth-form__msg" data-msg></div>
        <button class="btn btn--accent btn--block auth-form__submit" type="submit" data-submit>
          <span>登录</span>
        </button>
        <!-- 已添加通行密钥的账号可以免密登录；没有可发现凭据时会提示先填账号 -->
        <button class="btn btn--subtle btn--block auth-passkey" type="button" data-passkey-login hidden>
          <svg class="icon"><use href="#i-key"/></svg><span>${t("使用通行密钥登录")}</span>
        </button>
        <!-- 第三方登录：只在管理员配好凭据时才渲染内容（见 renderOAuthButtons） -->
        <div class="auth-oauth" data-oauth hidden></div>
        <div class="auth-links" data-links>
          <button class="link-btn" type="button" data-act="reg-back" hidden>上一步</button>
          <button class="link-btn" type="button" data-act="forgot">忘记密码？</button>
        </div>
      </form>

      <form class="auth-form" data-forgot novalidate hidden>
        <div class="auth-card__title auth-card__title--sm">找回密码</div>
        <div class="auth-card__sub" data-fsub>先填账号，我们再告诉你能怎么走</div>

        <label class="field">
          <span class="field__label">用户名 / 邮箱</span>
          <span class="textbox">
            <svg class="icon"><use href="#i-user"/></svg>
            <input name="faccount" type="text" autocomplete="username" placeholder="注册时用的用户名或邮箱" maxlength="254">
          </span>
        </label>

        <label class="field" data-f-femail hidden>
          <span class="field__label">绑定的邮箱</span>
          <span class="textbox">
            <svg class="icon"><use href="#i-mail"/></svg>
            <input name="femail" type="email" autocomplete="email" placeholder="输入注册时绑定的邮箱" maxlength="254">
          </span>
        </label>

        <label class="field" data-f-fcode hidden>
          <span class="field__label">邮箱验证码</span>
          <span class="textbox">
            <svg class="icon"><use href="#i-mail"/></svg>
            <input name="fcode" type="text" inputmode="numeric" autocomplete="one-time-code" placeholder="6 位验证码" maxlength="16">
          </span>
        </label>
        <button class="link-btn" type="button" data-fresend hidden>重新发送</button>
        <button class="link-btn" type="button" data-flink hidden>发送重置链接到邮箱</button>

        <label class="field" data-f-fnew hidden>
          <span class="field__label">新密码</span>
          <span class="textbox">
            <svg class="icon"><use href="#i-shield"/></svg>
            <input name="fnew" type="password" autocomplete="new-password" maxlength="${PASSWORD_MAX}" placeholder="至少 8 位，含数字与小写字母">
            <button class="pwd-eye" type="button" data-eye aria-label="显示密码" title="显示密码" aria-pressed="false">
              <svg class="icon"><use href="#i-eye"/></svg>
            </button>
          </span>
        </label>

        <div class="pwd" data-fstrength hidden>
          <div class="pwd__bar">
            <span class="pwd__cell" data-fcell="0"></span>
            <span class="pwd__cell" data-fcell="1"></span>
            <span class="pwd__cell" data-fcell="2"></span>
            <span class="pwd__cell" data-fcell="3"></span>
          </div>
          <span class="pwd__label" data-fstrength-label>密码强度</span>
          <ul class="pwd__rules">
            <li data-frule="len"><svg class="icon icon--s"><use href="#i-check"/></svg>至少 8 位</li>
            <li data-frule="digit"><svg class="icon icon--s"><use href="#i-check"/></svg>包含数字</li>
            <li data-frule="lower"><svg class="icon icon--s"><use href="#i-check"/></svg>包含小写字母</li>
            <li data-frule="ascii"><svg class="icon icon--s"><use href="#i-check"/></svg>仅英文/数字/符号</li>
          </ul>
        </div>

        <label class="field" data-f-fconfirm hidden>
          <span class="field__label">确认新密码</span>
          <span class="textbox">
            <svg class="icon"><use href="#i-check"/></svg>
            <input name="fconfirm" type="password" autocomplete="new-password" maxlength="${PASSWORD_MAX}" placeholder="再输入一次">
            <button class="pwd-eye" type="button" data-eye aria-label="显示密码" title="显示密码" aria-pressed="false">
              <svg class="icon"><use href="#i-eye"/></svg>
            </button>
          </span>
          <span class="field__error" data-fconfirm-err hidden></span>
        </label>

        <div class="auth-form__msg" data-fmsg></div>
        <button class="btn btn--accent btn--block" type="submit" data-fsubmit><span>下一步</span></button>
        <div class="forgot-help" data-fhelp hidden></div>
        <div class="auth-links">
          <button class="link-btn" type="button" data-act="back-login">返回登录</button>
        </div>
      </form>

      <form class="auth-form" data-tf novalidate hidden>
        <div class="auth-card__title auth-card__title--sm">两步验证</div>
        <div class="auth-card__sub" data-tf-sub>密码已通过，再验证一次就能进入</div>

        <div class="tf-methods" data-tf-methods>
          <button class="btn btn--accent btn--block" type="button" data-tf-passkey>
            <svg class="icon"><use href="#i-shield"/></svg>
            <span>使用通行密钥</span>
          </button>
          <button class="btn btn--subtle btn--block" type="button" data-tf-email>
            用邮箱验证码
          </button>
        </div>

        <div class="tf-email" data-tf-emailbox hidden>
          <div class="field">
            <span class="field__label">邮箱验证码</span>
            <div class="code-row">
              <span class="textbox">
                <svg class="icon"><use href="#i-mail"/></svg>
                <input name="tfcode" type="text" inputmode="numeric" autocomplete="one-time-code"
                       placeholder="6 位数字" maxlength="6" spellcheck="false">
              </span>
              <button class="btn" type="button" data-tf-send
                      data-idle-label="发送验证码">发送验证码</button>
            </div>
            <div class="auth-form__msg" data-tf-code-msg></div>
          </div>
          <button class="btn btn--accent btn--block" type="submit" data-tf-submit>
            <span>验证并登录</span>
          </button>
          <div class="auth-links" data-tf-switch hidden>
            <button class="link-btn" type="button" data-act="tf-back">换一种方式</button>
          </div>
        </div>

        <div class="auth-form__msg" data-tfmsg></div>
        <div class="auth-links">
          <button class="link-btn" type="button" data-act="tf-cancel">返回登录</button>
        </div>
      </form>

      <div class="auth-foot">
        <a class="auth-foot__link" href="/pickup">
          <svg class="icon"><use href="#i-bolt"/></svg>
          <span>${t("有取件码？去取件")}</span>
        </a>
      </div>
    </div>
  </div>
`;

/**
 * 第三方登录按钮。
 *
 * 走的是整页跳转（`/api/auth/oauth/<provider>/start`），不是 fetch：
 * Google / GitHub 的授权页禁止被 iframe 嵌套，X-Frame-Options 会直接拦住。
 * 因此没有回调处理代码——回来时服务端已经发好会话 Cookie，页面重新加载即可。
 *
 * 图标是品牌色实心 logo，跟站内的线性图标不是一套，所以直接内联在这里，
 * 不塞进 index.html 的 sprite（那个 sprite 全是 stroke 风格）。
 */
const BRAND_ICONS = {
  google: `<svg class="auth-oauth__icon" viewBox="0 0 24 24" aria-hidden="true">
      <path fill="#4285F4" d="M23.5 12.27c0-.79-.07-1.54-.2-2.27H12v4.51h6.47a5.53 5.53 0 0 1-2.4 3.58v3h3.86c2.26-2.09 3.57-5.17 3.57-8.82Z"/>
      <path fill="#34A853" d="M12 24c3.24 0 5.95-1.08 7.93-2.91l-3.86-3c-1.08.72-2.45 1.16-4.07 1.16-3.13 0-5.78-2.11-6.73-4.96H1.29v3.09A11.99 11.99 0 0 0 12 24Z"/>
      <path fill="#FBBC05" d="M5.27 14.29a7.2 7.2 0 0 1 0-4.58V6.62H1.29a11.99 11.99 0 0 0 0 10.76l3.98-3.09Z"/>
      <path fill="#EA4335" d="M12 4.75c1.77 0 3.35.61 4.6 1.8l3.42-3.42C17.95 1.19 15.24 0 12 0 7.7 0 3.99 2.47 1.29 6.62l3.98 3.09C6.22 6.86 8.87 4.75 12 4.75Z"/>
    </svg>`,
  github: `<svg class="auth-oauth__icon" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
      <path d="M12 .5a12 12 0 0 0-3.79 23.4c.6.1.82-.26.82-.57v-2.23c-3.34.73-4.04-1.41-4.04-1.41-.55-1.4-1.34-1.77-1.34-1.77-1.09-.75.08-.73.08-.73 1.2.08 1.84 1.24 1.84 1.24 1.07 1.84 2.81 1.31 3.5 1 .11-.78.42-1.31.76-1.61-2.67-.3-5.47-1.34-5.47-5.96 0-1.32.47-2.39 1.24-3.23-.13-.3-.54-1.52.11-3.18 0 0 1.01-.32 3.3 1.23a11.5 11.5 0 0 1 6.01 0c2.29-1.55 3.3-1.23 3.3-1.23.65 1.66.24 2.88.12 3.18.77.84 1.23 1.91 1.23 3.23 0 4.63-2.81 5.65-5.49 5.95.43.37.82 1.1.82 2.22v3.29c0 .31.21.68.83.57A12 12 0 0 0 12 .5Z"/>
    </svg>`,
  microsoft: `<svg class="auth-oauth__icon" viewBox="0 0 24 24" aria-hidden="true">
      <path fill="#F25022" d="M2 2h9.5v9.5H2z"/>
      <path fill="#7FBA00" d="M12.5 2H22v9.5h-9.5z"/>
      <path fill="#00A4EF" d="M2 12.5h9.5V22H2z"/>
      <path fill="#FFB900" d="M12.5 12.5H22V22h-9.5z"/>
    </svg>`,
};

const OAUTH_NAMES = { google: "Google", github: "GitHub", microsoft: "Microsoft" };

/**
 * 按 `meta.oauth`（服务端算好的可用列表）渲染按钮。
 *
 * 后端已经确认「开关打开 + 凭据齐全」才会出现在这个数组里，
 * 前端不再重复判断，避免两边开关不一致时出现「点了才报未配置」。
 * `mode` 是当前页签（login / register）：注册页签下按钮文案换成「注册」，
 * 登录和注册共用同一张卡片，切页签时重渲染一遍即可。
 */
function renderOAuthButtons(box, providers, mode = "login") {
  if (!box) return;
  const list = Array.isArray(providers)
    ? providers.filter((p) => p === "google" || p === "github" || p === "microsoft")
    : [];
  if (!list.length) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }

  // 从分享页点「登录」过来的会带 ?next=，第三方登录也要把人送回原页
  const params = new URLSearchParams(location.search);
  const next = params.get("next") || "/";
  const verbKey = mode === "register" ? "使用 {name} 注册" : "使用 {name} 登录";
  const buttons = list
    .map(
      (p) => `<a class="btn btn--subtle auth-oauth__btn" href="/api/auth/oauth/${p}/start?next=${encodeURIComponent(
        next
      )}" data-oauth-provider="${p}">${BRAND_ICONS[p]}<span>${t(verbKey, {
        name: OAUTH_NAMES[p],
      })}</span></a>`
    )
    .join("");

  box.innerHTML = `<div class="auth-oauth__divider"><span>${t("第三方登录")}</span></div>${buttons}`;
  box.hidden = false;
  // 第三方登录是整页跳转：点按钮时记一笔，回到主站后 app.js 据此补弹
  // 「进入网盘 / 进入管理后台」。绑定流程不经过这个组件，不会误记。
  // 用 sessionStorage（只在本标签页有效），并带时间戳，避免陈旧标记影响下次登录。
  box.onclick = (event) => {
    const link = event.target instanceof Element ? event.target.closest("[data-oauth-provider]") : null;
    if (!link) return;
    try {
      sessionStorage.setItem("cn:oauth-login", String(Date.now()));
    } catch {
      /* 隐身模式禁用 storage 也不影响登录本身 */
    }
  };
}

export function renderAuth(root, { meta = {}, onSuccess, onBanned, adminEdition = false }) {
  // #auth-root 是常驻节点，window 上的监听要随这次渲染一起收尾，别越叠越多
  authViewAbort?.abort();
  authViewAbort = new AbortController();
  const authSignal = authViewAbort.signal;

  root.innerHTML = template();

  // 后台端口只有「登录」一种入口：页签藏起来，标题换成后台文案。
  // 注册、第三方登录都不在这里给——管理员账号得先去主站建好。
  if (adminEdition) {
    const seg = root.querySelector("[data-segmented]");
    if (seg) seg.style.display = "none";
    if (root.querySelector("[data-title]")) root.querySelector("[data-title]").textContent = t("管理后台");
    if (root.querySelector("[data-sub]")) {
      root.querySelector("[data-sub]").textContent = meta.firstUser
        ? t("站点还没有账号，请先到主站注册（第一个账号会自动成为超级管理员）")
        : t("仅限管理员账号登录");
    }
  }

  // 第三方登录按钮：管理员没配凭据时 meta.oauth 是空数组，按钮整块隐藏；
  // 登录/注册共用一个渲染入口，切页签时按 mode 重写文案
  const oauthBox = root.querySelector("[data-oauth]");
  const oauthProviders = adminEdition || !Array.isArray(meta.oauth)
    ? []
    : meta.oauth.filter((p) => p === "google" || p === "github" || p === "microsoft");
  let oauthMode = "login";
  renderOAuthButtons(oauthBox, oauthProviders, oauthMode);

  const el = (sel) => root.querySelector(sel);
  const form = el("[data-form]");
  const forgotForm = el("[data-forgot]");
  const msg = el("[data-msg]");
  const fmsg = el("[data-fmsg]");
  const submit = el("[data-submit]");
  const passkeyBtn = el("[data-passkey-login]");
  // 服务端装了 webauthn + 浏览器处于安全上下文才显示免密入口
  const passkeyReady = Boolean(meta.passkeyReady) && webauthnSupported();
  const segButtons = [...root.querySelectorAll("[data-mode]")];
  const thumb = el("[data-thumb]");
  const titleEl = el("[data-title]");
  const subEl = el("[data-sub]");
  const announceEl = el("[data-auth-announce]");
  // 注册模式字段多，卡片换成「更宽更矮」的排版，靠这两个类切换
  const stageEl = el(".auth-stage");
  const cardEl = el(".auth-card");
  const accountLabel = el("[data-account-label]");
  const accountInput = form.querySelector('[name="account"]');
  const accountHint = el("[data-account-hint]");
  const passwordInput = form.querySelector('[name="password"]');
  const confirmField = el("[data-f-confirm]");
  const emailField = el("[data-f-email]");
  const strengthBox = el("[data-strength]");
  const captchaField = el("[data-f-captcha]");
  const captchaImg = el("[data-captcha-img]");
  const links = el("[data-links]");
  // 注册分两步：1 账号信息 / 2 密码与验证
  const regStep1 = el('[data-reg-step="1"]');
  const regStep2 = el('[data-reg-step="2"]');
  const regBackBtn = el('[data-act="reg-back"]');
  const forgotBtn = el('[data-act="forgot"]');
  const forgotSub = el("[data-fsub]");
  const forgotEmailField = el("[data-f-femail]");
  const forgotCodeField = el("[data-f-fcode]");
  const forgotResend = el("[data-fresend]");
  const forgotLinkBtn = el("[data-flink]");
  const forgotNewField = el("[data-f-fnew]");
  const forgotStrength = el("[data-fstrength]");
  const forgotConfirmField = el("[data-f-fconfirm]");
  const forgotHelp = el("[data-fhelp]");
  const forgotSubmit = el("[data-fsubmit]");
  const agreeRow = el("[data-agree-row]");
  const agreeInput = el("[data-agree]");
  const emailCodeField = el("[data-f-emailcode]");
  const emailCodeInput = form.querySelector('[name="emailcode"]');
  const sendCodeBtn = el('[data-act="send-code"]');
  const mailWarn = el("[data-mail-warn]");
  const emailOpt = el("[data-email-opt]");
  const tfForm = el("[data-tf]");
  const tfMsg = el("[data-tfmsg]");
  const tfEmailBox = el("[data-tf-emailbox]");
  const tfMethodsBox = el("[data-tf-methods]");
  const tfSendBtn = el("[data-tf-send]");
  // 两步验证的提示分两处：选方式那张放方法按钮下面，邮箱面板放验证码框下面。
  // 都写到一个容器里的话，报错会飘到卡片最底部，离正在输入的框老远
  const tfCodeMsg = el("[data-tf-code-msg]");
  const tfSwitchRow = el("[data-tf-switch]");
  const tfSubmit = el("[data-tf-submit]");

  // 邮件服务就绪才强制邮箱验证；「开了但没配完」降级并提醒管理员
  const emailRequired = Boolean(meta.emailCodeRequired);

  // 勾选状态跟着模块变量走，切语言重绘后还在
  agreeInput?.addEventListener("change", () => {
    agreeChecked = Boolean(agreeInput.checked);
    if (agreeChecked) agreeRow?.classList.remove("is-warn");
  });

  root.querySelectorAll("[data-auth-lang]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.dataset.authLang;
      if (!id || id === getLang()) return;
      setLang(id);
      // 登录页没有全局重绘（i18n:change 只重画已登录界面），这里自己来一次
      renderAuth(root, { meta, onSuccess, onBanned, adminEdition });
    });
  });

  renderAnnounce(announceEl, meta.announcement, { card: true });

  let mode = "login";
  // 首次渲染不播切换动画；只有用户真的在登录 / 注册之间来回点时才有方向
  let shownMode = null;
  let regStep = 1;
  let usernameTimer = 0;
  let usernameOk = false;
  const captchaCtrl = bindCaptcha({
    container: el("[data-f-captcha] .captcha"),
    action: "login",
    onError: (message) => showError(message),
  });

  /* ---------- 人机验证（内置图形码 / reCAPTCHA / Turnstile） ---------- */
  async function refreshCaptcha() {
    captchaImg?.removeAttribute("src");
    await captchaCtrl.refresh();
  }

  function showCaptcha(needRefresh = true) {
    if (captchaField.hidden) {
      captchaField.hidden = false;
      if (needRefresh) void refreshCaptcha();
    }
  }

  function hideCaptcha() {
    captchaField.hidden = true;
    captchaCtrl.clear();
  }

  /* ---------- 注册分步：先账号，再密码 ---------- */
  function setRegStep(next) {
    regStep = next === 2 ? 2 : 1;
    const first = regStep === 1;
    const registering = mode === "register";
    // 登录模式账号和密码都在，只有注册才真的拆成两步
    regStep1.hidden = registering && !first;
    regStep2.hidden = registering && first;
    if (regBackBtn) regBackBtn.hidden = first;
    // 注册流程里不提供「忘记密码」：还没账号，点它只会绕回去
    if (forgotBtn) forgotBtn.hidden = registering;
    if (registering) {
      // 图形码只在最后一步出现，第一步就亮出来容易让人以为马上要提交
      if (first) hideCaptcha();
      else showCaptcha();
      subEl.textContent = first
        ? meta.firstUser
          ? t("第 1 步 / 共 2 步 · 首个注册账号会成为超级管理员")
          : t("第 1 步 / 共 2 步 · 账号信息")
        : t("第 2 步 / 共 2 步 · 设置密码");
      submit.querySelector("span").textContent = first ? t("下一步") : t("注册并进入");
    }
    msg.textContent = "";
    msg.classList.remove("is-ok");
  }

  // 只在本地挡明显错的格式，真正的校验仍然在服务端
  const looksLikeEmail = (value) => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value);

  /* ---------- 分段切换 ---------- */
  function layoutThumb() {
    const activeBtn = segButtons.find((b) => b.classList.contains("is-active"));
    if (!activeBtn) return;
    thumb.style.width = `${activeBtn.offsetWidth}px`;
    thumb.style.transform = `translateX(${activeBtn.offsetLeft - 3}px)`;
  }

  /** 登录 / 注册切换：新内容从页签方向滑入（登录在左、注册在右）。 */
  function playModeSwitch(direction) {
    if (!cardEl) return;
    cardEl.classList.remove("auth-mode-in-left", "auth-mode-in-right");
    // 读一次布局，保证连续快速切换时同一个类也能重新触发动画
    void cardEl.offsetWidth;
    cardEl.classList.add(direction > 0 ? "auth-mode-in-right" : "auth-mode-in-left");
  }

  cardEl?.addEventListener("animationend", (event) => {
    if (event.animationName.startsWith("auth-mode-in")) {
      cardEl.classList.remove("auth-mode-in-left", "auth-mode-in-right");
    }
  });

  function setMode(next) {
    const switching = shownMode !== null && shownMode !== next;
    shownMode = next;
    mode = next;
    const registering = next === "register";
    // 第三方按钮跟着页签换文案（登录 / 注册）
    if (oauthProviders.length) {
      oauthMode = next;
      renderOAuthButtons(oauthBox, oauthProviders, oauthMode);
    }
    segButtons.forEach((b) => b.classList.toggle("is-active", b.dataset.mode === next));
    stageEl?.classList.toggle("is-register", registering);
    cardEl?.classList.toggle("is-register", registering);
    confirmField.hidden = !registering;
    emailField.hidden = !registering;
    // 邮箱验证码只在「注册 + 邮件服务就绪」时出现
    if (emailCodeField) emailCodeField.hidden = !(registering && emailRequired);
    if (mailWarn) mailWarn.hidden = !(registering && meta.mailMisconfigured);
    if (emailOpt) {
      emailOpt.textContent = t(emailRequired ? "必填" : "可选");
      emailOpt.classList.toggle("is-required", emailRequired);
    }
    if (mailWarn && meta.mailMisconfigured) {
      mailWarn.textContent = t(
        "管理员已开启邮件服务但尚未配置完成，本次注册暂不校验邮箱；请联系管理员补全配置。"
      );
    }
    accountLabel.textContent = next === "login" ? t("用户名 / 邮箱") : t("用户名");
    accountInput.placeholder =
      next === "login" ? t("用户名或邮箱") : t("至少 4 位，中英文/数字");
    accountInput.autocomplete = next === "login" ? "username" : "username";
    titleEl.textContent = adminEdition
      ? t("管理后台")
      : next === "login"
        ? t("欢迎回来")
        : t("创建你的空间");
    passwordInput.autocomplete = next === "login" ? "current-password" : "new-password";
    strengthBox.hidden = next !== "register";
    if (next === "register") {
      updateStrength();
    } else {
      subEl.textContent = adminEdition
        ? meta.firstUser
          ? t("站点还没有账号，请先到主站注册（第一个账号会自动成为超级管理员）")
          : t("仅限管理员账号登录")
        : t("登录后继续管理你的文件");
      submit.querySelector("span").textContent = t("登录");
      hideCaptcha();
    }
    if (passkeyBtn) {
      passkeyBtn.hidden = next !== "login" || !passkeyReady;
      passkeyBtn.disabled = false;
      passkeyBtn.querySelector("span").textContent = t("使用通行密钥登录");
    }
    // 每次切模式都回到第一步：subEl 与提交按钮文案也在这里统一设置
    setRegStep(1);
    accountHint.hidden = true;
    if (confirmErr) {
      confirmErr.hidden = true;
      confirmInput?.closest(".textbox")?.classList.remove("is-bad");
    }
    msg.textContent = "";
    msg.classList.remove("is-ok");
    layoutThumb();
    window.requestAnimationFrame(layoutThumb);
    if (switching) playModeSwitch(next === "register" ? 1 : -1);
  }

  segButtons.forEach((btn) => btn.addEventListener("click", () => setMode(btn.dataset.mode)));

  regBackBtn?.addEventListener("click", () => {
    setRegStep(1);
    accountInput.focus();
  });

  if (meta.allowRegister === false) {
    const regBtn = segButtons.find((b) => b.dataset.mode === "register");
    if (regBtn) {
      regBtn.disabled = true;
      regBtn.style.opacity = "0.4";
      regBtn.title = t("站点已关闭注册");
    }
  }

  /* ---------- 提示 ---------- */
  function showError(text, target = msg) {
    target.textContent = t(text);
    target.classList.remove("is-ok");
  }

  function showOk(text, target = msg) {
    target.textContent = t(text);
    target.classList.add("is-ok");
  }

  /* ---------- 密码强度 ---------- */
  // 注册与重置共用同一套渲染：结构相同，只有外壳的 data 前缀不同
  function paintStrength(box, value) {
    if (!box) return;
    const { level, label, rules } = strengthOf(value);
    box.dataset.level = String(level);
    const labelEl = box.querySelector(".pwd__label");
    if (labelEl) labelEl.textContent = value ? t("密码强度：{label}", { label }) : t("密码强度");
    box.querySelectorAll(".pwd__cell").forEach((cell, index) => {
      cell.classList.toggle("is-on", index < level);
    });
    box.querySelectorAll(".pwd__rules li").forEach((li) => {
      const key = li.dataset.rule || li.dataset.frule;
      li.classList.toggle("is-ok", Boolean(rules[key]));
    });
  }

  function updateStrength() {
    paintStrength(strengthBox, passwordInput.value);
  }

  function updateForgotStrength() {
    paintStrength(forgotStrength, forgotForm.querySelector('[name="fnew"]').value);
  }

  passwordInput.addEventListener("input", () => {
    if (mode === "register") updateStrength();
  });

  /* ---------- 密码显隐 ---------- */
  // 眼睛按钮就在输入框右侧：按住看明文，再点一次回到掩码
  root.querySelectorAll("[data-eye]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const box = btn.closest(".textbox");
      const input = box?.querySelector("input");
      if (!input) return;
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      btn.classList.toggle("is-on", show);
      btn.setAttribute("aria-pressed", show ? "true" : "false");
      const label = t(show ? "隐藏密码" : "显示密码");
      btn.title = label;
      btn.setAttribute("aria-label", label);
      btn.querySelector("use")?.setAttribute("href", show ? "#i-eye-off" : "#i-eye");
      // 换类型会把光标丢到开头，放回末尾再继续输入
      input.focus({ preventScroll: true });
      const end = input.value.length;
      try {
        input.setSelectionRange(end, end);
      } catch {
        /* 某些输入类型不支持选区，忽略 */
      }
    });
  });

  /* ---------- 确认密码：边输边比对 ---------- */
  const confirmInput = form.querySelector('[name="confirm"]');
  const confirmErr = el("[data-confirm-err]");

  function hintConfirm(input, errEl, first) {
    if (!input || !errEl) return true;
    const box = input.closest(".textbox");
    const again = input.value;
    const mismatch = Boolean(again) && again !== first.value;
    errEl.hidden = !mismatch;
    errEl.textContent = mismatch ? t("两次输入的密码不一致") : "";
    box?.classList.toggle("is-bad", mismatch);
    return !mismatch;
  }

  confirmInput?.addEventListener("input", () => {
    if (mode !== "register") return;
    hintConfirm(confirmInput, confirmErr, passwordInput);
    msg.textContent = "";
    msg.classList.remove("is-ok");
  });

  // 先填确认再回去改密码：主密码一改也要立刻重判，别等提交才发现
  passwordInput.addEventListener("input", () => {
    if (mode !== "register" || !confirmInput?.value) return;
    hintConfirm(confirmInput, confirmErr, passwordInput);
  });

  // 重置密码第 3 步：输入新密码时实时给强度与规则勾选，并清掉上一次的报错
  function clearForgotMsg() {
    if (!fmsg.textContent) return;
    fmsg.textContent = "";
    fmsg.classList.remove("is-ok");
  }

  forgotForm.querySelector('[name="fnew"]').addEventListener("input", () => {
    if (forgotStep !== 3) return;
    updateForgotStrength();
    clearForgotMsg();
  });

  const fNewInput = forgotForm.querySelector('[name="fnew"]');
  const fConfirmInput = forgotForm.querySelector('[name="fconfirm"]');
  const fConfirmErr = el("[data-fconfirm-err]");

  fConfirmInput.addEventListener("input", () => {
    if (forgotStep !== 3) return;
    clearForgotMsg();
    hintConfirm(fConfirmInput, fConfirmErr, fNewInput);
  });

  // 改了新密码也要重判确认框
  fNewInput.addEventListener("input", () => {
    if (forgotStep !== 3 || !fConfirmInput.value) return;
    hintConfirm(fConfirmInput, fConfirmErr, fNewInput);
  });

  /* ---------- 用户名可用性 ---------- */
  function setAccountHint(text, state) {
    accountHint.hidden = !text;
    accountHint.textContent = text ? t(text) : "";
    accountHint.dataset.state = state || "";
  }

  accountInput.addEventListener("input", () => {
    if (mode !== "register") return;
    window.clearTimeout(usernameTimer);
    const name = accountInput.value.trim();
    usernameOk = false;
    if (!name) {
      setAccountHint("", "");
      return;
    }
    if (name.length < 4) {
      setAccountHint("用户名至少 4 个字符", "bad");
      return;
    }
    setAccountHint("检查中…", "wait");
    usernameTimer = window.setTimeout(async () => {
      try {
        const data = await api.get(`/api/auth/check-username?username=${encodeURIComponent(name)}`);
        if (accountInput.value.trim() !== name) return;
        usernameOk = Boolean(data.available);
        setAccountHint(data.available ? "这个用户名可以用" : data.reason, data.available ? "ok" : "bad");
      } catch {
        setAccountHint("", "");
      }
    }, 420);
  });

  /* ---------- 注册：发送邮箱验证码 ---------- */
  sendCodeBtn?.addEventListener("click", async () => {
    const email = form.querySelector('[name="email"]').value.trim();
    if (!email) {
      showError("请先填写邮箱");
      form.querySelector('[name="email"]')?.focus();
      return;
    }
    try {
      await sendCode({
        url: "/api/auth/email/code",
        scene: "register",
        body: { target: email },
        button: sendCodeBtn,
      });
      showOk("验证码已发送，请查收邮件");
      emailCodeInput?.focus();
    } catch (err) {
      showError(err instanceof ApiError ? err.message : "发送失败，请稍后再试");
    }
  });

  /* ---------- 两步验证（登录第二步）---------- */
  let tfTicket = "";
  let tfMethods = [];

  function tfShowMessage(text, ok = false) {
    // 邮箱面板已经展开时，提示贴到验证码框下面；否则留在方法按钮下面
    const inEmail = !tfEmailBox.hidden;
    const target = inEmail ? tfCodeMsg : tfMsg;
    const idle = inEmail ? tfMsg : tfCodeMsg;
    if (idle) {
      idle.textContent = "";
      idle.classList.remove("is-ok");
    }
    if (!target) return;
    target.textContent = text ? t(text) : "";
    target.classList.toggle("is-ok", Boolean(text) && ok);
  }

  function tfReset() {
    tfTicket = "";
    tfMethods = [];
    tfForm.hidden = true;
    tfEmailBox.hidden = true;
    tfMethodsBox.hidden = false;
    tfSwitchRow.hidden = true;
    tfForm.querySelector('[name="tfcode"]').value = "";
    tfMsg.textContent = "";
    tfMsg.classList.remove("is-ok");
    form.hidden = false;
    el("[data-segmented]").hidden = false;
    links.hidden = false;
  }

  function tfEnterEmail() {
    tfMethodsBox.hidden = true;
    tfEmailBox.hidden = false;
    // 只有一种因子时没有「换一种方式」可换，露出来只会让人点了又回来
    tfSwitchRow.hidden = tfMethods.length <= 1;
    tfSendCode();
  }

  async function tfSendCode() {
    try {
      const res = await sendCode({
        url: "/api/auth/2fa/email",
        body: { ticket: tfTicket },
        button: tfSendBtn,
      });
      // 成功也走同一个提示位：之前「已发送到 xx」和「请查收邮件」两句话
      // 分别落在输入框下与卡片底部，看起来像重复报了两遍
      tfShowMessage(
        res?.maskedEmail
          ? t("验证码已发送到 {email}", { email: res.maskedEmail })
          : "验证码已发送，请查收邮件",
        true
      );
      tfForm.querySelector('[name="tfcode"]')?.focus();
    } catch (err) {
      tfShowMessage(err instanceof ApiError ? err.message : "发送失败，请稍后再试");
    }
  }

  function enterTwoFactor(payload) {
    tfTicket = payload.ticket || "";
    tfMethods = payload.methods || [];
    form.hidden = true;
    el("[data-segmented]").hidden = true;
    links.hidden = true;
    tfForm.hidden = false;
    tfMethodsBox.hidden = false;
    tfEmailBox.hidden = true;
    const passkeyBtn = el("[data-tf-passkey]");
    const emailBtn = el("[data-tf-email]");
    if (passkeyBtn) passkeyBtn.hidden = !tfMethods.includes("passkey");
    if (emailBtn) emailBtn.hidden = !tfMethods.includes("email");
    // 只有一种方式时别让用户多点一次
    if (!tfMethods.includes("passkey") && tfMethods.includes("email")) tfEnterEmail();
  }

  el('[data-act="tf-cancel"]')?.addEventListener("click", () => {
    tfReset();
    passwordInput.value = "";
    passwordInput.focus();
  });
  el('[data-act="tf-back"]')?.addEventListener("click", () => {
    tfEmailBox.hidden = true;
    tfMethodsBox.hidden = false;
    tfShowMessage("");
  });
  el("[data-tf-email]")?.addEventListener("click", () => tfEnterEmail());
  tfSendBtn?.addEventListener("click", () => tfSendCode());

  el("[data-tf-passkey]")?.addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    if (!webauthnSupported()) {
      tfShowMessage("当前页面无法使用通行密钥（需要 HTTPS 访问），请改用邮箱验证码");
      return;
    }
    if (btn.dataset.busy === "1") return;
    btn.dataset.busy = "1";
    tfShowMessage("");
    try {
      const { options, nonce } = await api.post("/api/auth/2fa/passkey/options", {
        ticket: tfTicket,
      });
      const credential = await getAssertion(options);
      const data = await api.post("/api/auth/2fa/passkey/verify", {
        ticket: tfTicket,
        nonce,
        credential,
      });
      onSuccess?.(data.user);
    } catch (err) {
      if (err instanceof ApiError) tfShowMessage(err.message);
      else tfShowMessage(describeWebauthnError(err));
    } finally {
      btn.dataset.busy = "0";
    }
  });

  tfForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (tfSubmit.dataset.busy === "1") return;
    const code = tfForm.querySelector('[name="tfcode"]').value.trim();
    if (!code) {
      tfShowMessage("请输入邮箱验证码");
      return;
    }
    tfSubmit.dataset.busy = "1";
    tfSubmit.disabled = true;
    try {
      const data = await api.post("/api/auth/2fa/email/verify", { ticket: tfTicket, code });
      onSuccess?.(data.user);
    } catch (err) {
      tfShowMessage(err instanceof ApiError ? err.message : "验证失败，请稍后再试");
    } finally {
      tfSubmit.dataset.busy = "0";
      tfSubmit.disabled = false;
    }
  });

  /* ---------- 免密通行密钥登录 ---------- */
  passkeyBtn?.addEventListener("click", async () => {
    if (!passkeyReady || mode !== "login") return;
    const account = accountInput.value.trim();
    const label = passkeyBtn.querySelector("span");
    const original = label.textContent;
    passkeyBtn.disabled = true;
    label.textContent = t("正在等待通行密钥…");
    msg.textContent = "";
    msg.classList.remove("is-ok");
    try {
      // 不向接口要账号的凭据列表（防枚举/防泄露）；由设备上的可发现凭据自己挑，
      // 填写的账号在验签通过后由服务端核对归属
      const start = await api.post(
        "/api/auth/passkey/options",
        account ? { username: account } : {}
      );
      let assertion;
      try {
        assertion = await getAssertion(start.options);
      } catch (err) {
        if (!account) {
          throw new Error(t("没有找到可用通行密钥；请先输入账号，或改用密码登录"));
        }
        throw err;
      }
      const data = await api.post("/api/auth/passkey/verify", {
        nonce: start.nonce,
        credential: assertion,
        username: account,
      });
      // 开了两步验证：通行密钥验完还只算第一步，继续走邮箱验证码
      if (data?.twoFactor?.required) {
        enterTwoFactor(data.twoFactor);
        return;
      }
      onSuccess?.(data.user);
    } catch (err) {
      if (err instanceof ApiError) showError(err.message);
      else showError(describeWebauthnError(err));
    } finally {
      passkeyBtn.disabled = false;
      label.textContent = original;
    }
  });

  /* ---------- 提交：登录 / 注册 ---------- */
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.dataset.busy === "1") return;

    const account = accountInput.value.trim();
    const password = passwordInput.value;
    const confirm = form.querySelector('[name="confirm"]').value;
    const email = form.querySelector('[name="email"]').value.trim();
    const emailCode = emailCodeInput?.value.trim() || "";

    if (mode === "login") {
      if (!account) return showError("请输入用户名或邮箱");
      if (!password) return showError("请输入密码");
    } else if (regStep === 1) {
      // 第一步只校验账号与邮箱：密码还没填，别在这里拦
      if (!account) return showError("请输入用户名");
      if (account.length < 4) return showError("用户名至少 4 个字符");
      if (usernameOk === false && accountHint.dataset.state === "bad") {
        return showError(accountHint.textContent || "这个用户名不能用");
      }
      // 邮件服务就绪时邮箱和验证码都是硬要求，服务端还会再校验一次
      if (emailRequired) {
        if (!email) return showError("请填写邮箱");
        if (!looksLikeEmail(email)) return showError("邮箱格式不正确");
        if (!emailCode) return showError("请填写邮箱验证码");
      } else if (email && !looksLikeEmail(email)) {
        return showError("邮箱格式不正确");
      }
      msg.textContent = "";
      msg.classList.remove("is-ok");
      setRegStep(2);
      passwordInput.focus();
      return;
    } else {
      if (!password) return showError("请输入密码");
      const pwdIssue = passwordProblem(password);
      if (pwdIssue) return showError(pwdIssue);
      if (password !== confirm) {
        hintConfirm(confirmInput, confirmErr, passwordInput);
        confirmInput?.focus();
        return showError("两次输入的密码不一致");
      }
    }

    // 登录与注册都要先同意协议；未勾选时把勾选行抖一下，比只飘一行字更容易看见
    if (!agreeInput?.checked) {
      if (agreeRow) {
        agreeRow.classList.remove("is-warn");
        void agreeRow.offsetWidth; // 强制重排，让动画能重放
        agreeRow.classList.add("is-warn");
      }
      agreeInput?.focus();
      return showError("请先阅读并同意《用户协议》和《隐私政策》");
    }

    // 人机验证在真正提交前再取一次 payload：reCAPTCHA v3 需要现取 token，
    // 内置图形码则从输入框读当前值。登录页只有服务端要求时才显示验证码框。
    let capPayload = { captchaId: "", captcha: "", captchaToken: "" };
    if (!captchaField.hidden) {
      capPayload = await captchaCtrl.getPayload(mode === "register" ? "register" : "login");
      const missing = captchaCtrl.missingMessage(capPayload);
      if (missing) return showError(missing);
    }

    submit.dataset.busy = "1";
    submit.disabled = true;
    const original = submit.innerHTML;
    submit.innerHTML = H`<span class="spinner" style="width:15px;height:15px;border-width:2px"></span>`;
    msg.textContent = "";
    msg.classList.remove("is-ok");

    const restore = () => {
      submit.innerHTML = original;
      submit.disabled = false;
      submit.dataset.busy = "0";
    };

    try {
      if (mode === "login") {
        const data = await api.post("/api/auth/login", {
          username: account,
          password,
          captchaId: capPayload.captchaId,
          captcha: capPayload.captcha,
          captchaToken: capPayload.captchaToken,
        });
        restore();
        // 两步验证：会话还没建立，先拿票据走第二步
        if (data?.twoFactor?.required) {
          passwordInput.value = "";
          enterTwoFactor(data.twoFactor);
          return;
        }
        onSuccess?.(data.user, data.firstAdmin);
      } else {
        const data = await api.post("/api/auth/register", {
          username: account,
          password,
          email: email || null,
          emailCode,
          captchaId: capPayload.captchaId,
          captcha: capPayload.captcha,
          captchaToken: capPayload.captchaToken,
          // 服务端也会校验：前端只是提前拦一次，接口不允许绕过
          agree: true,
        });
        restore();
        onSuccess?.(data.user, data.firstAdmin);
      }
    } catch (err) {
      restore();
      const apiErr = err instanceof ApiError ? err : null;
      // 账号被封：不当作普通登录失败，直接带去申诉页（服务端已下发票据）
      if (mode === "login" && apiErr?.status === 403 && apiErr.payload?.detail?.code === "banned") {
        onBanned?.(apiErr.payload.detail);
        return;
      }
      // 邮箱码是第一步填的：过期或错了就退回第一步，别让人卡在第二步干瞪眼
      if (mode === "register" && regStep === 2 && emailRequired) {
        const text = apiErr?.message || "";
        if (text.includes("请重新获取") || text.includes("还可尝试")) {
          setRegStep(1);
          emailCodeInput?.focus();
        }
      }
      const captchaVisible = !captchaField.hidden;
      if (
        (mode === "register" && regStep === 2) ||
        apiErr?.payload?.needCaptcha ||
        captchaVisible
      ) {
        // 一张码只能试一次：失败后立刻换新或重置组件，避免拿作废凭据重试
        if (captchaField.hidden) showCaptcha();
        else void captchaCtrl.reset();
      } else if (mode === "login" || regStep === 1) {
        hideCaptcha();
      }
      showError(apiErr ? apiErr.message : "操作失败，请稍后再试");
    }
  });

  /* ---------- 找回密码 ---------- */
  // 管理员联系方式是可选的：没配就只给一句指引，别把「请联系管理员」重复说两遍
  const contactLine = [];
  if (meta.contactEmail) contactLine.push(`邮箱 ${escapeHtml(meta.contactEmail)}`);
  if (meta.contactQq) contactLine.push(`QQ ${escapeHtml(meta.contactQq)}`);
  const contactHtml = contactLine.length
    ? `<p>${t("也可以直接联系站点管理员：")}<strong>${contactLine.join(" · ")}</strong></p>`
    : "";

  let forgotStep = 1;
  let resetToken = "";
  let forgotAccount = "";
  let forgotCodeSent = false;
  let resendTimer = 0;
  let resendLeft = 0;

  function stopResend() {
    window.clearInterval(resendTimer);
    resendTimer = 0;
    resendLeft = 0;
    if (forgotResend) {
      forgotResend.disabled = false;
      forgotResend.textContent = t("重新发送");
    }
  }

  function startResend(seconds) {
    stopResend();
    resendLeft = Math.max(1, Number(seconds) || 60);
    const tick = () => {
      if (resendLeft <= 0) {
        stopResend();
        return;
      }
      forgotResend.disabled = true;
      forgotResend.textContent = t("重新发送（{s} 秒）", { s: resendLeft });
      resendLeft -= 1;
    };
    tick();
    resendTimer = window.setInterval(tick, 1000);
  }

  function setForgotStep(step) {
    forgotStep = step;
    const onNew = step === 3;
    forgotNewField.hidden = !onNew;
    forgotStrength.hidden = !onNew;
    forgotConfirmField.hidden = !onNew;
    forgotEmailField.hidden = step !== 2;
    const showCode = step === 2 && forgotCodeSent;
    forgotCodeField.hidden = !showCode;
    forgotResend.hidden = !showCode;
    forgotLinkBtn.hidden = step !== 2;
    const labels = ["下一步", "验证并继续", "重置密码"];
    forgotSubmit.querySelector("span").textContent = labels[step - 1];
  }

  function openForgot() {
    form.hidden = true;
    el("[data-segmented]").hidden = true;
    el("[data-links]").hidden = true;
    forgotForm.hidden = false;
    links.hidden = true;
    titleEl.textContent = t("找回密码");
    subEl.textContent = t("两种方式：邮箱验证码，或邮件重置链接");
    fmsg.textContent = "";
    fmsg.classList.remove("is-ok");
    forgotHelp.hidden = true;
    forgotCodeSent = false;
    stopResend();
    forgotForm.querySelector('[name="faccount"]').value = accountInput.value.trim();
    // 重置密码的输入不留上一次的残留
    ["femail", "fcode", "fnew", "fconfirm"].forEach((name) => {
      const input = forgotForm.querySelector(`[name="${name}"]`);
      if (input) input.value = "";
    });
    paintStrength(forgotStrength, "");
    setForgotStep(1);
    forgotForm.querySelector('[name="faccount"]').focus();
  }

  function openResetLink(token) {
    // 邮件里的重置链接：#reset?token=... → 直接进入「设置新密码」步骤
    form.hidden = true;
    el("[data-segmented]").hidden = true;
    el("[data-links]").hidden = true;
    forgotForm.hidden = false;
    links.hidden = true;
    titleEl.textContent = t("重置密码");
    subEl.textContent = t("通过邮件链接重置密码");
    fmsg.textContent = "";
    fmsg.classList.remove("is-ok");
    forgotHelp.hidden = true;
    forgotCodeSent = false;
    stopResend();
    resetToken = token;
    ["femail", "fcode", "fnew", "fconfirm"].forEach((name) => {
      const input = forgotForm.querySelector(`[name="${name}"]`);
      if (input) input.value = "";
    });
    paintStrength(forgotStrength, "");
    setForgotStep(3);
    forgotForm.querySelector('[name="fnew"]').focus();
  }

  function backToLogin() {
    forgotForm.hidden = true;
    form.hidden = false;
    el("[data-segmented]").hidden = false;
    links.hidden = false;
    setMode(mode);
    resetToken = "";
    forgotCodeSent = false;
    stopResend();
    ["femail", "fcode", "fnew", "fconfirm"].forEach((name) => {
      const input = forgotForm.querySelector(`[name="${name}"]`);
      if (input) input.value = "";
    });
    paintStrength(forgotStrength, "");
    setForgotStep(1);
  }

  el('[data-act="forgot"]').addEventListener("click", openForgot);
  el('[data-act="back-login"]').addEventListener("click", backToLogin);
  forgotLinkBtn.addEventListener("click", async () => {
    const email = forgotForm.querySelector('[name="femail"]').value.trim();
    if (!email) {
      showError("请输入绑定的邮箱", fmsg);
      return;
    }
    if (forgotLinkBtn.disabled) return;
    forgotLinkBtn.disabled = true;
    try {
      const data = await api.post("/api/auth/forgot/link", {
        account: forgotAccount,
        email,
      });
      showOk(
        t("重置链接已发送到 {email}，请查收（15 分钟内有效）", {
          email: data.maskedEmail || email,
        }),
        fmsg
      );
      forgotHelpBox("没收到邮件的话注意看一下垃圾箱；链接点开后可以直接设置新密码。");
    } catch (err) {
      showError(err instanceof ApiError ? err.message : "发送失败，请稍后再试", fmsg);
    } finally {
      forgotLinkBtn.disabled = false;
    }
  });

  // 邮件里的 #reset?token=... 链接：直接进入设置新密码
  const resetHash = location.hash.startsWith("#reset") ? location.hash : "";
  if (resetHash.includes("?")) {
    const token = new URLSearchParams(resetHash.split("?")[1] || "").get("token") || "";
    if (token) openResetLink(token);
  }

  function forgotHelpBox(text) {
    forgotHelp.hidden = false;
    forgotHelp.innerHTML = H`<p>${t(text)}</p>${contactHtml}`;
  }

  forgotResend.addEventListener("click", async () => {
    if (!forgotCodeSent) return;
    const email = forgotForm.querySelector('[name="femail"]').value.trim();
    if (!email) {
      showError("请输入绑定的邮箱", fmsg);
      return;
    }
    forgotResend.disabled = true;
    try {
      const data = await api.post("/api/auth/forgot/email", { account: forgotAccount, email });
      showOk(t("验证码已重新发送"), fmsg);
      startResend(data.retryAfter || 60);
    } catch (err) {
      showError(err instanceof ApiError ? err.message : "发送失败，请稍后再试", fmsg);
      const wait = err?.payload?.detail?.retryAfter;
      if (wait) startResend(wait);
      else forgotResend.disabled = false;
    }
  });

  forgotForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (forgotSubmit.dataset.busy === "1") return;

    const account = forgotForm.querySelector('[name="faccount"]').value.trim();
    const email = forgotForm.querySelector('[name="femail"]').value.trim();
    const code = forgotForm.querySelector('[name="fcode"]').value.trim();
    const newPassword = forgotForm.querySelector('[name="fnew"]').value;
    const confirmNew = forgotForm.querySelector('[name="fconfirm"]').value;

    forgotSubmit.dataset.busy = "1";
    forgotSubmit.disabled = true;
    const original = forgotSubmit.innerHTML;
    forgotSubmit.innerHTML = H`<span class="spinner" style="width:15px;height:15px;border-width:2px"></span>`;

    try {
      if (forgotStep === 1) {
        if (!account) throw new ApiError("请输入用户名或邮箱", 0);
        const data = await api.post("/api/auth/forgot/start", { account });
        forgotAccount = account;

        if (!data.found) {
          showError("这个账号不存在", fmsg);
          forgotHelpBox("确认一下用户名有没有输错。");
          return;
        }
        if (!data.hasEmail) {
          showError("该账号还没有绑定邮箱，无法自助重置。", fmsg);
          forgotHelpBox("请把用户名和注册时间发给站点管理员，核验身份后由管理员帮你重置密码。");
          return;
        }
        forgotSub.textContent = t("账号 {account} 已绑定邮箱 {email}，请补全邮箱完成验证", {
          account,
          email: data.maskedEmail || "",
        });
        setForgotStep(2);
        fmsg.textContent = "";
        forgotHelp.hidden = true;
        forgotForm.querySelector('[name="femail"]').focus();
      } else if (forgotStep === 2) {
        if (!email) throw new ApiError("请输入绑定的邮箱", 0);
        if (!forgotCodeSent) {
          // 第一次提交只发码：邮箱对上不等于本人，得收到验证码才能换令牌
          const sent = await api.post("/api/auth/forgot/email", { account: forgotAccount, email });
          forgotCodeSent = true;
          forgotSub.textContent = t("验证码已发送到 {email}，请查收", {
            email: sent.maskedEmail || "",
          });
          setForgotStep(2);
          showOk(t("验证码已发送"), fmsg);
          forgotHelpBox("没收到邮件的话，注意看一下垃圾箱；也可以稍后点「重新发送」。");
          startResend(sent.retryAfter || 60);
          forgotForm.querySelector('[name="fcode"]').focus();
          return;
        }
        if (!code) throw new ApiError("请输入邮箱验证码", 0);
        const data = await api.post("/api/auth/forgot/email", { account: forgotAccount, email, code });
        resetToken = data.token;
        forgotSub.textContent = t("邮箱验证通过，设置一个新密码即可");
        setForgotStep(3);
        fmsg.textContent = "";
        forgotHelp.hidden = true;
        forgotForm.querySelector('[name="fnew"]').focus();
      } else {
        // 重置密码与注册用同一套规则；前端先挡一次，后端仍会再校验
        const pwdIssue = passwordProblem(newPassword);
        if (pwdIssue) throw new ApiError(pwdIssue, 0);
        if (newPassword !== confirmNew) throw new ApiError("两次输入的新密码不一致", 0);
        const data = await api.post("/api/auth/reset", { token: resetToken, password: newPassword });
        backToLogin();
        if (location.hash.startsWith("#reset")) {
          history.replaceState(null, "", location.pathname + location.search);
        }
        showOk(t("@{name} 的密码已重置，请用新密码登录。", { name: data.username }));
        accountInput.value = data.username;
      }
    } catch (err) {
      showError(err instanceof ApiError ? err.message : "操作失败，请稍后再试", fmsg);
    } finally {
      forgotSubmit.innerHTML = original;
      // 步骤可能在 try 里已经推进，original 是上一步的快照：
      // 这里按当前步骤重新写一遍文案，否则会退回「验证并继续」甚至「下一步」
      const labelEl = forgotSubmit.querySelector("span");
      if (labelEl) {
        labelEl.textContent = t(["下一步", "验证并继续", "重置密码"][forgotStep - 1]);
      }
      forgotSubmit.disabled = false;
      forgotSubmit.dataset.busy = "0";
    }
  });

  // 分享页右上角的「注册」会带 ?mode=register 过来，直接落在注册页签
  const startMode = new URLSearchParams(location.search).get("mode") === "register" ? "register" : "login";
  setMode(startMode);
  window.addEventListener("resize", layoutThumb, { passive: true, signal: authSignal });
  window.requestAnimationFrame(() => {
    layoutThumb();
    accountInput.focus();
  });
}
