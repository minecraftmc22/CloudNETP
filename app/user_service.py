"""用户相关公共逻辑：设置初始化、序列化、审计日志。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from .models import AuditLog, User, UserSetting, utcnow
from .security import client_ip
from .settings_store import get_flag


def ensure_settings(db: Session, user_id: int) -> UserSetting:
    row = db.get(UserSetting, user_id)
    if row is None:
        row = UserSetting(user_id=user_id)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def iso(dt) -> str | None:
    return dt.isoformat(timespec="seconds") + "Z" if dt else None


def user_payload(db: Session, user: User) -> dict[str, Any]:
    s = ensure_settings(db, user.id)
    return {
        "id": user.id,
        "username": user.username,
        "displayName": user.display_name or user.username,
        "bio": user.bio or "",
        "avatarUrl": f"/api/avatar/{user.avatar}" if user.avatar else None,
        "email": user.email or "",
        "emailVerified": bool(user.email_verified),
        # 没绑邮箱时前端会在右上角提醒（可关闭）
        "needEmail": not bool(user.email),
        # 两步验证开关（第二因子清单由 /api/me/security 另行返回）
        "twoFactorEnabled": bool(user.two_factor_enabled),
        "role": user.role,
        # 超级管理员：前端据此决定是否显示「成员权限」操作
        "isSuper": bool(user.is_super),
        "quotaBytes": user.quota_bytes,
        "usedBytes": user.used_bytes,
        "banned": bool(user.banned),
        "davReady": bool(user.dav_ha1),
        # 管理员总开关（用户自己的开关在 settings.webdavEnabled）
        "davServerEnabled": get_flag(db, "webdav_enabled"),
        "createdAt": iso(user.created_at),
        "lastLoginAt": iso(user.last_login_at),
        "settings": {
            "themeMode": s.theme_mode,
            "accentColor": s.accent_color,
            "accentStyle": s.accent_style or {},
            "wallpaper": s.wallpaper,
            "backgroundImage": (
                f"/api/background/{s.background_image}" if s.background_image else None
            ),
            "showMascot": bool(s.show_mascot),
            "showPetals": bool(s.show_petals),
            "trashEnabled": bool(s.trash_enabled),
            "webdavEnabled": bool(s.webdav_enabled),
            "viewMode": s.view_mode,
            "language": s.language or "",
            "navCollapsed": bool(s.nav_collapsed),
            "shareShowName": bool(s.share_show_name),
            "lyricsStyle": s.lyrics_style or {},
            "surfaceOpacity": s.surface_opacity or {},
            # 快传接收偏好（默认允许接收、不自动同意）
            "quickReceiveEnabled": bool(s.quick_receive_enabled),
            "quickAutoAccept": bool(s.quick_auto_accept),
            # 新手教程：None=老用户不自动弹；False=新用户登录后自动弹一次
            "tutorialDone": s.tutorial_done,
            "quickInboxFolder": s.quick_inbox_folder,
            # 消息提醒：站内小卡片 / 浏览器桌面通知
            "notifyInapp": bool(s.notify_inapp),
            "notifyDesktop": bool(s.notify_desktop),
        },
    }


def log_action(
    db: Session,
    action: str,
    user_id: int | None = None,
    detail: dict | str | None = None,
    request: Request | None = None,
) -> None:
    if isinstance(detail, dict):
        detail_text = json.dumps(detail, ensure_ascii=False)
    else:
        detail_text = detail
    db.add(
        AuditLog(
            user_id=user_id,
            action=action[:32],
            detail=detail_text,
            ip=client_ip(request) if request else None,
            created_at=utcnow(),
        )
    )
