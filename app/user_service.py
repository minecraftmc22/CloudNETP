"""用户相关公共逻辑：设置初始化、序列化、审计日志。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import AdminAccount, AuditLog, QuotaGrant, User, UserSetting, utcnow
from . import admin_entry, quota_service
from .config import settings
from .security import client_ip
from .settings_store import get_flag, get_value
from . import seo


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


# 内置出厂默认：用户存的值与之相同且没改过（*_custom=False）时，采用站点默认外观
_FACTORY_WALLPAPER = "sakura"
_FACTORY_ACCENT = "#c084fc"
_FACTORY_THEME_STYLE = "classic"
_FACTORY_FONT_SCALE = 100


def _effective_appearance(db: Session, s: UserSetting) -> tuple[str, str, dict, str, int, int]:
    """合并出用户实际生效的壁纸、主题色、主题风格、主题模式与字号。

    用户在设置里动过（wallpaper_custom / accent_custom / theme_style_custom /
    font_scale_custom）就完全用自己的；否则值仍是出厂默认的话，
    换成管理员在后台设置的站点默认。
    自定义背景图（wallpaper=custom）不算"没改过"，永远尊重本人选择。
    """
    wallpaper = s.wallpaper or _FACTORY_WALLPAPER
    if not s.wallpaper_custom and wallpaper == _FACTORY_WALLPAPER:
        wallpaper = get_value(db, "default_wallpaper").strip() or _FACTORY_WALLPAPER

    accent = (s.accent_color or _FACTORY_ACCENT).lower()
    accent_style = s.accent_style or {}
    if not s.accent_custom and accent == _FACTORY_ACCENT and not accent_style:
        accent = get_value(db, "default_accent_color").strip().lower() or _FACTORY_ACCENT

    theme_style = s.theme_style or _FACTORY_THEME_STYLE
    if not s.theme_style_custom and theme_style == _FACTORY_THEME_STYLE:
        theme_style = get_value(db, "default_theme_style").strip() or _FACTORY_THEME_STYLE

    # 站点默认的黑/白是「跟随主题模式的纯色底」：白必须配亮色、黑必须配暗色，
    # 否则「跟随系统」在暗色机器上会把白镜像成黑，黑/白两档看起来一个样。
    # 只对「没自己选过壁纸 + 主题模式仍是出厂跟随系统(2)」的人联动，
    # 本人改过模式或选过壁纸就完全尊重本人，免得顶栏切换被默认值反复拉回。
    theme_mode = s.theme_mode
    if (
        not s.wallpaper_custom
        and (s.wallpaper or _FACTORY_WALLPAPER) == _FACTORY_WALLPAPER
        and theme_mode == 2
        and wallpaper in ("black", "white")
    ):
        theme_mode = 1 if wallpaper == "black" else 0

    # 字号缩放：自己调过就用自己的，否则出厂 100 时套站点默认
    font_scale = s.font_scale if s.font_scale else _FACTORY_FONT_SCALE
    if not s.font_scale_custom and font_scale == _FACTORY_FONT_SCALE:
        try:
            font_scale = int(get_value(db, "default_font_scale").strip())
        except (TypeError, ValueError):
            font_scale = _FACTORY_FONT_SCALE
        font_scale = min(180, max(75, font_scale))

    return wallpaper, accent, accent_style, theme_style, theme_mode, font_scale


def user_payload(db: Session, user: User) -> dict[str, Any]:
    s = ensure_settings(db, user.id)
    # 管理后台账号已独立：普通用户不再拥有管理员身份；仅站长（超级管理员）
    # 关联的旧版用户账号允许从普通云盘一键进入管理后台（admin-handoff）。
    linked_super = db.scalar(
        select(AdminAccount).where(
            AdminAccount.legacy_user_id == user.id,
            AdminAccount.is_super.is_(True),
            AdminAccount.disabled.is_(False),
        )
    )
    is_admin = linked_super is not None
    # 入口配置非法时 resolve 会返回内部哨兵；不要把它下发到前端
    admin_entry_path = admin_entry.resolve(db) if is_admin else None
    if admin_entry_path == admin_entry.INVALID_ENTRY:
        admin_entry_path = None
    # 站点默认外观：只对没自己选过壁纸 / 主题色 / 主题风格的人生效（见 _effective_appearance）
    wallpaper, accent, accent_style, theme_style, theme_mode, font_scale = _effective_appearance(db, s)
    return {
        "id": user.id,
        "username": user.username,
        "displayName": user.display_name or user.username,
        "bio": user.bio or "",
        "avatarUrl": f"/api/avatar/{user.avatar}" if user.avatar else None,
        "email": user.email or "",
        "emailVerified": bool(user.email_verified),
        # 第三方自动建号的随机密码没人知道：前端据此引导补设
        "passwordSet": bool(getattr(user, "password_set", True)),
        # 没绑邮箱时前端会在右上角提醒（可关闭）
        "needEmail": not bool(user.email),
        # 两步验证开关（第二因子清单由 /api/me/security 另行返回）
        "twoFactorEnabled": bool(user.two_factor_enabled),
        # 管理员身份只在后台独立会话中生效，普通用户载荷恒为 false
        "role": 0,
        "isSuper": False,
        # 站长（超级管理员）可从普通云盘直接进入管理后台
        "adminHandoffAvailable": bool(linked_super),
        # 分离部署时后台的自定义入口路径（仅站长可见；空 = 根路径）
        "adminEntry": admin_entry_path,
        # 绑定了后台域名时的完整入口；前端优先用它跳转
        "adminEntryUrl": (admin_entry.entry_url(db) if is_admin else None),
        # 分离部署时的后台端口：只在管理员登录后下发，首页不向匿名访客暴露
        "adminPort": settings.ADMIN_PORT if (settings.admin_split and is_admin) else None,
        # 后台端口「返回个人云盘」要去的地址：后台绑定独立域名后自己推不出前台域名，
        # 只能用配好的公开地址；没配则为空，前端退回「当前主机 + 前台端口」
        "driveUrl": (
            seo.explicit_base(db) if (settings.admin_split and is_admin) else None
        ),
        "drivePort": settings.PORT if (settings.admin_split and is_admin) else None,
        "quotaBytes": quota_service.limit_bytes(user),
        "baseQuotaBytes": int(user.quota_bytes),
        "bonusQuotaBytes": int(getattr(user, "bonus_quota_bytes", 0) or 0),
        "bonusExpiresAt": (
            iso(
                db.scalar(
                    select(func.min(QuotaGrant.expires_at)).where(
                        QuotaGrant.user_id == user.id,
                        QuotaGrant.status == "active",
                        QuotaGrant.expires_at.is_not(None),
                    )
                )
            )
            if int(getattr(user, "bonus_quota_bytes", 0) or 0) > 0
            else None
        ),
        "usedBytes": user.used_bytes,
        "banned": bool(user.banned),
        "davReady": bool(user.dav_ha1),
        # 管理员总开关（用户自己的开关在 settings.webdavEnabled）
        "davServerEnabled": get_flag(db, "webdav_enabled"),
        "createdAt": iso(user.created_at),
        "lastLoginAt": iso(user.last_login_at),
        "settings": {
            "themeMode": theme_mode,
            "accentColor": accent,
            "accentStyle": accent_style,
            # 用户是否亲手挑过主题色：False = 换壁纸时主题色跟着壁纸搭配色走
            "accentCustom": bool(s.accent_custom),
            "wallpaper": wallpaper,
            "themeStyle": theme_style,
            "themeStyleCustom": bool(s.theme_style_custom),
            # 界面字号缩放百分比（85–130，100 = 标准）
            "fontScale": font_scale,
            "fontScaleCustom": bool(s.font_scale_custom),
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
