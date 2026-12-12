/**
 * 极简状态容器：发布-订阅，不引框架
 */
export function createStore(initial) {
  let state = { ...initial };
  const listeners = new Set();

  return {
    get() {
      return state;
    },
    set(patch) {
      const next = typeof patch === "function" ? patch(state) : patch;
      state = { ...state, ...next };
      listeners.forEach((fn) => {
        try {
          fn(state);
        } catch (err) {
          console.error("[store] listener error", err);
        }
      });
      return state;
    },
    subscribe(fn) {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
  };
}

export const store = createStore({
  user: null,
  meta: null,
  route: "files",
  navCollapsed: false,
});

/**
 * 当前界面版本：在线取 /api/meta（服务端真实版本），离线退回页面里的
 * <meta name="version">。后者随发版同步，是缓存外壳自己的版本号，不能写死。
 */
export function appVersion() {
  return (
    store.get().meta?.version ||
    document.querySelector('meta[name="version"]')?.content ||
    "0.1.0"
  );
}

/** 对外站点根地址：优先用 .env 的 SITE_URL，未配置时退回当前浏览器地址。 */
export function siteOrigin() {
  const configured = store.get().meta?.siteUrl;
  const base = configured && /^https?:\/\//i.test(configured) ? configured : location.origin;
  return base.replace(/\/+$/, "");
}
