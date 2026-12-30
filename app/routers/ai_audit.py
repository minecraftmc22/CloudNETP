"""AI 审核后台接口：独立配置、测试连接、待审队列、单条审核与一键处置。

权限：所有管理员（require_admin）都能查看/修改配置并使用 AI 审核；
申诉的「管理员账号只能超管处理」仍由服务层拦截。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from .. import admin_auth, admin_permissions as admin_perms, ai_audit_config, ai_audit_service
from ..db import get_db
from ..deps import require_admin, require_super
from ..models import AdminAccount
from ..schemas import AiAuditApplyIn, AiAuditConfigIn, AiAuditRunIn, AiAuditTestIn
from ..security import check_origin

router = APIRouter(prefix="/api/admin/ai-audit", tags=["admin"], dependencies=[Depends(admin_auth.admin_guard)])

DbSession = Annotated[Session, Depends(get_db)]
AdminUser = Annotated[AdminAccount, Depends(require_admin)]
# 配置里的 baseUrl + 已存密钥可以把密钥带到任意主机；改配置/测试连接只给超管
SuperUser = Annotated[AdminAccount, Depends(require_super)]

# AI 审核只是审核入口，不能绕过各审核类自己的细粒度权限
_KIND_PERMS = {
    "report": "audit.reports",
    "chat": "audit.chat_reports",
    "appeal": "audit.appeals",
}


def _raise(exc: ai_audit_service.AiAuditError) -> None:
    raise HTTPException(exc.status, exc.message) from None


def _allowed_kinds(me: AdminAccount) -> set[str]:
    return {
        kind
        for kind, perm in _KIND_PERMS.items()
        if admin_perms.has_permission(me, perm)
    }


def _check_kind(me: AdminAccount, kind: str) -> None:
    if kind == "all":
        return
    perm = _KIND_PERMS.get(kind)
    if perm and not admin_perms.has_permission(me, perm):
        raise HTTPException(
            403,
            {
                "code": "admin_permission_denied",
                "permission": perm,
                "message": "当前管理员没有该操作权限，请联系超级管理员",
            },
        )


@router.get("/config")
def get_config(db: DbSession, _: AdminUser) -> dict:
    return {"config": ai_audit_config.snapshot(db)}


@router.put("/config")
def put_config(
    payload: AiAuditConfigIn, request: Request, db: DbSession, me: SuperUser
) -> dict:
    check_origin(request)
    patch = payload.model_dump(exclude_none=True, by_alias=True)
    if not patch:
        return {"config": ai_audit_config.snapshot(db)}
    try:
        config = ai_audit_config.save(db, patch)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    admin_auth.log_admin_action(
        db,
        "ai_audit_config",
        me.id,
        {
            "enabled": config["enabled"],
            "baseUrl": config["baseUrl"],
            "model": config["model"],
            "hasKey": config["hasKey"],
            "autoEnabled": config["autoEnabled"],
        },
        request,
    )
    db.commit()
    return {"config": config}


@router.delete("/config")
def clear_config(request: Request, db: DbSession, me: SuperUser) -> dict:
    check_origin(request)
    ai_audit_config.clear(db)
    admin_auth.log_admin_action(db, "ai_audit_config", me.id, {"cleared": True}, request)
    db.commit()
    return {"config": ai_audit_config.snapshot(db)}


@router.post("/test")
def test_config(
    payload: AiAuditTestIn, request: Request, db: DbSession, me: SuperUser
) -> dict:
    check_origin(request)
    patch = payload.model_dump(exclude_none=True, by_alias=True)
    try:
        result = ai_audit_service.test_config(db, patch)
    except ai_audit_service.AiAuditError as exc:
        _raise(exc)
    admin_auth.log_admin_action(
        db,
        "ai_audit_test",
        me.id,
        {"model": result.get("model"), "protocol": result.get("protocol")},
        request,
    )
    db.commit()
    return result


@router.get("/queue")
def get_queue(
    db: DbSession,
    me: AdminUser,
    kind: str = Query(default="all", pattern="^(all|report|chat|appeal)$"),
    limit: int = Query(default=30, ge=1, le=100),
) -> dict:
    _check_kind(me, kind)
    try:
        return ai_audit_service.queue(
            db,
            kind=kind,
            limit=limit,
            me=me,
            allowed=_allowed_kinds(me) if kind == "all" else None,
        )
    except ai_audit_service.AiAuditError as exc:
        _raise(exc)


@router.post("/batch")
def batch_audit(
    request: Request,
    db: DbSession,
    me: AdminUser,
    kind: str = Query(default="all", pattern="^(all|report|chat|appeal)$"),
    limit: int = Query(default=10, ge=1, le=20),
) -> dict:
    """一键审核：只处理还没有 AI 结果的待审项，每类最多 limit 条。"""
    check_origin(request)
    _check_kind(me, kind)
    try:
        return ai_audit_service.batch_run(
            db,
            kind=kind,
            limit=limit,
            admin_id=me.id,
            allowed=_allowed_kinds(me) if kind == "all" else None,
        )
    except ai_audit_service.AiAuditError as exc:
        _raise(exc)


@router.post("/run")
def run_audit(
    payload: AiAuditRunIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    _check_kind(me, payload.kind)
    try:
        return ai_audit_service.run(db, payload.kind, payload.id, admin_id=me.id)
    except ai_audit_service.AiAuditError as exc:
        _raise(exc)


@router.post("/apply")
def apply_audit(
    payload: AiAuditApplyIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    _check_kind(me, payload.kind)
    try:
        return ai_audit_service.apply(
            db,
            payload.kind,
            payload.id,
            admin=me,
            reply=payload.reply,
        )
    except ai_audit_service.AiAuditError as exc:
        _raise(exc)
