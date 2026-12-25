/**
 * 公开页（分享 / 快传 / 个人主页）的主题启动：
 *   1. 先用本地缓存或页面静态默认（深色纯底）上色，避免先闪旧粉色背景；
 *   2. 再拉 /api/meta 的站点默认外观（默认黑底暗色）；
 *   3. 登录用户拿到 /api/me 后按账号设置覆盖，和主应用完全一致。
 */
import { applyAppearance } from "./theme.js";

export { applyAppearance };

/** 把 /api/meta 的站点默认外观转成 applyAppearance 用的 settings 结构。 */
export function appearanceFromSite(meta) {
  if (!meta || (!meta.defaultWallpaper && !meta.defaultAccentColor)) return null;
  const wallpaper = meta.defaultWallpaper || "black";
  return {
    wallpaper,
    accentColor: meta.defaultAccentColor || "#c084fc",
    themeStyle: meta.defaultThemeStyle || "classic",
    // 黑/白纯色底按站点默认钉死明暗（暗→黑、亮→白），与主应用登录页一致
    themeMode: wallpaper === "black" ? 1 : wallpaper === "white" ? 0 : 2,
    fontScale: meta.defaultFontScale || 100,
  };
}

export function applySiteAppearance(meta) {
  const settings = appearanceFromSite(meta);
  if (settings) applyAppearance(settings);
  return settings;
}

export function applyUserAppearance(settings) {
  if (settings && typeof settings === "object") applyAppearance(settings);
}

export function bootstrapPublicTheme() {
  let cached = null;
  try {
    cached = JSON.parse(localStorage.getItem("cn:appearance") || "null");
  } catch {
    cached = null;
  }
  if (cached && typeof cached === "object") {
    applyAppearance(cached);
    return;
  }
  // 没有本地缓存时先沿用页面静态默认（与 index.html 一致：深色 + 纯黑壁纸）
  const root = document.documentElement;
  root.dataset.theme = "dark";
  root.dataset.wallpaper = "black";
  root.dataset.style = "classic";
  root.dataset.petals = "on";
  root.style.setProperty("--font-scale", "1");
}
