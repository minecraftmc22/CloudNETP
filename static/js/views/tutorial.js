/**
 * 新手教程：聚光灯式引导（0.6.21 改版）。
 *
 * - 欢迎 / 收尾两步是居中卡片；中间各步用「聚光灯」高亮真实界面入口
 *   （侧栏导航项），引导用户点击它——真实跳转会照常发生，随后自动进入下一步；
 * - 高亮区之外的点击被遮罩挡住，不会误触别处；
 * - 新注册用户登录后自动弹一次（tutorialDone === false 时由 app.js 调起）；
 * - 老用户（tutorialDone === null）不自动弹，可从「设置 → 账号 → 新手教程」重看；
 * - 全程可跳过（右上角「跳过教程」/ Esc），看完或跳过都记 tutorialDone=true。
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
      title: t("欢迎来到 CloudNETP"),
      body: t("这是你的个人云盘：存文件、分享、和朋友互传聊天，都在这一个站里。跟着高亮提示把主要功能点一遍，随时可以跳过。"),
      cta: t("开始体验"),
    },
    {
      route: "files",
      title: t("我的文件"),
      body: t("你的网盘主页：上传文件、新建文件夹，右键有完整菜单，选中多项还能批量操作。"),
    },
    {
      route: "quick",
      title: t("快传"),
      body: t("把文件直接推给站内好友，对方点一下就收进网盘，不用走分享链接。"),
    },
    {
      route: "chat",
      title: t("聊天"),
      body: t("和好友单聊、建群聊，支持表情、图片、文件、@成员和消息撤回，对方不用刷新也能实时看到。"),
    },
    {
      route: "settings",
      title: t("设置"),
      body: t("主题外观、看板娘、账号安全都在这里；本教程随时可在「设置 → 账号 → 新手教程」重看。"),
    },
    {
      center: true,
      icon: "i-spark",
      title: t("一切就绪！"),
      body: t("主要功能就是这些，祝你用得愉快。"),
      cta: t("开始使用"),
    },
  ];
}

let active = null; // 当前浮层根节点：保证同一时间只有一个教程

/** 打开教程；看完/跳过后回调 done（已把 tutorialDone 记到服务端与本地 store） */
export function showTutorial({ onDone } = {}) {
  if (active) return;
  const root = document.createElement("div");
  root.className = "tutorial";
  const list = steps();
  let index = 0;
  let currentTarget = null; // 当前聚光灯照着的元素

  const targetEl = (step) =>
    step.route ? document.querySelector(`.nav-item[data-route="${step.route}"]`) : null;

  /** 聚光灯形态：四条遮罩围出高亮洞 + 高亮圈 + 跟随的说明卡 */
  const paintSpotlight = (step, target) => {
    root.innerHTML = H`
      <div class="tutorial__mask" data-tut-mask="top"></div>
      <div class="tutorial__mask" data-tut-mask="bottom"></div>
      <div class="tutorial__mask" data-tut-mask="left"></div>
      <div class="tutorial__mask" data-tut-mask="right"></div>
      <div class="tutorial__ring"></div>
      <aside class="tutorial__tip" role="dialog" aria-label="${t("新手教程")}">
        <h3 class="tutorial__tip-title">${step.title}</h3>
        <p class="tutorial__tip-body">${step.body}</p>
        <span class="tutorial__hint">
          <svg class="icon"><use href="#i-cursor"/></svg>${t("点击高亮位置进入下一步")}
        </span>
        <div class="tutorial__dots">
          ${list.map((_, i) => H`<span class="tutorial__dot ${i === index ? "is-on" : ""}"></span>`).join("")}
        </div>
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
      // 说明卡候选位置，按优先级取第一个「完整在视口内且不压住高亮目标」的：
      // 右侧 → 左侧 → 上方（手机底部导航的目标必走这条）→ 下方 → 兜底贴边
      const tw = tip.offsetWidth;
      const th = tip.offsetHeight;
      const M = 12;
      const fits = (tx, ty) =>
        tx >= M &&
        ty >= M &&
        tx + tw <= vw - M &&
        ty + th <= vh - M &&
        !(tx < x1 && tx + tw > x0 && ty < y1 && ty + th > y0);
      let tx;
      let ty;
      if (fits(x1 + 14, y0 + (y1 - y0) / 2 - th / 2)) {
        tx = x1 + 14;
        ty = y0 + (y1 - y0) / 2 - th / 2;
      } else if (fits(x0 - tw - 14, y0 + (y1 - y0) / 2 - th / 2)) {
        tx = x0 - tw - 14;
        ty = y0 + (y1 - y0) / 2 - th / 2;
      } else if (fits((x0 + x1) / 2 - tw / 2, y0 - th - 14)) {
        tx = (x0 + x1) / 2 - tw / 2;
        ty = y0 - th - 14;
      } else if (fits((x0 + x1) / 2 - tw / 2, y1 + 14)) {
        tx = (x0 + x1) / 2 - tw / 2;
        ty = y1 + 14;
      } else {
        // 兜底：贴视口边（保证可读，哪怕与目标轻微重叠也不再换位）
        tx = Math.min(Math.max(M, (x0 + x1) / 2 - tw / 2), vw - tw - M);
        ty = Math.min(Math.max(M, y0 - th - 14), vh - th - M);
      }
      Object.assign(tip.style, { left: `${tx}px`, top: `${ty}px` });
    };
    place();
  };

  /** 居中卡片形态（欢迎 / 收尾） */
  const paintCenter = (step) => {
    root.innerHTML = H`
      <div class="tutorial__backdrop"></div>
      <div class="tutorial__card" role="dialog" aria-modal="true" aria-label="${t("新手教程")}">
        <div class="tutorial__icon"><svg class="icon"><use href="#${step.icon}"/></svg></div>
        <h3 class="tutorial__title">${step.title}</h3>
        <p class="tutorial__body">${step.body}</p>
        <div class="tutorial__dots">
          ${list.map((_, i) => H`<span class="tutorial__dot ${i === index ? "is-on" : ""}"></span>`).join("")}
        </div>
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
    if (step.route && !target) {
      // 目标入口不存在（极端布局/权限差异）：降级成居中卡，流程不断
      paintCenter({ ...step, center: true, icon: "i-cursor", cta: t("下一步") });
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
    // 点到高亮入口：放行真实点击（导航照常发生），随后进入下一步
    if (currentTarget && event.composedPath().includes(currentTarget)) {
      setTimeout(() => {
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
