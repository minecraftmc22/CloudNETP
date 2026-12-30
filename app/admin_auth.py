"""管理后台独立认证、会话、个人设置与统一后台守卫。"""

from __future__ import annotations

import json
import logging
import math
import secrets
from typing import Any

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import admin_permissions as perms
from . import shared_state
from .config import settings
from .db import get_db
from .models import AdminAccount, AdminSession, AdminSettings, User, utcnow
from .security import (
    create_admin_token,
    create_migration_token,
    decode_admin_token,
    decode_migration_token,
    decode_token,
)

log = logging.getLogger("uvicorn.error").getChild("cloudnetp.admin_auth")

ADMIN_COOKIE_NAME = "cloudnetp_admin_session"
MIGRATION_COOKIE_NAME = "cloudnetp_admin_migration"
ADMIN_SEEN_INTERVAL = 60


# --------------------------------------------------------------------------- #
# 个人设置
# --------------------------------------------------------------------------- #
def ensure_admin_settings(db: Session, admin_id: int) -> AdminSettings:
    row = db.get(AdminSettings, admin_id)
    if row is None:
        row = AdminSettings(
            admin_id=admin_id,
            accent_style={},
            surface_opacity=None,
            mascot={},
            ai_memories=[],
        )
        db.add(row)
        db.flush()
    return row


def _mask_ai_config(cfg: Any) -> dict:
    if not isinstance(cfg, dict):
        return {}
    out = {k: v for k, v in cfg.items() if k not in ("key", "apiKey")}
    key = str(cfg.get("key") or cfg.get("apiKey") or "")
    out["hasKey"] = bool(key)
    # 库里的密钥是加密后的密文，只回固定掩码，不能把密文前后缀泄露给前端
    out["keyMasked"] = "********" if key else ""
    return out


def admin_settings_payload(db: Session, admin_id: int) -> dict:
    s = ensure_admin_settings(db, admin_id)
    return {
        "themeMode": s.theme_mode,
        "accentColor": s.accent_color,
        "accentStyle": s.accent_style or {},
        "accentCustom": bool(s.accent_custom),
        "wallpaper": s.wallpaper,
        "wallpaperCustom": bool(s.wallpaper_custom),
        "themeStyle": s.theme_style,
        "themeStyleCustom": bool(s.theme_style_custom),
        "fontScale": s.font_scale,
        "fontScaleCustom": bool(s.font_scale_custom),
        "backgroundImage": (
            f"/api/admin/me/background/{s.background_image}" if s.background_image else None
        ),
        "surfaceOpacity": s.surface_opacity or {},
        "language": s.language or "",
        "mascot": s.mascot or {},
        "aiConfig": _mask_ai_config(s.ai_config),
        "aiMemories": s.ai_memories or [],
    }


_ALLOWED_SETTINGS = {
    "theme_mode",
    "accent_color",
    "accent_custom",
    "accent_style",
    "wallpaper",
    "wallpaper_custom",
    "theme_style",
    "theme_style_custom",
    "font_scale",
    "font_scale_custom",
    "surface_opacity",
    "language",
    "mascot",
    "ai_config",
    "ai_memories",
}


def update_admin_settings(db: Session, admin_id: int, patch: dict) -> dict:
    """只允许外观/看板娘字段；其它字段一律拒绝。"""
    unknown = sorted(set(patch) - _ALLOWED_SETTINGS)
    if unknown:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"管理员个人设置只允许修改外观与看板娘设置，不支持：{', '.join(unknown)}",
        )
    row = ensure_admin_settings(db, admin_id)
    if "theme_mode" in patch and patch["theme_mode"] is not None:
        try:
            mode = int(patch["theme_mode"])
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "themeMode 只能是 0/1/2") from None
        if mode not in (0, 1, 2):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "themeMode 只能是 0/1/2")
        row.theme_mode = mode
    if "accent_color" in patch and patch["accent_color"] is not None:
        value = str(patch["accent_color"])
        if not (len(value) == 7 and value.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in value[1:])):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "主题色必须是 #rrggbb")
        row.accent_color = value.lower()
        row.accent_custom = True
    if "accent_custom" in patch and patch["accent_custom"] is not None:
        row.accent_custom = bool(patch["accent_custom"])
    if "accent_style" in patch and patch["accent_style"] is not None:
        style = patch["accent_style"]
        if not isinstance(style, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "主题色样式格式不正确")
        mode = str(style.get("mode") or "solid")
        if mode not in ("solid", "gradient"):
            mode = "solid"
        colors = [
            str(c).lower()
            for c in (style.get("colors") or [])
            if isinstance(c, str) and len(c) == 7 and c.startswith("#")
        ][:5]
        row.accent_style = {"mode": mode, "colors": colors}
    if "wallpaper" in patch and patch["wallpaper"] is not None:
        row.wallpaper = str(patch["wallpaper"])[:64]
        row.wallpaper_custom = True
    if "wallpaper_custom" in patch and patch["wallpaper_custom"] is not None:
        row.wallpaper_custom = bool(patch["wallpaper_custom"])
    if "theme_style" in patch and patch["theme_style"] is not None:
        style = str(patch["theme_style"])
        if style not in ("classic", "material", "emil"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "主题风格不正确")
        row.theme_style = style
        row.theme_style_custom = True
    if "theme_style_custom" in patch and patch["theme_style_custom"] is not None:
        row.theme_style_custom = bool(patch["theme_style_custom"])
    if "font_scale" in patch and patch["font_scale"] is not None:
        try:
            scale = int(patch["font_scale"])
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "字号缩放不正确") from None
        row.font_scale = max(75, min(180, scale))
        row.font_scale_custom = True
    if "font_scale_custom" in patch and patch["font_scale_custom"] is not None:
        row.font_scale_custom = bool(patch["font_scale_custom"])
    if "surface_opacity" in patch and patch["surface_opacity"] is not None:
        raw = patch["surface_opacity"]
        if not isinstance(raw, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "surfaceOpacity 格式不正确")
        cleaned: dict[str, int] = {}
        for key in ("nav", "titlebar", "panel", "dialog", "card"):
            val = raw.get(key)
            if (
                isinstance(val, (int, float))
                and not isinstance(val, bool)
                and math.isfinite(val)
            ):
                cleaned[key] = max(0, min(100, int(round(val))))
        row.surface_opacity = cleaned
    if "language" in patch and patch["language"] is not None:
        lang = str(patch["language"])
        if lang not in ("zh-CN", "en-US"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "界面语言不正确")
        row.language = lang
    if "mascot" in patch and patch["mascot"] is not None:
        if not isinstance(patch["mascot"], dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "看板娘设置格式不正确")
        row.mascot = dict(patch["mascot"])
    if "ai_config" in patch and patch["ai_config"] is not None:
        raw = patch["ai_config"]
        if not isinstance(raw, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "AI 配置格式不正确")
        current = dict(row.ai_config or {})
        for key, value in raw.items():
            if key in ("key", "apiKey"):
                text = str(value or "")
                if text == "__keep__" or text == "":
                    continue  # 空/占位表示不改密钥
                from .ai_service import encrypt_key

                current["key"] = encrypt_key(text.strip())
            elif key in ("baseUrl", "model", "protocol", "language"):
                current[key] = str(value or "").strip()[:300]
            else:
                current[key] = value
        row.ai_config = current
    if "ai_memories" in patch and patch["ai_memories"] is not None:
        if not isinstance(patch["ai_memories"], list):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "看板娘记忆格式不正确")
        row.ai_memories = patch["ai_memories"][:100]
    row.updated_at = utcnow()
    db.flush()
    return admin_settings_payload(db, admin_id)


# --------------------------------------------------------------------------- #
# 管理员 payload / 会话
# --------------------------------------------------------------------------- #
def admin_payload(db: Session, admin: AdminAccount) -> dict:
    effective = perms.effective_permissions(admin)
    return {
        "id": admin.id,
        "username": admin.username,
        "displayName": admin.display_name or admin.username,
        "bio": admin.bio or "",
        # 头像只能经管理员会话读取；/api/admin/me/* 路径只要求已登录管理员
        "avatarUrl": f"/api/admin/me/avatar/{admin.avatar}" if admin.avatar else None,
        "isSuper": bool(admin.is_super),
        "role": 1 if admin.is_super else 0,
        "disabled": bool(admin.disabled),
        "legacyUserId": admin.legacy_user_id,
        "lastLoginAt": admin.last_login_at.isoformat() + "Z" if admin.last_login_at else None,
        "createdAt": admin.created_at.isoformat() + "Z" if admin.created_at else None,
        "permissions": effective,
        "permissionOverrides": perms.normalize_overrides(admin.permission_overrides),
        # 兼容前端只关心「当前管理员是否有后台某功能权限」的列表形式
        "allowedPermissions": sorted(k for k, v in effective.items() if v),
        "settings": admin_settings_payload(db, admin.id),
    }


def _request_meta(request: Request) -> tuple[str, str, str]:
    ua = request.headers.get("user-agent") or ""
    ip = (request.client.host if request.client else "") or ""
    device = ua.split(")")[0][:120] if ua else ""
    return device, ua[:255], ip[:45]


def start_admin_session(db: Session, admin: AdminAccount, request: Request) -> AdminSession:
    device, ua, ip = _request_meta(request)
    sid = secrets.token_urlsafe(16)[:24]
    row = AdminSession(
        admin_id=admin.id,
        sid=sid,
        device=device,
        ua=ua,
        ip=ip,
        created_at=utcnow(),
        last_seen_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def find_admin_session(db: Session, sid: str) -> AdminSession | None:
    return db.scalar(select(AdminSession).where(AdminSession.sid == sid))


def touch_admin_session(db: Session, row: AdminSession) -> bool:
    now = utcnow()
    if row.last_seen_at and (now - row.last_seen_at).total_seconds() < ADMIN_SEEN_INTERVAL:
        return False
    row.last_seen_at = now
    return True


def revoke_all_admin_sessions(db: Session, admin_id: int) -> None:
    now = utcnow()
    for row in db.scalars(
        select(AdminSession).where(
            AdminSession.admin_id == admin_id, AdminSession.revoked_at.is_(None)
        )
    ).all():
        row.revoked_at = now


def revoke_admin_session(db: Session, admin_id: int, sid: str) -> None:
    row = find_admin_session(db, sid)
    if row and row.admin_id == admin_id and row.revoked_at is None:
        row.revoked_at = utcnow()


def _cookie_secure(request: Request) -> bool:
    return bool(settings.cookie_secure or request.url.scheme == "https")


def set_admin_cookie(response: Response, token: str, request: Request) -> None:
    response.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
        path="/",
    )


def clear_admin_cookie(response: Response) -> None:
    response.delete_cookie(ADMIN_COOKIE_NAME, path="/")


def set_migration_cookie(response: Response, token: str, request: Request) -> None:
    response.set_cookie(
        key=MIGRATION_COOKIE_NAME,
        value=token,
        max_age=1800,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
        path="/",
    )


def clear_migration_cookie(response: Response) -> None:
    response.delete_cookie(MIGRATION_COOKIE_NAME, path="/")


def issue_admin_cookie(
    db: Session, admin: AdminAccount, request: Request, response: Response
) -> AdminSession:
    row = start_admin_session(db, admin, request)
    token = create_admin_token(admin.id, admin.token_version, sid=row.sid)
    set_admin_cookie(response, token, request)
    return row


def _resolve_super_from_user_cookie(db: Session, request: Request) -> AdminAccount | None:
    """站长例外：超级管理员在普通云盘登录后，可直接进入管理后台（无需再登一次）。

    只有普通用户会话对应到「已启用的超级管理员迁移来源账号」时才放行；
    普通管理员/普通用户的前台会话一律无效，仍必须走后台独立登录。
    """
    token = request.cookies.get(settings.COOKIE_NAME)
    if not token:
        return None
    payload = decode_token(token)
    if not payload:
        return None
    user = db.get(User, int(payload.get("u") or 0))
    if user is None or int(payload.get("v") or 0) != int(user.token_version or 0):
        return None
    if user.banned:
        return None
    sid = payload.get("s")
    if sid:
        from . import session_service

        row = session_service.find_by_sid(db, str(sid))
        if not row or row.user_id != user.id or row.revoked_at is not None:
            return None
    return db.scalar(
        select(AdminAccount).where(
            AdminAccount.legacy_user_id == user.id,
            AdminAccount.is_super.is_(True),
            AdminAccount.disabled.is_(False),
        )
    )


def resolve_admin(db: Session, request: Request) -> AdminAccount:
    token = request.cookies.get(ADMIN_COOKIE_NAME)
    if not token:
        fallback = _resolve_super_from_user_cookie(db, request)
        if fallback is not None:
            return fallback
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "未登录管理后台")
    payload = decode_admin_token(token)
    if not payload:
        # 后台 cookie 失效/被删时，站长仍可用云盘会话兜底
        fallback = _resolve_super_from_user_cookie(db, request)
        if fallback is not None:
            return fallback
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "后台登录已过期，请重新登录")
    admin = db.get(AdminAccount, int(payload.get("a") or 0))
    if admin is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "管理员账号不存在")
    if admin.disabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "管理员账号已被禁用")
    if int(payload.get("v") or 0) != int(admin.token_version or 0):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "登录状态已失效，请重新登录")
    sid = payload.get("s")
    if sid:
        row = find_admin_session(db, str(sid))
        if not row or row.admin_id != admin.id or row.revoked_at is not None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "后台会话已下线，请重新登录")
        if touch_admin_session(db, row):
            db.commit()
    return admin


def resolve_migration_user(db: Session, request: Request):
    from .models import User

    token = request.cookies.get(MIGRATION_COOKIE_NAME)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "请先用旧站长账号验证身份")
    payload = decode_migration_token(token)
    if not payload:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "迁移会话已过期，请重新验证")
    user = db.get(User, int(payload.get("lu") or 0))
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "旧站长账号不存在")
    return user


def migration_login_token(legacy_user_id: int) -> str:
    return create_migration_token(legacy_user_id)


# --------------------------------------------------------------------------- #
# 后台统一守卫（挂载为 FastAPI 全局依赖）
# --------------------------------------------------------------------------- #
def _migration_error(kind: str) -> HTTPException:
    if kind == "setup":
        return HTTPException(
            status.HTTP_428_PRECONDITION_REQUIRED,
            {
                "code": "admin_setup_required",
                "message": "首次启用管理后台，请先创建站长账号",
                "migrationUrl": "/api/admin/migration/status",
            },
        )
    return HTTPException(
        status.HTTP_428_PRECONDITION_REQUIRED,
        {
            "code": "admin_migration_required",
            "message": "请先完成新版适配",
            "migrationUrl": "/api/admin/migration/status",
        },
    )


def log_admin_action(
    db: Session,
    action: str,
    admin_id: int | None = None,
    detail: Any = None,
    request: Request | None = None,
) -> None:
    """写后台审计日志：操作者落 admin_id（不再复用普通用户 user_id）。"""
    from .models import AuditLog
    from .security import client_ip

    if isinstance(detail, dict):
        detail_text = json.dumps(detail, ensure_ascii=False)
    elif detail is None:
        detail_text = None
    else:
        detail_text = str(detail)
    db.add(
        AuditLog(
            user_id=None,
            admin_id=admin_id,
            action=action[:32],
            detail=detail_text,
            ip=client_ip(request) if request else None,
            created_at=utcnow(),
        )
    )


def ensure_permission(admin: AdminAccount, key: str) -> None:
    if not perms.has_permission(admin, key):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            {
                "code": "admin_permission_denied",
                "permission": key,
                "message": "当前管理员没有该操作权限，请联系超级管理员",
            },
        )


def admin_guard(request: Request, db: Session = Depends(get_db)) -> None:
    """所有 /api/admin/* 的统一入口：迁移拦截 + 管理员会话 + 路由权限。"""
    path = request.url.path or ""
    if not (path == "/api/admin" or path.startswith("/api/admin/")):
        return
    # 登录、登出、自助信息和迁移流程使用各自认证
    if path.startswith("/api/admin/auth/") or path.startswith("/api/admin/migration/"):
        return
    # 个人设置 / 个人看板娘只要求后台会话，不再额外要权限项
    exempt_permission = path == "/api/admin/me" or path.startswith("/api/admin/me/")
    from . import admin_migration

    if admin_migration.is_setup_required(db):
        raise _migration_error("setup")
    if admin_migration.is_required(db):
        raise _migration_error("migration")
    admin = resolve_admin(db, request)
    if not exempt_permission:
        key = perms.permission_for(request.method, path)
        if not perms.has_permission(admin, key):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                {
                    "code": "admin_permission_denied",
                    "permission": key,
                    "message": "当前管理员没有该操作权限，请联系超级管理员",
                },
            )
    request.state.admin = admin
