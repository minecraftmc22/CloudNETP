"""后台独立账号认证、个人设置与管理员权限管理接口。"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import admin_auth, admin_entry, admin_migration, admin_permissions as perms, profile_service as ps, seo
from .. import shared_state
from ..config import settings
from ..db import get_db
from ..deps import get_current_admin
from ..models import AdminAccount, AdminMigrationCandidate, AdminSession, User, utcnow
from ..security import (
    check_origin,
    client_ip,
    create_migration_token,
    decode_admin_token,
    hash_password,
    password_problem,
    read_body_limited,
    username_problem,
    verify_password,
)
from ..user_service import log_action

router = APIRouter(prefix="/api/admin", tags=["admin-account"], dependencies=[Depends(admin_auth.admin_guard)])

DbSession = Annotated[Session, Depends(get_db)]
CurrentAdmin = Annotated[AdminAccount, Depends(get_current_admin)]

ADMIN_FAIL_WINDOW = 15 * 60
ADMIN_FAIL_LIMIT = 5
_FAIL_PREFIX = "admin:login:fail:"


def _fail_key(request: Request, account: str) -> str:
    return f"{_FAIL_PREFIX}{client_ip(request)}|{account.strip().lower()}"


def _recent_failures(key: str) -> int:
    now = time.time()
    data = shared_state.get_json(key)
    if not isinstance(data, list):
        return 0
    return sum(1 for raw in data if isinstance(raw, (int, float)) and now - float(raw) <= ADMIN_FAIL_WINDOW)


def _guard_rate(key: str) -> None:
    if _recent_failures(key) >= ADMIN_FAIL_LIMIT:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "登录失败次数过多，请 15 分钟后再试")


def _record_failure(key: str) -> None:
    now = time.time()
    tail = str(abs(hash(key)) % (10**16))
    with shared_state.distributed_lock(f"admin:rate:lock:{tail}", ttl=10, timeout=5):
        data = shared_state.get_json(key)
        items = [float(x) for x in data if isinstance(x, (int, float))] if isinstance(data, list) else []
        items = [x for x in items if now - x <= ADMIN_FAIL_WINDOW]
        items.append(now)
        shared_state.set_json(key, items[-ADMIN_FAIL_LIMIT * 2 :], ADMIN_FAIL_WINDOW)


def _clear_failures(key: str) -> None:
    shared_state.delete(key)


def _login_failed() -> HTTPException:
    return HTTPException(status.HTTP_401_UNAUTHORIZED, "用户名或密码错误")


def _context_payload(db: Session, admin: AdminAccount) -> dict:
    entry = admin_entry.snapshot(db, can_edit=bool(admin.is_super))
    return {
        "admin": admin_auth.admin_payload(db, admin),
        "entry": entry,
        # 返回个人云盘需要的地址信息（与旧 user_payload 的约定保持一致）
        "driveUrl": seo.explicit_base(db) or None,
        "drivePort": settings.PORT if settings.admin_split else None,
        "adminPort": settings.ADMIN_PORT if settings.admin_split else None,
    }


def _is_super_count(db: Session, *, exclude_id: int | None = None) -> int:
    stmt = select(func.count()).select_from(AdminAccount).where(
        AdminAccount.is_super.is_(True), AdminAccount.disabled.is_(False)
    )
    if exclude_id is not None:
        stmt = stmt.where(AdminAccount.id != exclude_id)
    return int(db.scalar(stmt) or 0)


@contextmanager
def _super_invariant_lock():
    """串行化会减少启用超管的修改，避免并发互相降级/禁用后一个超管都不剩。"""
    try:
        with shared_state.distributed_lock("admin:super:guard", ttl=15.0, timeout=8.0):
            yield
    except TimeoutError:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "系统繁忙，请稍后重试") from None


def _admin_summary(db: Session, admin: AdminAccount) -> dict:
    payload = admin_auth.admin_payload(db, admin)
    # 列表不返回个人设置与 AI 配置（避免越权看到别人的偏好）
    payload.pop("settings", None)
    return payload


def _issue_login(db: Session, admin: AdminAccount, request: Request, response: Response) -> dict:
    admin.last_login_at = utcnow()
    admin_auth.issue_admin_cookie(db, admin, request, response)
    admin_auth.log_admin_action(
        db, "admin_auth_login", admin.id, {"username": admin.username}, request
    )
    db.commit()
    db.refresh(admin)
    return _context_payload(db, admin)


# --------------------------------------------------------------------------- #
# 后台登录 / 登出 / 当前管理员
# --------------------------------------------------------------------------- #
@router.get("/auth/me")
def auth_me(request: Request, db: DbSession) -> dict:
    if admin_migration.is_setup_required(db):
        return {
            "authenticated": False,
            "setupRequired": True,
            "migrationRequired": False,
            "status": admin_migration.status_payload(db),
        }
    if admin_migration.is_required(db):
        return {
            "authenticated": False,
            "setupRequired": False,
            "migrationRequired": True,
            "status": admin_migration.status_payload(db),
        }
    try:
        admin = admin_auth.resolve_admin(db, request)
    except HTTPException:
        return {
            "authenticated": False,
            "setupRequired": False,
            "migrationRequired": False,
            "status": admin_migration.status_payload(db),
        }
    ctx = _context_payload(db, admin)
    ctx["authenticated"] = True
    ctx["setupRequired"] = False
    ctx["migrationRequired"] = False
    return ctx


@router.post("/auth/login")
def auth_login(
    request: Request,
    response: Response,
    db: DbSession,
    payload: dict = Body(default={}),
) -> dict:
    check_origin(request)
    account = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not account or not password:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请输入管理员用户名和密码")

    if admin_migration.is_setup_required(db):
        raise admin_auth._migration_error("setup")

    key = _fail_key(request, account)
    _guard_rate(key)

    # ---- 旧版升级适配阶段：用旧版站长凭据换取迁移会话 ----
    if admin_migration.is_required(db):
        ident = account.lower()
        user = db.scalar(
            select(User).where(
                (func.lower(User.username) == ident) | (func.lower(User.email) == ident)
            )
        )
        legacy_ids = {u.id for u in admin_migration.legacy_admin_users(db)}
        if user is None or user.id not in legacy_ids or not verify_password(password, user.password_hash):
            _record_failure(key)
            log_action(db, "admin_auth_failed", user.id if user else None, {"account": account, "stage": "migration"}, request)
            db.commit()
            raise _login_failed()
        if not admin_migration.can_operate_migration(db, user):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "只有旧版站长可以完成新版适配")
        _clear_failures(key)
        token = create_migration_token(user.id)
        admin_auth.set_migration_cookie(response, token, request)
        log_action(db, "admin_migration_login", user.id, {"account": user.username}, request)
        db.commit()
        return {
            "migrationRequired": True,
            "legacyUserId": user.id,
            "status": admin_migration.status_payload(db),
        }

    # ---- 正常阶段：独立管理员账号表 ----
    admin = db.scalar(
        select(AdminAccount).where(func.lower(AdminAccount.username) == account.lower())
    )
    if admin is None or not verify_password(password, admin.password_hash):
        _record_failure(key)
        admin_auth.log_admin_action(
            db, "admin_auth_failed", None, {"username": account}, request
        )
        db.commit()
        raise _login_failed()
    if admin.disabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "管理员账号已被禁用，请联系超级管理员")
    _clear_failures(key)
    ctx = _issue_login(db, admin, request, response)
    return {"migrationRequired": False, **ctx}


@router.post("/auth/logout")
def auth_logout(
    request: Request,
    response: Response,
    db: DbSession,
) -> dict:
    check_origin(request)
    admin_id: int | None = None
    token = request.cookies.get(admin_auth.ADMIN_COOKIE_NAME)
    if token:
        payload = decode_admin_token(token) or {}
        admin_id = int(payload.get("a") or 0) or None
        sid = payload.get("s")
        if admin_id and sid:
            admin_auth.revoke_admin_session(db, admin_id, str(sid))
    if admin_id:
        # 即使 cookie 过期/被删，也用管理员会话表核对一次 id
        if db.get(AdminAccount, admin_id) is not None:
            admin_auth.log_admin_action(db, "admin_auth_logout", admin_id, None, request)
    db.commit()
    admin_auth.clear_admin_cookie(response)
    return {"ok": True}


@router.post("/auth/handoff")
def auth_handoff(
    request: Request,
    response: Response,
    db: DbSession,
    payload: dict = Body(default={}),
) -> dict:
    """站长从普通云盘跳转到独立后台域名时，用一次性交接令牌换取后台会话。"""
    check_origin(request)
    token = str(payload.get("token") or "").strip()
    if not token:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "缺少交接凭证")
    key = f"admin:handoff:{token}"
    data = shared_state.pop_json(key)
    if not isinstance(data, dict) or not data.get("adminId"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "交接凭证无效或已过期，请返回云盘重新进入")
    admin = db.get(AdminAccount, int(data["adminId"]))
    if admin is None or admin.disabled or not admin.is_super:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "该账号已不能进入管理后台")
    admin.last_login_at = utcnow()
    admin_auth.issue_admin_cookie(db, admin, request, response)
    admin_auth.log_admin_action(
        db, "admin_auth_handoff", admin.id, {"via": "drive"}, request
    )
    db.commit()
    db.refresh(admin)
    return _context_payload(db, admin)


@router.put("/auth/password")
def change_password(
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
    payload: dict = Body(default={}),
) -> dict:
    check_origin(request)
    old = str(payload.get("oldPassword") or payload.get("old_password") or "")
    new = str(payload.get("newPassword") or payload.get("new_password") or "")
    if not old or not new:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写当前密码和新密码")
    if not verify_password(old, admin.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "当前密码不正确")
    problem = password_problem(new)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    admin.password_hash = hash_password(new)
    admin.token_version = int(admin.token_version or 1) + 1
    admin.updated_at = utcnow()
    admin_auth.revoke_all_admin_sessions(db, admin.id)
    admin_auth.log_admin_action(
        db, "admin_password_change", admin.id, {"username": admin.username}, request
    )
    # 当前设备重新签发会话，其它设备全部下线
    admin_auth.issue_admin_cookie(db, admin, request, response)
    db.commit()
    db.refresh(admin)
    return {"ok": True, "admin": admin_auth.admin_payload(db, admin)}


# --------------------------------------------------------------------------- #
# 后台个人资料：头像 / 昵称 / 简介（与普通用户设置·个人资料同构）
# --------------------------------------------------------------------------- #
def _clean_admin_display_name(raw: str) -> str | None:
    """昵称只做长度与控制字符校验；空串表示清空（回落到用户名）。"""
    name = " ".join(str(raw or "").split())
    if not name:
        return None
    if len(name) > ps.DISPLAY_NAME_MAX:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"昵称最多 {ps.DISPLAY_NAME_MAX} 个字符"
        )
    if any(ord(ch) < 32 for ch in name):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "昵称不能包含控制字符")
    return name


@router.patch("/me/profile")
def update_my_profile(
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
    payload: dict = Body(default={}),
) -> dict:
    check_origin(request)
    if not isinstance(payload, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "资料格式不正确")
    changed: list[str] = []
    if "displayName" in payload or "display_name" in payload:
        raw = payload.get("displayName") if "displayName" in payload else payload.get("display_name")
        admin.display_name = _clean_admin_display_name(str(raw or ""))
        changed.append("displayName")
    if "bio" in payload:
        bio = str(payload.get("bio") or "").strip()
        if len(bio) > ps.BIO_MAX:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"简介最多 {ps.BIO_MAX} 个字符")
        admin.bio = bio or None
        changed.append("bio")
    if changed:
        admin.updated_at = utcnow()
        admin_auth.log_admin_action(
            db, "admin_profile_update", admin.id, {"fields": changed}, request
        )
        db.commit()
        db.refresh(admin)
    return {"admin": admin_auth.admin_payload(db, admin)}


@router.put("/me/avatar")
async def upload_my_avatar(
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    """管理员头像：原始字节上传，服务端裁方图 + 缩到 256px。"""
    check_origin(request)
    declared = request.headers.get("content-length")
    if declared and declared.isascii() and declared.isdigit() and int(declared) > ps.AVATAR_MAX_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "头像不能超过 4 MB")
    raw = await read_body_limited(request, ps.AVATAR_MAX_BYTES)
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有收到图片数据")
    try:
        name = ps.save_avatar(admin.id, raw)
    except ValueError as exc:
        if str(exc) == "too-large":
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "头像不能超过 4 MB"
            ) from None
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "图片读取失败，请换一张试试") from None
    except Exception:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "无法识别这张图片，请用 png / jpg / webp"
        ) from None
    old = admin.avatar
    admin.avatar = name
    admin.updated_at = utcnow()
    admin_auth.log_admin_action(db, "admin_avatar_update", admin.id, None, request)
    db.commit()
    db.refresh(admin)
    ps.drop_avatar(old)
    return {"admin": admin_auth.admin_payload(db, admin)}


@router.delete("/me/avatar")
def remove_my_avatar(
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    check_origin(request)
    old = admin.avatar
    if old:
        admin.avatar = None
        admin.updated_at = utcnow()
        admin_auth.log_admin_action(db, "admin_avatar_remove", admin.id, None, request)
        db.commit()
        db.refresh(admin)
        ps.drop_avatar(old)
    return {"admin": admin_auth.admin_payload(db, admin)}


@router.get("/me/avatar/{name}")
def get_admin_avatar(name: str, admin: CurrentAdmin):
    """管理员之间互相可见头像（管理员列表 / 顶部栏）；文件名带 12 位随机段。"""
    path = ps.avatar_path(name)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "头像不存在")
    return FileResponse(
        path,
        media_type=ps.avatar_media_type(name),
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


# --------------------------------------------------------------------------- #
# 个人设置：只允许外观与看板娘，独立 admin_settings
# --------------------------------------------------------------------------- #
_SETTING_ALIASES = {
    "themeMode": "theme_mode",
    "accentColor": "accent_color",
    "accentCustom": "accent_custom",
    "accentStyle": "accent_style",
    "wallpaper": "wallpaper",
    "wallpaperCustom": "wallpaper_custom",
    "themeStyle": "theme_style",
    "themeStyleCustom": "theme_style_custom",
    "fontScale": "font_scale",
    "fontScaleCustom": "font_scale_custom",
    "surfaceOpacity": "surface_opacity",
    "language": "language",
    "mascot": "mascot",
    "aiConfig": "ai_config",
    "aiMemories": "ai_memories",
}


@router.get("/me/settings")
def get_my_settings(db: DbSession, admin: CurrentAdmin) -> dict:
    return {"settings": admin_auth.admin_settings_payload(db, admin.id)}


@router.patch("/me/settings")
def patch_my_settings(
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
    payload: dict = Body(default={}),
) -> dict:
    check_origin(request)
    if not isinstance(payload, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "设置格式不正确")
    patch: dict[str, Any] = {}
    for key, value in payload.items():
        patch[_SETTING_ALIASES.get(key, key)] = value
    settings_payload = admin_auth.update_admin_settings(db, admin.id, patch)
    admin_auth.log_admin_action(
        db,
        "admin_prefs_update",
        admin.id,
        {"fields": sorted(patch.keys())},
        request,
    )
    db.commit()
    return {"settings": settings_payload}


@router.put("/me/background")
async def upload_my_background(
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    check_origin(request)
    declared = request.headers.get("content-length")
    if declared and declared.isascii() and declared.isdigit() and int(declared) > ps.BACKGROUND_MAX_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "背景图片不能超过 16 MB")
    raw = await read_body_limited(request, ps.BACKGROUND_MAX_BYTES)
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有收到图片数据")
    try:
        name = ps.save_background(admin.id, raw)
    except ValueError as exc:
        if str(exc) == "too-large":
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "背景图片不能超过 16 MB") from None
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "图片读取失败，请换一张试试") from None
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "无法识别这张图片，请用 png / jpg / webp") from None
    row = admin_auth.ensure_admin_settings(db, admin.id)
    old = row.background_image
    row.background_image = name
    row.wallpaper = "custom"
    row.wallpaper_custom = True
    row.updated_at = utcnow()
    db.commit()
    ps.drop_background(old)
    return {"settings": admin_auth.admin_settings_payload(db, admin.id)}


@router.delete("/me/background")
def delete_my_background(
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    check_origin(request)
    row = admin_auth.ensure_admin_settings(db, admin.id)
    old = row.background_image
    if old or row.wallpaper == "custom":
        row.background_image = None
        if row.wallpaper == "custom":
            row.wallpaper = "sakura"
        row.updated_at = utcnow()
        db.commit()
        ps.drop_background(old)
    return {"settings": admin_auth.admin_settings_payload(db, admin.id)}


@router.get("/me/background/{name}")
def get_my_background(name: str, admin: CurrentAdmin):
    if not name.startswith(f"{admin.id}-"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "背景不存在")
    path = ps.background_path(name)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "背景不存在")
    return FileResponse(
        path,
        media_type=ps.background_media_type(name),
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


# --------------------------------------------------------------------------- #
# 管理员账号与权限管理（仅超级管理员）
# --------------------------------------------------------------------------- #
@router.get("/admins")
def list_admins(db: DbSession) -> dict:
    rows = db.scalars(select(AdminAccount).order_by(AdminAccount.id.asc())).all()
    return {
        "items": [_admin_summary(db, admin) for admin in rows],
        "catalog": perms.catalog_payload(),
    }


@router.post("/admins")
def create_admin(request: Request, db: DbSession, payload: dict = Body(default={})) -> dict:
    check_origin(request)
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    display_name = str(payload.get("displayName") or payload.get("display_name") or username).strip()
    is_super = bool(payload.get("isSuper") if "isSuper" in payload else payload.get("is_super"))
    problem = username_problem(username)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    problem = password_problem(password)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    exists = db.scalar(
        select(AdminAccount).where(func.lower(AdminAccount.username) == username.lower())
    )
    if exists is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "管理员用户名已存在")
    now = utcnow()
    admin = AdminAccount(
        username=username,
        password_hash=hash_password(password),
        display_name=display_name[:32] if display_name else username,
        is_super=is_super,
        disabled=False,
        permission_overrides={},
        token_version=1,
        created_at=now,
        updated_at=now,
    )
    db.add(admin)
    db.flush()
    admin_auth.ensure_admin_settings(db, admin.id)
    actor = getattr(request.state, "admin", None)
    admin_auth.log_admin_action(
        db,
        "admin_account_create",
        getattr(actor, "id", None),
        {"id": admin.id, "username": admin.username, "isSuper": bool(is_super)},
        request,
    )
    db.commit()
    return {"admin": _admin_summary(db, admin)}


@router.patch("/admins/{admin_id}")
def patch_admin(
    admin_id: int,
    request: Request,
    db: DbSession,
    payload: dict = Body(default={}),
) -> dict:
    with _super_invariant_lock():
        return _patch_admin_impl(admin_id, request, db, payload)


def _patch_admin_impl(
    admin_id: int,
    request: Request,
    db: Session,
    payload: dict,
) -> dict:
    check_origin(request)
    actor: AdminAccount | None = getattr(request.state, "admin", None)
    target = db.get(AdminAccount, admin_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "管理员账号不存在")
    changed: dict[str, Any] = {}
    if "displayName" in payload or "display_name" in payload:
        raw = " ".join(str(payload.get("displayName") if "displayName" in payload else payload.get("display_name") or "").split())
        if len(raw) > 32:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "显示名称最多 32 个字符")
        target.display_name = raw or target.username
        changed["displayName"] = target.display_name

    super_touched = "isSuper" in payload or "is_super" in payload
    want_super = bool(target.is_super)
    if super_touched:
        want_super = bool(payload.get("isSuper") if "isSuper" in payload else payload.get("is_super"))
    disabled_touched = "disabled" in payload
    want_disabled = bool(target.disabled)
    if disabled_touched:
        want_disabled = bool(payload.get("disabled"))
    if disabled_touched and want_disabled and not target.disabled and actor is not None and actor.id == target.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能禁用当前登录的管理员账号")

    # 不变量：任何修改完成后，至少还存在一名启用的超级管理员。
    # 按更新后的最终状态统一计算，避免同一个 PATCH 同时降级+禁用绕过检查。
    remaining_enabled_supers = _is_super_count(db, exclude_id=target.id)
    if want_super and not want_disabled:
        remaining_enabled_supers += 1
    if target.is_super and not target.disabled and remaining_enabled_supers <= 0:
        if super_touched and not want_super:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能取消最后一个超级管理员")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "至少需要保留一名启用的超级管理员")
    if super_touched and want_super != bool(target.is_super):
        target.is_super = want_super
        changed["isSuper"] = want_super
    if disabled_touched and want_disabled != bool(target.disabled):
        target.disabled = want_disabled
        if want_disabled:
            target.token_version = int(target.token_version or 1) + 1
            admin_auth.revoke_all_admin_sessions(db, target.id)
        changed["disabled"] = want_disabled
    if changed:
        target.updated_at = utcnow()
        admin_auth.log_admin_action(
            db,
            "admin_account_update",
            getattr(actor, "id", None),
            {"id": target.id, "username": target.username, **changed},
            request,
        )
        db.commit()
        db.refresh(target)
    return {"admin": _admin_summary(db, target)}


@router.put("/admins/{admin_id}/permissions")
def update_admin_permissions(
    admin_id: int,
    request: Request,
    db: DbSession,
    payload: dict = Body(default={}),
) -> dict:
    check_origin(request)
    target = db.get(AdminAccount, admin_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "管理员账号不存在")
    if target.is_super:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "超级管理员拥有全部权限，无需单独配置")
    raw = payload.get("overrides")
    if raw is None:
        raw = payload.get("permissionOverrides")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "权限覆盖必须是对象")
    problem = perms.validate_overrides(raw)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    before = dict(target.permission_overrides or {})
    target.permission_overrides = perms.normalize_overrides(raw)
    target.updated_at = utcnow()
    actor: AdminAccount | None = getattr(request.state, "admin", None)
    admin_auth.log_admin_action(
        db,
        "admin_permission_update",
        getattr(actor, "id", None),
        {
            "targetAdminId": target.id,
            "targetUsername": target.username,
            "from": before,
            "to": target.permission_overrides,
        },
        request,
    )
    db.commit()
    return {"admin": _admin_summary(db, target)}


@router.put("/admins/{admin_id}/password")
def reset_admin_password(
    admin_id: int,
    request: Request,
    db: DbSession,
    payload: dict = Body(default={}),
) -> dict:
    check_origin(request)
    target = db.get(AdminAccount, admin_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "管理员账号不存在")
    password = str(payload.get("password") or "")
    problem = password_problem(password)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    target.password_hash = hash_password(password)
    target.token_version = int(target.token_version or 1) + 1
    target.updated_at = utcnow()
    admin_auth.revoke_all_admin_sessions(db, target.id)
    actor: AdminAccount | None = getattr(request.state, "admin", None)
    admin_auth.log_admin_action(
        db,
        "admin_account_password",
        getattr(actor, "id", None),
        {"id": target.id, "username": target.username},
        request,
    )
    db.commit()
    return {"ok": True}


@router.delete("/admins/{admin_id}")
def delete_admin(admin_id: int, request: Request, db: DbSession) -> dict:
    with _super_invariant_lock():
        return _delete_admin_impl(admin_id, request, db)


def _delete_admin_impl(admin_id: int, request: Request, db: Session) -> dict:
    check_origin(request)
    actor: AdminAccount | None = getattr(request.state, "admin", None)
    target = db.get(AdminAccount, admin_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "管理员账号不存在")
    if actor is not None and actor.id == target.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能删除当前登录的管理员账号")
    if target.is_super and _is_super_count(db, exclude_id=target.id) <= 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "至少需要保留一名启用的超级管理员")
    username = target.username
    admin_auth.log_admin_action(
        db,
        "admin_account_delete",
        getattr(actor, "id", None),
        {"id": target.id, "username": username},
        request,
    )
    db.delete(target)
    db.commit()
    return {"deleted": True}
