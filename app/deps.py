"""FastAPI 依赖：普通用户会话、管理员后台会话与权限校验。"""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .models import AdminAccount, User
from .security import decode_token, sign_ban_ticket
from .user_service import log_action


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    token = request.cookies.get(settings.COOKIE_NAME)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "未登录")
    payload = decode_token(token)
    if not payload:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "登录已过期，请重新登录")
    user = db.get(User, int(payload.get("u", 0)))
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号不存在")
    if int(payload.get("v", 0)) != user.token_version:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "登录状态已失效，请重新登录")
    sid = payload.get("s")
    if sid:
        # 设备管理：token 携带会话 id，被下线（撤销）的会话下一次请求立刻失效。
        # 旧式 token 没有 s 声明，走原来的逻辑直到自然过期。
        from . import session_service

        row = session_service.find_by_sid(db, str(sid))
        if not row or row.user_id != user.id or row.revoked_at is not None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "登录已在其它操作中下线，请重新登录")
        if session_service.touch(db, row):
            db.commit()
    if user.banned:
        from . import ban_service

        # 临时封禁到期了就顺手放行，不用等管理员手动解封
        if ban_service.lift_expired(db, user):
            log_action(db, "ban_expired", user.id, {"reason": "到期自动解封"}, request)
            db.commit()
        else:
            # 403 + 结构化 detail：前端据此弹「你已被管理员封禁」而不是当普通错误
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "banned",
                    "message": "你已被管理员封禁",
                    "ban": ban_service.info(user),
                    "ticket": sign_ban_ticket(user.id, ban_service.stamp_of(user)),
                },
            )
    return user


def get_current_admin(
    request: Request, db: Session = Depends(get_db)
) -> AdminAccount:
    """后台管理员会话。优先复用 admin_guard 已解析的结果。"""
    admin = getattr(request.state, "admin", None)
    if admin is not None:
        return admin
    from . import admin_auth, admin_migration

    if admin_migration.is_setup_required(db):
        raise admin_auth._migration_error("setup")
    if admin_migration.is_required(db):
        raise admin_auth._migration_error("migration")
    admin = admin_auth.resolve_admin(db, request)
    request.state.admin = admin
    return admin


def require_admin(admin: AdminAccount = Depends(get_current_admin)) -> AdminAccount:
    """已登录管理员（任何角色）。细粒度操作权限由 admin_guard / require_permission 控制。"""
    return admin


def require_super(admin: AdminAccount = Depends(require_admin)) -> AdminAccount:
    """超级管理员：服务凭据、更新、审计清理这类高危操作只给他。"""
    if not admin.is_super:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            {
                "code": "admin_permission_denied",
                "permission": "__super__",
                "message": "只有超级管理员能执行这项操作",
            },
        )
    return admin


def require_permission(key: str):
    """按权限目录校验当前管理员（用于非 /api/admin 路径或路由内二次校验）。"""

    def _dep(admin: AdminAccount = Depends(require_admin)) -> AdminAccount:
        from . import admin_permissions

        if not admin_permissions.has_permission(admin, key):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                {
                    "code": "admin_permission_denied",
                    "permission": key,
                    "message": "当前管理员没有该操作权限，请联系超级管理员",
                },
            )
        return admin

    return _dep
