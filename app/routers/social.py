"""消息中心 + 好友。

消息中心（/api/notices）分两个口径：``user`` 是个人网盘的消息，
``admin`` 是管理后台的消息（举报 / 申诉 / 反馈 / AI 审核待办）。
两边各自只看到自己那一类，已读与角标也分开算。
好友（/api/friends）：搜索、申请、同意/拒绝、删除。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import delete
from sqlalchemy.orm import Session

from .. import chat_service as chat_svc
from .. import friend_service as fsv
from .. import notice_service as ns
from ..db import get_db
from ..deps import get_current_user
from ..models import Notice, User
from ..schemas import FriendAliasIn, FriendRequestIn, NoticeReadIn
from ..security import check_origin
from ..user_service import log_action

router = APIRouter(prefix="/api", tags=["social"])

DbSession = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def _notice_actor(request: Request, db: Session, scope_raw: str):
    """消息中心按口径选用不同身份：user 走普通会话，admin 走后台管理员会话。"""
    channel = "admin" if (scope_raw or "").strip().lower() == "admin" else "user"
    if channel == "admin":
        state = request.app.state
        if not (getattr(state, "admin_edition", False) or getattr(state, "allow_admin", False)):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "后台通知只能在管理后台查看")
        from .. import admin_auth, admin_migration

        if admin_migration.is_setup_required(db):
            raise admin_auth._migration_error("setup")
        if admin_migration.is_required(db):
            raise admin_auth._migration_error("migration")
        return "admin", admin_auth.resolve_admin(db, request)
    return "user", get_current_user(request, db)


# --------------------------------------------------------------------------- #
# 消息中心
# --------------------------------------------------------------------------- #
@router.get("/notices")
def list_notices(
    request: Request,
    db: DbSession,
    unread_only: bool = Query(default=False, alias="unreadOnly"),
    limit: int = Query(default=60, ge=1, le=200),
    scope: str = Query(default="user", pattern="^(user|admin)$"),
) -> dict:
    channel, actor = _notice_actor(request, db, scope)
    if channel == "admin":
        return {
            "scope": "admin",
            "items": ns.list_admin_for(db, actor.id, limit=limit, unread_only=unread_only),
            "unread": ns.unread_admin_count(db, actor.id),
            "pending": ns.pending_for_admin(db, actor),
        }
    return {
        "scope": "user",
        "items": ns.list_for(
            db, actor.id, limit=limit, unread_only=unread_only, scope="user"
        ),
        "unread": ns.unread_count(db, actor.id, "user"),
        "pending": ns.pending_for(db, actor, "user"),
    }


@router.get("/notices/unread")
def notice_badge(
    request: Request,
    db: DbSession,
    scope: str = Query(default="user", pattern="^(user|admin)$"),
) -> dict:
    """角标轮询用：只回数字，尽量轻。"""
    channel, actor = _notice_actor(request, db, scope)
    if channel == "admin":
        return {
            "scope": "admin",
            "unread": ns.unread_admin_count(db, actor.id),
            "pending": ns.pending_for_admin(db, actor),
        }
    return {
        "scope": "user",
        "unread": ns.unread_count(db, actor.id, "user"),
        "pending": ns.pending_for(db, actor, "user"),
    }


@router.post("/notices/read")
def read_notices(
    payload: NoticeReadIn,
    request: Request,
    db: DbSession,
    scope: str = Query(default="user", pattern="^(user|admin)$"),
) -> dict:
    check_origin(request)
    channel, actor = _notice_actor(request, db, scope)
    if channel == "admin":
        changed = ns.mark_admin_read(db, actor.id, payload.ids)
        db.commit()
        return {"changed": changed, "unread": ns.unread_admin_count(db, actor.id)}
    changed = ns.mark_read(db, actor.id, payload.ids, "user")
    db.commit()
    return {"changed": changed, "unread": ns.unread_count(db, actor.id, "user")}


@router.delete("/notices/read")
def clear_read_notices(
    request: Request,
    db: DbSession,
    scope: str = Query(default="user", pattern="^(user|admin)$"),
) -> dict:
    """清空已读通知（未读的不动；只清当前口径）。"""
    check_origin(request)
    channel, actor = _notice_actor(request, db, scope)
    if channel == "admin":
        from ..models import AdminNotice

        db.execute(
            delete(AdminNotice).where(
                AdminNotice.admin_id == actor.id, AdminNotice.read_at.is_not(None)
            )
        )
        db.commit()
        return {"unread": ns.unread_admin_count(db, actor.id)}
    db.execute(
        delete(Notice).where(
            Notice.user_id == actor.id,
            Notice.scope == "user",
            Notice.read_at.is_not(None),
        )
    )
    db.commit()
    return {"unread": ns.unread_count(db, actor.id, "user")}


# --------------------------------------------------------------------------- #
# 好友
# --------------------------------------------------------------------------- #
@router.get("/friends")
def list_friends(db: DbSession, user: CurrentUser) -> dict:
    data = fsv.list_all(db, user)
    data["pending"] = ns.pending_for(db, user)
    # 已拉黑的人：好友关系已断，得单独给个入口才能解除
    data["blocked"] = chat_svc.list_blocks(db, user)
    return data


@router.get("/friends/search")
def search_friends(
    db: DbSession,
    user: CurrentUser,
    q: str = Query(default="", max_length=32),
) -> dict:
    return {"items": fsv.search(db, user, q)}


@router.post("/friends/requests", status_code=status.HTTP_201_CREATED)
def add_friend(
    payload: FriendRequestIn, request: Request, db: DbSession, user: CurrentUser
) -> dict:
    check_origin(request)
    result = fsv.request(db, user, payload.user_id, payload.message)
    db.commit()
    log_action(db, "friend_request", user.id, {"to": payload.user_id}, request)
    db.commit()
    return result


@router.post("/friends/requests/{request_id}/accept")
def accept_friend(request_id: int, request: Request, db: DbSession, user: CurrentUser) -> dict:
    check_origin(request)
    result = fsv.accept(db, user, request_id)
    db.commit()
    log_action(db, "friend_accept", user.id, {"request": request_id}, request)
    db.commit()
    return result


@router.post("/friends/requests/{request_id}/reject")
def reject_friend(request_id: int, request: Request, db: DbSession, user: CurrentUser) -> dict:
    check_origin(request)
    result = fsv.reject(db, user, request_id)
    db.commit()
    return result


@router.patch("/friends/{other_id}")
def set_friend_alias(
    other_id: int, payload: FriendAliasIn, request: Request, db: DbSession, user: CurrentUser
) -> dict:
    """给好友改备注：只影响我这里显示的名字，对方看不到。空串 = 清空。"""
    check_origin(request)
    result = fsv.set_alias(db, user, other_id, payload.alias)
    db.commit()
    return result


@router.delete("/friends/{other_id}")
def remove_friend(other_id: int, request: Request, db: DbSession, user: CurrentUser) -> dict:
    check_origin(request)
    result = fsv.remove(db, user, other_id)
    db.commit()
    log_action(db, "friend_remove", user.id, {"with": other_id}, request)
    db.commit()
    return result
