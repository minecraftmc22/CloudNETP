"""存储扩容申请：用户提交 / 查看自己的申请；管理员审核。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import admin_auth, notice_service, quota_request_service as qs, quota_service
from ..db import get_db
from ..deps import get_current_user, require_admin
from ..models import AdminAccount, QuotaGrant, User
from ..schemas import AdminQuotaRequestReviewIn, QuotaRequestIn
from ..security import check_origin
from ..user_service import log_action

router = APIRouter(prefix="/api", tags=["quota"], dependencies=[Depends(admin_auth.admin_guard)])

DbSession = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[AdminAccount, Depends(require_admin)]


def _quota_summary(db: Session, user: User) -> dict:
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
        "bonusExpiresAt": escapes_iso(expires),
        "usedBytes": int(user.used_bytes or 0),
    }


def escapes_iso(value) -> str | None:
    return value.isoformat(timespec="seconds") + "Z" if value else None


@router.get("/quota/requests")
def my_requests(db: DbSession, user: CurrentUser) -> dict:
    quota_service.expire_due_grants(db, user.id)
    db.commit()
    fresh = db.get(User, user.id) or user
    return {
        "items": qs.list_mine(db, fresh.id),
        **_quota_summary(db, fresh),
        **qs.config(db),
    }


@router.post("/quota/requests", status_code=status.HTTP_201_CREATED)
def submit_request(
    payload: QuotaRequestIn, request: Request, db: DbSession, user: CurrentUser
) -> dict:
    check_origin(request)
    row, locked, _cfg = qs.create(
        db, user, increase_bytes=payload.increase_bytes, reason=payload.reason
    )
    notice_service.notify_admins(
        db,
        "quota_request",
        f"新的扩容申请：{locked.display_name or locked.username}",
        f"申请增加 {quota_service.fmt_bytes(row.requested_bytes)}：{row.reason[:100]}",
        "#/admin/quota",
    )
    db.commit()
    db.refresh(row)
    log_action(
        db,
        "quota_request_create",
        user.id,
        {"id": row.id, "requestedBytes": int(row.requested_bytes)},
        request,
    )
    db.commit()
    return {"item": qs.payload(row)}


@router.get("/admin/quota-requests")
def admin_list(
    db: DbSession,
    _: AdminUser,
    req_status: str = Query(
        default="pending", pattern="^(pending|approved|rejected|all)$", alias="status"
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100, alias="pageSize"),
) -> dict:
    return qs.list_all(db, status=req_status, page=page, page_size=page_size)


@router.post("/admin/quota-requests/{request_id}/review")
def admin_review(
    request_id: int,
    payload: AdminQuotaRequestReviewIn,
    request: Request,
    db: DbSession,
    me: AdminUser,
) -> dict:
    check_origin(request)
    try:
        result = qs.review(
            db,
            request_id,
            me.id,
            approve=payload.approve,
            approved_bytes=payload.approved_bytes,
            reply=payload.reply,
        )
    except HTTPException:
        db.rollback()
        raise
    row = result["row"]
    db.commit()
    db.refresh(row)
    admin_auth.log_admin_action(
        db,
        "admin_quota_request_approve" if payload.approve else "admin_quota_request_reject",
        me.id,
        {
            "id": row.id,
            "userId": row.user_id,
            "requestedBytes": int(row.requested_bytes),
            "approvedBytes": result["approvedBytes"],
            "quotaFrom": result["oldQuotaBytes"],
            "quotaTo": result["newQuotaBytes"],
            "limitFrom": result["oldLimitBytes"],
            "limitTo": result["newLimitBytes"],
        },
        request,
    )
    db.commit()
    owner = db.get(User, row.user_id)
    return {"item": qs.payload(row, owner)}
