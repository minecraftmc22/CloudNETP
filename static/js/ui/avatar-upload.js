/**
 * 头像上传共用：浏览器端先把图裁成正方形并压到 256px，
 * 再按原始字节 PUT 给服务端（服务端还会再兜底规格化一次）。
 */
import { api } from "../api.js";
import { H, t } from "../i18n.js";
import { Toast } from "./toast.js";

export const AVATAR_MAX_INPUT_BYTES = 12 * 1024 * 1024;
export const AVATAR_SIDE = 256;

function loadBitmap(file) {
  if (window.createImageBitmap) {
    return createImageBitmap(file).catch(() => loadViaImg(file));
  }
  return loadViaImg(file);
}

function loadViaImg(file) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = () => {
      URL.revokeObjectURL(url);
      resolve(img);
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error(t("图片读取失败，请换一张试试")));
    };
    img.src = url;
  });
}

export async function squareBlob(file, side = AVATAR_SIDE) {
  const bmp = await loadBitmap(file);
  const canvas = document.createElement("canvas");
  canvas.width = side;
  canvas.height = side;
  const ctx = canvas.getContext("2d");
  const w = bmp.width || bmp.naturalWidth;
  const h = bmp.height || bmp.naturalHeight;
  const edge = Math.min(w, h);
  ctx.drawImage(bmp, (w - edge) / 2, (h - edge) / 2, edge, edge, 0, 0, side, side);
  bmp.close?.();
  const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/webp", 0.92));
  return blob || file;
}

/**
 * 校验并压缩一张用户选择的头像文件。失败时抛错（中文文案可直接展示）。
 */
export async function prepareAvatarFile(file) {
  if (!file) throw new Error(t("请选择图片文件"));
  if (!/^image\//.test(file.type || "")) throw new Error(t("请选择图片文件"));
  if (file.size > AVATAR_MAX_INPUT_BYTES) {
    throw new Error(t("图片太大了，请选 12 MB 以内的"));
  }
  return squareBlob(file, AVATAR_SIDE);
}

/**
 * 上传头像到指定接口（默认自己的 /api/me/avatar；后台是 /api/admin/users/<id>/avatar）。
 * 返回服务端响应（含 user 或更新后的目标行）。
 */
export async function uploadAvatarBlob(blob, { url = "/api/me/avatar", method = "PUT" } = {}) {
  return api.raw(url, blob, method);
}

/** 头像上传按钮的公共外框（设置页与后台弹窗共用样式） */
export function avatarFieldHtml({ avatarUrl, displayName, username, attrs = "" }) {
  return H`
    <button class="profile__avatar" type="button" ${attrs} title="${t("更换头像")}">
      <span class="profile__avatar-inner" data-avatar-inner>
        ${avatarUrl
          ? `<img class="avatar-img" src="${escapeAttr(avatarUrl)}" alt="" draggable="false">`
          : `<span class="avatar-initial">${escapeAttr(
              (displayName || username || "?").trim().slice(0, 1).toUpperCase()
            )}</span>`}
      </span>
      <span class="profile__avatar-mask">
        <svg class="icon icon--s"><use href="#i-image"/></svg>
        <span>${t("更换")}</span>
      </span>
      <span class="profile__spinner" data-avatar-busy hidden><span class="spinner"></span></span>
    </button>`;
}

function escapeAttr(value) {
  return String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]
  );
}
