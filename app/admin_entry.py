"""管理后台的自定义入口路径。

为什么放在单独模块：
- 后台独立端口默认在根路径 `/` 暴露登录页，容易被扫描到；管理员可以把它改成
  一个自定义路径（如 ``manage-9f3k``），旧路径立即 404。
- 这个设置必须在 **服务端** 判定（首页路由），并且要能被 ``user_payload`` 和
  后台设置卡复用，所以集中在这里。
- `.env` 的 ``ADMIN_ENTRY_PATH`` 是硬覆盖：万一管理员忘了自定义路径，改 .env
  并重启即可恢复，不受库里旧值影响。

只作用于「分离部署」的管理后台端口；单端口部署仍走站内 ``#/admin``。
"""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from . import settings_store
from .config import settings

STORE_KEY = "admin_entry_path"

# 只允许单词字符和连字符；长度 3-32。路径会直接进 URL，不能带斜杠/点/空格。
_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")

# 这些前缀/路径已经被站点占用，不能拿来当后台入口。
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
    """清洗入口路径；非法值返回空串（空串 = 不启用自定义入口）。"""
    text = (value or "").strip().strip("/")
    if not text:
        return ""
    if not _ENTRY_RE.fullmatch(text):
        return ""
    if text.lower() in _RESERVED:
        return ""
    return text


def env_value() -> str:
    return normalize(getattr(settings, "ADMIN_ENTRY_PATH", ""))


def resolve(db: Session | None = None) -> str:
    """当前生效的入口路径：.env 硬覆盖 > 后台设置 > 空（根路径）。"""
    env = env_value()
    if env:
        return env
    if db is None:
        return ""
    return normalize(settings_store.get_value(db, STORE_KEY))


def snapshot(db: Session, *, can_edit: bool = True) -> dict:
    """后台设置卡要的信息；密钥类字段不涉及，只回路径与来源。"""
    env = env_value()
    stored = normalize(settings_store.get_value(db, STORE_KEY))
    path = env or stored
    source = "env" if env else ("admin" if stored else "default")
    return {
        "path": path,
        "source": source,
        "locked": bool(env),
        "canEdit": bool(can_edit and not env),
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
        raise ValueError("入口路径只允许 3-32 位字母、数字、下划线或连字符，且不能使用保留路径")
    settings_store.set_value(db, STORE_KEY, text)
    return text
