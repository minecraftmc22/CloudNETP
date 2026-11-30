/**
 * 新手教程：首次登录（或从设置里重看）时的引导浮层。
 *
 * - 新注册用户登录后自动弹一次（tutorialDone === false 时由 app.js 调起）；
 * - 老用户（tutorialDone === null）不自动弹，可从「设置 → 账号 → 新手教程」重看；
 * - 全程可跳过（「跳过教程」按钮 / Esc / 点背板），看完或跳过都会记 tutorialDone=true，
 *   之后不再自动弹。
 */
import { api } from "../api.js";
import { H, t } from "../i18n.js";
import { store } from "../store.js";

/** 教程步骤（写成函数：模块级 const 存 H 模板会在 import 时求值，翻译拿不到） */
function steps() {
  return [
    {
      icon: "i-cloud",
      title: t("欢迎来到 CloudNETP"),
      body: t("这是你的个人云盘：存文件、分享、和朋友互传聊天，都在这一个站里。30 秒带你过一遍主要功能。"),
    },
    {
      icon: "i-folder",
      title: t("我的文件"),
      body: t("上传文件、新建文件夹，右键有完整菜单：预览、下载、分享、复制、移动、重命名。选中多项还能批量操作。"),
    },
    {
      icon: "i-link",
      title: t("分享与快传"),
      body: t("「分享链接」把文件发给任何人；「快传」直接把文件推给站内好友，对方点一下就收进网盘。"),
    },
    {
      icon: "i-chat",
      title: t("聊天"),
      body: t("和好友单聊、建群聊，支持表情、图片、文件、@成员和消息撤回。对方不用刷新也能实时看到。"),
    },
    {
      icon: "i-bolt",
      title: t("看板娘"),
      body: t("右下角的小家伙可以拖动、滚轮缩放，位置会记住。在设置里还能给她接上大模型陪聊。"),
    },
    {
      icon: "i-settings",
      title: t("设置"),
      body: t("主题外观、看板娘、账号安全都在「设置」里。这个教程随时可以在「设置 → 账号 → 新手教程」重看。"),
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

  const paint = () => {
    const step = list[index];
    root.innerHTML = H`
      <div class="tutorial__backdrop" data-tut-close></div>
      <div class="tutorial__card" role="dialog" aria-modal="true" aria-label="${t("新手教程")}">
        <button class="tutorial__skip icon-btn" type="button" data-tut-close title="${t("跳过教程")}">
          <svg class="icon"><use href="#i-close"/></svg>
        </button>
        <div class="tutorial__icon"><svg class="icon"><use href="#${step.icon}"/></svg></div>
        <h3 class="tutorial__title">${step.title}</h3>
        <p class="tutorial__body">${step.body}</p>
        <div class="tutorial__dots">
          ${list.map((_, i) => H`<span class="tutorial__dot ${i === index ? "is-on" : ""}"></span>`)}
        </div>
        <div class="tutorial__foot">
          <span class="tutorial__count">${t("第 {n} / {total} 步", { n: index + 1, total: list.length })}</span>
          <span style="flex:1"></span>
          <button class="btn btn--subtle" type="button" data-tut-prev ${index === 0 ? "hidden" : ""}>
            ${t("上一步")}
          </button>
          <button class="btn btn--accent" type="button" data-tut-next>
            ${index === list.length - 1 ? t("开始使用") : t("下一步")}
          </button>
        </div>
      </div>`;
  };
  paint();

  const finish = async () => {
    if (!active) return;
    active = null;
    window.removeEventListener("keydown", onKey, true);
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
  const onKey = (event) => {
    if (event.key !== "Escape") return;
    event.stopPropagation();
    void finish();
  };

  root.addEventListener("click", (event) => {
    const hit = event.target.closest("[data-tut-next],[data-tut-prev],[data-tut-close]");
    if (!hit) return;
    if (hit.hasAttribute("data-tut-close")) return void finish();
    if (hit.hasAttribute("data-tut-prev")) {
      index = Math.max(0, index - 1);
      paint();
      return;
    }
    if (index >= list.length - 1) return void finish();
    index += 1;
    paint();
  });
  window.addEventListener("keydown", onKey, true);

  document.body.appendChild(root);
  active = root;
}
