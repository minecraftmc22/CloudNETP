"""管理后台的自定义入口路径与对外域名。

为什么放在单独模块：
- 后台独立端口默认在根路径 `/` 暴露登录页，容易被扫描到；管理员可以把它改成
  一个自定义路径（如 ``manage-9f3k``），旧路径立即 404。
- 后台也可以绑定一个对外域名（如 ``https://admin.example.com``）；前端
  「管理后台」入口会直接跳到这个域名，而不是「当前主机:ADMIN_PORT」。
- 这个设置必须在 **服务端** 判定（首页路由），并且要能被 ``user_payload`` 和
  后台设置卡复用，所以集中在这里。
- `.env` 的 ``ADMIN_ENTRY_PATH`` / ``ADMIN_PUBLIC_URL`` 是硬覆盖：万一管理员
  忘了配置，改 .env 并重启即可恢复，不受库里旧值影响。

只作用于「分离部署」的管理后台端口；单端口部署仍走站内 ``#/admin``。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from . import settings_store
from .config import settings

STORE_KEY = "admin_entry_path"
PUBLIC_STORE_KEY = "admin_public_url"

# 路径按 ``/`` 分段（如 ``alpha/beta/gamma``）：每段只允许字母数字、
# 下划线和连字符，不能有 . / ..、空段或反斜杠；总长与段数都有上限。
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
MAX_SEGMENTS = 6
MAX_PATH_LENGTH = 128

# 这些前缀/路径已经被站点占用，不能拿来当后台入口的第一段。
_RESERVED = {
    "api",
    "static",
    "assets",
    "live2d",
    "dav",
    "s",
    "u",
    "pickup",
    "drop",
    "terms",
    "privacy",
    "robots.txt",
    "sitemap.xml",
    "favicon.ico",
}


def normalize(value: str | None) -> str:
    """清洗入口路径；非法值返回空串（空串 = 不启用自定义入口）。

    支持多段路径（``a/b/c``）。首尾斜杠会去掉，反斜杠当分隔符处理；
    连续斜杠、``.`` / ``..``、超长、超过 6 段、首段撞保留路径都算非法。
    """
    text = (value or "").strip().replace("\\", "/").strip("/")
    if not text:
        return ""
    if len(text) > MAX_PATH_LENGTH:
        return ""
    segments = text.split("/")
    if len(segments) > MAX_SEGMENTS:
        return ""
    if any(not _SEGMENT_RE.fullmatch(segment) for segment in segments):
        return ""
    if segments[0].lower() in _RESERVED:
        return ""
    return "/".join(segments)


def env_value() -> str:
    return normalize(getattr(settings, "ADMIN_ENTRY_PATH", ""))


def normalize_public_url(value: str | None) -> str:
    """清洗后台对外域名/地址；必须是 http(s)://host[:port][/path]，无查询串。"""
    text = (value or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    if parts.query or parts.fragment:
        return ""
    path = parts.path.rstrip("/")
    if ".." in path:
        return ""
    return f"{parts.scheme}://{parts.netloc}{path}"


def env_public_url() -> str:
    return normalize_public_url(getattr(settings, "ADMIN_PUBLIC_URL", ""))


def resolve(db: Session | None = None) -> str:
    """当前生效的入口路径：.env 硬覆盖 > 后台设置 > 空（根路径）。"""
    env = env_value()
    if env:
        return env
    if db is None:
        return ""
    return normalize(settings_store.get_value(db, STORE_KEY))


def public_url(db: Session | None = None) -> str:
    """当前生效的后台对外地址：.env 硬覆盖 > 后台设置 > 空（当前主机:ADMIN_PORT）。"""
    env = env_public_url()
    if env:
        return env
    if db is None:
        return ""
    return normalize_public_url(settings_store.get_value(db, PUBLIC_STORE_KEY))


def entry_url(db: Session | None = None) -> str:
    """完整后台入口（含域名与路径，末尾带 /）；没配域名时返回空串。"""
    base = public_url(db)
    if not base:
        return ""
    path = resolve(db)
    return f"{base}/{path}/" if path else f"{base}/"


def snapshot(db: Session, *, can_edit: bool = True) -> dict:
    """后台设置卡要的信息；密钥类字段不涉及，只回路径/域名与来源。"""
    env_path = env_value()
    env_public = env_public_url()
    stored_path = normalize(settings_store.get_value(db, STORE_KEY))
    stored_public = normalize_public_url(settings_store.get_value(db, PUBLIC_STORE_KEY))
    path = env_path or stored_path
    public = env_public or stored_public
    path_source = "env" if env_path else ("admin" if stored_path else "default")
    public_source = "env" if env_public else ("admin" if stored_public else "default")
    return {
        "path": path,
        "source": path_source,
        "locked": bool(env_path),
        "pathLocked": bool(env_path),
        "publicUrl": public,
        "publicSource": public_source,
        "publicLocked": bool(env_public),
        "entryUrl": f"{public}/{path}/" if public and path else (f"{public}/" if public else ""),
        "canEdit": bool(can_edit and not (env_path or env_public)),
        "canEditPath": bool(can_edit and not env_path),
        "canEditPublic": bool(can_edit and not env_public),
        "split": bool(settings.admin_split),
    }


def save(db: Session, path: str) -> str:
    """保存自定义路径；`.env` 固定时拒绝。空串 = 恢复根路径。

    只写 session，不 commit；由调用方连同审计日志一起提交。
    """
    if env_value():
        raise ValueError("入口路径已由 .env 的 ADMIN_ENTRY_PATH 固定，请修改 .env 并重启")
    raw = (path or "").strip()
    text = normalize(raw)
    if raw not in ("", "/") and not text:
        raise ValueError(
            "入口路径只允许 1-6 段、每段 1-32 位字母/数字/下划线/连字符，"
            "用 / 分隔，且首段不能使用保留路径"
        )
    settings_store.set_value(db, STORE_KEY, text)
    return text


def save_public(db: Session, url: str) -> str:
    """保存后台对外域名；`.env` 固定时拒绝。空串 = 恢复「当前主机:ADMIN_PORT」。

    只写 session，不 commit；由调用方连同审计日志一起提交。
    """
    if env_public_url():
        raise ValueError("后台域名已由 .env 的 ADMIN_PUBLIC_URL 固定，请修改 .env 并重启")
    raw = (url or "").strip()
    text = normalize_public_url(raw)
    if raw and not text:
        raise ValueError("后台域名必须是 http(s):// 开头的完整地址（可带端口/子路径），不能带查询参数")
    settings_store.set_value(db, PUBLIC_STORE_KEY, text)
    return text
