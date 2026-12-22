"""管理后台路由：概览、用户管理、系统设置、审计日志、磁盘维护。

所有端点都强制管理员身份；写操作额外做 Origin 校验（与其它路由一致）。
"""

from __future__ import annotations

import logging
import secrets
import time
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import admin_service as admin
from .. import admin_entry
from .. import ai_defaults
from .. import ban_service
from .. import chat_service as chat_svc
from .. import cleanup_service as cs
from .. import dav_auth as da
from .. import db_failover
from .. import email_code
from .. import job_queue
from .. import lyrics_config
from .. import lyrics_service
from .. import mail_config
from .. import mail_service
from .. import session_service
from .. import netease_auth as ng
from .. import node_service as ns
from .. import oauth_config
from .. import oauth_service
from .. import profile_service as ps
from .. import quick_service as qs
from .. import storage
from ..config import settings
from ..db import get_db
from ..deps import require_admin, require_super
from ..models import User, utcnow
from ..schemas import (
    AdminAiDefaultIn,
    AdminCleanupIn,
    AdminDbReconnectIn,
    AdminDbRolesIn,
    AdminGcIn,
    AdminLogPurgeIn,
    AdminLyricsIn,
    AdminMailIn,
    AdminMailTestIn,
    AdminOAuthIn,
    AdminOrphanGcIn,
    AdminQuickCleanupIn,
    AdminSecurityIn,
    ChatReportHandleIn,
    AdminLyricsTestIn,
    AdminSettingsIn,
    AdminUserPatchIn,
    NeteaseCookieIn,
)
from ..security import (
    check_origin,
    email_problem,
    hash_password,
    normalize_email,
    read_body_limited,
    username_problem,
)
from ..settings_store import set_value
from ..user_service import log_action

router = APIRouter(prefix="/api/admin", tags=["admin"])

log = logging.getLogger("uvicorn.error")

DbSession = Annotated[Session, Depends(get_db)]
AdminUser = Annotated[User, Depends(require_admin)]
# 服务凭据（邮箱/AI/歌词/OAuth/网易云）、更新与审计清理只给超级管理员：
# 普通管理员能看到掩码，但不能改地址把已存密钥带到自己的服务器上。
SuperUser = Annotated[User, Depends(require_super)]

# 去掉容易看错的 0/O/1/l/I，管理员抄写临时密码时少踩坑
_TEMP_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _temp_password(length: int = 12) -> str:
    """生成临时密码，并保证它本身就满足 password_problem 的规则。

    随机拼 12 位几乎不可能缺数字或小写，但「几乎」不等于「一定」：
    真抽到全大写时，用户拿临时密码去改密码会被自己的规则拦住。
    """
    chars = [secrets.choice(_TEMP_ALPHABET) for _ in range(length)]
    if not any(ch.isdigit() for ch in chars):
        chars[0] = secrets.choice("23456789")
    if not any(ch.islower() for ch in chars):
        chars[1 if length > 1 else 0] = secrets.choice("abcdefghjkmnpqrstuvwxyz")
    rng = secrets.SystemRandom()
    rng.shuffle(chars)
    return "".join(chars)


def _load_user(db: Session, user_id: int) -> User:
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "用户不存在")
    return user


# --------------------------------------------------------------------------- #
# 概览
# --------------------------------------------------------------------------- #
@router.get("/overview")
def overview(db: DbSession, _: AdminUser) -> dict:
    return admin.overview(db)


# --------------------------------------------------------------------------- #
# 用户
# --------------------------------------------------------------------------- #
@router.get("/users")
def list_users(
    db: DbSession,
    _: AdminUser,
    query: str = Query(default="", max_length=64),
    state: str = Query(default="all", pattern="^(all|active|banned|admin)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100, alias="pageSize"),
) -> dict:
    return admin.list_users(db, query=query, state=state, page=page, page_size=page_size)


@router.patch("/users/{user_id}")
def patch_user(
    user_id: int,
    payload: AdminUserPatchIn,
    request: Request,
    db: DbSession,
    me: AdminUser,
) -> dict:
    check_origin(request)
    target = _load_user(db, user_id)
    changed: list[str] = []

    if payload.quota_bytes is not None and int(target.quota_bytes) != payload.quota_bytes:
        old = int(target.quota_bytes)
        target.quota_bytes = payload.quota_bytes
        log_action(
            db,
            "admin_user_quota",
            me.id,
            {"target": target.username, "from": old, "to": payload.quota_bytes},
            request,
        )
        changed.append("quota")

    # 修改用户资料：用户名是登录标识，只有超管能动；昵称/简介/邮箱所有管理员都能改
    profile_fields = (
        payload.username,
        payload.display_name,
        payload.bio,
        payload.email,
        payload.email_verified,
    )
    if any(value is not None for value in profile_fields):
        if target.role == 1 and not me.is_super:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "只有超级管理员能修改管理员 / 超管的资料"
            )
        touched: list[str] = []
        if payload.username is not None:
            if not me.is_super:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "只有超级管理员能修改用户名")
            if target.id == me.id:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能在这里修改自己的用户名")
            name = payload.username.strip()
            problem = username_problem(name)
            if problem:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
            if name.lower() != target.username.lower():
                other = db.scalar(
                    select(User.id).where(
                        func.lower(User.username) == name.lower(), User.id != target.id
                    )
                )
                if other:
                    raise HTTPException(status.HTTP_409_CONFLICT, "这个用户名已被占用")
                target.username = name
                # 用户名参与 WebDAV Digest 的 HA1 计算；没有明文密码，只能置空，
                # 让用户下次网页登录时自动补齐。旧会话也全部失效。
                target.dav_ha1 = None
                target.token_version += 1
                session_service.revoke_all(db, target.id)
                touched.append("username")
        if payload.display_name is not None:
            if target.name_banned:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, "该用户的昵称已被封禁，请先在封禁设置里解禁"
                )
            raw = " ".join(str(payload.display_name).split())
            if len(raw) > ps.DISPLAY_NAME_MAX:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"昵称最多 {ps.DISPLAY_NAME_MAX} 个字符",
                )
            if any(ord(ch) < 32 for ch in raw):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "昵称不能包含控制字符")
            target.display_name = raw or None
            touched.append("displayName")
        if payload.bio is not None:
            bio = str(payload.bio).strip()
            if len(bio) > ps.BIO_MAX:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, f"简介最多 {ps.BIO_MAX} 个字符"
                )
            target.bio = bio or None
            touched.append("bio")
        if payload.email is not None:
            email = normalize_email(str(payload.email))
            if email:
                problem = email_problem(email)
                if problem:
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
                other = db.scalar(
                    select(User.id).where(
                        func.lower(User.email) == email, User.id != target.id
                    )
                )
                if other:
                    raise HTTPException(status.HTTP_409_CONFLICT, "该邮箱已被其它账号绑定")
            rebind = (target.email or "").lower() != email
            target.email = email or None
            # 管理员改邮箱默认不替用户认证；只有显式勾了「已验证」才置 True
            target.email_verified = bool(email) and bool(
                payload.email_verified
                if payload.email_verified is not None
                else (not rebind and target.email_verified)
            )
            touched.append("email")
        elif payload.email_verified is not None:
            target.email_verified = bool(target.email) and bool(payload.email_verified)
            touched.append("emailVerified")
        if touched:
            log_action(
                db,
                "admin_user_profile",
                me.id,
                {"target": target.username, "fields": touched},
                request,
            )
            changed.append("profile")

    # 已经是封禁状态时，再提交原因/时长视为「改判」，允许刷新封禁详情
    reban = bool(
        payload.banned
        and target.banned
        and (payload.ban_reason is not None or payload.ban_days is not None)
    )
    if payload.banned is not None and (bool(target.banned) != payload.banned or reban):
        if target.id == me.id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能封禁自己")
        if payload.banned and target.is_super:
            # 封超管等于绕过「超管不能降级超管」的限制，一律先取消超管身份
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "不能封禁超级管理员，请先取消其超级管理员身份"
            )
        if target.role == 1 and not me.is_super:
            # 管理员成员归超管管：否则两个管理员可以互相封号 / 悄悄解封
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "只有超级管理员能封禁或解封管理员",
            )
        if payload.banned and target.role == 1 and admin.admin_count(db) <= 1:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "至少需要保留一名可用管理员")
        if payload.banned:
            days = int(payload.ban_days or 0)
            until = utcnow() + timedelta(days=days) if days > 0 else None
            reason = (payload.ban_reason or "").strip()[:200]
            ban_service.apply_ban(db, target, reason=reason, until=until, by_id=me.id)
            # 封禁弹窗里的两个可选项：连头像 / 昵称一起封（原值暂存，解封恢复）
            ban_service.set_profile_ban(
                db,
                target,
                avatar=payload.avatar_banned,
                name=payload.name_banned,
            )
            # 故意不踢会话：让还在线的用户马上看到「你已被封禁」弹窗，而不是被静默登出
            detail = {
                "target": target.username,
                "reason": reason,
                "days": days,
                "until": until.isoformat(timespec="seconds") + "Z" if until else None,
                "avatarBanned": bool(payload.avatar_banned),
                "nameBanned": bool(payload.name_banned),
            }
        else:
            ban_service.clear_ban(db, target)
            detail = {"target": target.username}
        log_action(
            db,
            "admin_user_ban" if payload.banned else "admin_user_unban",
            me.id,
            detail,
            request,
        )
        changed.append("banned")
    elif payload.banned is None and (
        payload.avatar_banned is not None or payload.name_banned is not None
    ):
        # 单独调整「封禁头像/昵称」（不改封禁时长）：仍在封禁中的用户也能改。
        # 权限跟「封禁账号」同一套：普通管理员碰不了管理员/超管，超管也不能
        # 悄悄把另一个超管的头像昵称摘掉。
        if target.id == me.id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "不能在后台封禁自己的头像或昵称"
            )
        if target.role == 1 and not me.is_super:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "只有超级管理员能修改管理员 / 超管的头像与昵称"
            )
        if target.is_super:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "不能封禁超级管理员的头像或昵称，请先取消其超级管理员身份",
            )
        ban_service.set_profile_ban(
            db, target, avatar=payload.avatar_banned, name=payload.name_banned
        )
        log_action(
            db,
            "admin_user_profile_ban",
            me.id,
            {
                "target": target.username,
                "avatarBanned": bool(target.avatar_banned),
                "nameBanned": bool(target.name_banned),
            },
            request,
        )
        changed.append("profileBan")

    # 角色与超管标记都属于「成员权限」，只有超管能动（普通管理员只能看）
    if payload.role is not None and int(target.role) != payload.role:
        if not me.is_super:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "只有超级管理员能调整成员角色")
        if target.id == me.id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能修改自己的角色")
        if target.is_super:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "不能直接把超级管理员降为普通用户，请先取消其超管身份"
            )
        if target.role == 1 and admin.admin_count(db) <= 1:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "至少需要保留一名管理员")
        target.role = payload.role
        log_action(
            db,
            "admin_user_role",
            me.id,
            {"target": target.username, "role": payload.role},
            request,
        )
        changed.append("role")

    if payload.is_super is not None and bool(target.is_super) != payload.is_super:
        if not me.is_super:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "只有超级管理员能调整成员角色")
        if target.id == me.id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "不能取消自己的超级管理员身份"
            )
        if payload.is_super:
            if target.banned:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, "这个账号已被封禁，先解封再设为超管"
                )
            target.is_super = True
            target.role = 1  # 超管必然同时是管理员
        else:
            if admin.super_count(db, exclude_id=target.id) <= 0:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, "至少需要保留一名超级管理员"
                )
            target.is_super = False  # 退回普通管理员，不连管理员一起取消
        log_action(
            db,
            "admin_user_super",
            me.id,
            {"target": target.username, "isSuper": payload.is_super},
            request,
        )
        changed.append("super")

    if not changed:
        return {"user": admin.user_row(db, target)}
    db.commit()
    db.refresh(target)
    return {"user": admin.user_row(db, target)}


@router.post("/users/{user_id}/password")
def reset_password(
    user_id: int, request: Request, db: DbSession, me: AdminUser
) -> dict:
    """重置为一次性随机密码：只在这里明文返回一次，库里仍只存哈希。"""
    check_origin(request)
    target = _load_user(db, user_id)
    if target.is_super and not me.is_super:
        # 能重置超管密码就等于能接管超管账号，普通管理员不行
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "只有超级管理员能重置其他超级管理员的密码"
        )
    if target.role == 1 and target.id != me.id and not me.is_super:
        # 同级管理员互相重置密码同样是接管，归超管处理
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "只有超级管理员能重置其他管理员的密码"
        )
    temp = _temp_password()
    target.password_hash = hash_password(temp)
    # 管理员重置密码同样算「已经设置过密码」：否则 password_set=0 的第三方账号
    # 被重置后还能走免旧密码的 init 接口再改一次密码，重置等于白做。
    target.password_set = True
    target.dav_ha1 = da.ha1(target.username, temp)  # WebDAV 用 Digest，得同步
    target.token_version += 1  # 踢掉该用户所有已登录设备
    session_service.revoke_all(db, target.id)  # 设备列表同步成事实
    log_action(db, "admin_user_password", me.id, {"target": target.username}, request)
    db.commit()
    return {"password": temp, "username": target.username}


def _check_admin_avatar_target(db: DbSession, me: User, target: User) -> None:
    """后台代改头像的权限与封禁校验。

    头像和昵称/简介同属资料，权限沿用「修改用户资料」那一套：普通管理员
    不能改管理员 / 超管的资料；头像被单独封禁时先解禁再改，否则解封恢复
    原头像的行为会被覆盖。
    """
    if target.role == 1 and not me.is_super:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "只有超级管理员能修改管理员 / 超管的资料"
        )
    if target.avatar_banned:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "该用户的头像已被封禁，请先在封禁设置里解禁"
        )


@router.put("/users/{user_id}/avatar")
async def upload_user_avatar(
    user_id: int, request: Request, db: DbSession, me: AdminUser
) -> dict:
    """后台替用户更换头像：原始字节上传，和「我的头像」走同一套规格化与落盘。"""
    check_origin(request)
    target = _load_user(db, user_id)
    _check_admin_avatar_target(db, me, target)

    declared = request.headers.get("content-length")
    if declared and declared.isascii() and declared.isdigit() and int(declared) > ps.AVATAR_MAX_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "头像不能超过 4 MB"
        )
    raw = await read_body_limited(request, ps.AVATAR_MAX_BYTES)
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有收到图片数据")
    try:
        name = ps.save_avatar(target.id, raw)
    except ValueError as exc:
        if str(exc) == "too-large":
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "头像不能超过 4 MB"
            ) from None
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "图片读取失败，请换一张试试"
        ) from None
    except Exception:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "无法识别这张图片，请用 png / jpg / webp"
        ) from None

    old = target.avatar
    target.avatar = name
    log_action(db, "admin_user_avatar_update", me.id, {"target": target.username}, request)
    db.commit()
    db.refresh(target)
    ps.drop_avatar(old)  # 落库成功再删旧文件，避免中途失败丢头像
    return {"user": admin.user_row(db, target)}


@router.delete("/users/{user_id}/avatar")
def remove_user_avatar(
    user_id: int, request: Request, db: DbSession, me: AdminUser
) -> dict:
    """后台移除用户头像，恢复成昵称首字。"""
    check_origin(request)
    target = _load_user(db, user_id)
    _check_admin_avatar_target(db, me, target)
    old = target.avatar
    if old:
        target.avatar = None
        log_action(db, "admin_user_avatar_remove", me.id, {"target": target.username}, request)
        db.commit()
        db.refresh(target)
        ps.drop_avatar(old)
    return {"user": admin.user_row(db, target)}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, request: Request, db: DbSession, me: AdminUser) -> dict:
    check_origin(request)
    target = _load_user(db, user_id)
    if target.id == me.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能删除自己")
    if target.is_super:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "不能删除超级管理员，请先取消其超级管理员身份"
        )
    if target.role == 1 and not me.is_super:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "只有超级管理员能删除管理员"
        )
    if target.role == 1 and admin.admin_count(db) <= 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "至少需要保留一名管理员")

    name = target.username
    result = admin.purge_user(db, target)
    log_action(
        db,
        "admin_user_delete",
        me.id,
        {"target": name, "id": user_id, **result},
        request,
    )
    db.commit()
    return {"deleted": True, **result}


# --------------------------------------------------------------------------- #
# 系统设置
# --------------------------------------------------------------------------- #
@router.get("/settings")
def get_settings(db: DbSession, _: AdminUser) -> dict:
    return {"settings": admin.settings_payload(db)}


# --------------------------------------------------------------------------- #
# 快传：概况与清理
# --------------------------------------------------------------------------- #
@router.get("/quick")
def quick_overview(db: DbSession, _: AdminUser) -> dict:
    return {"quick": qs.overview(db)}


@router.post("/quick/cleanup")
def quick_cleanup(
    body: AdminQuickCleanupIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    """立刻回收过期 / 撤销的取件码文件；只删快传自己存的文件，不动用户的网盘。"""
    check_origin(request)
    result = qs.cleanup_expired(db, retention_days=body.days)
    log_action(db, "admin_quick_cleanup", me.id, result, request)
    db.commit()
    return {"cleaned": result, "quick": qs.overview(db)}


@router.patch("/settings")
def update_settings(
    payload: AdminSettingsIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    patch = payload.model_dump(exclude_none=True)
    if not patch:
        return {"settings": admin.settings_payload(db)}

    # 自动更新会拉代码、装依赖并重启服务，等同远程执行：只给超级管理员改
    if not me.is_super:
        guarded = {"auto_update", "auto_update_interval_hours", "auto_update_time"} & set(patch)
        if guarded:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "只有超级管理员能修改自动更新设置"
            )

    # 更新时刻必须是合法的 HH:MM（或空串 = 清除，回到按间隔调度）
    time_value = patch.get("auto_update_time")
    if time_value is not None and time_value:
        parts = time_value.split(":")
        bad = len(parts) != 2 or not all(
            p.isascii() and p.isdigit() and len(p) == 2 for p in parts
        )
        if not bad:
            hour, minute = (int(p) for p in parts)
            bad = hour > 23 or minute > 59
        if bad:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "更新时刻格式应为 HH:MM（如 03:30）")

    for key, value in patch.items():
        text = ("1" if value else "0") if isinstance(value, bool) else str(value)
        set_value(db, key, text)
    log_action(db, "admin_settings_update", me.id, patch, request)
    db.commit()
    return {"settings": admin.settings_payload(db)}


# --------------------------------------------------------------------------- #
# 安全入口：自定义后台路径（分离部署时生效）
# --------------------------------------------------------------------------- #
@router.get("/security")
def get_security(db: DbSession, me: AdminUser) -> dict:
    return {"entry": admin_entry.snapshot(db, can_edit=me.is_super)}


@router.put("/security")
def update_security(
    payload: AdminSecurityIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    if not me.is_super:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有超级管理员能修改安全入口")
    if payload.path is None and payload.public_url is None:
        return {"entry": admin_entry.snapshot(db, can_edit=True)}
    try:
        derived_public = ""
        if payload.path is not None:
            # 允许直接粘贴完整后台地址：路径与域名自动拆开保存
            path_value, derived_public = admin_entry.parse(payload.path)
            path = admin_entry.save(db, path_value)
        else:
            path = admin_entry.resolve(db)
        if payload.public_url is not None:
            public = admin_entry.save_public(db, payload.public_url)
        elif derived_public:
            public = admin_entry.save_public(db, derived_public)
        else:
            public = admin_entry.public_url(db)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    log_action(
        db,
        "admin_security_entry",
        me.id,
        {"path": path, "publicUrl": public},
        request,
    )
    db.commit()
    return {"entry": admin_entry.snapshot(db, can_edit=True)}


# --------------------------------------------------------------------------- #
# 审计日志
# --------------------------------------------------------------------------- #
@router.get("/logs")
def list_logs(
    db: DbSession,
    _: AdminUser,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100, alias="pageSize"),
    action: str = Query(default="", max_length=32),
    user_id: int | None = Query(default=None, alias="userId"),
    query: str = Query(default="", max_length=64),
) -> dict:
    return admin.list_logs(
        db, page=page, page_size=page_size, action=action, user_id=user_id, query=query
    )


@router.get("/logs/actions")
def log_actions(db: DbSession, _: AdminUser) -> dict:
    return {"items": admin.action_catalog(db)}


@router.post("/logs/purge")
def purge_logs(payload: AdminLogPurgeIn, request: Request, db: DbSession, me: SuperUser) -> dict:
    check_origin(request)
    removed = admin.purge_logs(db, payload.days)
    log_action(db, "admin_logs_purge", me.id, {"days": payload.days, "removed": removed}, request)
    db.commit()
    return {"removed": removed}


# --------------------------------------------------------------------------- #
# 分享举报审核
# --------------------------------------------------------------------------- #
@router.get("/reports")
def list_reports(
    db: DbSession,
    _: AdminUser,
    report_status: str = Query(default="pending", pattern="^(pending|approved|rejected|all)$", alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100, alias="pageSize"),
) -> dict:
    return admin.list_reports(db, status=report_status, page=page, page_size=page_size)


@router.get("/reports/{report_id}/files")
def report_files(report_id: int, db: DbSession, _: AdminUser) -> dict:
    """举报涉及的文件清单：管理员先看清是什么内容，再决定通过还是驳回。"""
    try:
        return admin.report_files(db, report_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None


@router.get("/reports/{report_id}/preview")
def report_preview(
    report_id: int,
    request: Request,
    db: DbSession,
    _: AdminUser,
    node_id: int | None = Query(default=None, alias="nodeId"),
    download: bool = Query(default=False),
):
    """被举报文件的内容流（支持 Range）。与分享是否撤销无关，管理员始终能看。"""
    try:
        report, node, sha = admin.report_file_for_preview(db, report_id, node_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    path = storage.blob_path(sha)
    name = (node.name if node else report.first_name) or "file"
    kind = ns.preview_kind(node, is_admin=True) if node else "none"
    media = ns.preview_mime(kind, node.mime if node else None, name) if kind != "none" else None
    # 浏览器不能内联显示的类型（压缩包、可执行文件等）直接按附件下载
    return storage.file_response(
        path,
        name,
        media,
        request,
        inline=(not download) and kind != "none",
        cache="no-store",
    )


@router.get("/reports/{report_id}/thumb")
def report_thumb(
    report_id: int,
    db: DbSession,
    _: AdminUser,
    node_id: int | None = Query(default=None, alias="nodeId"),
    w: int = Query(default=160, ge=64, le=640),
):
    """举报图片的缩略图，列表与详情里直接看到画面。"""
    try:
        path = admin.report_thumb_path(db, report_id, node_id, w)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except Exception:  # Pillow 打不开的格式（HEIC 等）
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "这个格式没法生成缩略图") from None
    return storage.file_response(path, "thumb.webp", "image/webp", cache="private, max-age=86400")


@router.get("/reports/{report_id}/text")
def report_text(
    report_id: int,
    db: DbSession,
    _: AdminUser,
    node_id: int | None = Query(default=None, alias="nodeId"),
    max_bytes: int = Query(default=200_000, ge=1024, le=4_000_000, alias="maxBytes"),
) -> dict:
    try:
        report, node, sha = admin.report_file_for_preview(db, report_id, node_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    try:
        return storage.text_payload(storage.blob_path(sha), max_bytes)
    except ValueError:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "这是二进制文件，无法按文本预览"
        ) from None


@router.post("/reports/{report_id}/approve")
def approve_report(
    report_id: int, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    try:
        result = admin.approve_report(db, report_id, me)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    log_action(db, "admin_report_approve", me.id, {"reportId": report_id, **result}, request)
    db.commit()
    return {"approved": True, **result}


@router.post("/reports/{report_id}/reject")
def reject_report(
    report_id: int, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    try:
        admin.reject_report(db, report_id, me)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    log_action(db, "admin_report_reject", me.id, {"reportId": report_id}, request)
    db.commit()
    return {"rejected": True}


# --------------------------------------------------------------------------- #
# 聊天举报审核
# --------------------------------------------------------------------------- #
@router.get("/chat-reports")
def list_chat_reports(
    db: DbSession,
    _: AdminUser,
    report_status: str = Query(
        default="pending", pattern="^(pending|approved|rejected|all)$", alias="status"
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100, alias="pageSize"),
) -> dict:
    return chat_svc.admin_list_reports(
        db, report_status=report_status, page=page, page_size=page_size
    )


@router.post("/chat-reports/{report_id}/approve")
def approve_chat_report(
    report_id: int, payload: ChatReportHandleIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    result = chat_svc.admin_handle_report(db, me, report_id, approve=True, reason=payload.reason)
    log_action(db, "admin_chat_report_approve", me.id, {"reportId": report_id}, request)
    db.commit()
    return result


@router.post("/chat-reports/{report_id}/reject")
def reject_chat_report(
    report_id: int, payload: ChatReportHandleIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    result = chat_svc.admin_handle_report(db, me, report_id, approve=False, reason=payload.reason)
    log_action(db, "admin_chat_report_reject", me.id, {"reportId": report_id}, request)
    db.commit()
    return result


@router.post("/blacklist/{sha256}/unblock")
def unblock_blob(sha256: str, request: Request, db: DbSession, me: AdminUser) -> dict:
    check_origin(request)
    if len(sha256) != 64 or not all(c in "0123456789abcdef" for c in sha256):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "哈希格式不正确")
    removed = admin.unblock_blob(db, sha256, me)
    if removed:
        log_action(db, "admin_blob_unblock", me.id, {"sha256": sha256}, request)
        db.commit()
    return {"unblocked": removed}


# --------------------------------------------------------------------------- #
# 数据库（容灾状态 / 刷新配置 / 手动重连）
# --------------------------------------------------------------------------- #
def _db_audit(request: Request, user_id: int, action: str, detail: dict) -> None:
    """库可能刚被换掉，请求里那条会话绑的是旧引擎，另开一个写审计。"""
    session = db_failover.current_sessionmaker()()
    try:
        log_action(session, action, user_id, detail, request)
        session.commit()
    except Exception as exc:  # 审计写失败不该让「库已经连上了」变成 500
        log.warning("写数据库审计日志失败：%s", exc)
    finally:
        session.close()


@router.get("/db")
def db_state(_: AdminUser) -> dict:
    """当前服务库、主库探活、容灾副本与看门狗参数（连接串已脱敏）。"""
    return {"db": db_failover.describe()}


@router.post("/db/refresh")
def db_refresh(request: Request, me: SuperUser) -> dict:
    """重读 .env 的数据库配置，重建连接池并按容灾规则落回可用的库。"""
    check_origin(request)
    result = db_failover.reload_config()
    _db_audit(
        request,
        me.id,
        "admin_db_refresh",
        {"changes": result["changes"], "landed": result["landed"]},
    )
    return {"result": result, "db": db_failover.describe()}


@router.post("/db/roles")
def db_roles(payload: AdminDbRolesIn, request: Request, me: SuperUser) -> dict:
    """选择主库 / 次库的数据库类型；换主库时自动把当前数据搬过去。"""
    check_origin(request)
    try:
        result = db_failover.apply_roles(payload.primary, payload.secondary)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    _db_audit(request, me.id, "admin_db_roles", result)
    return {"result": result, "db": db_failover.describe()}


@router.post("/db/reconnect")
def db_reconnect(payload: AdminDbReconnectIn, request: Request, me: SuperUser) -> dict:
    """手动重连并切到指定库；连不上直接报错，保持当前库不动。"""
    check_origin(request)
    try:
        result = db_failover.reconnect(payload.target)
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    _db_audit(request, me.id, "admin_db_reconnect", result)
    return {"result": result, "db": db_failover.describe()}


# --------------------------------------------------------------------------- #
# 网易云歌词账号（扫码登录，Cookie 只在服务端）
# --------------------------------------------------------------------------- #
@router.get("/netease")
def netease_status(db: DbSession, _: AdminUser) -> dict:
    """当前网易云连接状态。只回昵称/头像/时间，**不回 Cookie**。"""
    return {"account": ng.status(db)}


@router.put("/netease/cookie")
def netease_cookie(
    payload: NeteaseCookieIn, request: Request, db: DbSession, me: SuperUser
) -> dict:
    """直接填写 Cookie（扫码之外的入口）：先验证，再加密保存。"""
    check_origin(request)
    try:
        profile = ng.save_cookie_text(db, payload.cookie)
    except ng.NeteaseError as exc:
        raise HTTPException(exc.status or status.HTTP_400_BAD_REQUEST, exc.message) from None
    log_action(
        db,
        "admin_netease_login",
        me.id,
        {"nickname": profile.get("nickname", ""), "via": "cookie"},
        request,
    )
    db.commit()
    return {"account": ng.status(db, verify=False)}


@router.post("/netease/qr")
def netease_qr(request: Request, _: SuperUser) -> dict:
    """申请一个扫码登录会话，返回二维码内容与本站会话 id。"""
    check_origin(request)
    try:
        return ng.qr_create()
    except ng.NeteaseError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, exc.message) from None


# 注意顺序：带 .svg 的必须写在 /{session} 之前，否则会被当成本 session id
@router.get("/netease/qr/{session}.svg")
def netease_qr_svg(session: str, _: AdminUser) -> Response:
    try:
        svg = ng.qr_svg(session)
    except ng.NeteaseError as exc:
        raise HTTPException(exc.status or status.HTTP_404_NOT_FOUND, exc.message) from None
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/netease/qr/{session}")
def netease_qr_poll(session: str, request: Request, db: DbSession, me: AdminUser) -> dict:
    """轮询扫码状态；803 时把 Cookie 落库，响应里只带账号信息。"""
    try:
        result = ng.qr_poll(session)
    except ng.NeteaseError as exc:
        raise HTTPException(exc.status or status.HTTP_400_BAD_REQUEST, exc.message) from None

    if result.get("code") != 803:
        return result

    cookie = result.pop("cookie", "")
    try:
        profile = ng.fetch_profile(cookie)
    except ng.NeteaseError:
        # 拿不到账号信息不影响用：Cookie 本身就是可用的
        profile = {"nickname": result.get("nickname") or ""}
    ng.save_cookie(db, cookie, profile)
    log_action(db, "admin_netease_login", me.id, {"nickname": profile.get("nickname", "")}, request)
    db.commit()
    return {"code": 803, "account": ng.status(db, verify=False)}


@router.delete("/netease")
def netease_logout(request: Request, db: DbSession, me: SuperUser) -> dict:
    """退出网易云：清掉后台保存的 Cookie（.env 里配的不动）。"""
    check_origin(request)
    result = ng.clear_cookie(db)
    log_action(db, "admin_netease_logout", me.id, result, request)
    db.commit()
    return {"result": result, "account": ng.status(db, verify=False)}


# --------------------------------------------------------------------------- #
# 看板娘 AI 默认接口（普通用户看不到，只有管理员能读能改）
# --------------------------------------------------------------------------- #
@router.get("/ai")
def ai_default_status(_: AdminUser) -> dict:
    """AI 默认接口的生效配置：密钥只回掩码，原文不出服务端。"""
    return {"config": ai_defaults.snapshot()}


@router.put("/ai")
def ai_default_save(payload: AdminAiDefaultIn, request: Request, db: DbSession, me: SuperUser) -> dict:
    """保存默认接口（存 system_settings，立即生效）。"""
    check_origin(request)
    ai_defaults.save(db, payload.model_dump(exclude_none=True, by_alias=True))
    config = ai_defaults.snapshot()
    log_action(
        db,
        "admin_ai_default_save",
        me.id,
        {
            "enabled": config["enabled"],
            "baseUrl": config["baseUrl"],
            "hasKey": config["hasKey"],
            "model": config["model"],
        },
        request,
    )
    db.commit()
    return {"config": config}


@router.delete("/ai")
def ai_default_clear(request: Request, db: DbSession, me: SuperUser) -> dict:
    """清掉后台覆盖，全部回到 .env。"""
    check_origin(request)
    ai_defaults.clear(db)
    log_action(db, "admin_ai_default_clear", me.id, {}, request)
    db.commit()
    return {"config": ai_defaults.snapshot()}


# --------------------------------------------------------------------------- #
# 歌词来源（网易云 / MC22 歌词库）
# --------------------------------------------------------------------------- #
@router.get("/lyrics")
def lyrics_status(_: AdminUser) -> dict:
    """歌词来源的生效配置。密钥与 Cookie 只回掩码，不回原文。"""
    return {"config": lyrics_config.snapshot()}


@router.put("/lyrics")
def lyrics_save(payload: AdminLyricsIn, request: Request, db: DbSession, me: SuperUser) -> dict:
    """保存歌词来源配置（存 system_settings，立即生效）。"""
    check_origin(request)
    config = lyrics_config.save(
        db,
        providers=list(payload.providers) if payload.providers is not None else None,
        api_base=payload.api_base,
        api_key=payload.api_key,
        api_cookie=payload.api_cookie,
        clear_key=payload.clear_key,
        clear_cookie=payload.clear_cookie,
    )
    log_action(
        db,
        "admin_lyrics_save",
        me.id,
        {
            "providers": config["providers"],
            "apiBase": config["apiBase"],
            "hasKey": config["hasKey"],
            "hasCookie": config["hasCookie"],
        },
        request,
    )
    db.commit()
    return {"config": config}


@router.post("/lyrics/test")
def lyrics_test(payload: AdminLyricsTestIn, request: Request, _: SuperUser) -> dict:
    """用「还没保存」的地址/密钥试搜一首；成功返回前几条结果。"""
    check_origin(request)
    started = time.perf_counter()
    try:
        items = lyrics_service.lyriclib_search(
            payload.query or "晴天",
            5,
            base=(payload.api_base or "").strip() or None,
            key=(payload.api_key or "").strip() or None,
            cookie=(payload.api_cookie or "").strip() or None,
            use_cache=False,
        )
    except lyrics_service.LyricsApiError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message or "连接失败") from None
    elapsed = int((time.perf_counter() - started) * 1000)
    return {
        "ok": True,
        "elapsedMs": elapsed,
        "total": len(items),
        "items": [
            {k: item.get(k, "") for k in ("title", "artist", "album")} for item in items[:3]
        ],
    }


# --------------------------------------------------------------------------- #
# 邮箱服务（验证码发信：BillionMail 发件 API / SMTP）
# --------------------------------------------------------------------------- #
@router.get("/mail")
def mail_status(_: AdminUser) -> dict:
    """生效配置。API Key 与 SMTP 密码只回掩码，原文不出服务端。"""
    return {"config": mail_config.snapshot()}


@router.get("/mail/template")
def mail_template_export(
    _: AdminUser, codeVar: str = Query("code", max_length=40)
) -> Response:
    """下载 BillionMail 模板 API 用的 HTML 正文（变量位跟着「验证码变量名」走）。

    只是导出静态模板，不改任何配置，所以不写审计。
    """
    try:
        html = email_code.billionmail_template(codeVar)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return Response(
        content=html,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="cloudnetp-billionmail-template.html"',
            "Cache-Control": "no-store",
        },
    )


@router.put("/mail")
def mail_save(payload: AdminMailIn, request: Request, db: DbSession, me: SuperUser) -> dict:
    """保存邮箱服务配置（存 system_settings，立即生效）。"""
    check_origin(request)
    try:
        config = mail_config.save(db, payload.model_dump(exclude_none=True, by_alias=True))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    log_action(
        db,
        "admin_mail_save",
        me.id,
        {
            "enabled": config["enabled"],
            "provider": config["provider"],
            "fromAddr": config["fromAddr"],
            "bmMode": config["billionmail"]["mode"],
            "hasBmKey": config["billionmail"]["hasKey"],
            "smtpHost": config["smtp"]["host"],
            "hasSmtpPass": config["smtp"]["hasPassword"],
            "codeResendSeconds": config["codeResendSeconds"],
            "ready": config["ready"],
        },
        request,
    )
    db.commit()
    return {"config": config}


@router.delete("/mail")
def mail_clear(request: Request, db: DbSession, me: SuperUser) -> dict:
    """清掉后台覆盖，全部回到 .env。"""
    check_origin(request)
    config = mail_config.clear(db)
    log_action(db, "admin_mail_clear", me.id, {}, request)
    db.commit()
    return {"config": config}


@router.post("/mail/test")
def mail_test(payload: AdminMailTestIn, request: Request, db: DbSession, me: SuperUser) -> dict:
    """用「还没保存」的表单值发一封测试邮件。

    会产生真实外发，所以同样过 Origin 校验并留审计。
    """
    check_origin(request)
    to = payload.to.strip()
    problem = email_problem(to)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)

    patch = payload.model_dump(exclude_none=True, by_alias=True)
    patch.pop("to", None)
    try:
        cfg = mail_config.merge_preview(patch)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    # 测试只验证「这套参数能不能发出去」，不受总开关影响：
    # 管理员常常是先试通再打开开关，这里卡住会很反直觉。
    cfg["enabled"] = True

    started = time.perf_counter()
    site = settings.APP_NAME
    html = (
        f"<p>这是一封来自 {site} 的测试邮件。</p>"
        f"<p>通道：{cfg['provider']}；发件人：{cfg['fromName']} &lt;{cfg['fromAddr']}&gt;</p>"
        "<p>收到这封邮件说明验证码发信已经打通。</p>"
    )
    try:
        mail_service.send(
            to,
            f"【{site}】邮件服务测试",
            html,
            "这是一封测试邮件，收到即表示发信通道可用。",
            config=cfg,
        )
    except mail_service.MailError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from None

    elapsed = int((time.perf_counter() - started) * 1000)
    log_action(
        db,
        "admin_mail_test",
        me.id,
        {"provider": cfg["provider"], "to": _mask_addr(to), "elapsedMs": elapsed},
        request,
    )
    db.commit()
    return {
        "ok": True,
        "elapsedMs": elapsed,
        "provider": cfg["provider"],
        "message": "测试邮件已发送",
    }


def _mask_addr(addr: str) -> str:
    """审计/日志里的收件地址脱敏。"""
    name, _, domain = (addr or "").partition("@")
    if not domain:
        return "***"
    head = name[:2] if len(name) > 2 else name[:1]
    return f"{head}***@{domain}"


# --------------------------------------------------------------------------- #
# 第三方登录（Google / GitHub OAuth）
# --------------------------------------------------------------------------- #
@router.get("/oauth")
def oauth_status(_: AdminUser) -> dict:
    """生效配置。Client Secret 只回掩码，原文不出服务端。"""
    return {"config": oauth_config.snapshot()}


@router.put("/oauth")
def oauth_save(
    payload: AdminOAuthIn, request: Request, db: DbSession, me: SuperUser
) -> dict:
    """保存第三方登录配置（存 system_settings，立即生效）。"""
    check_origin(request)
    config = oauth_config.save(db, payload.model_dump(exclude_none=True, by_alias=True))
    log_action(
        db,
        "admin_oauth_save",
        me.id,
        {
            "google": config["providers"]["google"]["enabled"],
            "hasGoogleSecret": config["providers"]["google"]["hasSecret"],
            "github": config["providers"]["github"]["enabled"],
            "hasGithubSecret": config["providers"]["github"]["hasSecret"],
            "microsoft": config["providers"]["microsoft"]["enabled"],
            "hasMicrosoftSecret": config["providers"]["microsoft"]["hasSecret"],
            "autoRegister": config["autoRegister"],
            "hasProxy": config["hasProxy"],
            "ready": config["ready"],
        },
        request,
    )
    db.commit()
    return {"config": config}


@router.delete("/oauth")
def oauth_clear(request: Request, db: DbSession, me: SuperUser) -> dict:
    """清掉后台覆盖，全部回到 .env。"""
    check_origin(request)
    config = oauth_config.clear(db)
    log_action(db, "admin_oauth_clear", me.id, {}, request)
    db.commit()
    return {"config": config}


@router.post("/oauth/test")
def oauth_test(request: Request, db: DbSession, me: SuperUser) -> dict:
    """「测试连接」：向 Google / GitHub / Microsoft 的 token 端点各发一次探测请求，
    把真实失败原因（代理不通 / Secret 错 / 回调不一致）带回给管理员。"""
    check_origin(request)
    cfg = oauth_config.resolved()
    proxy = str(cfg.get("proxy") or "").strip() or None
    # 回调地址基座与 /callback 同源：SITE_URL 没配时跟随这次请求的域名
    base = None if settings.SITE_URL else str(request.base_url).rstrip("/")
    results = {
        provider: oauth_service.diagnose(provider, cfg, proxy, base)
        for provider in oauth_config.PROVIDERS
    }
    log_action(
        db,
        "admin_oauth_test",
        me.id,
        {provider: result.get("stage") for provider, result in results.items()},
        request,
    )
    db.commit()
    return {
        "results": results,
        "proxy": oauth_config.mask_proxy(cfg.get("proxy") or ""),
    }


# --------------------------------------------------------------------------- #
# 磁盘维护
# --------------------------------------------------------------------------- #
@router.post("/maintenance/blob-gc")
def blob_gc(payload: AdminGcIn, request: Request, db: DbSession, me: AdminUser) -> dict:
    check_origin(request)
    result = admin.blob_gc(db, apply=payload.apply)
    if payload.apply and (result["removed"] or result["tmpStale"]):
        log_action(db, "admin_blob_gc", me.id, result, request)
        db.commit()
    return result


# --------------------------------------------------------------------------- #
# 存储空间：概况 / 无人引用 / 自动清理
# --------------------------------------------------------------------------- #
@router.get("/storage")
def storage_state(db: DbSession, _: AdminUser) -> dict:
    """存储页一次取齐：物理占用、快传占用、无人引用规模、自动清理配置、后台任务指标。"""
    return {
        "storage": cs.storage_snapshot(db),
        "quick": qs.overview(db),
        "cleanup": cs.config(db),
        "jobs": job_queue.metrics(db),
    }


@router.get("/jobs")
def jobs_overview(db: DbSession, _: AdminUser, limit: int = Query(50, ge=1, le=200)) -> dict:
    """后台任务队列指标与最近任务（异步删号等）。"""
    return {"metrics": job_queue.metrics(db), "jobs": job_queue.list_jobs(db, limit)}


@router.post("/jobs/{job_id}/retry")
def job_retry(job_id: int, request: Request, db: DbSession, me: AdminUser) -> dict:
    """把失败/已完成的任务重新放回队列（管理员手动重试）。"""
    from ..models import BackgroundJob

    check_origin(request)
    job = db.get(BackgroundJob, job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    if job.status not in ("failed", "done"):
        raise HTTPException(status.HTTP_409_CONFLICT, "只有已结束的任务可以重试")
    now = utcnow()
    job.status = "pending"
    job.attempts = 0
    job.run_after = now
    job.lease_owner = ""
    job.lease_until = None
    job.last_error = ""
    job.finished_at = None
    job.updated_at = now
    log_action(db, "admin_job_retry", me.id, {"jobId": job.id, "kind": job.kind}, request)
    db.commit()
    return {
        "ok": True,
        "job": next(
            (item for item in job_queue.list_jobs(db, 200) if item["id"] == job_id), None
        ),
    }


@router.post("/storage/orphans")
def orphan_gc(
    payload: AdminOrphanGcIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    """清理 blobs 表里没有任何节点引用的记录与物理文件；apply=false 只扫描。"""
    check_origin(request)
    result = cs.scan_unreferenced(db, apply=payload.apply)
    if payload.apply and result["removed"]:
        log_action(db, "admin_orphan_gc", me.id, result, request)
        db.commit()
    return {"result": result, "storage": cs.storage_snapshot(db)}


@router.post("/storage/orphans/async")
def orphan_gc_async(request: Request, db: DbSession, me: AdminUser) -> dict:
    """把孤儿文件清理写入后台任务队列（高优先级，可由 worker 异步执行）。"""
    check_origin(request)
    job = job_queue.enqueue_unique(
        db,
        "orphan_gc",
        {"keep_hours": cs.AUTO_KEEP_HOURS},
        max_attempts=1,
        priority=30,
    )
    if job is None:
        active = job_queue.active_job(db, "orphan_gc")
        return {"queued": False, "jobId": active.id if active else None}
    log_action(db, "admin_orphan_gc", me.id, {"jobId": job.id, "queued": True}, request)
    db.commit()
    return {"queued": True, "jobId": job.id}


@router.put("/storage/cleanup")
def save_cleanup(
    payload: AdminCleanupIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    """保存自动清理安排：开关、每天几点、清哪些项目。"""
    check_origin(request)
    cs.save(
        db,
        enabled=payload.enabled,
        hour=payload.hour,
        orphans=payload.orphans,
        quick=payload.quick,
    )
    log_action(
        db,
        "admin_cleanup_save",
        me.id,
        {
            "enabled": payload.enabled,
            "hour": payload.hour,
            "orphans": payload.orphans,
            "quick": payload.quick,
        },
        request,
    )
    db.commit()
    return {"cleanup": cs.config(db)}


@router.post("/storage/cleanup/run")
def run_cleanup(request: Request, db: DbSession, me: AdminUser) -> dict:
    """按当前配置立即执行一次自动清理（不影响下次定时）。"""
    check_origin(request)
    result = cs.run(db)
    orphans = result.get("orphans") or {}
    quick = result.get("quick") or {}
    log_action(
        db,
        "admin_cleanup_run",
        me.id,
        {
            "at": result["at"],
            "orphans": orphans.get("removed", 0),
            "orphanBytes": orphans.get("freedBytes", 0),
            "quickFiles": quick.get("files", 0),
            "quickBytes": quick.get("bytes", 0),
        },
        request,
    )
    db.commit()
    return {
        "result": result,
        "cleanup": cs.config(db),
        "storage": cs.storage_snapshot(db),
        "quick": qs.overview(db),
    }
