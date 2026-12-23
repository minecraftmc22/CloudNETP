"""版本检查与更新接口：检查只读；更新需要管理员且工作区干净。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from .. import admin_auth, update_service
from ..db import get_db
from ..deps import get_current_user, require_super
from ..models import AdminAccount, User
from ..schemas import UpdateApplyIn
from ..security import check_origin
from ..user_service import log_action

router = APIRouter(prefix="/api", tags=["update"], dependencies=[Depends(admin_auth.admin_guard)])

DbSession = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
# 执行更新 = 拉远端代码 + 装依赖 + 重启，只给超级管理员
SuperUser = Annotated[AdminAccount, Depends(require_super)]


@router.get("/version/check")
def check_version(
    request: Request,
    db: DbSession,
    force: int = Query(default=0, ge=0, le=1),
) -> dict:
    """普通用户读缓存；管理员可以 force=1 立即刷新（30 秒冷却）。"""
    is_admin = False
    try:
        admin_auth.resolve_admin(db, request)
        is_admin = True
    except HTTPException:
        pass
    if not is_admin:
        get_current_user(request, db)
    return update_service.check(force=bool(force) and is_admin)


@router.post("/admin/update/apply")
def apply_update(
    payload: UpdateApplyIn,
    request: Request,
    db: DbSession,
    me: SuperUser,
) -> dict:
    """手动更新：git fetch + merge --ff-only，成功后重启服务。"""
    check_origin(request)
    result = update_service.apply_update(restart=payload.restart, trigger="manual")
    admin_auth.log_admin_action(db, "admin_update_apply", me.id, result, request)
    db.commit()
    return result
