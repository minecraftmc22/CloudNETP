"""旧版升级适配路由：状态、旧站长验证、候选列表、备份与事务提交。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import admin_auth, admin_migration, shared_state
from ..db import get_db
from ..models import User
from ..security import check_origin, client_ip, create_migration_token, verify_password
from ..user_service import log_action
from .admin_account import (
    _clear_failures,
    _fail_key,
    _guard_rate,
    _login_failed,
    _record_failure,
)

router = APIRouter(prefix="/api/admin/migration", tags=["admin-migration"])

DbSession = Annotated[Session, Depends(get_db)]


@router.get("/status")
def migration_status(db: DbSession) -> dict:
    status_payload = admin_migration.status_payload(db)
    # 首次查询时把状态行/候选快照落库，后续请求看到同一份快照
    if status_payload.get("required") or status_payload.get("setupRequired"):
        db.commit()
    return status_payload


@router.post("/login")
def migration_login(
    request: Request,
    response: Response,
    db: DbSession,
    payload: dict = Body(default={}),
) -> dict:
    check_origin(request)
    if admin_migration.is_setup_required(db):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"code": "admin_setup_required", "message": "首次启用管理后台，请先创建站长账号"},
        )
    if not admin_migration.is_required(db):
        return {"migrationRequired": False, "completed": True}

    account = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not account or not password:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请输入旧版站长用户名和密码")
    key = _fail_key(request, account)
    _guard_rate(key)
    ident = account.lower()
    user = db.scalar(
        select(User).where(
            (func.lower(User.username) == ident) | (func.lower(User.email) == ident)
        )
    )
    legacy_ids = {u.id for u in admin_migration.legacy_admin_users(db)}
    if user is None or user.id not in legacy_ids or not verify_password(password, user.password_hash):
        _record_failure(key)
        log_action(
            db, "admin_auth_failed", user.id if user else None,
            {"account": account, "stage": "migration"}, request,
        )
        db.commit()
        raise _login_failed()
    if not admin_migration.can_operate_migration(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有旧版站长可以完成新版适配")
    _clear_failures(key)
    admin_migration.ensure_state(db)
    token = create_migration_token(user.id)
    admin_auth.set_migration_cookie(response, token, request)
    log_action(db, "admin_migration_login", user.id, {"account": user.username}, request)
    db.commit()
    return {
        "migrationRequired": True,
        "legacyUserId": user.id,
        "status": admin_migration.status_payload(db),
    }


@router.get("/candidates")
def migration_candidates(request: Request, db: DbSession) -> dict:
    if not admin_migration.is_required(db):
        if admin_migration.is_setup_required(db):
            return {"setupRequired": True, "candidates": [], "status": "setup"}
        return {"setupRequired": False, "candidates": [], "status": "completed"}
    user = admin_auth.resolve_migration_user(db, request)
    if not admin_migration.can_operate_migration(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有旧版站长可以完成新版适配")
    state = admin_migration.ensure_state(db)
    db.commit()
    return {
        "setupRequired": False,
        "status": "pending",
        "targetVersion": state.target_version,
        "candidates": admin_migration.candidates_payload(db),
        "backupReady": bool(
            state.backup_path
            and __import__("pathlib").Path(state.backup_path).is_file()
        ),
        "backupSha256": state.backup_sha256,
    }


@router.post("/backup")
def migration_backup(request: Request, db: DbSession) -> dict:
    check_origin(request)
    if not admin_migration.is_required(db):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "当前没有需要迁移的旧版管理员")
    user = admin_auth.resolve_migration_user(db, request)
    if not admin_migration.can_operate_migration(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有旧版站长可以完成新版适配")
    state = admin_migration.ensure_state(db)
    admin_migration.ensure_backup(db, state)
    db.commit()
    return {
        "ready": True,
        "sha256": state.backup_sha256,
        "completedAt": (
            state.updated_at.isoformat(timespec="seconds") + "Z"
            if state.updated_at
            else None
        ),
    }


@router.post("/complete")
def migration_complete(
    request: Request,
    response: Response,
    db: DbSession,
    payload: dict = Body(default={}),
) -> dict:
    check_origin(request)
    try:
        lock = shared_state.distributed_lock("admin:migration:complete", ttl=180, timeout=10)
        lock.__enter__()
    except TimeoutError:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "迁移正在处理中，请稍后再试") from None
    try:
        # 锁内重新读取状态，避免并发提交时使用进入前的旧快照
        db.expire_all()
        setup = admin_migration.is_setup_required(db)
        required = admin_migration.is_required(db)
        if not setup and not required:
            response.status_code = status.HTTP_200_OK
            return {"alreadyCompleted": True, "status": "completed", "admins": [], "dropped": []}

        setup_fail_key = ""
        if setup:
            # 全新安装创建首位站长必须带初始化令牌，防止管理端口暴露时被路人抢注
            setup_fail_key = f"admin:setup:fail:{client_ip(request)}"
            if shared_state.get_int(setup_fail_key) >= 20:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS, "初始化令牌尝试次数过多，请 10 分钟后再试"
                )
            candidate = payload.get("bootstrapToken") or payload.get("bootstrap_token") or ""
            if not admin_migration.verify_bootstrap_token(candidate):
                shared_state.incr(setup_fail_key, ttl=600)
                raise HTTPException(
                    status.HTTP_403_FORBIDDEN,
                    "初始化令牌不正确；请查看服务器启动日志或 storage/.admin_bootstrap_token（可在 .env 设置 ADMIN_BOOTSTRAP_TOKEN）",
                )

        legacy_user = None
        if required:
            legacy_user = admin_auth.resolve_migration_user(db, request)
            if not admin_migration.can_operate_migration(db, legacy_user):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "只有旧版站长可以完成新版适配")

        # 迁移前先把备份落盘并持久化（即使后面校验失败，备份也保留）
        if required:
            state = admin_migration.ensure_state(db)
            admin_migration.ensure_backup(db, state)
            db.commit()

        new_admin = payload.get("newAdmin") or payload.get("new_admin")
        if setup and not isinstance(new_admin, dict):
            new_admin = {
                "username": payload.get("username"),
                "password": payload.get("password"),
            }
        try:
            result = admin_migration.complete_migration(
                db,
                decisions=payload.get("decisions") or [],
                new_admin=new_admin if isinstance(new_admin, dict) else None,
                legacy_user_id=legacy_user.id if legacy_user is not None else None,
            )
            db.commit()
            if setup:
                admin_migration.clear_bootstrap_token()
                if setup_fail_key:
                    try:
                        shared_state.delete(setup_fail_key)
                    except Exception:
                        pass
        except HTTPException as exc:
            db.rollback()
            state = admin_migration.get_state(db)
            if state is not None and state.status != "completed":
                state.last_error = str(exc.detail)[:500]
                db.add(state)
                db.commit()
            raise
        admin_auth.clear_migration_cookie(response)
        return result
    finally:
        try:
            lock.__exit__(None, None, None)
        except Exception:
            pass
