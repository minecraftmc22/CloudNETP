"""消息中心：普通用户通知（Notice）与管理后台通知（AdminNotice）彻底分离。

- 普通用户通知落 ``notices``，按 user_id 收件；
- 管理后台通知落 ``admin_notices``，按 admin_id 收件（管理员账号独立后不再
  复用普通 users 表，避免普通用户与管理员 id 串号）；
- 「待处理」数字不落库，直接数源表（pending 状态），后台按管理员有效权限展示。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from .models import (
    AdminAccount,
    AdminNotice,
    BanAppeal,
    ChatReport,
    Feedback,
    Friendship,
    Notice,
    QuotaRequest,
    ShareReport,
    Task,
    TaskCompletion,
    User,
    utcnow,
)
from .user_service import iso

ADMIN_KINDS = ("report", "appeal", "feedback", "quota_request", "task_submission")
LIST_LIMIT = 60
SCOPES = ("user", "admin")


def _scope(value: str | None) -> str:
    return "admin" if value == "admin" else "user"


def admin_ids(db: Session) -> list[int]:
    return list(
        db.scalars(
            select(AdminAccount.id).where(AdminAccount.disabled.is_(False))
        ).all()
    )


# --------------------------------------------------------------------------- #
# 普通用户通知
# --------------------------------------------------------------------------- #
def notify(
    db: Session,
    user_id: int,
    kind: str,
    title: str,
    body: str = "",
    link: str = "",
    scope: str = "user",
) -> Notice:
    row = Notice(
        user_id=int(user_id),
        kind=kind[:24],
        title=title[:120],
        body=(body or "")[:500],
        link=(link or "")[:160],
        # 管理类通知现在走 AdminNotice；这里保留字段只为历史兼容
        scope=_scope(scope),
        created_at=utcnow(),
    )
    db.add(row)
    return row


def notify_admins(db: Session, kind: str, title: str, body: str = "", link: str = "") -> int:
    """给所有启用的后台管理员各发一条后台通知（只进 admin_notices）。"""
    n = 0
    for aid in admin_ids(db):
        db.add(
            AdminNotice(
                admin_id=aid,
                kind=kind[:24],
                title=title[:120],
                body=(body or "")[:500],
                link=(link or "")[:160],
                created_at=utcnow(),
            )
        )
        n += 1
    return n


def payload(row: Notice | AdminNotice) -> dict[str, Any]:
    return {
        "id": row.id,
        "kind": row.kind,
        "title": row.title,
        "body": row.body or "",
        "link": row.link or "",
        "read": row.read_at is not None,
        "createdAt": iso(row.created_at),
    }


def list_for(
    db: Session,
    user_id: int,
    *,
    limit: int = LIST_LIMIT,
    unread_only: bool = False,
    scope: str = "user",
) -> list[dict[str, Any]]:
    stmt = select(Notice).where(Notice.user_id == user_id, Notice.scope == _scope(scope))
    if unread_only:
        stmt = stmt.where(Notice.read_at.is_(None))
    stmt = stmt.order_by(Notice.id.desc()).limit(max(1, min(limit, 200)))
    return [payload(row) for row in db.scalars(stmt).all()]


def unread_count(db: Session, user_id: int, scope: str = "user") -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(Notice)
            .where(
                Notice.user_id == user_id,
                Notice.scope == _scope(scope),
                Notice.read_at.is_(None),
            )
        )
        or 0
    )


def mark_read(
    db: Session, user_id: int, ids: list[int] | None = None, scope: str = "user"
) -> int:
    stmt = update(Notice).where(
        Notice.user_id == user_id,
        Notice.scope == _scope(scope),
        Notice.read_at.is_(None),
    )
    if ids is not None:
        clean = [int(i) for i in ids]
        if not clean:
            return 0
        stmt = stmt.where(Notice.id.in_(clean))
    result = db.execute(stmt.values(read_at=utcnow()))
    return int(result.rowcount or 0)


def pending_for(db: Session, user: User, scope: str = "user") -> dict[str, int]:
    """普通用户待办：好友申请。管理后台待办见 pending_for_admin。"""
    incoming = int(
        db.scalar(
            select(func.count())
            .select_from(Friendship)
            .where(Friendship.addressee_id == user.id, Friendship.status == "pending")
        )
        or 0
    )
    return {"friendRequests": incoming}


# --------------------------------------------------------------------------- #
# 管理后台通知
# --------------------------------------------------------------------------- #
def list_admin_for(
    db: Session,
    admin_id: int,
    *,
    limit: int = LIST_LIMIT,
    unread_only: bool = False,
) -> list[dict[str, Any]]:
    stmt = select(AdminNotice).where(AdminNotice.admin_id == admin_id)
    if unread_only:
        stmt = stmt.where(AdminNotice.read_at.is_(None))
    stmt = stmt.order_by(AdminNotice.id.desc()).limit(max(1, min(limit, 200)))
    return [payload(row) for row in db.scalars(stmt).all()]


def unread_admin_count(db: Session, admin_id: int) -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(AdminNotice)
            .where(AdminNotice.admin_id == admin_id, AdminNotice.read_at.is_(None))
        )
        or 0
    )


def mark_admin_read(db: Session, admin_id: int, ids: list[int] | None = None) -> int:
    stmt = update(AdminNotice).where(
        AdminNotice.admin_id == admin_id, AdminNotice.read_at.is_(None)
    )
    if ids is not None:
        clean = [int(i) for i in ids]
        if not clean:
            return 0
        stmt = stmt.where(AdminNotice.id.in_(clean))
    result = db.execute(stmt.values(read_at=utcnow()))
    return int(result.rowcount or 0)


def pending_for_admin(db: Session, admin: AdminAccount) -> dict[str, int]:
    """管理后台待办计数，按当前管理员的有效权限返回（没权限的队列不显示角标）。"""
    from . import admin_permissions as perms

    def allowed(key: str) -> bool:
        return perms.has_permission(admin, key)

    def count(model, *conds) -> int:
        return int(db.scalar(select(func.count()).select_from(model).where(*conds)) or 0)

    data: dict[str, int] = {}
    if allowed("audit.reports"):
        data["reports"] = count(ShareReport, ShareReport.status == "pending")
    if allowed("audit.chat_reports"):
        data["chatReports"] = count(ChatReport, ChatReport.status == "pending")
    if allowed("audit.appeals"):
        data["appeals"] = count(BanAppeal, BanAppeal.status == "pending")
    if allowed("feedback.view"):
        data["feedback"] = count(Feedback, Feedback.status == 0)
    if allowed("audit.quota_requests"):
        data["quotaRequests"] = count(QuotaRequest, QuotaRequest.status == "pending")
    if allowed("tasks.view") or allowed("tasks.manage"):
        data["taskSubmissions"] = int(
            db.scalar(
                select(func.count())
                .select_from(TaskCompletion)
                .join(Task, Task.id == TaskCompletion.task_id)
                .where(
                    or_(Task.task_type == "manual", TaskCompletion.status == "pending"),
                    TaskCompletion.status == "pending",
                )
            )
            or 0
        )
    return data
