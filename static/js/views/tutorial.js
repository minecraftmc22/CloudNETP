/**
 * 新手教程：沉浸式引导（0.6.23 改版）。
 *
 * - 居中卡（欢迎 / 收尾）：渐变头图 + 大图标 + 功能预告 + 进度条；
 * - 聚光灯步骤：高亮真实界面入口/按钮，周围压暗、说明卡带「功能要点 + 小技巧」；
 *   点高亮位置 = 真实操作照常发生（导航 / 打开文件选择器 / 聚焦输入框），
 *   随后自动进入下一步；
 * - 实战步骤：上传文件、聊天发消息——让新用户真的动手做一遍；
 * - 全程可跳过（右上角 / Esc），看完或跳过都记 tutorialDone=true；
 * - 新用户首次登录自动弹，老用户（NULL）不弹，设置 → 账号可重看。
 */
import { api } from "../api.js";
import { H, t } from "../i18n.js";
import { store } from "../store.js";

/** 高亮圈比目标元素外扩多少 px */
const PAD = 8;

/** 教程步骤（写成函数：模块级 const 存 H 模板会在 import 时求值，翻译拿不到） */
function steps() {
  return [
    {
      center: true,
      icon: "i-cloud",
      eyebrow: t("欢迎来到 CloudNETP"),
      title: t("你的云盘，一站搞定"),
      body: t("存文件、分享链接、和好友互传聊天，都在这一个站里。接下来带你把主要功能亲手点一遍——大约 1 分钟。"),
      chips: [
        { icon: "i-folder", label: t("网盘") },
        { icon: "i-bolt", label: t("快传") },
        { icon: "i-chat", label: t("聊天") },
      ],
      cta: t("开始体验"),
    },
    {
      route: "files",
      icon: "i-folder",
      title: t("我的文件"),
      body: t("你的网盘主页，所有文件都从这里出发。"),
      bullets: [
        t("上传文件、新建文件夹，支持拖拽上传"),
        t("右键菜单：预览、下载、分享、复制、移动"),
        t("选中多项可批量操作，回收站可恢复"),
      ],
      tip: t("小技巧：按住 Shift 点选，可以一次选中连续多个文件。"),
    },
    {
      selector: '#view-root [data-act="upload"]',
      icon: "i-upload",
      title: t("动手试试：上传一个文件"),
      body: t("点高亮的「上传」按钮，从电脑里挑一个文件试试——这就是把文件存进云盘的方式。"),
      bullets: [
        t("支持一次选中多个文件"),
        t("上传后可在列表里直接预览"),
      ],
      tip: t("选完文件后弹窗会自动关闭；临时不想传也可以取消，不影响教程。"),
      advanceOn: "click",
    },
    {
      route: "quick",
      icon: "i-bolt",
      title: t("快传"),
      body: t("把文件直接推给站内好友，对方点一下就收进网盘。"),
      bullets: [
        t("无需分享链接，站内直达"),
        t("可设置自动接收，对方在线即到"),
      ],
      tip: t("小技巧：在「设置 → 快传」里可以指定接收文件的默认文件夹。"),
    },
    {
      route: "chat",
      icon: "i-chat",
      title: t("聊天"),
      body: t("和好友单聊、建群聊，表情、图片、文件都能发。"),
      bullets: [
        t("支持 @ 成员、引用回复、消息撤回"),
        t("对方不用刷新就能实时看到"),
      ],
      tip: t("小技巧：Enter 发送，Shift+Enter 换行；聊天里发的文件会存进网盘。"),
    },
    {
      selector: ".chat-compose__input textarea[data-input]",
      icon: "i-send",
      title: t("动手试试：发一条消息"),
      body: t("在高亮的输入框里打一句话，按 Enter 发出去——消息会立刻出现在对话里。"),
      bullets: [
        t("没有好友？先去「好友」页添加一个吧"),
        t("也可以点旁边的表情按钮，发个表情包"),
      ],
      tip: t("这一步可跳过：没有会话时输入框不会显示，教程会自动继续。"),
      optional: true,
      advanceOn: "key",
    },
    {
      route: "settings",
      icon: "i-settings",
      title: t("设置"),
      body: t("所有个性化选项都在这里。"),
      bullets: [
        t("主题外观、看板娘、消息提醒"),
        t("账号安全、存储配额、第三方登录"),
      ],
      tip: t("本教程随时可以在「设置 → 账号 → 新手教程」重看。"),
    },
    {
      selector: "#mascot",
      icon: "i-spark",
      title: t("云奈"),
      body: t("右下角的小家伙可以拖动、滚轮缩放，位置会记住。"),
      bullets: [
        t("点一下有惊喜，设置里还能给她接上大模型陪聊"),
      ],
      tip: t("拖动到屏幕任意角落，下次打开还在那里。"),
      optional: true,
    },
    {
      center: true,
      icon: "i-spark",
      eyebrow: t("全部完成"),
      title: t("一切就绪！"),
      body: t("主要功能就是这些，祝你用得愉快。随时可以从「设置 → 账号 → 新手教程」重看。"),
      chips: [
        { icon: "i-check", label: t("已了解") },
      ],
      cta: t("开始使用"),
    },
  ];
}

let active = null; // 当前浮层根节点：保证同一时间只有一个教程

/** 找当前步骤要照亮的真实元素：导航项 / 任意选择器；隐藏元素视为不存在 */
function targetEl(step) {
  let el = null;
  if (step.selector) el = document.querySelector(step.selector);
  else if (step.route) el = document.querySelector(`.nav-item[data-route="${step.route}"]`);
  if (!el) return null;
  if (el.closest("[hidden]") || el.classList.contains("is-hidden")) return null;
  const r = el.getBoundingClientRect();
  if (!r.width || !r.height) return null; // 隐藏/占位元素不照亮
  return el;
}

/** 打开教程；看完/跳过后回调 done（已把 tutorialDone 记到服务端与本地 store） */
export function showTutorial({ onDone } = {}) {
  if (active) return;
  const root = document.createElement("div");
  root.className = "tutorial";
  const list = steps();
  let index = 0;
  let currentTarget = null; // 当前聚光灯照着的元素

  /** 说明卡（聚光灯步骤） */
  const tipMarkup = (step) => H`
    <div class="tutorial__tip-accent"></div>
    <div class="tutorial__tip-head">
      <span class="tutorial__tip-icon"><svg class="icon"><use href="#${step.icon}"/></svg></span>
      <div>
        <div class="tutorial__tip-kicker">${t("第 {n} / {total} 步", { n: index + 1, total: list.length })}</div>
        <h3 class="tutorial__tip-title">${step.title}</h3>
      </div>
    </div>
    <p class="tutorial__tip-body">${step.body}</p>
    <ul class="tutorial__bullets">
      ${step.bullets.map((line) => H`<li><svg class="icon"><use href="#i-check"/></svg><span>${line}</span></li>`).join("")}
    </ul>
    ${step.tip ? H`<div class="tutorial__tip-note"><svg class="icon"><use href="#i-spark"/></svg><span>${step.tip}</span></div>` : ""}
    <div class="tutorial__hint">
      <svg class="icon"><use href="#i-cursor"/></svg>${t("点击高亮位置继续")}
    </div>
    <div class="tutorial__progress"><span style="width:${((index + 1) / list.length) * 100}%"></span></div>`;

  /** 聚光灯形态：四条遮罩围出高亮洞 + 高亮圈 + 跟随的说明卡 */
  const paintSpotlight = (step, target) => {
    root.innerHTML = H`
      <div class="tutorial__mask" data-tut-mask="top"></div>
      <div class="tutorial__mask" data-tut-mask="bottom"></div>
      <div class="tutorial__mask" data-tut-mask="left"></div>
      <div class="tutorial__mask" data-tut-mask="right"></div>
      <div class="tutorial__ring"></div>
      <aside class="tutorial__tip" role="dialog" aria-label="${t("新手教程")}">
        ${tipMarkup(step)}
      </aside>
      <button class="btn btn--subtle tutorial__skip" type="button" data-tut-skip>${t("跳过教程")}</button>`;

    const ring = root.querySelector(".tutorial__ring");
    const masks = {
      top: root.querySelector('[data-tut-mask="top"]'),
      bottom: root.querySelector('[data-tut-mask="bottom"]'),
      left: root.querySelector('[data-tut-mask="left"]'),
      right: root.querySelector('[data-tut-mask="right"]'),
    };
    const tip = root.querySelector(".tutorial__tip");

    const place = () => {
      if (!currentTarget || !currentTarget.isConnected) return;
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const r = currentTarget.getBoundingClientRect();
      const x0 = Math.max(0, r.left - PAD);
      const y0 = Math.max(0, r.top - PAD);
      const x1 = Math.min(vw, r.right + PAD);
      const y1 = Math.min(vh, r.bottom + PAD);
      const set = (el, left, top, width, height) =>
        Object.assign(el.style, {
          left: `${left}px`,
          top: `${top}px`,
          width: `${width}px`,
          height: `${height}px`,
        });
      set(masks.top, 0, 0, vw, y0);
      set(masks.bottom, 0, y1, vw, vh - y1);
      set(masks.left, 0, y0, x0, y1 - y0);
      set(masks.right, x1, y0, vw - x1, y1 - y0);
      Object.assign(ring.style, {
        left: `${x0}px`,
        top: `${y0}px`,
        width: `${x1 - x0}px`,
        height: `${y1 - y0}px`,
      });
      // 候选位择优：右侧 → 左侧 → 上方 → 下方 → 兜底贴边
      const tw = tip.offsetWidth;
      const th = tip.offsetHeight;
      const M = 12;
      const fits = (tx, ty) =>
        tx >= M &&
        ty >= M &&
        tx + tw <= vw - M &&
        ty + th <= vh - M &&
        !(tx < x1 && tx + tw > x0 && ty < y1 && ty + th > y0);
      const cy = y0 + (y1 - y0) / 2 - th / 2;
      const cx = (x0 + x1) / 2 - tw / 2;
      let tx;
      let ty;
      if (fits(x1 + 14, cy)) {
        tx = x1 + 14;
        ty = cy;
      } else if (fits(x0 - tw - 14, cy)) {
        tx = x0 - tw - 14;
        ty = cy;
      } else if (fits(cx, y0 - th - 14)) {
        tx = cx;
        ty = y0 - th - 14;
      } else if (fits(cx, y1 + 14)) {
        tx = cx;
        ty = y1 + 14;
      } else {
        // 全都放不下：贴**离目标最远**的视口边，绝不能压住高亮目标
        const targetCx = (x0 + x1) / 2;
        const targetCy = (y0 + y1) / 2;
        if (targetCx < vw / 2 && targetCy >= vh * 0.62) {
          // 左下角（手机底部导航最左项）→ 贴右上
          tx = vw - tw - M;
          ty = M;
        } else if (targetCx >= vw / 2 && targetCy >= vh * 0.62) {
          // 右下角 → 贴左上
          tx = M;
          ty = M;
        } else if (targetCx < vw / 2) {
          // 左侧（桌面侧栏）→ 贴右
          tx = vw - tw - M;
          ty = Math.min(Math.max(M, cy), vh - th - M);
        } else {
          tx = M;
          ty = Math.min(Math.max(M, cy), vh - th - M);
        }
      }
      Object.assign(tip.style, { left: `${tx}px`, top: `${ty}px` });
    };
    place();
  };

  /** 居中卡片（欢迎 / 收尾）：渐变头图 + 功能预告 + 进度条 */
  const paintCenter = (step) => {
    root.innerHTML = H`
      <div class="tutorial__backdrop"></div>
      <div class="tutorial__card" role="dialog" aria-modal="true" aria-label="${t("新手教程")}">
        <div class="tutorial__card-glow"></div>
        <div class="tutorial__hero">
          <div class="tutorial__hero-icon"><svg class="icon"><use href="#${step.icon}"/></svg></div>
          <span class="tutorial__spark tutorial__spark--a"></span>
          <span class="tutorial__spark tutorial__spark--b"></span>
          <span class="tutorial__spark tutorial__spark--c"></span>
        </div>
        <div class="tutorial__eyebrow">${step.eyebrow}</div>
        <h3 class="tutorial__title">${step.title}</h3>
        <p class="tutorial__body">${step.body}</p>
        <div class="tutorial__chips">
          ${step.chips.map((chip) => H`<span class="tutorial__chip"><svg class="icon icon--s"><use href="#${chip.icon}"/></svg>${chip.label}</span>`).join("")}
        </div>
        <div class="tutorial__progress"><span style="width:${((index + 1) / list.length) * 100}%"></span></div>
        <div class="tutorial__foot">
          <span class="tutorial__count">${t("第 {n} / {total} 步", { n: index + 1, total: list.length })}</span>
          <span style="flex:1"></span>
          <button class="btn btn--accent" type="button" data-tut-cta>${step.cta}</button>
        </div>
      </div>
      <button class="btn btn--subtle tutorial__skip" type="button" data-tut-skip>${t("跳过教程")}</button>`;
  };

  const paint = () => {
    const step = list[index];
    let target = targetEl(step);
    // 可选步骤目标不存在（如没有会话时聊天输入框不显示）→ 直接跳过，流程不断
    if (!step.center && !target && step.optional) {
      index += 1;
      if (index >= list.length) return void finish();
      return paint();
    }
    if (!step.center && !target) {
      // 目标入口不存在（极端布局/权限差异）：降级成居中卡，流程不断
      paintCenter({ ...step, center: true, eyebrow: step.title, chips: [], cta: t("下一步"), icon: "i-cursor" });
      currentTarget = null;
      return;
    }
    currentTarget = target;
    if (step.center) paintCenter(step);
    else paintSpotlight(step, target);
  };
  paint();

  const finish = async () => {
    if (!active) return;
    active = null;
    window.clearTimeout(advanceTimer);
    advanceTimer = 0;
    window.removeEventListener("keydown", onKey, true);
    document.removeEventListener("click", onDocClick, true);
    window.removeEventListener("resize", onResize);
    root.remove();
    try {
      await api.patch("/api/me/settings", { tutorialDone: true });
      const user = store.get().user;
      if (user?.settings) user.settings.tutorialDone = true;
    } catch {
      /* 记录失败也不影响：下次登录会再弹一次而已 */
    }
    onDone?.();
  };
  const next = () => {
    if (index >= list.length - 1) return void finish();
    index += 1;
    paint();
  };
  const onKey = (event) => {
    if (event.key !== "Escape") return;
    event.stopPropagation();
    void finish();
  };
  const onResize = () => {
    if (active && currentTarget) paint();
  };
  // 点到高亮位置后延时进入下一步：双击时合并成一个定时器，不能连跳两步
  let advanceTimer = 0;
  const onDocClick = (event) => {
    if (!active) return;
    if (event.target.closest?.("[data-tut-skip]")) {
      event.preventDefault();
      return void finish();
    }
    if (list[index].center) {
      if (event.target.closest?.("[data-tut-cta]")) {
        event.preventDefault();
        next();
      }
      return;
    }
    // 点到高亮位置：放行真实操作（导航 / 上传 / 输入），随后进入下一步
    if (currentTarget && event.composedPath().includes(currentTarget)) {
      window.clearTimeout(advanceTimer);
      advanceTimer = window.setTimeout(() => {
        advanceTimer = 0;
        if (active) next();
      }, 350);
    }
  };

  window.addEventListener("keydown", onKey, true);
  document.addEventListener("click", onDocClick, true);
  window.addEventListener("resize", onResize);

  document.body.appendChild(root);
  active = root;
}
