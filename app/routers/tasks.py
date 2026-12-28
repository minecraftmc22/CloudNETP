"""存储空间任务：用户查看/完成任务；管理员配置任务与审核提交。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import admin_auth, quota_service, task_service as ts
from ..db import get_db
from ..deps import get_current_user, require_admin
from ..models import AdminAccount, QuotaGrant, User
from ..schemas import AdminTaskIn, AdminTaskPatchIn, AdminTaskReviewIn, TaskSubmitIn
from ..security import check_origin

router = APIRouter(prefix="/api", tags=["tasks"], dependencies=[Depends(admin_auth.admin_guard)])

DbSession = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[AdminAccount, Depends(require_admin)]


def _quota_brief(db: Session, user: User) -> dict:
    bonus = int(getattr(user, "bonus_quota_bytes", 0) or 0)
    expires = None
    if bonus > 0:
        expires = db.scalar(
            select(func.min(QuotaGrant.expires_at)).where(
                QuotaGrant.user_id == user.id,
                QuotaGrant.status == "active",
                QuotaGrant.expires_at.is_not(None),
            )
        )
    return {
        "quotaBytes": quota_service.limit_bytes(user),
        "baseQuotaBytes": int(user.quota_bytes or 0),
        "bonusQuotaBytes": bonus,
        "bonusExpiresAt": (expires.isoformat(timespec="seconds") + "Z") if expires else None,
        "usedBytes": int(user.used_bytes or 0),
    }


@router.get("/tasks")
def my_tasks(db: DbSession, user: CurrentUser) -> dict:
    quota_service.expire_due_grants(db, user.id)
    db.commit()
    fresh = db.get(User, user.id) or user
    fresh = ts.sync_profile_tasks(db, fresh)
    db.commit()
    db.refresh(fresh)
    return ts.list_for_user(db, fresh)


@router.post("/tasks/{task_id}/complete")
def complete_task(
    task_id: int, request: Request, db: DbSession, user: CurrentUser
) -> dict:
    check_origin(request)
    try:
        row, task, owner = ts.complete_task(db, user, task_id)
    except HTTPException:
        db.rollback()
        raise
    db.commit()
    db.refresh(row)
    db.refresh(owner)
    return {
        "item": ts.user_task_payload(task, row, owner),
        **_quota_brief(db, owner),
    }


@router.post("/tasks/{task_id}/submit", status_code=status.HTTP_201_CREATED)
def submit_task(
    task_id: int, payload: TaskSubmitIn, request: Request, db: DbSession, user: CurrentUser
) -> dict:
    check_origin(request)
    try:
        row, task, owner = ts.submit_manual_task(db, user, task_id, payload.proof_text)
    except HTTPException:
        db.rollback()
        raise
    db.commit()
    db.refresh(row)
    db.refresh(owner)
    return {"item": ts.user_task_payload(task, row, owner)}


@router.get("/admin/tasks")
def admin_list_tasks(db: DbSession, _: AdminUser) -> dict:
    return {"items": ts.admin_list_tasks(db)}


@router.post("/admin/tasks", status_code=status.HTTP_201_CREATED)
def admin_create_task(
    payload: AdminTaskIn, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    try:
        task = ts.create_task(db, me.id, payload.model_dump())
    except HTTPException:
        db.rollback()
        raise
    db.commit()
    db.refresh(task)
    admin_auth.log_admin_action(
        db,
        "admin_task_create",
        me.id,
        {"id": task.id, "title": task.title, "type": task.task_type, "rewardBytes": int(task.reward_bytes)},
        request,
    )
    db.commit()
    return {"item": ts.admin_task_payload(task)}


@router.patch("/admin/tasks/{task_id}")
def admin_update_task(
    task_id: int,
    payload: AdminTaskPatchIn,
    request: Request,
    db: DbSession,
    me: AdminUser,
) -> dict:
    check_origin(request)
    task = ts.get_task(db, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    patch = payload.model_dump(exclude_unset=True)
    if not patch:
        return {"item": ts.admin_task_payload(task)}
    try:
        task = ts.update_task(db, task, patch)
    except HTTPException:
        db.rollback()
        raise
    db.commit()
    db.refresh(task)
    admin_auth.log_admin_action(
        db,
        "admin_task_update",
        me.id,
        {"id": task.id, "title": task.title, "fields": sorted(patch.keys())},
        request,
    )
    db.commit()
    return {"item": ts.admin_task_payload(task)}


@router.delete("/admin/tasks/{task_id}")
def admin_delete_task(
    task_id: int, request: Request, db: DbSession, me: AdminUser
) -> dict:
    check_origin(request)
    task = ts.get_task(db, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    info = {"id": task.id, "title": task.title}
    ts.delete_task(db, task)
    db.commit()
    admin_auth.log_admin_action(db, "admin_task_delete", me.id, info, request)
    db.commit()
    return {"deleted": True}


@router.get("/admin/task-submissions")
def admin_submissions(
    db: DbSession,
    _: AdminUser,
    sub_status: str = Query(
        default="pending", pattern="^(pending|completed|rejected|all)$", alias="status"
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100, alias="pageSize"),
) -> dict:
    return ts.list_submissions(db, status=sub_status, page=page, page_size=page_size)


@router.post("/admin/task-submissions/{completion_id}/review")
def admin_review_submission(
    completion_id: int,
    payload: AdminTaskReviewIn,
    request: Request,
    db: DbSession,
    me: AdminUser,
) -> dict:
    check_origin(request)
    try:
        result = ts.review_submission(
            db,
            completion_id,
            me.id,
            approve=payload.approve,
            reply=payload.reply,
        )
    except HTTPException:
        db.rollback()
        raise
    row = result["row"]
    task = result["task"]
    owner = result["user"]
    db.commit()
    db.refresh(row)
    admin_auth.log_admin_action(
        db,
        "admin_task_review_approve" if payload.approve else "admin_task_review_reject",
        me.id,
        {
            "completionId": row.id,
            "taskId": task.id,
            "taskTitle": task.title,
            "userId": row.user_id,
            "rewardBytes": int(row.reward_bytes or task.reward_bytes or 0),
            "reply": row.reply or "",
        },
        request,
    )
    db.commit()
    return {"item": ts.submission_payload(row, task, owner)}
