/**
 * 封禁申诉页：被ban的人在这里看封禁详情、提交申诉、看审核结果。
 *
 * 不依赖登录态：身份来自登录被拒时下发的票据（query / sessionStorage）
 * 或仍然存在的封禁会话 cookie。两者都没有时提示回去重新登录。
 */
import { api, escapeHtml, formatBytes, ApiError } from "../api.js";
import { H, t } from "../i18n.js";
import { hashFile } from "../sha256.js";
import { Toast } from "../ui/toast.js";
import { absTime, banInfoRows } from "../ui/ban.js";

const TICKET_KEY = "cn:ban-ticket";
const MAX = 1000;
// 申诉页的轮询定时器：重复进入 / 离开页面都要清掉，别越积越多
let pollTimer = null;
// 解封后自动回网盘的延时器：只安排一次，别让轮询反复触发跳转
let returnTimer = null;

/** 封禁状态指纹：只取影响展示的字段，剩余秒数每轮都变、不参与比较 */
function banSig(ban) {
  if (!ban) return "";
  return [ban.active ? 1 : 0, ban.reason || "", ban.banUntil || "", ban.permanent ? 1 : 0].join("|");
}

function appealSig(appeal) {
  if (!appeal) return "";
  return [appeal.id || 0, appeal.status || "", appeal.reply || ""].join("|");
}

export function storedBanTicket() {
  try {
    return sessionStorage.getItem(TICKET_KEY) || "";
  } catch {
    return "";
  }
}

export function rememberBanTicket(ticket) {
  try {
    if (ticket) sessionStorage.setItem(TICKET_KEY, ticket);
  } catch {
    /* 隐私模式下写不了，不影响本次使用 */
  }
}

export function forgetBanTicket() {
  try {
    sessionStorage.removeItem(TICKET_KEY);
  } catch {
    /* 忽略 */
  }
}

const statusText = (status) =>
  status === "approved" ? t("已通过") : status === "rejected" ? t("未通过") : t("审核中");

export function renderAppeal(root, { detail = null, ticket = "", onExit } = {}) {
  let ban = detail?.ban || null;
  let appeal = null;
  let username = detail?.username || "";
  // 票据可能来自参数、登录被拒时的会话存储、或后端下发的 cookie
  let currentTicket = ticket || storedBanTicket();
  // 附件：服务端下发的开关/上限 + 本地已选（含上传中）的条目
  let attachCfg = null;
  let attachments = [];
  let serverStagedLoaded = false;

  root.hidden = false;
  root.innerHTML = H`
    <div class="appeal-stage">
      <div class="appeal-card" data-card>
        <div class="appeal-card__head">
          <span class="appeal-card__logo"><img src="/assets/brand-avatar.png" alt="" width="42" height="42"></span>
          <div>
            <div class="appeal-card__title">${t("你已被管理员封禁")}</div>
            <div class="appeal-card__sub" data-who>${username ? `@${escapeHtml(username)}` : ""}</div>
          </div>
        </div>
        <div data-body>${H`<div class="appeal-loading"><span class="spinner"></span></div>`}</div>
        <div class="appeal-card__foot">
          <button class="btn btn--subtle btn--sm" type="button" data-act="logout">${t("退出登录")}</button>
          <button class="btn btn--subtle btn--sm" type="button" data-act="login">${t("返回登录")}</button>
        </div>
      </div>
    </div>`;

  const body = root.querySelector("[data-body]");
  const who = root.querySelector("[data-who]");
  root.querySelector('[data-act="logout"]').addEventListener("click", () => banLogout(onExit));
  root.querySelector('[data-act="login"]').addEventListener("click", () => onExit?.());

  function paint() {
    if (!ban || ban.active === false) {
      const idle = !appeal;
      body.innerHTML = H`
        <div class="appeal-state is-ok">
          <svg class="icon"><use href="#i-check"/></svg>
          <div>
            <div class="appeal-state__title">${
              idle ? t("当前账号没有被封禁") : t("账号已恢复，可以正常登录了")
            }</div>
            <div class="appeal-state__desc">${
              idle
                ? t("如果你是误点进来的，直接返回登录即可。")
                : appeal?.status === "approved"
                  ? t("管理员已通过了你的申诉。")
                  : t("封禁已经解除。")
            }</div>
          </div>
        </div>
        <button class="btn btn--accent appeal-submit" type="button" data-act="back">${t("返回登录")}</button>`;
      // 直接重载：还有效的会话会回到网盘，没有会话的自然落到登录页
      body.querySelector('[data-act="back"]').addEventListener("click", () => window.location.assign("/"));
      return;
    }

    const pending = appeal?.status === "pending";
    const rejected = appeal?.status === "rejected";
    body.innerHTML = H`
      <div class="ban-info">${banInfoRows(ban)}</div>
      ${
        appeal
          ? H`
        <div class="appeal-history is-${escapeHtml(appeal.status)}">
          <div class="appeal-history__top">
            <span class="appeal-history__tag">${statusText(appeal.status)}</span>
            <span class="appeal-history__time">${escapeHtml(absTime(appeal.createdAt))}</span>
          </div>
          <p class="appeal-history__msg">${escapeHtml(appeal.message)}</p>
          ${
            appeal.reply
              ? H`<p class="appeal-history__reply">${t("管理员回复：{text}", {
                  text: escapeHtml(appeal.reply),
                })}</p>`
              : ""
          }
          ${appealFilesMarkup(appeal.attachments)}
        </div>`
          : ""
      }
      ${
        pending
          ? H`<p class="appeal-note">${t("申诉已提交，管理员审核后会在这里更新结果，也可以稍后刷新查看。")}</p>`
          : H`
        <label class="appeal-field">
          <span class="field__label">${rejected ? t("再次申诉") : t("申诉说明")}</span>
          <textarea data-msg maxlength="${MAX}" rows="5"
            placeholder="${t("说说具体情况，比如你并不知道哪里违规、文件来源是否合法等")}"></textarea>
          <span class="appeal-counter" data-count>0 / ${MAX}</span>
        </label>
        ${attachSectionMarkup()}
        <p class="appeal-note">${t("提交后由管理员在后台审核；审核通过会立即解封，驳回时会附上说明。")}</p>
        <button class="btn btn--accent appeal-submit" type="button" data-act="submit">${t("提交申诉")}</button>
      `}`;

    if (!pending) {
      const msg = body.querySelector("[data-msg]");
      const count = body.querySelector("[data-count]");
      msg.addEventListener("input", () => {
        count.textContent = `${msg.value.length} / ${MAX}`;
      });
      body.querySelector('[data-act="submit"]').addEventListener("click", () => submit(msg));
      bindAttach();
      renderFiles();
    }
  }

  /* ---------------- 申诉附件 ---------------- */

  function attachmentUrl(file) {
    const base = file.url || `/api/appeal/attachment/${file.id}`;
    return currentTicket ? `${base}?ticket=${encodeURIComponent(currentTicket)}` : base;
  }

  /** 已随申诉提交的附件（历史卡片里展示） */
  function appealFilesMarkup(files) {
    if (!files?.length) return "";
    return H`<div class="appeal-files">${files
      .map((file) => {
        const url = attachmentUrl(file);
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
      })
      .join("")}</div>`;
  }

  function pickMarkup() {
    if (!attachCfg?.anyEnabled) return "";
    const icon = { image: "i-image", video: "i-video", file: "i-file" };
    const label = { image: t("添加图片"), video: t("添加视频"), file: t("添加文件") };
    const accept = { image: "image/*", video: "video/*", file: "" };
    return Object.entries(attachCfg.kinds)
      .filter(([, info]) => info.enabled)
      .map(
        ([kind, info]) => H`
        <label class="appeal-pick">
          <input type="file" data-attach-pick="${kind}" ${accept[kind] ? `accept="${accept[kind]}"` : ""} hidden>
          <svg class="icon icon--s"><use href="#${icon[kind]}"/></svg>
          <span>${label[kind]}</span>
          <span class="appeal-pick__cap">${t("≤ {n} MB", { n: info.maxMb })}</span>
        </label>`
      )
      .join("");
  }

  function attachSectionMarkup() {
    if (!attachCfg?.anyEnabled) return "";
    return H`
      <div class="appeal-attach" data-attach>
        <div class="appeal-attach__head">
          <span class="field__label">${t("附件（可选）")}</span>
          <span class="appeal-attach__count" data-attach-count></span>
        </div>
        <div class="appeal-attach__picks">${pickMarkup()}</div>
        <div class="appeal-attach__list" data-attach-list></div>
      </div>`;
  }

  function attachStateText(entry) {
    if (entry.state === "hashing") return t("正在计算校验值 {n}%", { n: entry.progress });
    if (entry.state === "uploading") return t("正在上传 {n}%", { n: entry.progress });
    if (entry.state === "error") return entry.error || t("上传失败");
    return formatBytes(entry.size);
  }

  function filesMarkup() {
    const icon = { image: "i-image", video: "i-video", file: "i-file" };
    return attachments
      .map(
        (entry) => H`
        <div class="appeal-file appeal-file--row" data-attach-row="${entry.key}">
          ${
            entry.preview
              ? H`<img class="appeal-file__img" src="${entry.preview}" alt="">`
              : H`<span class="appeal-file__icon"><svg class="icon icon--s"><use href="#${icon[entry.kind] || "i-file"}"/></svg></span>`
          }
          <span class="appeal-file__main">
            <span class="appeal-file__name">${escapeHtml(entry.name)}</span>
            <span class="appeal-file__meta" data-attach-meta>${attachStateText(entry)}</span>
          </span>
          <button class="btn btn--subtle btn--sm" type="button" data-attach-remove="${entry.key}">${t("移除")}</button>
        </div>`
      )
      .join("");
  }

  function renderFiles() {
    const list = body.querySelector("[data-attach-list]");
    if (!list) return;
    list.innerHTML = filesMarkup();
    const count = body.querySelector("[data-attach-count]");
    if (count && attachCfg) {
      count.textContent = t("已选 {n} / {max} 个", {
        n: attachments.length,
        max: attachCfg.maxCount,
      });
    }
  }

  function refreshEntry(entry) {
    const row = body.querySelector(`[data-attach-row="${entry.key}"]`);
    const meta = row?.querySelector("[data-attach-meta]");
    if (meta) meta.textContent = attachStateText(entry);
  }

  function bindAttach() {
    if (!attachCfg?.anyEnabled) return;
    body.querySelectorAll("[data-attach-pick]").forEach((input) => {
      input.addEventListener("change", () => {
        const kind = input.dataset.attachPick;
        const files = [...(input.files || [])];
        input.value = "";
        addFiles(kind, files);
      });
    });
    body.querySelector("[data-attach-list]")?.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-attach-remove]");
      if (!btn) return;
      const entry = attachments.find((item) => item.key === btn.dataset.attachRemove);
      if (entry) void removeEntry(entry);
    });
  }

  function addFiles(kind, files) {
    const info = attachCfg?.kinds?.[kind];
    if (!info?.enabled) return;
    for (const file of files) {
      if (attachments.length >= attachCfg.maxCount) {
        Toast.warn(t("最多只能添加 {n} 个附件", { n: attachCfg.maxCount }));
        break;
      }
      if (!file.size) {
        Toast.warn(t("空文件不能作为附件"));
        continue;
      }
      if (file.size > info.maxMb * 1024 * 1024) {
        Toast.warn(t("单个附件不能超过 {n} MB", { n: info.maxMb }));
        continue;
      }
      const entry = {
        key: Math.random().toString(36).slice(2),
        name: file.name || t("附件"),
        size: file.size,
        kind,
        state: "hashing",
        progress: 0,
        preview: kind === "image" ? URL.createObjectURL(file) : "",
      };
      attachments.push(entry);
      renderFiles();
      void sendOne(entry, file);
    }
  }

  /** 先算哈希 → 让服务端查黑名单/秒传 → 需要时再传内容 */
  async function sendOne(entry, file) {
    try {
      const sha256 = await hashFile(file, {
        onProgress: (done, total) => {
          entry.progress = total ? Math.round((done / total) * 100) : 0;
          refreshEntry(entry);
        },
      });
      if (entry.removed) return;
      const prep = await api.post("/api/ban/appeal/attachment/prepare", {
        ticket: currentTicket,
        kind: entry.kind,
        name: entry.name,
        size: entry.size,
        sha256,
      });
      if (prep?.duplicated) {
        // 同一个文件选了两次：服务端返回的是已暂存的那条，本地不要多一条同 id 的
        entry.removed = true;
        if (entry.preview) URL.revokeObjectURL(entry.preview);
        attachments = attachments.filter((item) => item !== entry);
        renderFiles();
        Toast.info(t("这个文件已经添加过了"));
        return;
      }
      let attachment = prep?.attachment || null;
      if (!attachment) {
        entry.state = "uploading";
        entry.progress = 0;
        refreshEntry(entry);
        const uploaded = await uploadBytes(entry, file, sha256);
        attachment = uploaded?.attachment || null;
      }
      if (!attachment) throw new Error(t("上传失败"));
      entry.id = attachment.id;
      entry.url = attachment.url;
      entry.state = "ready";
      entry.progress = 100;
      if (entry.removed) {
        // 上传过程中被移除：服务端已经落行，补一次删除
        void api
          .del(
            `/api/ban/appeal/attachment/${attachment.id}?ticket=${encodeURIComponent(currentTicket)}`
          )
          .catch(() => {});
        return;
      }
      renderFiles();
    } catch (err) {
      entry.state = "error";
      entry.error = err?.message || t("上传失败");
      renderFiles();
    }
  }

  /** 裸 body 上传：带进度，文件名走 X-File-Name，避免中文进访问日志 */
  function uploadBytes(entry, file, sha256) {
    return new Promise((resolve, reject) => {
      const query = new URLSearchParams({
        ticket: currentTicket,
        kind: entry.kind,
        size: String(entry.size),
        sha256,
      });
      const xhr = new XMLHttpRequest();
      xhr.open("POST", `/api/ban/appeal/attachment?${query}`);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.setRequestHeader("X-File-Name", encodeURIComponent(entry.name));
      xhr.upload.addEventListener("progress", (event) => {
        if (!event.lengthComputable) return;
        entry.progress = Math.round((event.loaded / (event.total || entry.size)) * 100);
        refreshEntry(entry);
      });
      xhr.addEventListener("load", () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          try {
            resolve(JSON.parse(xhr.responseText));
          } catch {
            reject(new Error(t("上传失败")));
          }
          return;
        }
        let message = t("上传失败（{status}）", { status: xhr.status });
        try {
          const data = JSON.parse(xhr.responseText);
          if (typeof data?.detail === "string") message = data.detail;
        } catch {
          /* 忽略非 JSON 响应 */
        }
        reject(new Error(message));
      });
      xhr.addEventListener("error", () => reject(new Error(t("网络中断，附件没传完"))));
      xhr.addEventListener("abort", () => reject(new Error(t("已取消"))));
      entry.xhr = xhr;
      xhr.send(file);
    });
  }

  async function removeEntry(entry) {
    entry.removed = true;
    entry.xhr?.abort();
    if (entry.id) {
      try {
        await api.del(
          `/api/ban/appeal/attachment/${entry.id}?ticket=${encodeURIComponent(currentTicket)}`
        );
      } catch {
        /* 已提交/已失效也照样从列表里移除 */
      }
    }
    if (entry.preview) URL.revokeObjectURL(entry.preview);
    attachments = attachments.filter((item) => item !== entry);
    renderFiles();
  }

  async function submit(msgEl) {
    const message = msgEl.value.trim();
    if (message.length < 4) {
      Toast.warn(t("再多写几个字吧，方便管理员判断"));
      msgEl.focus();
      return;
    }
    if (attachments.some((entry) => entry.state === "hashing" || entry.state === "uploading")) {
      Toast.warn(t("等附件传完再提交吧"));
      return;
    }
    if (attachments.some((entry) => entry.state === "error")) {
      Toast.warn(t("有附件没传成功，先移除或重新选择"));
      return;
    }
    const btn = body.querySelector('[data-act="submit"]');
    btn.disabled = true;
    btn.textContent = t("正在提交…");
    try {
      const res = await api.post("/api/ban/appeal", {
        message,
        ticket: currentTicket,
        attachmentIds: attachments.filter((entry) => entry.id).map((entry) => entry.id),
      });
      if (res?.unbanned) {
        ban = { ...(ban || {}), active: false };
        Toast.success(t("封禁刚好到期，已经自动解封了"));
        scheduleReturn(true);
      } else {
        appeal = res?.appeal || null;
        // 附件已绑到申诉上，列表改由 appeal.attachments 展示
        attachments = [];
        Toast.success(t("申诉已提交，请等待管理员审核"));
      }
      paint();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        // 别处已经提交过：按待审核展示，别让用户重复点
        await load(true);
        return;
      }
      Toast.error(err.message);
      btn.disabled = false;
      btn.textContent = t("提交申诉");
    }
  }

  async function load(silent = false) {
    try {
      const query = currentTicket ? `?ticket=${encodeURIComponent(currentTicket)}` : "";
      const data = await api.get(`/api/ban/info${query}`);
      const wasBanned = ban?.active === true;
      const beforeBan = banSig(ban);
      const beforeAppeal = appealSig(appeal);
      ban = data.ban || ban;
      appeal = data.appeal || null;
      username = data.username || username;
      attachCfg = data.attach || attachCfg;
      // 服务端暂存附件：只在第一次加载且本地列表为空时接管，
      // 免得 30 秒轮询把正在上传/刚选好的本地条目冲掉
      if (!serverStagedLoaded && Array.isArray(data.staged)) {
        serverStagedLoaded = true;
        if (!attachments.length) {
          attachments = data.staged.map((file) => ({
            key: `s${file.id}`,
            id: file.id,
            name: file.name,
            size: file.size,
            kind: file.kind,
            url: file.url,
            state: "ready",
            progress: 100,
            preview: "",
          }));
        }
      }
      if (username) who.textContent = `@${username}`;
      // 静默轮询只有内容真变了才重画：否则会把正在写的申诉输入框清空
      if (!silent || beforeBan !== banSig(ban) || beforeAppeal !== appealSig(appeal)) paint();
      // 刚才还被封、这次已经放行：说明管理员处理完了，自动回网盘
      if (wasBanned && ban?.active === false) scheduleReturn();
    } catch (err) {
      if (!silent) {
        const expired = err instanceof ApiError && err.status === 401;
        body.innerHTML = H`
          <div class="appeal-state is-warn">
            <svg class="icon"><use href="#i-alert"/></svg>
            <div>
              <div class="appeal-state__title">${
                expired ? t("申诉链接已失效") : t("封禁信息读取失败")
              }</div>
              <div class="appeal-state__desc">${
                expired ? t("请回到登录页重新登录一次，会重新进入申诉页。") : escapeHtml(err.message)
              }</div>
            </div>
          </div>`;
      }
    }
  }

  /** 解封后自动回网盘：会话还有效就直接进应用，失效了自然落到登录页 */
  function scheduleReturn(quiet = false) {
    if (returnTimer) return;
    if (pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    if (!quiet) Toast.success(t("账号已解封，正在返回网盘…"));
    returnTimer = window.setTimeout(() => {
      returnTimer = null;
      window.location.assign("/");
    }, 1200);
  }

  if (ban) paint();
  load();
  // 只要还在封禁中就继续查：审核结果、到期解封、管理员直接放行都从这里发现
  // （没提交申诉时 appeal 是空的，不能只按 pending 判断）
  if (pollTimer) window.clearInterval(pollTimer);
  pollTimer = window.setInterval(() => {
    if (!root.querySelector(".appeal-card")) {
      window.clearInterval(pollTimer);
      pollTimer = null;
      return;
    }
    if (!ban || ban.active !== false) load(true);
  }, 30000);
}

async function banLogout(onExit) {
  try {
    await api.post("/api/ban/logout");
  } catch {
    /* 清不掉也照常回登录页 */
  }
  forgetBanTicket();
  onExit?.();
}

