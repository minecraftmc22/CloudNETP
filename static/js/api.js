/**
 * 后端接口封装 + 通用格式化工具
 */
import { t } from "./i18n.js";

export class ApiError extends Error {
  constructor(message, status = 0, code = 0, payload = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code || status;
    // 原始响应体：登录失败要靠 needCaptcha 判断是否弹验证码
    this.payload = payload;
  }
}

async function request(path, { method = "GET", body, headers = {}, raw = false } = {}) {
  const opts = {
    method,
    headers: { Accept: "application/json", ...headers },
    credentials: "same-origin",
  };

  if (body !== undefined && body !== null) {
    if (raw) {
      opts.body = body;
      opts.headers["Content-Type"] = body.type || "application/octet-stream";
    } else {
      opts.body = JSON.stringify(body);
      opts.headers["Content-Type"] = "application/json";
    }
  }

  let res;
  try {
    res = await fetch(path, opts);
  } catch {
    throw new ApiError(t("网络连接失败，请检查服务是否在运行"), 0);
  }

  const ct = res.headers.get("content-type") || "";
  const data = ct.includes("application/json") ? await res.json().catch(() => null) : null;

  if (!res.ok) {
    // 管理员登录/交接接口自己的 401 由登录页处理，不触发普通用户的会话过期弹回
    const adminMode = document.documentElement.dataset.adminMode === "1";
    const adminApi = path.startsWith("/api/admin/");
    if (
      res.status === 401 &&
      !path.startsWith("/api/auth/") &&
      !path.startsWith("/api/admin/auth/") &&
      (!adminMode || adminApi)
    ) {
      window.dispatchEvent(new CustomEvent("session:expired"));
    }
    // 封禁是「有身份但不能用」，跟普通 403 不是一回事：广播出去让外壳弹提示
    if (res.status === 403 && data?.detail?.code === "banned") {
      window.dispatchEvent(new CustomEvent("session:banned", { detail: data.detail }));
    }
    throw new ApiError(errorText(data, res.status), res.status, data?.code, data);
  }
  return data;
}

/** 把后端各种形态的 detail 统一成可读文案（422 校验错误是数组）
 *
 * 后端的报错文案都是中文原文：字典里有就换成英文、没有就原样返回。
 * 这样新加的后端报错不用改后端代码也能被翻，翻不到的仍可读。
 */
function errorText(data, status) {
  const detail = data?.detail;
  if (typeof detail === "string" && detail) return t(detail);
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => (typeof item === "string" ? item : item?.msg || item?.loc?.join(".") || ""))
      .filter(Boolean);
    if (parts.length) return t("参数有误：{parts}", { parts: parts.map((part) => t(part)).join(t("；")) });
  }
  if (detail && typeof detail === "object") {
    // 结构化 detail（例如封禁信息）里带 message，优先用它，别把 JSON 甩给用户
    if (typeof detail.message === "string" && detail.message) return t(detail.message);
    return JSON.stringify(detail);
  }
  return t("请求失败（{status}）", { status });
}

export const api = {
  get: (p) => request(p),
  post: (p, body) => request(p, { method: "POST", body }),
  put: (p, body) => request(p, { method: "PUT", body }),
  patch: (p, body) => request(p, { method: "PATCH", body }),
  del: (p, body) => request(p, { method: "DELETE", body }),
  raw: (p, blob, method = "PUT") => request(p, { method, body: blob, raw: true }),
};

/* ------------------------------------------------------------------ */
/* 格式化                                                             */
/* ------------------------------------------------------------------ */
const UNITS = ["B", "KB", "MB", "GB", "TB"];

export function formatBytes(bytes) {
  if (bytes === null || bytes === undefined || bytes === "") return "—";
  let n = Number(bytes);
  if (!Number.isFinite(n)) return "—";
  if (n < 1024) return `${n} B`;
  let i = 0;
  while (n >= 1024 && i < UNITS.length - 1) {
    n /= 1024;
    i += 1;
  }
  return `${n >= 100 ? Math.round(n) : n.toFixed(1)} ${UNITS[i]}`;
}

export function percent(part, total) {
  if (!total) return 0;
  return Math.min(100, Math.max(0, Math.round((part / total) * 100)));
}

export function formatSpeed(bytesPerSecond) {
  const value = Number(bytesPerSecond) || 0;
  if (value < 1) return "";
  return `${formatBytes(value)}/s`;
}

export function formatEta(remainingBytes, bytesPerSecond) {
  const speed = Number(bytesPerSecond) || 0;
  if (speed < 1 || remainingBytes <= 0) return "";
  const seconds = Math.round(remainingBytes / speed);
  if (seconds < 60) return t("剩 {n} 秒", { n: seconds });
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return t("剩 {n} 分钟", { n: minutes });
  const hours = Math.floor(minutes / 60);
  return t("剩 {h} 小时 {m} 分", { h: hours, m: minutes % 60 });
}

export function formatTime(value) {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n) => String(n).padStart(2, "0");
  const absolute = () =>
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const now = Date.now();
  const stamp = d.getTime();
  // 未来时间（任务截止 / 开始、奖励到期）显示具体日期时间，不能落进「刚刚」
  if (stamp > now) return absolute();
  const diff = now - stamp;
  const minute = 60_000;
  if (diff < minute) return t("刚刚");
  if (diff < 60 * minute) return t("{n} 分钟前", { n: Math.floor(diff / minute) });
  if (diff < 24 * 60 * minute) return t("{n} 小时前", { n: Math.floor(diff / (60 * minute)) });
  if (diff < 7 * 24 * 60 * minute) return t("{n} 天前", { n: Math.floor(diff / (24 * 60 * minute)) });
  return absolute();
}

export function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  })[c]);
}
