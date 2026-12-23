/**
 * 主题：主题模式 / 主题色 / 壁纸 / 花瓣开关
 */
import { store } from "./store.js";

export const ACCENT_PRESETS = [
  { name: "樱紫", value: "#c084fc" },
  { name: "桃粉", value: "#f472b6" },
  { name: "天青", value: "#60a5fa" },
  { name: "薄荷", value: "#34d399" },
  { name: "琥珀", value: "#fbbf24" },
  { name: "珊瑚", value: "#fb7185" },
];

/** 预设渐变：用户不想自己配多个颜色时一键选 */
export const ACCENT_GRADIENTS = [
  { name: "樱霞", colors: ["#c084fc", "#f472b6"] },
  { name: "晨海", colors: ["#60a5fa", "#34d399"] },
  { name: "琥珀霞", colors: ["#fbbf24", "#fb7185"] },
  { name: "极光", colors: ["#34d399", "#60a5fa", "#c084fc"] },
];

const HEX_RE = /^#[0-9a-f]{6}$/;
const DEFAULT_ACCENT = "#c084fc";

/**
 * 主题风格：整套界面观感的「设计语言」，独立于明暗模式 / 壁纸 / 主题色。
 *   classic  经典（Fluent × 粉紫，出厂默认）
 *   material Material You（大圆角、表面色调跟随主题色、去阴影改色阶）
 *   emil     Emil 精致风（Vercel/Linear：中性灰、发丝边、半透明层叠阴影、克制动效）
 * 每档只覆盖 token 层（圆角/阴影/描边/文本/fill/面板底色），见 theme.css 末尾的
 * :root[data-style=…] 覆盖块；组件类名一行不改，所以能和任意壁纸、明暗、主题色组合。
 */
export const THEMES = [
  { id: "classic", name: "经典" },
  { id: "material", name: "Material You" },
  { id: "emil", name: "Emil" },
];

// 字号档位（百分比）：只缩放文字，不动间距与布局。设置页与后台默认外观共用。
export const FONT_SCALES = [
  { value: 75, label: "小号" },
  { value: 100, label: "标准" },
  { value: 140, label: "大号" },
  { value: 180, label: "特大号" },
];

const THEME_IDS = new Set(THEMES.map((th) => th.id));

/** 非法值（老缓存 / 手改坏了）一律回落经典 */
export function themeStyleOf(style) {
  return THEME_IDS.has(style) ? style : "classic";
}

/**
 * 把用户配置解析成 { mode, colors }。
 * 渐变不足两色（老数据 / 手改坏了）时按单色处理，避免渲染出半截渐变。
 */
export function accentStyleOf(settings = {}) {
  const style = settings.accentStyle || {};
  const base = String(settings.accentColor || DEFAULT_ACCENT).toLowerCase();
  const primary = HEX_RE.test(base) ? base : DEFAULT_ACCENT;
  const raw = Array.isArray(style.colors) ? style.colors : [];
  const colors = [...new Set(raw.map((c) => String(c || "").toLowerCase()).filter((c) => HEX_RE.test(c)))].slice(0, 5);
  if (style.mode === "gradient" && colors.length >= 2) return { mode: "gradient", colors };
  return { mode: "solid", colors: [primary] };
}

/** 同色系的第二个颜色：色相挪一点、亮一点，单张背景图也能出好看的渐变 */
export function accentCompanion(hex) {
  const text = String(hex || "").toLowerCase();
  if (!HEX_RE.test(text)) return DEFAULT_ACCENT;
  const [h, s, l] = rgbToHsl(
    parseInt(text.slice(1, 3), 16),
    parseInt(text.slice(3, 5), 16),
    parseInt(text.slice(5, 7), 16)
  );
  return hslToHex(h + 28, clamp(s * 0.96, 0.5, 0.92), clamp(l + 0.08, 0.5, 0.8));
}

function withAlpha(hex, alpha) {
  const a = Math.round(clamp(alpha, 0, 1) * 255)
    .toString(16)
    .padStart(2, "0");
  return `${hex}${a}`;
}

function gradientCss(colors, angle = "135deg") {
  if (!colors.length) return DEFAULT_ACCENT;
  if (colors.length === 1) return `linear-gradient(${angle}, ${colors[0]} 0%, ${colors[0]} 100%)`;
  const step = 100 / (colors.length - 1);
  const stops = colors.map((c, i) => `${c} ${(i * step).toFixed(1)}%`).join(", ");
  return `linear-gradient(${angle}, ${stops})`;
}

/** 卡片上那层主题薄雾：亮色淡一点、暗色稍重，深色底才看得出色调 */
function accentTint(colors, theme) {
  const alpha = theme === "dark" ? 0.18 : 0.12;
  return gradientCss(colors.map((c) => withAlpha(c, alpha)));
}

/**
 * 壁纸预设。tone 标记这块底色的明暗倾向：
 *   樱雾 / 素色 / 自定义图 = 跟随主题（tone 为空）
 *   夜樱 / 黑 = 深色，奶油 / 白 = 浅色
 * 深色壁纸配亮色主题就是深底深字，浅色壁纸配暗色主题就是浅底浅字，都读不出来，
 * 所以有 tone 的壁纸会把界面的明暗一起钉死（见 applyAppearance）。
 * accent 是这档壁纸的搭配主题色（云母取色）：用户没自己挑过颜色时，换壁纸跟着换。
 * tint 是各主题下壁纸渐变的真实颜色，「从背景取色 / AI 取色」按它采样。
 */
export const WALLPAPERS = [
  {
    id: "sakura",
    name: "樱雾",
    accent: "#c084fc",
    tint: { light: ["#fdf4fa", "#f2ecfe", "#e9f4ff"], dark: ["#150f21", "#1c1430", "#100d1e"] },
  },
  {
    id: "night",
    name: "夜樱",
    tone: "dark",
    accent: "#a78bfa",
    tint: { light: ["#efe9fb", "#e2e2fd", "#dfeafd"], dark: ["#0b0716", "#171034", "#0a0a1e"] },
  },
  {
    id: "cream",
    name: "奶油",
    tone: "light",
    accent: "#fbbf24",
    tint: { light: ["#fffaf2", "#fdf1f6", "#f4f0ff"], dark: ["#241c2e", "#2a2138", "#1f1a2c"] },
  },
  {
    id: "plain",
    name: "素色",
    accent: "#60a5fa",
    tint: { light: ["#f7f6fa", "#f2f2f6", "#eef0f4"], dark: ["#141317", "#17161c", "#111015"] },
  },
  {
    id: "black",
    name: "黑",
    tone: "dark",
    accent: "#818cf8",
    tint: { light: ["#e9e9ee", "#e4e4ea", "#dfdfe6"], dark: ["#050508", "#050508", "#050508"] },
  },
  {
    id: "white",
    name: "白",
    tone: "light",
    accent: "#5aa9e6",
    tint: { light: ["#ffffff", "#ffffff", "#ffffff"], dark: ["#f5f6f8", "#f5f6f8", "#f5f6f8"] },
  },
];

/** 壁纸固定的明暗；没有就返回 null（跟随主题模式）。
 * 黑/白比较特殊：它们是「跟随主题模式的纯色底」（见 effectiveWallpaper），
 * tone 只在判断夜樱/奶油这类固定观感时才用。 */
export function wallpaperTone(id) {
  return WALLPAPERS.find((w) => w.id === id)?.tone || null;
}

/** 黑/白纯色底跟随主题模式：暗色用黑、亮色用白，模式切过去壁纸自动互换。
 * 记住的选择不变（存的是黑就还是黑），只是渲染时按明暗取对应那一档。 */
export function effectiveWallpaper(id, theme) {
  if (id === "black") return theme === "light" ? "white" : "black";
  if (id === "white") return theme === "dark" ? "black" : "white";
  return id;
}

/** 壁纸的搭配主题色；自定义图没有（它自己取色） */
export function wallpaperAccent(id) {
  return WALLPAPERS.find((w) => w.id === id)?.accent || null;
}

/**
 * 预设壁纸的取色样本：按当前主题把壁纸渐变画到画布上，
 * 「从背景取色 / AI 取色」拿它当背景采样源（自定义图仍然用真图）。
 */
export function presetBackdropCanvas(id, theme) {
  const colors = WALLPAPERS.find((w) => w.id === id)?.tint?.[theme === "dark" ? "dark" : "light"];
  // 纯色壁纸（黑白）没有渐变可采：交给「落到搭配色」的兜底，别硬造颜色
  if (!colors?.length || new Set(colors).size === 1) return null;
  const canvas = document.createElement("canvas");
  canvas.width = 72;
  canvas.height = 72;
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;
  const grad = ctx.createLinearGradient(0, 0, 72, 72);
  colors.forEach((c, i) => grad.addColorStop(colors.length === 1 ? 0 : i / (colors.length - 1), c));
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, 72, 72);
  return canvas;
}

const MEDIA = window.matchMedia("(prefers-color-scheme: dark)");
const CACHE_KEY = "cn:appearance";
const LUMA_KEY = "cn:bgLuma";

/** 可单独调不透明度的模块（键名与 user_settings.surface_opacity 一致） */
export const SURFACE_KEYS = ["nav", "titlebar", "panel", "dialog", "card"];

/** 把 { nav: 0-100, ... } 写进 --op-*；缺省则交回 CSS 里的主题默认值 */
function applySurfaceOpacity(map) {
  const root = document.documentElement;
  for (const key of SURFACE_KEYS) {
    const raw = map?.[key];
    if (typeof raw === "number" && Number.isFinite(raw)) {
      root.style.setProperty(`--op-${key}`, (clamp(raw, 0, 100) / 100).toFixed(3));
    } else {
      root.style.removeProperty(`--op-${key}`);
    }
  }
}

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

/* ------------------------------------------------------------------ */
/* 背景图亮度 → 蒙层强度                                                */
/* 亮照片要压得更狠才看得清字，暗照片压狠了又什么都看不见，              */
/* 所以按图片平均亮度算一个蒙层值，存 localStorage 免得每次重新采样。    */
/* ------------------------------------------------------------------ */
function applyScrim(luma) {
  const root = document.documentElement;
  const dark = clamp(0.26 + luma * 0.34, 0.24, 0.6); // 暗色主题：压暗
  const light = clamp(0.26 + (1 - luma) * 0.34, 0.24, 0.6); // 亮色主题：提亮
  root.style.setProperty("--bg-scrim", dark.toFixed(3));
  root.style.setProperty("--bg-veil", light.toFixed(3));
}

function averageLuma(source) {
  const S = 32;
  const canvas = document.createElement("canvas");
  canvas.width = S;
  canvas.height = S;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (!ctx) return null;
  try {
    ctx.drawImage(source, 0, 0, S, S);
    const px = ctx.getImageData(0, 0, S, S).data;
    let sum = 0;
    let n = 0;
    for (let i = 0; i < px.length; i += 4) {
      if (px[i + 3] < 128) continue;
      sum += (0.2126 * px[i] + 0.7152 * px[i + 1] + 0.0722 * px[i + 2]) / 255;
      n += 1;
    }
    return n ? sum / n : null;
  } catch {
    return null;
  }
}

/** 读缓存里的亮度；没有就取一张图算一次（HTTP 有缓存，不会重复下载） */
export function tuneBackgroundScrim(url) {
  let cache = {};
  try {
    cache = JSON.parse(localStorage.getItem(LUMA_KEY) || "{}");
  } catch {
    cache = {};
  }
  if (typeof cache[url] === "number") {
    applyScrim(cache[url]);
    return;
  }
  const img = new Image();
  img.onload = () => {
    const luma = averageLuma(img);
    if (luma == null) return;
    try {
      localStorage.setItem(LUMA_KEY, JSON.stringify({ ...cache, [url]: luma }));
    } catch {
      /* 存不下就每次重算，不影响显示 */
    }
    applyScrim(luma);
  };
  img.src = url;
}

/** 上传后已经拿到图了，直接算亮度写进缓存，省一次加载 */
export function rememberBackgroundLuma(url, source) {
  const luma = averageLuma(source);
  if (luma == null) return null;
  let cache = {};
  try {
    cache = JSON.parse(localStorage.getItem(LUMA_KEY) || "{}");
  } catch {
    cache = {};
  }
  try {
    localStorage.setItem(LUMA_KEY, JSON.stringify({ ...cache, [url]: luma }));
  } catch {
    /* 忽略 */
  }
  applyScrim(luma);
  return luma;
}

export function resolveTheme(mode) {
  if (mode === 0) return "light";
  if (mode === 1) return "dark";
  return MEDIA.matches ? "dark" : "light";
}

/**
 * 写主题色相关的四个变量：
 *   --accent-user  主色（color-mix / 文字 / 边框都用它，必须是纯色）
 *   --accent-grad  按钮、图标块等「色块」用的渐变
 *   --accent-bar   进度条用的渐变
 *   --accent-tint  卡片底色上叠的那层主题薄雾
 * 单色时不覆盖前两个，让 CSS 里的默认粉紫过渡继续生效（老观感不变）。
 */
function applyAccentStyle(root, settings, theme) {
  const accent = accentStyleOf(settings);
  root.style.setProperty("--accent-user", accent.colors[0]);
  root.style.setProperty("--accent-tint", accentTint(accent.colors, theme));
  if (accent.mode === "gradient") {
    root.style.setProperty("--accent-grad", gradientCss(accent.colors, "135deg"));
    root.style.setProperty("--accent-bar", gradientCss(accent.colors, "90deg"));
  } else {
    root.style.removeProperty("--accent-grad");
    root.style.removeProperty("--accent-bar");
  }
}

export function applyAppearance(settings = {}) {
  const root = document.documentElement;
  const mode = settings.themeMode ?? 2;
  // custom 只是“用自定义图片”的标记，图片没了就回落到默认壁纸
  const wantsCustom = settings.wallpaper === "custom";
  const custom = wantsCustom && !!settings.backgroundImage;
  const chosen = wantsCustom ? (custom ? "custom" : "sakura") : settings.wallpaper || "sakura";
  // 夜樱/奶油是固定观感：深色底配深色字读不出来，把界面明暗一起钉死。
  // 黑/白相反——它们就是「暗色/亮色的纯色底」，跟随主题模式渲染（暗→黑、亮→白），
  // 记住的选择不变，主题模式切换（设置页或顶栏按钮）界面和壁纸一起翻。
  let wallpaper = chosen;
  let theme;
  if (wallpaper === "black" || wallpaper === "white") {
    theme = resolveTheme(mode);
    wallpaper = effectiveWallpaper(wallpaper, theme);
  } else {
    theme = wallpaperTone(wallpaper) || resolveTheme(mode);
  }

  root.dataset.theme = theme;
  root.dataset.wallpaper = wallpaper;
  root.dataset.style = themeStyleOf(settings.themeStyle);
  root.dataset.petals = settings.showPetals === false ? "off" : "on";
  applyAccentStyle(root, settings, theme);
  applySurfaceOpacity(settings.surfaceOpacity);
  // 字号缩放：全站 font-size 都是 calc(Npx * var(--font-scale))，改这一个变量即可
  const fontScale = clampFontScale(settings.fontScale);
  root.style.setProperty("--font-scale", String(fontScale / 100));

  if (custom) {
    root.style.setProperty("--bg-image", `url("${settings.backgroundImage}")`);
    tuneBackgroundScrim(settings.backgroundImage);
  } else {
    root.style.removeProperty("--bg-image");
  }

  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme === "dark" ? "#150f21" : "#fdf4fa");

  try {
    // 缓存记住的是用户选的那一档（黑/白原值），渲染时再按明暗镜像，
    // 否则「选黑 → 亮色模式显示白」会把缓存里的选择悄悄改掉
    localStorage.setItem(CACHE_KEY, JSON.stringify({ ...settings, wallpaper: chosen }));
  } catch {
    /* 隐私模式下忽略 */
  }

  document.dispatchEvent(new CustomEvent("appearance:change", { detail: { theme, settings } }));
}

/** 启动时先用本地缓存 / 系统偏好上色，避免登录页闪白 */
export function applyCachedAppearance() {
  let cached = null;
  try {
    cached = JSON.parse(localStorage.getItem(CACHE_KEY) || "null");
  } catch {
    cached = null;
  }
  if (cached && typeof cached === "object") {
    applyAppearance(cached);
  } else {
    document.documentElement.dataset.theme = MEDIA.matches ? "dark" : "light";
    document.documentElement.dataset.style = "classic";
    document.documentElement.dataset.petals = "on";
    document.documentElement.style.setProperty("--font-scale", "1");
  }
}

/** 字号百分比夹到 75–180；非法值回落到 100（标准） */
export function clampFontScale(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return 100;
  return Math.min(180, Math.max(75, Math.round(n)));
}

/** 退出登录：自定义背景图要鉴权才能读，登录页挂着它只会 401，顺手摘掉 */
export function dropCachedBackground() {
  let cached = null;
  try {
    cached = JSON.parse(localStorage.getItem(CACHE_KEY) || "null");
  } catch {
    return;
  }
  if (!cached || typeof cached !== "object") return;
  if (!cached.backgroundImage && cached.wallpaper !== "custom") return;
  const next = { ...cached, backgroundImage: null };
  if (next.wallpaper === "custom") next.wallpaper = "sakura";
  applyAppearance(next);
}

export function watchSystemTheme() {
  const handler = () => {
    const user = store.get().user;
    if (!user) return;
    const s = user.settings || {};
    if ((s.themeMode ?? 2) === 2) applyAppearance(s);
  };
  if (MEDIA.addEventListener) MEDIA.addEventListener("change", handler);
  else MEDIA.addListener(handler); // 兼容旧内核
}

function startThemeTransition(update) {
  const reduce = typeof window.matchMedia === "function"
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (document.startViewTransition && !reduce) {
    document.startViewTransition(update);
    return;
  }
  update();
}

export function patchSettingsLocal(patch) {
  const { user } = store.get();
  if (!user) return null;
  const prevTheme = (user.settings || {}).themeMode ?? 2;
  const next = { ...user, settings: { ...(user.settings || {}), ...patch } };
  store.set({ user: next });
  const update = () => applyAppearance(next.settings);
  // 亮/暗切换用 View Transition 做整页交叉淡入淡出；其它设置即时生效
  if (patch.themeMode !== undefined && patch.themeMode !== prevTheme) {
    startThemeTransition(update);
  } else {
    update();
  }
  return next.settings;
}

/* ------------------------------------------------------------------ */
/* 从图片里取主色                                                      */
/* ------------------------------------------------------------------ */

function rgbToHsl(r, g, b) {
  const rr = r / 255;
  const gg = g / 255;
  const bb = b / 255;
  const max = Math.max(rr, gg, bb);
  const min = Math.min(rr, gg, bb);
  const l = (max + min) / 2;
  const d = max - min;
  if (!d) return [0, 0, l];
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  let h;
  if (max === rr) h = ((gg - bb) / d) % 6;
  else if (max === gg) h = (bb - rr) / d + 2;
  else h = (rr - gg) / d + 4;
  h *= 60;
  return [h < 0 ? h + 360 : h, s, l];
}

function hslToHex(h, s, l) {
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const hp = (((h % 360) + 360) % 360) / 60;
  const x = c * (1 - Math.abs((hp % 2) - 1));
  const [r1, g1, b1] =
    hp < 1 ? [c, x, 0] : hp < 2 ? [x, c, 0] : hp < 3 ? [0, c, x]
    : hp < 4 ? [0, x, c] : hp < 5 ? [x, 0, c] : [c, 0, x];
  const m = l - c / 2;
  const to = (v) => Math.round((v + m) * 255).toString(16).padStart(2, "0");
  return `#${to(r1)}${to(g1)}${to(b1)}`;
}

/** 两个色相在环上的最短距离（度） */
function hueDistance(a, b) {
  const d = Math.abs(a - b) % 360;
  return d > 180 ? 360 - d : d;
}

/**
 * 取图中最显著的几种颜色（按色相聚类，灰/近白/近黑不参与，避免照片大面积
 * 天空、阴影把主色拉成灰色），再把饱和度和明度收进「适合当主题色」的区间。
 * 色相太接近的桶会合并，保证拿来当渐变时有区分度。
 * source: ImageBitmap / HTMLImageElement / HTMLCanvasElement
 */
export function dominantColors(source, limit = 3) {
  const SIZE = 72;
  const canvas = document.createElement("canvas");
  canvas.width = SIZE;
  canvas.height = SIZE;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (!ctx) return [];
  try {
    ctx.drawImage(source, 0, 0, SIZE, SIZE);
  } catch {
    return []; // 跨域图不能取像素
  }
  let px;
  try {
    px = ctx.getImageData(0, 0, SIZE, SIZE).data;
  } catch {
    return [];
  }

  const buckets = new Map(); // 24 个色相桶
  const plain = new Map(); // 兜底：直接数颜色
  for (let i = 0; i < px.length; i += 4) {
    const a = px[i + 3] / 255;
    if (a < 0.5) continue;
    const r = px[i];
    const g = px[i + 1];
    const b = px[i + 2];
    const key = ((r >> 4) << 8) | ((g >> 4) << 4) | (b >> 4);
    plain.set(key, (plain.get(key) || 0) + 1);

    const [h, s, l] = rgbToHsl(r, g, b);
    if (l < 0.1 || l > 0.94 || s < 0.14) continue; // 灰白黑跳过
    const idx = Math.min(23, Math.floor((h / 360) * 24));
    const weight = s * (1 - Math.abs(l - 0.56) * 1.1) * a;
    if (weight <= 0) continue;
    const b2 = buckets.get(idx) || { w: 0, r: 0, g: 0, b: 0 };
    b2.w += weight;
    b2.r += r * weight;
    b2.g += g * weight;
    b2.b += b * weight;
    buckets.set(idx, b2);
  }

  const ranked = [...buckets.entries()]
    .filter(([, b]) => b.w > 0)
    .sort((a, b) => b[1].w - a[1].w);

  const picked = [];
  for (const [, b] of ranked) {
    if (picked.length >= limit) break;
    const [h, s, l] = rgbToHsl(b.r / b.w, b.g / b.w, b.b / b.w);
    // 与已选颜色色相太近就跳过：优先保证渐变的跨度
    if (picked.some((p) => hueDistance(p.h, h) < 26)) continue;
    picked.push({ h, hex: hslToHex(h, clamp(s, 0.62, 0.9), clamp(l, 0.62, 0.74)) });
  }
  if (picked.length) return picked.map((p) => p.hex);

  // 整张图都偏低饱和：退回最频繁的那一桶，强行提一点饱和度
  let topKey = null;
  let topN = 0;
  for (const [k, n] of plain) if (n > topN) [topKey, topN] = [k, n];
  if (topKey === null) return [];
  const r = ((topKey >> 8) & 15) * 17;
  const g = ((topKey >> 4) & 15) * 17;
  const b = (topKey & 15) * 17;
  const [h, s, l] = rgbToHsl(r, g, b);
  return [hslToHex(h, clamp(s, 0.35, 0.8), clamp(l, 0.58, 0.72))];
}

/** 只要一个主色时的便捷入口 */
export function dominantColor(source) {
  return dominantColors(source, 1)[0] || null;
}

/**
 * 把图片压成一张小 JPEG 的 data URL（给 AI 看图用，省 token）。
 * 长边不超过 maxSide；透明区域铺白，否则模型会把透明当成纯黑。
 * source: ImageBitmap / HTMLImageElement / HTMLCanvasElement
 */
export function snapshotDataUrl(source, maxSide = 768, quality = 0.82) {
  const width = source.width || source.naturalWidth || 0;
  const height = source.height || source.naturalHeight || 0;
  if (!width || !height) return "";
  const k = Math.min(1, maxSide / Math.max(width, height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(width * k));
  canvas.height = Math.max(1, Math.round(height * k));
  const ctx = canvas.getContext("2d");
  if (!ctx) return "";
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  try {
    ctx.drawImage(source, 0, 0, canvas.width, canvas.height);
  } catch {
    return ""; // 跨域图不能画
  }
  try {
    return canvas.toDataURL("image/jpeg", quality);
  } catch {
    return "";
  }
}
