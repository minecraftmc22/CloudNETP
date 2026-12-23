/**
 * 后台个人设置 · 外观面板
 *
 * 与普通用户「设置 → 外观」保持完全一致的界面与交互（语言 / 主题模式 / 主题风格 /
 * 字号 / 单色与渐变主题色 / 从背景取色 / AI 取色 / 预设与自定义壁纸 /
 * 模块不透明度），数据只落到当前管理员的 /api/admin/me/settings 与
 * /api/admin/me/background，不影响其他管理员与普通用户。
 */
import { api, escapeHtml } from "../api.js";
import { H, LANGS, getLang, setLang, t } from "../i18n.js";
import { store } from "../store.js";
import { Dialog } from "./dialog.js";
import { Toast } from "./toast.js";
import {
  ACCENT_GRADIENTS,
  ACCENT_PRESETS,
  FONT_SCALES,
  THEMES,
  WALLPAPERS,
  accentCompanion,
  accentStyleOf,
  applyAppearance,
  clampFontScale,
  dominantColors,
  rememberBackgroundLuma,
  snapshotDataUrl,
  presetBackdropCanvas,
  effectiveWallpaper,
  wallpaperAccent,
  wallpaperTone,
  themeStyleOf,
} from "../theme.js";

const THEME_MODES = [
  { value: 0, label: "亮色" },
  { value: 1, label: "暗色" },
  { value: 2, label: "跟随系统" },
];

const SURFACE_FALLBACK = { nav: 42, titlebar: 46, panel: 62, dialog: 82, card: 100 };
const SURFACE_VARS = {
  nav: "--nav-a",
  titlebar: "--title-a",
  panel: "--panel-a",
  dialog: "--dialog-a",
  card: "--card-a",
};
const clampPercent = (v) => Math.max(0, Math.min(100, Math.round(Number(v) || 0)));
function surfaceDefault(key) {
  const raw = parseFloat(
    getComputedStyle(document.documentElement).getPropertyValue(SURFACE_VARS[key] || "")
  );
  return Number.isFinite(raw) ? Math.round(raw * 100) : SURFACE_FALLBACK[key] ?? 50;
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
      reject(new Error("图片读取失败，请换一张试试"));
    };
    img.src = url;
  });
}

function loadBitmap(file) {
  if (window.createImageBitmap) {
    return createImageBitmap(file).catch(() => loadViaImg(file));
  }
  return loadViaImg(file);
}

const BG_MAX_SIDE = 2560;
const BG_INLINE_LIMIT = 4 * 1024 * 1024;

function loadImageUrl(url) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("图片读取失败"));
    img.src = url;
  });
}

async function prepareBackground(file) {
  const bmp = await loadBitmap(file);
  const w = bmp.width || bmp.naturalWidth;
  const h = bmp.height || bmp.naturalHeight;
  const long = Math.max(w, h);
  if (file.size <= BG_INLINE_LIMIT && long <= BG_MAX_SIDE) {
    return { blob: file, bitmap: bmp };
  }
  const scale = Math.min(1, BG_MAX_SIDE / long);
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(w * scale));
  canvas.height = Math.max(1, Math.round(h * scale));
  const ctx = canvas.getContext("2d");
  ctx.drawImage(bmp, 0, 0, canvas.width, canvas.height);
  const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/webp", 0.9));
  return { blob: blob || file, bitmap: bmp };
}

export function renderAdminAppearance(container, { settings = {}, signal } = {}) {
  const s = settings || {};
  const mode = s.themeMode ?? 2;
  const accent = (s.accentColor || "#c084fc").toLowerCase();
  const isPreset = ACCENT_PRESETS.some((c) => c.value.toLowerCase() === accent);
  const accentStyle = accentStyleOf(s);
  const gradColors =
    accentStyle.colors.length >= 2 ? accentStyle.colors : [accent, accentCompanion(accent)];
  const wallpaper =
    s.wallpaper === "custom" && !s.backgroundImage ? "sakura" : s.wallpaper || "sakura";
  const themeStyle = themeStyleOf(s.themeStyle);
  const fontScale = clampFontScale(s.fontScale);
  const savedOpacity = s.surfaceOpacity || {};
  const opacityRows = [
    ["nav", "侧栏"],
    ["titlebar", "标题栏"],
    ["panel", "内容面板"],
    ["card", "卡片"],
    ["dialog", "弹窗"],
  ].map(([key, name]) => {
    const saved = Number(savedOpacity[key]);
    return { key, name, value: Number.isFinite(saved) ? clampPercent(saved) : surfaceDefault(key) };
  });

  let current = { ...s };

  const root = container;
  root.innerHTML = H`
    <section class="settings-card" data-card="admin-appearance">
      <div class="settings-card__head"><svg class="icon icon--s"><use href="#i-palette"/></svg>${t("外观")}</div>
      <div class="settings-card__body">
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("界面语言")}</div>
            <div class="setting-row__desc">${t("切换后立即生效，并记到这个账号；换设备会自动跟随")}</div>
          </div>
          <div class="segmented segmented--wide" data-lang-seg>
            ${LANGS.map(
              (l) =>
                `<button class="segmented__btn ${l.id === getLang() ? "is-active" : ""}"
                         type="button" data-lang="${l.id}">${l.label}</button>`
            ).join("")}
          </div>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("主题模式")}</div>
            <div class="setting-row__desc" data-theme-mode-desc>${t("跟随系统时会随系统深色模式自动切换")}</div>
          </div>
          <div class="segmented segmented--wide" data-theme-seg>
            <div class="segmented__thumb" data-thumb></div>
            ${THEME_MODES.map(
              (m) =>
                H`<button class="segmented__btn ${m.value === mode ? "is-active" : ""}" type="button" data-mode="${m.value}">${t(m.label)}</button>`
            ).join("")}
          </div>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("主题风格")}</div>
            <div class="setting-row__desc">${t("整套界面的设计语言；和壁纸、主题色、明暗模式随意组合")}</div>
          </div>
          <div class="segmented segmented--wide" data-style-seg>
            <div class="segmented__thumb" data-style-thumb></div>
            ${THEMES.map(
              (th) =>
                H`<button class="segmented__btn ${th.id === themeStyle ? "is-active" : ""}" type="button" data-style-id="${th.id}">${t(th.name)}</button>`
            ).join("")}
          </div>
        </div>
        <div class="setting-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("字体大小")}</div>
            <div class="setting-row__desc">${t("只缩放界面文字，不改变间距与布局")}</div>
          </div>
          <div class="segmented segmented--wide" data-font-seg>
            <div class="segmented__thumb" data-font-thumb></div>
            ${FONT_SCALES.map(
              (f) =>
                H`<button class="segmented__btn ${f.value === fontScale ? "is-active" : ""}" type="button" data-font-scale="${f.value}">${t(f.label)}</button>`
            ).join("")}
          </div>
        </div>
        <div class="setting-row setting-row--stack accent-row">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("主题色")}</div>
            <div class="setting-row__desc">${t("用于按钮、选中状态和卡片底色；可以单色，也可以渐变（最多 5 个颜色）")}</div>
          </div>
          <div class="accent-editor" data-accent-editor>
            <div class="accent-editor__head">
              <div class="accent-mode" data-accent-mode>
                <button class="accent-mode__btn ${accentStyle.mode === "solid" ? "is-active" : ""}"
                        type="button" data-accent-mode-btn="solid">${t("单色")}</button>
                <button class="accent-mode__btn ${accentStyle.mode === "gradient" ? "is-active" : ""}"
                        type="button" data-accent-mode-btn="gradient">${t("渐变")}</button>
              </div>
              <div class="accent-editor__acts">
                <button class="btn btn--subtle btn--sm accent-editor__pick" type="button"
                        data-act="pick-bg" ${s.backgroundImage || wallpaperAccent(s.wallpaper) ? "" : "disabled"}>
                  <svg class="icon icon--s"><use href="#i-image"/></svg>${t("从背景取色")}
                </button>
                <button class="btn btn--subtle btn--sm accent-editor__pick accent-editor__pick--ai"
                        type="button" data-act="pick-ai"
                        title="${t("用「看板娘 · 对话设置」里的 AI 接口取色")}">
                  <svg class="icon icon--s"><use href="#i-spark"/></svg><span data-ai-pick-label>${t("AI 取色")}</span>
                </button>
              </div>
            </div>
            <div class="accent-solid" data-accent-solid ${accentStyle.mode === "gradient" ? "hidden" : ""}>
              <div class="swatch-row" data-swatches>
                ${ACCENT_PRESETS.map(
                  (c) =>
                    H`<button class="swatch ${c.value === accent ? "is-active" : ""}"
                       type="button" data-color="${c.value}" title="${t(c.name)}"
                       style="background:${c.value}"></button>`
                ).join("")}
                <label class="swatch swatch--pick ${isPreset ? "" : "is-active"}"
                       data-swatch-pick title="${t("打开取色板挑颜色")}"
                       style="${isPreset ? "" : H`background:${escapeHtml(accent)}`}">
                  <input type="color" value="${escapeHtml(accent)}" data-color-pick aria-label="${t("自定义主题色")}">
                </label>
              </div>
              <input class="accent-hex" data-accent-hex maxlength="7" spellcheck="false"
                     value="${escapeHtml(accent)}" placeholder="#c084fc"
                     aria-label="${t("自定义颜色，填 #rrggbb")}">
            </div>
            <div class="accent-gradient" data-accent-gradient ${accentStyle.mode === "solid" ? "hidden" : ""}>
              <div class="accent-stops" data-accent-stops>
                ${gradColors
                  .map(
                    (c, i) => H`<span class="accent-stop" style="--stop:${c}">
                      <span class="accent-stop__chip" title="${t("打开取色板挑颜色")}">
                        <input type="color" value="${c}" data-accent-stop="${i}"
                               aria-label="${t("渐变颜色 {n}", { n: i + 1 })}">
                      </span>
                      <input class="accent-hex accent-hex--stop" value="${c}" data-accent-stop-hex="${i}"
                             maxlength="7" spellcheck="false" aria-label="${t("渐变颜色 {n}", { n: i + 1 })}">
                      <button class="accent-stop__del" type="button" data-accent-stop-del="${i}"
                              title="${t("移除这个颜色")}" aria-label="${t("移除这个颜色")}"
                              ${gradColors.length <= 2 ? "disabled" : ""}>
                        <svg class="icon icon--s"><use href="#i-close"/></svg>
                      </button>
                    </span>`
                  )
                  .join("")}
              </div>
              <div class="accent-gradient__foot">
                <button class="btn btn--subtle btn--sm" type="button" data-accent-add
                        ${gradColors.length >= 5 ? "disabled" : ""}>${t("添加颜色")}</button>
                <div class="grad-presets" data-accent-presets>
                  ${ACCENT_GRADIENTS.map(
                    (g) =>
                      H`<button class="grad-preset" type="button"
                        data-accent-preset="${g.colors.join(",")}"
                        style="background:linear-gradient(135deg, ${g.colors.join(", ")})"
                        title="${t(g.name)}" aria-label="${t(g.name)}"></button>`
                  ).join("")}
                </div>
              </div>
            </div>
          </div>
        </div>
        <div class="setting-row setting-row--stack">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("背景壁纸")}</div>
            <div class="setting-row__desc">${t("云母（Mica）底层的取色来源；也可以换成自己的图片（没选过时跟随站点默认）")}</div>
          </div>
          <div class="wallpaper-row" data-wallpapers>
            ${WALLPAPERS.map(
              (w) =>
                H`<button class="wallpaper-opt wp-${w.id} ${w.id === wallpaper ? "is-active" : ""}"
                   type="button" data-wallpaper="${w.id}" title="${t(w.name)}">
                   <span class="wallpaper-opt__name">${t(w.name)}</span>
                 </button>`
            ).join("")}
            <button class="wallpaper-opt wp-custom ${wallpaper === "custom" ? "is-active" : ""}"
                    type="button" data-wallpaper="custom" data-bg-tile title="${t("上传自己的背景图")}">
              <span class="wp-custom__thumb" data-bg-thumb
                    ${s.backgroundImage ? H`style="background-image:url('${escapeHtml(s.backgroundImage)}')"` : ""}></span>
              <svg class="icon icon--s wp-custom__plus" data-bg-plus ${s.backgroundImage ? "hidden" : ""}><use href="#i-plus"/></svg>
              <span class="wallpaper-opt__name" data-bg-name>${s.backgroundImage ? t("自定义") : t("上传图片")}</span>
              <span class="wp-custom__busy" data-bg-busy hidden><span class="spinner"></span></span>
            </button>
          </div>
        </div>
        <div class="wallpaper-actions" data-bg-actions ${s.backgroundImage ? "" : "hidden"}>
          <button class="btn btn--subtle btn--sm" type="button" data-act="bg-replace">${t("换一张")}</button>
          <button class="btn btn--subtle btn--sm" type="button" data-act="bg-remove">${t("移除图片")}</button>
          <span class="muted" data-bg-note>${t("上传后会从图片里取出现最多的颜色当主题色")}</span>
        </div>
        <input type="file" accept="image/*" hidden data-bg-input>
        <div class="setting-row setting-row--opacity">
          <div class="setting-row__main">
            <div class="setting-row__label">${t("模块不透明度")}</div>
            <div class="setting-row__desc">${t("分别控制各块背景的实心程度，0% 完全透明；卡片以当前默认观感为 100%，往下拖会越来越透")}</div>
          </div>
          <div class="opacity-list" data-opacity-list>
            ${opacityRows
              .map(
                (r) => H`<label class="opacity-item">
                  <span class="opacity-item__name">${t(r.name)}</span>
                  <input type="range" min="0" max="100" step="1" value="${r.value}"
                         data-opacity="${r.key}" style="--fill:${r.value}%"
                         aria-label="${t("{name} 不透明度", { name: t(r.name) })}">
                  <span class="opacity-item__val" data-opacity-val="${r.key}">${r.value}%</span>
                </label>`
              )
              .join("")}
            <div class="opacity-foot">
              <span class="muted">${t("调低后壁纸会透出来，文字对比度也会下降")}</span>
              <button class="btn btn--subtle btn--sm" type="button" data-act="opacity-reset">${t("恢复默认")}</button>
            </div>
          </div>
        </div>
      </div>
    </section>`;

  const keep = signal ? { signal } : {};

  const settingsNow = () => store.get().user?.settings || current;

  function applyLocal(patch) {
    const user = store.get().user;
    if (!user) return;
    const next = { ...(user.settings || {}), ...patch };
    user.settings = next;
    current = next;
    store.set({ user: { ...user } });
    applyAppearance(next);
  }

  function applyServerSettings(next, { merge = true } = {}) {
    if (!next) return;
    const old = store.get().user?.settings || {};
    const merged = merge ? { ...old, ...next } : { ...next };
    const user = store.get().user;
    const ctx = store.get().admin || {};
    if (ctx.admin) ctx.admin.settings = merged;
    if (user) {
      user.settings = merged;
      store.set({ user: { ...user }, admin: { ...ctx } });
      applyAppearance(merged);
    }
    current = merged;
  }

  async function persist(patch) {
    applyLocal(patch);
    try {
      const res = await api.patch("/api/admin/me/settings", patch);
      if (res?.settings) applyServerSettings(res.settings);
    } catch {
      Toast.error(t("设置已应用，但同步到服务器失败"));
    }
  }

  root.querySelectorAll("[data-lang]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.dataset.lang;
      if (!id || id === getLang()) return;
      applyLocal({ language: id });
      setLang(id);
      try {
        const res = await api.patch("/api/admin/me/settings", { language: id });
        if (res?.settings) applyServerSettings(res.settings);
      } catch {
        Toast.error(t("语言设置没同步到服务器，本次已切换"));
      }
    }, keep);
  });

  /* --- 主题模式 --- */
  const seg = root.querySelector("[data-theme-seg]");
  const thumb = root.querySelector("[data-thumb]");
  const segBtns = [...seg.querySelectorAll("[data-mode]")];

  function layoutThumb() {
    const active = segBtns.find((b) => b.classList.contains("is-active"));
    if (!active) return;
    if (!seg.offsetParent) return;
    thumb.style.width = `${active.offsetWidth}px`;
    thumb.style.transform = `translateX(${active.offsetLeft - thumb.offsetLeft}px)`;
  }

  segBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      const value = Number(btn.dataset.mode);
      segBtns.forEach((b) => b.classList.toggle("is-active", b === btn));
      layoutThumb();
      persist({ themeMode: value });
      syncWallpaperTiles();
    }, keep);
  });

  const modeDesc = root.querySelector("[data-theme-mode-desc]");
  const MODE_DESC_DEFAULT = t("跟随系统时会随系统深色模式自动切换");

  function syncThemeLock() {
    const cur = settingsNow();
    const wp =
      cur.wallpaper === "custom" && !cur.backgroundImage
        ? "sakura"
        : cur.wallpaper || "sakura";
    const tone = wallpaperTone(wp);
    const locked = Boolean(tone) && wp !== "black" && wp !== "white";
    segBtns.forEach((b) => {
      b.disabled = locked;
      if (locked) b.classList.toggle("is-active", b.dataset.mode === String(tone === "dark" ? 1 : 0));
    });
    seg.classList.toggle("is-locked", locked);
    layoutThumb();
    if (modeDesc) {
      if (locked) {
        modeDesc.textContent = t(
          tone === "dark"
            ? "当前壁纸是深色，界面固定深色；换回樱雾或素色可跟随上面的设置"
            : "当前壁纸是浅色，界面固定浅色；换回樱雾或素色可跟随上面的设置"
        );
      } else if (wp === "black" || wp === "white") {
        modeDesc.textContent = t("黑 / 白壁纸跟随主题模式：暗色用黑底，亮色用白底");
      } else {
        modeDesc.textContent = MODE_DESC_DEFAULT;
      }
    }
  }
  syncThemeLock();

  /* --- 主题风格 --- */
  const styleSeg = root.querySelector("[data-style-seg]");
  const styleThumb = root.querySelector("[data-style-thumb]");
  const styleBtns = [...styleSeg.querySelectorAll("[data-style-id]")];

  function layoutStyleThumb() {
    const active = styleBtns.find((b) => b.classList.contains("is-active"));
    if (!active) return;
    if (!styleSeg.offsetParent) return;
    styleThumb.style.width = `${active.offsetWidth}px`;
    styleThumb.style.transform = `translateX(${active.offsetLeft - styleThumb.offsetLeft}px)`;
  }

  styleBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      styleBtns.forEach((b) => b.classList.toggle("is-active", b === btn));
      layoutStyleThumb();
      persist({ themeStyle: btn.dataset.styleId });
    }, keep);
  });

  /* --- 字体大小 --- */
  const fontSeg = root.querySelector("[data-font-seg]");
  const fontThumb = root.querySelector("[data-font-thumb]");
  const fontBtns = [...fontSeg.querySelectorAll("[data-font-scale]")];

  function layoutFontThumb() {
    const active = fontBtns.find((b) => b.classList.contains("is-active"));
    if (!active) return;
    if (!fontSeg.offsetParent) return;
    fontThumb.style.width = `${active.offsetWidth}px`;
    fontThumb.style.transform = `translateX(${active.offsetLeft - fontThumb.offsetLeft}px)`;
  }

  fontBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      fontBtns.forEach((b) => b.classList.toggle("is-active", b === btn));
      layoutFontThumb();
      persist({ fontScale: Number(btn.dataset.fontScale) });
    }, keep);
  });

  function snapSegs() {
    const els = [thumb, styleThumb, fontThumb].filter(Boolean);
    els.forEach((el) => {
      el.style.transition = "none";
    });
    layoutThumb();
    layoutStyleThumb();
    layoutFontThumb();
    void styleSeg.offsetWidth;
    els.forEach((el) => {
      el.style.transition = "";
    });
  }
  snapSegs();

  const styleFlip = new MutationObserver(() => {
    if (signal?.aborted) return;
    snapSegs();
  });
  styleFlip.observe(document.documentElement, { attributes: true, attributeFilter: ["data-style"] });
  if (signal) signal.addEventListener("abort", () => styleFlip.disconnect());

  /* --- 主题色：单色 / 渐变 --- */
  const solidPane = root.querySelector("[data-accent-solid]");
  const gradPane = root.querySelector("[data-accent-gradient]");
  const stopsBox = root.querySelector("[data-accent-stops]");
  const addStopBtn = root.querySelector("[data-accent-add]");
  const modeBtns = [...root.querySelectorAll("[data-accent-mode-btn]")];
  const pickInput = root.querySelector("[data-color-pick]");
  const pickSwatch = root.querySelector("[data-swatch-pick]");
  const pickFromBg = root.querySelector('[data-act="pick-bg"]');
  const aiPick = root.querySelector('[data-act="pick-ai"]');
  const aiPickLabel = root.querySelector("[data-ai-pick-label]");
  const hexInput = root.querySelector("[data-accent-hex]");

  let editColors = [...gradColors];
  const currentAccent = () => (settingsNow().accentColor || accent).toLowerCase();

  function normalizeHex(raw) {
    let hex = String(raw || "").trim().toLowerCase().replace(/\s+/g, "");
    if (!hex) return "";
    if (!hex.startsWith("#")) hex = `#${hex}`;
    if (/^#[0-9a-f]{3}$/.test(hex)) {
      hex = `#${hex
        .slice(1)
        .split("")
        .map((c) => c + c)
        .join("")}`;
    }
    return /^#[0-9a-f]{6}$/.test(hex) ? hex : "";
  }

  function cleanColors(list) {
    return [
      ...new Set(
        list.map((c) => String(c || "").toLowerCase()).filter((c) => /^#[0-9a-f]{6}$/.test(c))
      ),
    ].slice(0, 5);
  }

  function saveAccent(mode, colors) {
    const list = cleanColors(colors);
    const finalColors = list.length ? list : [currentAccent()];
    const realMode = mode === "gradient" && finalColors.length >= 2 ? "gradient" : "solid";
    persist({
      accentColor: finalColors[0],
      accentStyle: { mode: realMode, colors: finalColors },
    });
  }

  function markAccent(color) {
    const hex = (color || "").toLowerCase();
    const preset = ACCENT_PRESETS.find((c) => c.value.toLowerCase() === hex);
    root.querySelectorAll("[data-color]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.color.toLowerCase() === hex);
    });
    if (pickSwatch) {
      pickSwatch.classList.toggle("is-active", !preset);
      pickSwatch.style.background = preset ? "" : hex;
    }
    if (pickInput) pickInput.value = hex;
    if (hexInput) hexInput.value = hex;
  }

  function paintStops() {
    if (!stopsBox) return;
    stopsBox.innerHTML = editColors
      .map(
        (color, index) => H`<span class="accent-stop" style="--stop:${color}">
          <span class="accent-stop__chip" title="${t("打开取色板挑颜色")}">
            <input type="color" value="${color}" data-accent-stop="${index}"
                   aria-label="${t("渐变颜色 {n}", { n: index + 1 })}">
          </span>
          <input class="accent-hex accent-hex--stop" value="${color}" data-accent-stop-hex="${index}"
                 maxlength="7" spellcheck="false" aria-label="${t("渐变颜色 {n}", { n: index + 1 })}">
          <button class="accent-stop__del" type="button" data-accent-stop-del="${index}"
                  title="${t("移除这个颜色")}" aria-label="${t("移除这个颜色")}"
                  ${editColors.length <= 2 ? "disabled" : ""}>
            <svg class="icon icon--s"><use href="#i-close"/></svg>
          </button>
        </span>`
      )
      .join("");
    if (addStopBtn) addStopBtn.disabled = editColors.length >= 5;
  }

  function paintMode(mode) {
    modeBtns.forEach((btn) => btn.classList.toggle("is-active", btn.dataset.accentModeBtn === mode));
    if (solidPane) solidPane.hidden = mode !== "solid";
    if (gradPane) gradPane.hidden = mode !== "gradient";
  }

  function ensureGradientColors() {
    if (editColors.length >= 2) return;
    const base = editColors[0] || currentAccent();
    editColors = [base, accentCompanion(base)];
    paintStops();
  }

  function applyGradient(colors) {
    editColors = cleanColors(colors);
    ensureGradientColors();
    paintMode("gradient");
    paintStops();
    saveAccent("gradient", editColors);
  }

  window.addEventListener(
    "accent:change",
    () => {
      const live = accentStyleOf(settingsNow());
      const first = live.colors[0] || currentAccent();
      editColors = live.mode === "gradient" ? [...live.colors] : [first, accentCompanion(first)];
      paintMode(live.mode);
      paintStops();
      markAccent(first);
    },
    keep
  );

  modeBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.dataset.accentModeBtn;
      if (mode === "gradient") ensureGradientColors();
      paintMode(mode);
      const main = editColors[0] || currentAccent();
      if (mode === "solid") markAccent(main);
      saveAccent(mode, mode === "solid" ? [main] : editColors);
    }, keep);
  });

  function applyAccent(color) {
    const hex = String(color || "").toLowerCase();
    if (!/^#[0-9a-f]{6}$/.test(hex)) return;
    markAccent(hex);
    editColors = [hex];
    persist({ accentColor: hex, accentStyle: { mode: "solid", colors: [hex] } });
  }

  root.querySelectorAll("[data-color]").forEach((btn) => {
    btn.addEventListener("click", () => applyAccent(btn.dataset.color), keep);
  });

  const previewSolid = (hex) =>
    applyLocal({ accentColor: hex, accentStyle: { mode: "solid", colors: [hex] } });

  pickInput?.addEventListener("input", () => {
    const hex = pickInput.value.toLowerCase();
    markAccent(hex);
    previewSolid(hex);
  }, keep);
  pickInput?.addEventListener("change", () => applyAccent(pickInput.value), keep);

  let hexTimer = 0;
  hexInput?.addEventListener("input", () => {
    const hex = normalizeHex(hexInput.value);
    if (!hex) return;
    window.clearTimeout(hexTimer);
    hexTimer = window.setTimeout(() => {
      markAccent(hex);
      editColors = [hex];
      previewSolid(hex);
    }, 160);
  }, keep);
  hexInput?.addEventListener("change", () => {
    const hex = normalizeHex(hexInput.value);
    window.clearTimeout(hexTimer);
    if (!hex) {
      Toast.warn(t("色值要写成 #rrggbb 这样"));
      hexInput.value = currentAccent();
      return;
    }
    applyAccent(hex);
  }, keep);
  hexInput?.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    hexInput.blur();
  }, keep);

  stopsBox?.addEventListener("input", (event) => {
    const input = event.target.closest("[data-accent-stop]");
    if (!input) return;
    const index = Number(input.dataset.accentStop);
    if (!Number.isInteger(index) || index < 0 || index >= editColors.length) return;
    editColors[index] = input.value.toLowerCase();
    const stop = input.closest(".accent-stop");
    stop?.style.setProperty("--stop", editColors[index]);
    const hexField = stop?.querySelector("[data-accent-stop-hex]");
    if (hexField) hexField.value = editColors[index];
    applyLocal({ accentColor: editColors[0], accentStyle: { mode: "gradient", colors: [...editColors] } });
  }, keep);
  stopsBox?.addEventListener("change", (event) => {
    if (!event.target.closest("[data-accent-stop]")) return;
    saveAccent("gradient", editColors);
  }, keep);
  stopsBox?.addEventListener("input", (event) => {
    const field = event.target.closest("[data-accent-stop-hex]");
    if (!field) return;
    const index = Number(field.dataset.accentStopHex);
    const hex = normalizeHex(field.value);
    if (!Number.isInteger(index) || index < 0 || index >= editColors.length || !hex) return;
    editColors[index] = hex;
    const stop = field.closest(".accent-stop");
    stop?.style.setProperty("--stop", hex);
    const chip = stop?.querySelector("[data-accent-stop]");
    if (chip) chip.value = hex;
    applyLocal({ accentColor: editColors[0], accentStyle: { mode: "gradient", colors: [...editColors] } });
  }, keep);
  stopsBox?.addEventListener("change", (event) => {
    const field = event.target.closest("[data-accent-stop-hex]");
    if (!field) return;
    const index = Number(field.dataset.accentStopHex);
    const hex = normalizeHex(field.value);
    if (!hex) {
      Toast.warn(t("色值要写成 #rrggbb 这样"));
      field.value = editColors[index] || "";
      return;
    }
    editColors[index] = hex;
    field.value = hex;
    paintStops();
    saveAccent("gradient", editColors);
  }, keep);
  stopsBox?.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !event.target.closest("[data-accent-stop-hex]")) return;
    event.preventDefault();
    event.target.blur();
  }, keep);
  stopsBox?.addEventListener("click", (event) => {
    const del = event.target.closest("[data-accent-stop-del]");
    if (!del || editColors.length <= 2) return;
    const index = Number(del.dataset.accentStopDel);
    editColors.splice(index, 1);
    paintStops();
    saveAccent("gradient", editColors);
  }, keep);

  addStopBtn?.addEventListener("click", () => {
    if (editColors.length >= 5) return;
    editColors.push(accentCompanion(editColors[editColors.length - 1] || currentAccent()));
    paintStops();
    saveAccent("gradient", editColors);
  }, keep);

  root.querySelectorAll("[data-accent-preset]").forEach((btn) => {
    btn.addEventListener("click", () => applyGradient(btn.dataset.accentPreset.split(",")), keep);
  });

  const activeImage = () => {
    const cur = settingsNow();
    return cur.wallpaper === "custom" ? cur.backgroundImage || "" : "";
  };

  pickFromBg?.addEventListener("click", async () => {
    const url = activeImage();
    if (!url && wallpaperAccent(document.documentElement.dataset.wallpaper) == null) {
      Toast.error(t("先上传一张背景图"));
      return;
    }
    pickFromBg.disabled = true;
    try {
      let colors;
      if (url) {
        const img = await loadImageUrl(url);
        colors = dominantColors(img, 3);
      } else {
        const canvas = presetBackdropCanvas(
          document.documentElement.dataset.wallpaper,
          document.documentElement.dataset.theme
        );
        colors = canvas ? dominantColors(canvas, 3) : [];
      }
      if (!colors.length) {
        const fallback = wallpaperAccent(document.documentElement.dataset.wallpaper);
        if (fallback) {
          applyAccent(fallback);
          Toast.success(t("纯色壁纸取不出渐变，主题色已换成它的搭配色"));
          return;
        }
        Toast.error(t("这张图取不出颜色，换一张试试"));
        return;
      }
      applyGradient(colors);
      Toast.success(t("已从背景取到 {n} 个颜色，也可以自己调整", { n: editColors.length }));
    } catch {
      Toast.error(t("背景图读取失败，请重新上传"));
    } finally {
      pickFromBg.disabled = false;
    }
  }, keep);

  const accentModeNow = () => (gradPane && !gradPane.hidden ? "gradient" : "solid");

  async function pickAccentByAi() {
    if (!aiPick || aiPick.disabled) return;
    const url = activeImage();
    const presetId = document.documentElement.dataset.wallpaper;
    if (!url && wallpaperAccent(presetId) == null) {
      Toast.warn(t("还没设置背景图，AI 取色用不了（去「设置 → 外观」换一张自定义背景图）"));
      return;
    }
    aiPick.disabled = true;
    if (aiPickLabel) aiPickLabel.textContent = t("AI 正在挑颜色…");
    try {
      let cfg = null;
      try {
        const res = await api.get("/api/admin/me/ai/config");
        cfg = res?.config ?? res;
      } catch {
        cfg = null;
      }
      if (cfg && cfg.aiEnabled === false) {
        Toast.warn(t("管理员已关闭 AI 功能"));
        return;
      }
      if (cfg && cfg.ready === false) {
        Toast.warn(t("还没填 AI 接口，去「个人设置 → 看板娘设置」填好就能取色啦~"));
        return;
      }
      let candidates;
      let image;
      if (url) {
        const img = await loadImageUrl(url);
        candidates = dominantColors(img, 8);
        image = snapshotDataUrl(img, 768, 0.82);
      } else {
        const canvas = presetBackdropCanvas(presetId, document.documentElement.dataset.theme);
        candidates = canvas ? dominantColors(canvas, 8) : [];
        image = canvas ? snapshotDataUrl(canvas, 768, 0.82) : "";
      }
      if (!image) {
        Toast.error(t("背景图读取失败，请重新上传"));
        return;
      }
      const result = await api.post("/api/admin/me/ai/accent", {
        mode: accentModeNow(),
        image,
        candidates,
        lang: getLang(),
      });
      const colors = Array.isArray(result?.colors) ? result.colors : [];
      if (!colors.length) {
        Toast.error(t("AI 没挑出可用的颜色，换个模型再试试"));
        return;
      }
      if (result.mode === "gradient" && colors.length >= 2) applyGradient(colors);
      else applyAccent(colors[0]);
      if (result.source === "sampled") {
        Toast.warn(t("模型没返回颜色，先用从背景图里提取的颜色；想更准可以换个模型再试"));
        return;
      }
      Toast.success(
        colors.length > 1
          ? t("AI 挑了 {n} 个颜色，不满意可以自己改", { n: colors.length })
          : t("AI 挑了 {color}，不满意可以自己改", { color: colors[0] })
      );
    } catch (err) {
      Toast.error(err?.message || t("AI 取色失败了，稍后再试"));
    } finally {
      aiPick.disabled = false;
      if (aiPickLabel) aiPickLabel.textContent = t("AI 取色");
    }
  }
  aiPick?.addEventListener("click", pickAccentByAi, keep);

  /* --- 壁纸：预设 / 自定义图片 --- */
  const wpButtons = [...root.querySelectorAll("[data-wallpaper]")];
  const bgInput = root.querySelector("[data-bg-input]");
  const bgTile = root.querySelector("[data-bg-tile]");
  const bgBusy = root.querySelector("[data-bg-busy]");
  const bgThumb = root.querySelector("[data-bg-thumb]");
  const bgName = root.querySelector("[data-bg-name]");
  const bgActions = root.querySelector("[data-bg-actions]");

  function syncWallpaperTiles() {
    const wp = settingsNow().wallpaper || "sakura";
    const eff = effectiveWallpaper(wp, document.documentElement.dataset.theme);
    wpButtons.forEach((b) => b.classList.toggle("is-active", b.dataset.wallpaper === eff));
  }
  syncWallpaperTiles();

  function selectWallpaper(id) {
    wpButtons.forEach((b) => b.classList.toggle("is-active", b.dataset.wallpaper === id));
    const patch = { wallpaper: id };
    if (id === "black") patch.themeMode = 1;
    else if (id === "white") patch.themeMode = 0;
    const companion = id === "custom" ? null : wallpaperAccent(id);
    if (companion && !settingsNow().accentCustom) {
      patch.accentColor = companion;
      patch.accentStyle = { mode: "solid", colors: [companion] };
      markAccent(companion);
    }
    persist(patch);
    syncThemeLock();
    syncWallpaperTiles();
  }

  function openBgPicker() {
    bgInput?.click();
  }

  wpButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.dataset.wallpaper;
      if (id === "custom" && !settingsNow().backgroundImage) {
        openBgPicker();
        return;
      }
      selectWallpaper(id);
    }, keep);
  });

  function refreshBackgroundUi(settings) {
    const url = settings?.backgroundImage || "";
    if (bgThumb) bgThumb.style.backgroundImage = url ? H`url("${url}")` : "";
    const plus = root.querySelector("[data-bg-plus]");
    if (plus) plus.hidden = !!url;
    if (bgName) bgName.textContent = url ? t("自定义") : t("上传图片");
    if (bgActions) bgActions.hidden = !url;
    if (pickFromBg) {
      pickFromBg.disabled =
        !url && wallpaperAccent(document.documentElement.dataset.wallpaper) == null;
    }
  }

  bgInput?.addEventListener("change", async () => {
    const file = bgInput.files?.[0];
    bgInput.value = "";
    if (!file) return;
    if (!/^image\//.test(file.type)) {
      Toast.error(t("请选择图片文件"));
      return;
    }
    if (file.size > 16 * 1024 * 1024) {
      Toast.error(t("图片太大了，请选 16 MB 以内的"));
      return;
    }
    if (bgBusy) bgBusy.hidden = false;
    if (bgTile) bgTile.classList.add("is-busy");
    let bitmap = null;
    try {
      const prepared = await prepareBackground(file);
      bitmap = prepared.bitmap;
      const res = await api.raw("/api/admin/me/background", prepared.blob, "PUT");
      applyServerSettings(res.settings || {});
      refreshBackgroundUi(settingsNow());
      selectWallpaper("custom");
      if (bitmap && res.settings?.backgroundImage) {
        rememberBackgroundLuma(res.settings.backgroundImage, bitmap);
      }
      const colors = bitmap ? dominantColors(bitmap, 3) : [];
      if (colors.length) {
        applyGradient(colors);
        Toast.success(t("背景已更新，主题色改用图片渐变"));
      } else {
        Toast.success(t("背景已更新"));
      }
    } catch (err) {
      Toast.error(err?.message || t("背景上传失败"));
    } finally {
      bitmap?.close?.();
      if (bgBusy) bgBusy.hidden = true;
      if (bgTile) bgTile.classList.remove("is-busy");
    }
  }, keep);

  root.querySelector('[data-act="bg-replace"]')?.addEventListener("click", openBgPicker, keep);

  root.querySelector('[data-act="bg-remove"]')?.addEventListener("click", async () => {
    const ok = await Dialog.confirm({
      title: t("移除背景图片"),
      message: t("移除后回到默认壁纸，图片文件会从服务器上删掉。"),
      confirmText: t("移除"),
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await api.del("/api/admin/me/background");
      applyServerSettings(res.settings || {});
      refreshBackgroundUi(settingsNow());
      selectWallpaper(settingsNow().wallpaper || "sakura");
      Toast.success(t("背景图片已移除"));
    } catch (err) {
      Toast.error(err?.message || t("操作失败"));
    }
  }, keep);

  /* --- 模块不透明度 --- */
  const opInputs = [...root.querySelectorAll("[data-opacity]")];
  const currentOpacity = () => ({ ...(settingsNow().surfaceOpacity || {}) });

  function paintOpacity(input) {
    const value = clampPercent(input.value);
    input.style.setProperty("--fill", `${value}%`);
    const out = root.querySelector(`[data-opacity-val="${input.dataset.opacity}"]`);
    if (out) out.textContent = `${value}%`;
  }

  opInputs.forEach((input) => {
    paintOpacity(input);
    input.addEventListener("input", () => {
      paintOpacity(input);
      applyLocal({
        surfaceOpacity: { ...currentOpacity(), [input.dataset.opacity]: clampPercent(input.value) },
      });
    }, keep);
    input.addEventListener("change", () => {
      persist({ surfaceOpacity: currentOpacity() });
    }, keep);
  });

  root.querySelector('[data-act="opacity-reset"]')?.addEventListener("click", () => {
    opInputs.forEach((input) => {
      input.value = surfaceDefault(input.dataset.opacity);
      paintOpacity(input);
    });
    persist({ surfaceOpacity: {} });
  }, keep);

  return () => {
    styleFlip.disconnect();
  };
}
