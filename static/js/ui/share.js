/**
 * 分享链接：创建对话框 + 结果展示。
 * 只用页内 Dialog，不碰原生 prompt。
 */
import { api, escapeHtml } from "../api.js";
import { H, langTag, t } from "../i18n.js";
import { Dialog } from "./dialog.js";
import { Toast } from "./toast.js";
import { siteOrigin } from "../store.js";
import { copyText } from "./clipboard.js";

const DAY_OPTIONS = [
  { label: "1 天", value: "1" },
  { label: "7 天", value: "7" },
  { label: "30 天", value: "30" },
  { label: "永久有效", value: "" },
];

// 复制统一走 ui/clipboard.js（http 内网里 navigator.clipboard 不存在，那里有兜底）；
// 这里再导出一份，老调用点不用改 import 路径
export { copyText };

const SHARE_FIELDS = [
  {
    name: "days",
    label: "有效期",
    type: "select",
    value: "7",
    options: DAY_OPTIONS,
  },
  {
    name: "code",
    label: "提取码（可选）",
    placeholder: "留空则凭链接直接访问",
    validate: (v) => {
      const t = v.trim();
      if (t && !/^[A-Za-z0-9]{1,8}$/.test(t)) return "只能填 1–8 位字母或数字";
      return null;
    },
  },
  {
    name: "max",
    label: "下载次数上限（可选）",
    placeholder: "留空表示不限次数",
    validate: (v) => {
      const t = v.trim();
      if (t && !/^[1-9]\d{0,5}$/.test(t)) return "请填 1–999999 之间的整数";
      return null;
    },
  },
];

/**
 * 创建分享（单个或多个）。
 * @param {Array<{id:number,name:string,type:string}>} items 至少一项
 * @returns {Promise<object|null>} 创建成功的 share 数据
 */
async function createShare(items) {
  const single = items.length === 1 ? items[0] : null;
  const total = items.length;

  const values = await Dialog.form({
    title: single
      ? t("分享「{name}」", { name: escapeHtml(single.name) })
      : t("分享 {n} 个项目", { n: total }),
    message: single
      ? single.type === "folder"
        ? t("任何人打开链接都能浏览这个文件夹里的内容，你可以随时取消分享。")
        : t("任何人打开链接都能在线预览或下载这个文件，你可以随时取消分享。")
      : t("这 {n} 个项目会合并成一条链接，打开后是一个列表，可逐个预览或下载。", { n: total }),
    confirmText: t("创建链接"),
    fields: SHARE_FIELDS,
  });
  if (!values) return null;

  const code = values.code.trim().toUpperCase();
  let payload;
  try {
    payload = await api.post("/api/shares", {
      nodeIds: items.map((item) => item.id),
      expiresDays: values.days ? Number(values.days) : null,
      extractCode: code || null,
      maxDownloads: values.max.trim() ? Number(values.max.trim()) : null,
    });
  } catch (err) {
    Toast.error(err.message);
    return null;
  }

  const share = payload.share;
  const url = `${siteOrigin()}${share.url}`;
  const copied = await copyText(url);
  Toast.success(copied ? t("链接已复制到剪贴板") : t("分享链接已创建"));

  const hintParts = [
    copied ? t("链接已自动复制。") : t("自动复制被浏览器拦截，请手动选中上面的链接复制。"),
    share.expiresAt ? t("有效期至 {time}。", { time: new Date(share.expiresAt).toLocaleString(langTag()) }) : t("永久有效。"),
    share.maxDownloads ? t("最多下载 {n} 次。", { n: share.maxDownloads }) : "",
  ].filter(Boolean);
  await Dialog.alert({
    title: total > 1 ? t("已创建合集分享（{n} 项）", { n: total }) : t("分享链接已创建"),
    message: H`
      <div class="share-result">
        <div class="share-result__row">
          <span class="share-result__label">${t("链接")}</span>
          <code class="share-result__url">${escapeHtml(url)}</code>
        </div>
        ${
          code
            ? H`<div class="share-result__row">
                 <span class="share-result__label">${t("提取码")}</span>
                 <b class="share-result__code">${escapeHtml(code)}</b>
               </div>`
            : ""
        }
        <div class="share-result__hint">${hintParts.join(" ")}</div>
      </div>`,
  });

  return share;
}

/** 单个文件/文件夹：弹出创建对话框并提交。 */
export function shareItem(item) {
  return createShare([item]);
}

/** 批量分享：多项合并成一条合集链接。 */
export function shareItems(items) {
  return createShare(items);
}
