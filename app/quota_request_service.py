"""用户自助扩容申请：提交、个人记录、管理员审核。"""

from __future__ import annotations

from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from . import quota_service, settings_store
from .models import QuotaRequest, User, utcnow

GB = 1024**3
MAX_QUOTA_BYTES = 1024**5
STATUS_LABELS = {"pending": "待审核", "approved": "已通过", "rejected": "已拒绝"}


def _iso(value) -> str | None:
    return value.isoformat() + "Z" if value else None


def config(db: Session) -> dict:
    max_gb = settings_store.get_int(db, "quota_request_max_gb") or 100
    per_day = settings_store.get_int(db, "quota_request_per_day") or 3
    return {
        "enabled": settings_store.get_flag(db, "quota_request_enabled"),
        "maxIncreaseBytes": int(max_gb) * GB,
        "perDay": int(per_day),
    }


def payload(row: QuotaRequest, owner: User | None = None) -> dict:
    data = {
        "id": row.id,
        "userId": row.user_id,
        "requestedBytes": int(row.requested_bytes or 0),
        "reason": row.reason,
        "status": row.status,
        "statusLabel": STATUS_LABELS.get(row.status, row.status),
        "approvedBytes": int(row.approved_bytes) if row.approved_bytes is not None else None,
        "reply": row.reply or "",
        "createdAt": _iso(row.created_at),
        "handledAt": _iso(row.handled_at),
    }
    if owner is not None:
        data.update(
            {
                "username": owner.username,
                "displayName": owner.display_name or owner.username,
                "quotaBytes": quota_service.limit_bytes(owner),
                "baseQuotaBytes": int(owner.quota_bytes or 0),
                "bonusQuotaBytes": int(getattr(owner, "bonus_quota_bytes", 0) or 0),
                "usedBytes": int(owner.used_bytes or 0),
                "banned": bool(owner.banned),
            }
        )
    return data


def create(
    db: Session, user: User, *, increase_bytes: int, reason: str
) -> tuple[QuotaRequest, User, dict]:
    cfg = config(db)
    if not cfg["enabled"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "扩容申请暂未开放")
    text = (reason or "").strip()
    if len(text) < 5:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "申请理由至少写 5 个字")
    if len(text) > 500:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "申请理由不能超过 500 字")
    inc = int(increase_bytes or 0)
    if inc < GB:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "单次申请至少增加 1 GB")
    if inc > cfg["maxIncreaseBytes"]:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"单次最多申请 {cfg['maxIncreaseBytes'] // GB} GB",
        )

    # 锁用户行后再检查 pending / 次数并插入，避免并发重复提交
    locked = quota_service.lock_user_for_quota(db, user.id) or user
    if quota_service.limit_bytes(locked) + inc > MAX_QUOTA_BYTES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "申请后配额将超过系统上限")
    pending = db.scalars(
        select(QuotaRequest)
        .where(QuotaRequest.user_id == locked.id, QuotaRequest.status == "pending")
        .limit(1)
    ).first()
    if pending is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "已有一条扩容申请正在审核中，请等待管理员处理")
    cutoff = utcnow() - timedelta(hours=24)
    recent = int(
        db.scalar(
            select(func.count())
            .select_from(QuotaRequest)
            .where(QuotaRequest.user_id == locked.id, QuotaRequest.created_at >= cutoff)
        )
        or 0
    )
    if recent >= cfg["perDay"]:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"24 小时内最多提交 {cfg['perDay']} 条扩容申请",
        )
    row = QuotaRequest(
        user_id=locked.id,
        requested_bytes=inc,
        reason=text,
        status="pending",
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row, locked, cfg


def list_mine(db: Session, user_id: int, limit: int = 30) -> list[dict]:
    rows = db.scalars(
        select(QuotaRequest)
        .where(QuotaRequest.user_id == user_id)
        .order_by(QuotaRequest.created_at.desc(), QuotaRequest.id.desc())
        .limit(limit)
    ).all()
    return [payload(row) for row in rows]


def list_all(db: Session, *, status: str, page: int, page_size: int) -> dict:
    # 后台展示用户当前配额前先回收到期的限时奖励，避免显示过期的 bonus
    quota_service.expire_due_grants(db)
    db.commit()
    stmt = select(QuotaRequest, User).join(User, User.id == QuotaRequest.user_id, isouter=True)
    count_stmt = select(func.count()).select_from(QuotaRequest)
    if status in {"pending", "approved", "rejected"}:
        stmt = stmt.where(QuotaRequest.status == status)
        count_stmt = count_stmt.where(QuotaRequest.status == status)
    total = int(db.scalar(count_stmt) or 0)
    rows = db.execute(
        stmt.order_by(QuotaRequest.created_at.desc(), QuotaRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return {
        "items": [payload(row, owner) for row, owner in rows],
        "total": total,
        "page": page,
        "pageSize": page_size,
    }


def get(db: Session, request_id: int) -> QuotaRequest | None:
    return db.get(QuotaRequest, request_id)


def review(
    db: Session,
    request_id: int,
    admin_id: int,
    *,
    approve: bool,
    approved_bytes: int | None = None,
    reply: str = "",
) -> dict:
    initial = db.get(QuotaRequest, request_id)
    if initial is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "扩容申请不存在")
    uid = int(initial.user_id)
    # 锁用户行后重读申请，避免两台后台同时点通过造成重复加配额
    user = quota_service.lock_user_for_quota(db, uid)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "申请用户不存在")
    row = db.execute(
        select(QuotaRequest)
        .where(QuotaRequest.id == request_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "扩容申请不存在")
    if row.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, "这条扩容申请已经处理过了")

    old_quota = int(user.quota_bytes or 0)
    old_limit = quota_service.limit_bytes(user)
    reply_text = (reply or "").strip()[:500]
    now = utcnow()
    if approve:
        if approved_bytes is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写批准增加的容量")
        approved = int(approved_bytes)
        if approved < GB:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "批准额度至少为 1 GB")
        if old_limit + approved > MAX_QUOTA_BYTES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "批准后配额将超过系统上限")
    else:
        approved = None
    new_status = "approved" if approve else "rejected"
    # 条件更新确认自己抢到了这条 pending 记录：SQLite 没有行锁时也能防重复审批
    claimed = db.execute(
        update(QuotaRequest)
        .where(QuotaRequest.id == request_id, QuotaRequest.status == "pending")
        .values(
            status=new_status,
            approved_bytes=approved,
            reply=reply_text or None,
            handled_by=int(admin_id),
            handled_at=now,
        )
    )
    if int(claimed.rowcount or 0) != 1:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "这条扩容申请已经处理过了")
    row.status = new_status
    row.approved_bytes = approved
    row.reply = reply_text or None
    row.handled_by = int(admin_id)
    row.handled_at = now
    if approve:
        user.quota_bytes = old_quota + approved
    new_limit = quota_service.limit_bytes(user)

    from . import notice_service

    if approve:
        body = (
            f"已为你的账号增加 {quota_service.fmt_bytes(approved)} 存储空间，"
            f"当前可用配额 {quota_service.fmt_bytes(new_limit)}"
        )
        if reply_text:
            body += f"；管理员回复：{reply_text}"
        notice_service.notify(db, uid, "quota", "存储扩容申请已通过", body, "#/quota")
    else:
        body = (
            f"管理员回复：{reply_text}"
            if reply_text
            else "管理员未通过本次扩容申请，可以补充理由后重新申请"
        )
        notice_service.notify(db, uid, "quota", "存储扩容申请未通过", body, "#/quota")
    db.flush()
    return {
        "row": row,
        "user": user,
        "oldQuotaBytes": old_quota,
        "newQuotaBytes": int(user.quota_bytes or 0),
        "oldLimitBytes": old_limit,
        "newLimitBytes": new_limit,
        "approvedBytes": approved,
    }
