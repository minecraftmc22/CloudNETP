/**
 * 管理后台独立入口：管理员登录 / 首次创建站长 / 旧版升级适配。
 *
 * 后台账号与普通用户账号彻底分离：这里只调用 /api/admin/auth/* 与
 * /api/admin/migration/*，不依赖普通用户的 /api/auth/login 会话。
 */
import { api, escapeHtml } from "../api.js";
import { H, t } from "../i18n.js";
import { PASSWORD_MAX, passwordProblem } from "../password.js";
import { Toast } from "../ui/toast.js";

function shell(title, subtitle, body) {
  return H`
    <div class="auth-stage auth-stage--single admin-access">
      <div class="auth-card admin-access__card">
        <div class="auth-card__head">
          <div class="auth-card__logo"><img src="/assets/brand-avatar.png" alt="" width="46" height="46"></div>
          <div class="auth-card__title">${title}</div>
          <div class="auth-card__sub">${subtitle}</div>
        </div>
        ${body}
      </div>
    </div>`;
}

function bindPasswordEyes(root) {
  root.querySelectorAll("[data-eye]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const input = btn.closest(".textbox")?.querySelector("input");
      if (!input) return;
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      btn.classList.toggle("is-on", show);
      btn.setAttribute("aria-pressed", show ? "true" : "false");
      btn.querySelector("use")?.setAttribute("href", show ? "#i-eye-off" : "#i-eye");
    });
  });
}

function passwordField(name, label, autocomplete = "new-password") {
  return H`
    <label class="field">
      <span class="field__label">${label}</span>
      <span class="textbox">
        <svg class="icon"><use href="#i-shield"/></svg>
        <input name="${name}" type="password" autocomplete="${autocomplete}"
               maxlength="${PASSWORD_MAX}" placeholder="${t("至少 8 位，包含数字与小写字母")}">
        <button class="pwd-eye" type="button" data-eye aria-label="${t("显示密码")}" title="${t("显示密码")}" aria-pressed="false">
          <svg class="icon"><use href="#i-eye"/></svg>
        </button>
      </span>
    </label>`;
}

/* ------------------------------------------------------------------ */
/* 管理员登录                                                          */
/* ------------------------------------------------------------------ */
export function renderAdminLogin(root, { onSuccess, onMigration } = {}) {
  root.innerHTML = shell(
    t("管理员登录"),
    t("管理后台使用独立管理员账号，与普通云盘账号分开"),
    H`
      <form class="auth-form" data-form novalidate>
        <label class="field">
          <span class="field__label">${t("管理员用户名")}</span>
          <span class="textbox">
            <svg class="icon"><use href="#i-user"/></svg>
            <input name="username" type="text" autocomplete="username" maxlength="32" spellcheck="false"
                   placeholder="${t("管理员用户名")}">
          </span>
        </label>
        <label class="field">
          <span class="field__label">${t("密码")}</span>
          <span class="textbox">
            <svg class="icon"><use href="#i-shield"/></svg>
            <input name="password" type="password" autocomplete="current-password" maxlength="${PASSWORD_MAX}"
                   placeholder="${t("密码")}">
            <button class="pwd-eye" type="button" data-eye aria-label="${t("显示密码")}" title="${t("显示密码")}" aria-pressed="false">
              <svg class="icon"><use href="#i-eye"/></svg>
            </button>
          </span>
        </label>
        <div class="auth-form__msg" data-msg></div>
        <button class="btn btn--accent btn--block auth-form__submit" type="submit" data-submit>
          <span>${t("登录管理后台")}</span>
        </button>
      </form>`
  );
  bindPasswordEyes(root);
  const form = root.querySelector("[data-form]");
  const msg = root.querySelector("[data-msg]");
  const submit = root.querySelector("[data-submit]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const username = form.username.value.trim();
    const password = form.password.value;
    if (!username || !password) {
      msg.textContent = t("请输入管理员用户名和密码");
      return;
    }
    submit.disabled = true;
    msg.textContent = "";
    try {
      const data = await api.post("/api/admin/auth/login", { username, password });
      if (data?.migrationRequired) {
        onMigration?.();
        return;
      }
      onSuccess?.(data);
    } catch (err) {
      msg.textContent = err?.message || t("登录失败，请稍后重试");
    } finally {
      submit.disabled = false;
    }
  });
}

/* ------------------------------------------------------------------ */
/* 全新安装：创建首位站长                                              */
/* ------------------------------------------------------------------ */
export function renderAdminSetup(root, { onSuccess, onLogin } = {}) {
  root.innerHTML = shell(
    t("创建站长账号"),
    t("首次启用管理后台：请设置独立的超级管理员账号（与普通云盘账号无关）"),
    H`
      <form class="auth-form" data-form novalidate>
        <label class="field">
          <span class="field__label">${t("管理员用户名")}</span>
          <span class="textbox">
            <svg class="icon"><use href="#i-user"/></svg>
            <input name="username" type="text" autocomplete="username" maxlength="32" spellcheck="false"
                   placeholder="${t("4-32 位，中英文/数字/下划线/点/连字符")}">
          </span>
        </label>
        <label class="field">
          <span class="field__label">${t("初始化令牌")}</span>
          <span class="textbox">
            <svg class="icon"><use href="#i-key"/></svg>
            <input name="bootstrapToken" type="text" autocomplete="off" spellcheck="false" maxlength="256"
                   placeholder="${t("首次启动时在服务器日志或 storage/.admin_bootstrap_token 查看")}">
          </span>
          <span class="muted" style="font-size:12px">${t("也可在 .env 设置 ADMIN_BOOTSTRAP_TOKEN 自定义；创建完成后令牌失效")}</span>
        </label>
        ${passwordField("password", t("密码"))}
        ${passwordField("confirm", t("确认密码"))}
        <div class="auth-form__msg" data-msg></div>
        <button class="btn btn--accent btn--block auth-form__submit" type="submit" data-submit>
          <span>${t("创建并进入管理后台")}</span>
        </button>
        <div class="admin-access__links">
          <button class="link-btn" type="button" data-act="to-login">${t("已有管理员账号？去登录")}</button>
        </div>
      </form>`
  );
  bindPasswordEyes(root);
  const form = root.querySelector("[data-form]");
  const msg = root.querySelector("[data-msg]");
  const submit = root.querySelector("[data-submit]");
  root.querySelector('[data-act="to-login"]').addEventListener("click", () => onLogin?.());
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const username = form.username.value.trim();
    const bootstrapToken = form.bootstrapToken.value.trim();
    const password = form.password.value;
    const confirm = form.confirm.value;
    const problem = passwordProblem(password);
    if (username.length < 4) {
      msg.textContent = t("用户名至少 4 个字符");
      return;
    }
    if (!bootstrapToken) {
      msg.textContent = t("请填写初始化令牌");
      return;
    }
    if (problem) {
      msg.textContent = problem;
      return;
    }
    if (password !== confirm) {
      msg.textContent = t("两次输入的密码不一致");
      return;
    }
    submit.disabled = true;
    msg.textContent = t("正在创建站长账号…");
    try {
      await api.post("/api/admin/migration/complete", {
        bootstrapToken,
        newAdmin: { username, password },
      });
      try {
        const data = await api.post("/api/admin/auth/login", { username, password });
        msg.textContent = "";
        onSuccess?.(data);
      } catch {
        Toast.success(t("站长账号已创建，请登录"));
        onLogin?.();
      }
    } catch (err) {
      msg.textContent = err?.message || t("创建失败，请稍后重试");
    } finally {
      submit.disabled = false;
    }
  });
}

/* ------------------------------------------------------------------ */
/* 旧版升级适配                                                        */
/* ------------------------------------------------------------------ */
export function renderAdminMigration(root, { onSuccess, onLogin } = {}) {
  const state = {
    step: "loading",
    candidates: [],
    decisions: {},
    message: "",
    busy: false,
  };

  function paint() {
    if (state.step === "login") return paintLogin();
    if (state.step === "loading") {
      root.innerHTML = shell(t("新版适配"), t("正在检查旧版管理员数据…"), H`<div class="admin-loading"><span class="spinner"></span></div>`);
      return;
    }
    if (state.step === "done") return paintDone();
    return paintCandidates();
  }

  function paintLogin() {
    root.innerHTML = shell(
      t("新版适配"),
      t("请先用旧版站长账号验证身份；只有旧版站长可以完成本次适配"),
      H`
        <form class="auth-form" data-form novalidate>
          <label class="field">
            <span class="field__label">${t("旧版站长用户名 / 邮箱")}</span>
            <span class="textbox">
              <svg class="icon"><use href="#i-user"/></svg>
              <input name="username" type="text" autocomplete="username" maxlength="254" spellcheck="false"
                     placeholder="${t("旧版站长用户名或邮箱")}">
            </span>
          </label>
          <label class="field">
            <span class="field__label">${t("旧版站长密码")}</span>
            <span class="textbox">
              <svg class="icon"><use href="#i-shield"/></svg>
              <input name="password" type="password" autocomplete="current-password" maxlength="${PASSWORD_MAX}"
                     placeholder="${t("密码")}">
              <button class="pwd-eye" type="button" data-eye aria-label="${t("显示密码")}" title="${t("显示密码")}" aria-pressed="false">
                <svg class="icon"><use href="#i-eye"/></svg>
              </button>
            </span>
          </label>
          <div class="auth-form__msg" data-msg></div>
          <button class="btn btn--accent btn--block auth-form__submit" type="submit" data-submit>
            <span>${t("验证并开始适配")}</span>
          </button>
        </form>`
    );
    bindPasswordEyes(root);
    const form = root.querySelector("[data-form]");
    const msg = root.querySelector("[data-msg]");
    const submit = root.querySelector("[data-submit]");
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const username = form.username.value.trim();
      const password = form.password.value;
      if (!username || !password) {
        msg.textContent = t("请输入旧版站长账号和密码");
        return;
      }
      submit.disabled = true;
      msg.textContent = "";
      try {
        await api.post("/api/admin/migration/login", { username, password });
        await loadCandidates();
      } catch (err) {
        msg.textContent = err?.message || t("验证失败，请稍后重试");
      } finally {
        submit.disabled = false;
      }
    });
  }

  function ensureDecision(cand) {
    if (!state.decisions[cand.sourceUserId]) {
      state.decisions[cand.sourceUserId] = {
        decision: cand.defaultDecision === "super" ? "super" : "admin",
        password: "",
        confirm: "",
      };
    }
    return state.decisions[cand.sourceUserId];
  }

  function paintCandidates() {
    const rows = state.candidates
      .map((cand) => {
        const d = ensureDecision(cand);
        const kept = d.decision !== "drop";
        return H`
          <div class="admin-candidate" data-candidate="${cand.sourceUserId}">
            <div class="admin-candidate__head">
              <div class="admin-candidate__who">
                <b>${escapeHtml(cand.displayName || cand.username)}</b>
                <span class="admin-user__meta">@${escapeHtml(cand.username)} · #${cand.sourceUserId}</span>
              </div>
              <span class="admin-badge ${cand.legacyIsSuper ? "is-super" : "is-ok"}">
                ${cand.legacyIsSuper ? t("旧版超级管理员") : t("旧版管理员")}
              </span>
            </div>
            <div class="admin-candidate__grid">
              <label class="field">
                <span class="field__label">${t("保留方式")}</span>
                <span class="selectbox">
                  <select data-decision>
                    <option value="super" ${d.decision === "super" ? "selected" : ""}>${t("保留为超级管理员")}</option>
                    <option value="admin" ${d.decision === "admin" ? "selected" : ""}>${t("保留为普通管理员")}</option>
                    <option value="drop" ${d.decision === "drop" ? "selected" : ""}>${t("不保留后台身份（仍保留普通用户）")}</option>
                  </select>
                  <svg class="icon icon--s"><use href="#i-chevron-down"/></svg>
                </span>
              </label>
              <div class="admin-candidate__passwords" ${kept ? "" : "hidden"}>
                <label class="field">
                  <span class="field__label">${t("设置独立后台密码")}</span>
                  <span class="textbox">
                    <input data-password type="password" autocomplete="new-password" maxlength="${PASSWORD_MAX}"
                           value="${escapeHtml(d.password)}" placeholder="${t("至少 8 位，包含数字与小写字母")}">
                  </span>
                </label>
                <label class="field">
                  <span class="field__label">${t("确认密码")}</span>
                  <span class="textbox">
                    <input data-confirm type="password" autocomplete="new-password" maxlength="${PASSWORD_MAX}"
                           value="${escapeHtml(d.confirm)}" placeholder="${t("再输入一次")}">
                  </span>
                </label>
              </div>
            </div>
          </div>`;
      })
      .join("");

    root.innerHTML = H`
      <div class="auth-stage auth-stage--single admin-access admin-access--wide">
        <div class="auth-card admin-access__card">
          <div class="auth-card__head">
            <div class="auth-card__logo"><img src="/assets/brand-avatar.png" alt="" width="46" height="46"></div>
            <div class="auth-card__title">${t("新版适配")}</div>
            <div class="auth-card__sub">${t(
              "管理后台已与普通用户账号分离。请确认保留哪些旧版管理员账号及其后台角色，并为保留账号设置独立的后台密码。"
            )}</div>
          </div>
          <div class="admin-access__notice">
            <svg class="icon icon--s"><use href="#i-shield"/></svg>
            <span>${t(
              "开始前会自动备份旧数据；未保留的旧管理员只保留普通用户身份和网盘文件，不再拥有后台权限。至少需要保留一名启用的超级管理员。"
            )}</span>
          </div>
          <div class="admin-access__bulk">
            <button class="btn btn--subtle" type="button" data-act="keep-defaults">${t("一键保留当前管理状态")}</button>
            <span class="admin-count">${t("共 {n} 个旧版管理员", { n: state.candidates.length })}</span>
          </div>
          <div class="admin-candidates" data-candidates>${rows}</div>
          <div class="auth-form__msg" data-msg>${escapeHtml(state.message || "")}</div>
          <button class="btn btn--accent btn--block" type="button" data-act="submit" ${state.busy ? "disabled" : ""}>
            ${state.busy ? t("正在处理…") : t("开始适配并保留所选账号")}
          </button>
        </div>
      </div>`;

    const cards = [...root.querySelectorAll("[data-candidate]")];
    cards.forEach((card) => {
      const sid = Number(card.dataset.candidate);
      const cand = state.candidates.find((c) => c.sourceUserId === sid);
      const d = ensureDecision(cand);
      const select = card.querySelector("[data-decision]");
      const passwords = card.querySelector(".admin-candidate__passwords");
      select.addEventListener("change", () => {
        d.decision = select.value;
        passwords.hidden = d.decision === "drop";
      });
      card.querySelector("[data-password]").addEventListener("input", (event) => {
        d.password = event.target.value;
      });
      card.querySelector("[data-confirm]").addEventListener("input", (event) => {
        d.confirm = event.target.value;
      });
    });
    root.querySelector('[data-act="keep-defaults"]').addEventListener("click", () => {
      state.candidates.forEach((cand) => {
        ensureDecision(cand).decision = cand.defaultDecision === "super" ? "super" : "admin";
      });
      paintCandidates();
      Toast.info(t("已按旧版角色恢复默认选择，请继续为保留的账号设置新密码"));
    });
    root.querySelector('[data-act="submit"]').addEventListener("click", () => void submit());
  }

  function paintDone() {
    root.innerHTML = shell(
      t("新版适配已完成"),
      t("旧版管理员账号已迁移到独立的后台账号体系"),
      H`<div class="admin-access__done">
          <p>${t("请使用新设置的管理员用户名和密码登录管理后台。")}</p>
          <button class="btn btn--accent btn--block" type="button" data-act="login">${t("前往管理员登录")}</button>
        </div>`
    );
    root.querySelector('[data-act="login"]').addEventListener("click", () => onLogin?.());
  }

  async function submit() {
    if (state.busy) return;
    const msg = root.querySelector("[data-msg]");
    const submitBtn = root.querySelector('[data-act="submit"]');
    const decisions = [];
    let superCount = 0;
    for (const cand of state.candidates) {
      const d = ensureDecision(cand);
      if (d.decision === "super") superCount += 1;
      if (d.decision !== "drop") {
        if (!d.password) {
          msg.textContent = t("{name} 必须设置独立后台密码", { name: cand.username });
          return;
        }
        const problem = passwordProblem(d.password);
        if (problem) {
          msg.textContent = `${cand.username}：${problem}`;
          return;
        }
        if (d.password !== d.confirm) {
          msg.textContent = t("{name} 两次输入的密码不一致", { name: cand.username });
          return;
        }
      }
      decisions.push({
        sourceUserId: cand.sourceUserId,
        decision: d.decision,
        password: d.decision === "drop" ? "" : d.password,
      });
    }
    if (superCount < 1) {
      msg.textContent = t("至少需要保留一个旧管理员并设为超级管理员");
      return;
    }
    state.busy = true;
    if (submitBtn) submitBtn.disabled = true;
    msg.textContent = t("正在备份旧数据，请稍候…");
    try {
      await api.post("/api/admin/migration/backup", {});
      msg.textContent = t("正在完成迁移，请稍候…");
      await api.post("/api/admin/migration/complete", { decisions });
      // 尝试用刚设置的超级管理员账号直接登录
      const superCand = state.candidates.find(
        (c) => state.decisions[c.sourceUserId]?.decision === "super"
      );
      const superPassword = superCand ? state.decisions[superCand.sourceUserId].password : "";
      if (superCand && superPassword) {
        try {
          const ctx = await api.post("/api/admin/auth/login", {
            username: superCand.username,
            password: superPassword,
          });
          if (ctx && !ctx.migrationRequired) {
            onSuccess?.(ctx);
            return;
          }
        } catch {
          /* 自动登录失败就引导去登录页 */
        }
      }
      state.step = "done";
      paint();
    } catch (err) {
      state.message = err?.message || t("适配失败，请稍后重试");
      msg.textContent = state.message;
    } finally {
      state.busy = false;
      if (submitBtn) submitBtn.disabled = false;
    }
  }

  async function loadCandidates() {
    state.step = "loading";
    paint();
    try {
      const data = await api.get("/api/admin/migration/candidates");
      if (data.setupRequired) {
        onLogin?.();
        return;
      }
      state.candidates = data.candidates || [];
      state.decisions = {};
      state.candidates.forEach(ensureDecision);
      state.step = "form";
      paint();
    } catch (err) {
      if (err?.status === 401 || err?.status === 403) {
        state.step = "login";
        paint();
        return;
      }
      state.step = "login";
      paint();
      Toast.error(err?.message || t("读取旧版管理员列表失败"));
    }
  }

  loadCandidates();
}
