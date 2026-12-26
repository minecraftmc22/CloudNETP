"""存储空间任务系统：管理员配置任务，用户完成/提交后获得永久或限时空间。"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import notice_service, quota_service
from .models import QuotaGrant, Task, TaskCompletion, User, utcnow
from .user_service import log_action

GB = 1024**3
MAX_REWARD_BYTES = 1024**5

TASK_TYPES = ("checkin", "upload", "share", "profile", "reading", "manual", "simple")
TASK_TYPE_LABELS = {
    "checkin": "每日签到",
    "upload": "上传文件",
    "share": "分享文件",
    "profile": "完善资料",
    "reading": "阅读确认",
    "manual": "管理员审核",
    "simple": "一键完成",
}
REPEAT_TYPES = ("once", "daily", "weekly", "unlimited")
REPEAT_LABELS = {
    "once": "一次性",
    "daily": "每日可做",
    "weekly": "每周可做",
    "unlimited": "可重复",
}
PROFILE_ITEMS = {
    "email": "绑定邮箱",
    "avatar": "设置头像",
    "bio": "填写简介",
    "password": "设置登录密码",
    "two_factor": "开启两步验证",
}
STATUS_LABELS = {
    "available": "可完成",
    "in_progress": "进行中",
    "pending": "待审核",
    "completed": "已完成",
    "rejected": "未通过",
}


def _iso(value) -> str | None:
    return value.isoformat(timespec="seconds") + "Z" if value else None


def _naive_utc(value):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _active_now(task: Task, now: datetime | None = None) -> bool:
    now = now or utcnow()
    if not task.enabled:
        return False
    if task.starts_at is not None and now < task.starts_at:
        return False
    if task.ends_at is not None and now > task.ends_at:
        return False
    return True


def _period_key(task: Task) -> str:
    repeat = task.repeat_type or "once"
    if repeat == "once":
        return "once"
    if repeat == "daily":
        return datetime.now().strftime("%Y-%m-%d")
    if repeat == "weekly":
        iso = datetime.now().isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    # unlimited：每一轮独立一行，配合 (task_id, user_id, period_key) 唯一约束
    return f"u{int(utcnow().timestamp() * 1000):x}{secrets.token_hex(2)}"[:16]


def _find_row(db: Session, task: Task, user_id: int) -> TaskCompletion | None:
    stmt = select(TaskCompletion).where(
        TaskCompletion.task_id == task.id, TaskCompletion.user_id == user_id
    )
    if task.repeat_type == "unlimited":
        stmt = stmt.order_by(TaskCompletion.id.desc()).limit(1)
    else:
        stmt = (
            stmt.where(TaskCompletion.period_key == _period_key(task))
            .order_by(TaskCompletion.id.desc())
            .limit(1)
        )
    return db.scalars(stmt).first()


def _new_row(db: Session, task: Task, user_id: int, period_key: str) -> TaskCompletion:
    row = TaskCompletion(
        task_id=task.id,
        user_id=user_id,
        period_key=period_key,
        status="in_progress",
        progress=0,
        created_at=utcnow(),
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        # 同一任务同一用户同一周期已被并发请求创建：唯一约束兜底转成 409
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "任务记录已存在，请刷新后重试") from None
    return row


def profile_progress(user: User, items: list[str]) -> tuple[bool, dict[str, bool]]:
    checks = {
        "email": bool((user.email or "").strip()),
        "avatar": bool(user.avatar),
        "bio": bool((user.bio or "").strip()),
        "password": bool(getattr(user, "password_set", True)),
        "two_factor": bool(getattr(user, "two_factor_enabled", False)),
    }
    detail = {key: bool(checks.get(key, False)) for key in items}
    return all(detail.values()) if detail else False, detail


def _complete_row(
    db: Session,
    task: Task,
    row: TaskCompletion,
    user: User,
    *,
    reply: str | None = None,
) -> TaskCompletion:
    """把记录置为完成并发放奖励（永久/限时由任务配置决定）。"""
    now = utcnow()
    row.status = "completed"
    row.completed_at = now
    row.reward_bytes = int(task.reward_bytes)
    row.reward_expire_days = int(task.reward_expire_days or 0)
    db.flush()
    grant = quota_service.grant_reward(
        db,
        user.id,
        int(task.reward_bytes),
        int(task.reward_expire_days or 0),
        source_type="task",
        source_id=row.id,
        title=task.title,
        notify=False,
    )
    row.grant_id = grant.id if grant is not None else None
    days = int(task.reward_expire_days or 0)
    valid = f"有效期 {days} 天，到期后自动回收" if days > 0 else "永久有效"
    if task.task_type == "manual":
        title = f"任务审核通过：{task.title}"
    else:
        title = f"完成任务：{task.title}"
    body = (
        f"获得 {quota_service.fmt_bytes(int(task.reward_bytes))} 存储空间（{valid}），"
        f"当前可用配额 {quota_service.fmt_bytes(quota_service.limit_bytes(user))}"
    )
    reply_text = (reply if reply is not None else row.reply) or ""
    if reply_text:
        body += f"；管理员回复：{reply_text}"
    notice_service.notify(db, user.id, "task", title, body, "#/tasks")
    log_action(
        db,
        "task_complete",
        user.id,
        {
            "taskId": task.id,
            "title": task.title,
            "rewardBytes": int(task.reward_bytes),
            "expireDays": days,
            "completionId": row.id,
        },
    )
    db.flush()
    return row


def normalize_condition(task_type: str, raw) -> dict:
    cond = raw if isinstance(raw, dict) else {}
    if task_type == "upload":
        metric = str(cond.get("metric") or "count")
        if metric not in {"count", "bytes"}:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "上传任务的条件类型无效")
        try:
            target = int(cond.get("target") or 0)
        except (TypeError, ValueError):
            target = 0
        if target <= 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写大于 0 的目标值")
        return {"metric": metric, "target": target}
    if task_type == "share":
        action = str(cond.get("action") or "create")
        if action not in {"create", "save"}:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "分享任务的行为无效")
        try:
            target = int(cond.get("target") or 0)
        except (TypeError, ValueError):
            target = 0
        if target <= 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写大于 0 的目标次数")
        return {"action": action, "target": target}
    if task_type == "profile":
        items = cond.get("items")
        if not isinstance(items, list):
            items = []
        clean: list[str] = []
        for item in items:
            key = str(item)
            if key not in PROFILE_ITEMS:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, f"未知的资料项：{key}")
            if key not in clean:
                clean.append(key)
        if not clean:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "至少选择一个资料项")
        return {"items": clean}
    return {}


def _clean_task_values(values: dict) -> dict:
    title = str(values.get("title") or "").strip()
    if not title:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写任务标题")
    if len(title) > 120:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "任务标题不能超过 120 字")
    description = str(values.get("description") or "").strip()
    if len(description) > 4000:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "任务内容不能超过 4000 字")
    task_type = str(values.get("task_type") or "simple")
    if task_type not in TASK_TYPES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "任务类型无效")
    repeat_type = str(values.get("repeat_type") or "once")
    if repeat_type not in REPEAT_TYPES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "重复周期无效")
    if task_type == "profile" and repeat_type == "unlimited":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "资料类任务不支持无限重复")
    condition = normalize_condition(task_type, values.get("condition"))
    try:
        reward_bytes = int(values.get("reward_bytes") or 0)
    except (TypeError, ValueError):
        reward_bytes = 0
    if reward_bytes <= 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "奖励容量必须大于 0")
    if reward_bytes > MAX_REWARD_BYTES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "奖励容量超过系统上限")
    try:
        expire_days = int(values.get("reward_expire_days") or 0)
    except (TypeError, ValueError):
        expire_days = 0
    if expire_days < 0 or expire_days > 3650:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "奖励时效须在 0–3650 天之间")
    starts_at = _naive_utc(values.get("starts_at"))
    ends_at = _naive_utc(values.get("ends_at"))
    if starts_at is not None and ends_at is not None and ends_at <= starts_at:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "结束时间必须晚于开始时间")
    try:
        sort_order = int(values.get("sort_order") or 0)
    except (TypeError, ValueError):
        sort_order = 0
    return {
        "title": title,
        "description": description,
        "task_type": task_type,
        "condition": condition,
        "reward_bytes": reward_bytes,
        "reward_expire_days": expire_days,
        "repeat_type": repeat_type,
        "starts_at": starts_at,
        "ends_at": ends_at,
        "enabled": bool(values.get("enabled", True)),
        "sort_order": sort_order,
    }


def create_task(db: Session, admin_id: int, values: dict) -> Task:
    clean = _clean_task_values(values)
    task = Task(
        **clean,
        created_by=int(admin_id),
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(task)
    db.flush()
    return task


def _task_record_count(db: Session, task_id: int, statuses: tuple[str, ...] | None = None) -> int:
    stmt = select(func.count()).select_from(TaskCompletion).where(TaskCompletion.task_id == task_id)
    if statuses:
        stmt = stmt.where(TaskCompletion.status.in_(statuses))
    return int(db.scalar(stmt) or 0)


def update_task(db: Session, task: Task, patch: dict) -> Task:
    merged = {
        "title": task.title,
        "description": task.description,
        "task_type": task.task_type,
        "condition": dict(task.condition or {}),
        "reward_bytes": task.reward_bytes,
        "reward_expire_days": task.reward_expire_days,
        "repeat_type": task.repeat_type,
        "starts_at": task.starts_at,
        "ends_at": task.ends_at,
        "enabled": task.enabled,
        "sort_order": task.sort_order,
    }
    merged.update(patch)
    clean = _clean_task_values(merged)
    # 已有进行中/提交/完成记录时不允许改任务类型：进行中的 upload/share 记录
    # 也带着旧条件的进度，改类型会让它被新类型的 record_event 接着累加，
    # 出现「上传 9/10 后管理员改成分享 1 次，用户一次分享就完成并领奖」。
    # 人工审核的 pending 记录被「按 manual 过滤」的列表和审核逻辑藏起来也是同理。
    if clean["task_type"] != task.task_type and _task_record_count(
        db, task.id, ("in_progress", "pending", "completed", "rejected")
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "任务已有提交或完成记录，不能修改任务类型")
    # 周期决定 period_key 身份：已有记录时改周期会绕过旧完成记录重复领奖。
    if clean["repeat_type"] != task.repeat_type and _task_record_count(db, task.id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "任务已有完成或待审核记录，不能修改重复周期")
    for key, value in clean.items():
        setattr(task, key, value)
    task.updated_at = utcnow()
    db.flush()
    return task


def delete_task(db: Session, task: Task) -> None:
    db.execute(delete(TaskCompletion).where(TaskCompletion.task_id == task.id))
    db.delete(task)
    db.flush()


def admin_task_payload(task: Task, stats: dict | None = None) -> dict:
    data = {
        "id": task.id,
        "title": task.title,
        "description": task.description or "",
        "taskType": task.task_type,
        "taskTypeLabel": TASK_TYPE_LABELS.get(task.task_type, task.task_type),
        "condition": task.condition or {},
        "rewardBytes": int(task.reward_bytes or 0),
        "rewardExpireDays": int(task.reward_expire_days or 0),
        "repeatType": task.repeat_type,
        "repeatTypeLabel": REPEAT_LABELS.get(task.repeat_type, task.repeat_type),
        "startsAt": _iso(task.starts_at),
        "endsAt": _iso(task.ends_at),
        "enabled": bool(task.enabled),
        "sortOrder": int(task.sort_order or 0),
        "createdAt": _iso(task.created_at),
        "updatedAt": _iso(task.updated_at),
    }
    if stats is not None:
        data["stats"] = stats
    return data


def admin_list_tasks(db: Session) -> list[dict]:
    tasks = db.scalars(
        select(Task).order_by(Task.sort_order.asc(), Task.id.asc())
    ).all()
    rows = db.execute(
        select(TaskCompletion.task_id, TaskCompletion.status, func.count())
        .group_by(TaskCompletion.task_id, TaskCompletion.status)
    ).all()
    stats: dict[int, dict[str, int]] = {}
    for task_id, st, n in rows:
        bucket = stats.setdefault(int(task_id), {"total": 0, "completed": 0, "pending": 0, "rejected": 0})
        bucket["total"] += int(n or 0)
        if st in bucket:
            bucket[st] += int(n or 0)
    return [admin_task_payload(task, stats.get(task.id, {"total": 0, "completed": 0, "pending": 0, "rejected": 0})) for task in tasks]


def get_task(db: Session, task_id: int) -> Task | None:
    return db.get(Task, task_id)


def user_task_payload(task: Task, row: TaskCompletion | None, user: User) -> dict:
    cond = task.condition or {}
    status_key = row.status if row is not None else "available"
    if status_key == "in_progress" and task.task_type not in {"upload", "share"}:
        status_key = "available"
    data = {
        "id": task.id,
        "title": task.title,
        "description": task.description or "",
        "taskType": task.task_type,
        "taskTypeLabel": TASK_TYPE_LABELS.get(task.task_type, task.task_type),
        "condition": cond,
        "rewardBytes": int(task.reward_bytes or 0),
        "rewardExpireDays": int(task.reward_expire_days or 0),
        "repeatType": task.repeat_type,
        "repeatTypeLabel": REPEAT_LABELS.get(task.repeat_type, task.repeat_type),
        "startsAt": _iso(task.starts_at),
        "endsAt": _iso(task.ends_at),
        "sortOrder": int(task.sort_order or 0),
        "status": status_key,
        "statusLabel": STATUS_LABELS.get(status_key, status_key),
        "progress": int(row.progress or 0) if row is not None else 0,
        "target": int(cond.get("target") or 0) if task.task_type in {"upload", "share"} else None,
        "metric": cond.get("metric") or cond.get("action") or "",
        "proofText": (row.proof_text or "") if row is not None else "",
        "reply": (row.reply or "") if row is not None else "",
        "createdAt": _iso(row.created_at) if row is not None else None,
        "completedAt": _iso(row.completed_at) if row is not None else None,
        "reviewedAt": _iso(row.reviewed_at) if row is not None else None,
    }
    can_again = row is None or (
        task.repeat_type == "unlimited" and row.status != "pending"
    ) or row.status not in {"completed", "pending"}
    if task.task_type in {"checkin", "reading", "simple"}:
        data["canComplete"] = bool(can_again)
        data["canSubmit"] = False
    elif task.task_type == "manual":
        data["canComplete"] = False
        data["canSubmit"] = bool(can_again)
    else:
        data["canComplete"] = False
        data["canSubmit"] = False
    if task.task_type in {"upload", "share"}:
        data["actionUrl"] = "#/files" if task.task_type == "upload" else "#/shares"
    if task.task_type == "profile":
        items = [str(item) for item in (cond.get("items") or [])]
        satisfied, detail = profile_progress(user, items)
        data["profileItems"] = [
            {"key": key, "label": PROFILE_ITEMS.get(key, key), "done": bool(detail.get(key))}
            for key in items
        ]
        data["profileSatisfied"] = bool(satisfied)
    return data


def _recent_for_user(db: Session, user_id: int, limit: int = 20) -> list[dict]:
    rows = db.execute(
        select(TaskCompletion, Task)
        .join(Task, Task.id == TaskCompletion.task_id)
        .where(TaskCompletion.user_id == user_id)
        .order_by(TaskCompletion.id.desc())
        .limit(limit)
    ).all()
    items: list[dict] = []
    for row, task in rows:
        items.append(
            {
                "id": row.id,
                "taskId": task.id,
                "taskTitle": task.title,
                "status": row.status,
                "statusLabel": STATUS_LABELS.get(row.status, row.status),
                "proofText": row.proof_text or "",
                "reply": row.reply or "",
                "rewardBytes": int(row.reward_bytes) if row.reward_bytes is not None else int(task.reward_bytes or 0),
                "rewardExpireDays": int(row.reward_expire_days) if row.reward_expire_days is not None else int(task.reward_expire_days or 0),
                "createdAt": _iso(row.created_at),
                "completedAt": _iso(row.completed_at),
                "reviewedAt": _iso(row.reviewed_at),
            }
        )
    return items


def list_for_user(db: Session, user: User) -> dict:
    now = utcnow()
    tasks = [
        task
        for task in db.scalars(select(Task).where(Task.enabled.is_(True)).order_by(Task.sort_order.asc(), Task.id.asc())).all()
        if _active_now(task, now)
    ]
    items = [user_task_payload(task, _find_row(db, task, user.id), user) for task in tasks]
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
        "items": items,
        "recent": _recent_for_user(db, user.id),
        "quotaBytes": quota_service.limit_bytes(user),
        "baseQuotaBytes": int(user.quota_bytes or 0),
        "bonusQuotaBytes": bonus,
        "bonusExpiresAt": _iso(expires),
        "usedBytes": int(user.used_bytes or 0),
    }


def sync_profile_tasks(db: Session, user: User) -> User:
    tasks = [
        task
        for task in db.scalars(
            select(Task)
            .where(Task.enabled.is_(True), Task.task_type == "profile")
            .order_by(Task.sort_order.asc(), Task.id.asc())
        ).all()
        if _active_now(task)
    ]
    if not tasks:
        return user
    locked = quota_service.lock_user_for_quota(db, user.id) or user
    for task in tasks:
        cond = task.condition or {}
        items = [str(item) for item in (cond.get("items") or [])]
        satisfied, _ = profile_progress(locked, items)
        if not satisfied:
            continue
        row = _find_row(db, task, locked.id)
        if row is not None and row.status == "completed":
            continue
        if row is None:
            row = _new_row(db, task, locked.id, _period_key(task))
        elif row.status != "in_progress":
            row.status = "in_progress"
        row.progress = 1
        _complete_row(db, task, row, locked)
    db.flush()
    return locked


def complete_task(db: Session, user: User, task_id: int) -> tuple[TaskCompletion, Task, User]:
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    if task.task_type not in {"checkin", "reading", "simple"}:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这个任务需要按对应方式完成")
    if not _active_now(task):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "任务不在有效期内或已停用")
    user = quota_service.lock_user_for_quota(db, user.id) or user
    row = _find_row(db, task, user.id)
    if task.repeat_type == "unlimited":
        if row is not None and row.status == "pending":
            raise HTTPException(status.HTTP_409_CONFLICT, "任务正在等待审核")
        if row is None or row.status in {"completed", "rejected"}:
            row = _new_row(db, task, user.id, _period_key(task))
        else:
            row.status = "in_progress"
    else:
        if row is not None and row.status == "completed":
            raise HTTPException(status.HTTP_409_CONFLICT, "这个任务已经完成过了")
        if row is not None and row.status == "pending":
            raise HTTPException(status.HTTP_409_CONFLICT, "这个任务正在等待审核")
        if row is None:
            row = _new_row(db, task, user.id, _period_key(task))
        else:
            row.status = "in_progress"
            row.progress = 0
            row.reply = None
    _complete_row(db, task, row, user)
    db.flush()
    return row, task, user


def submit_manual_task(
    db: Session, user: User, task_id: int, proof_text: str
) -> tuple[TaskCompletion, Task, User]:
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    if task.task_type != "manual":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这个任务不需要提交审核")
    if not _active_now(task):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "任务不在有效期内或已停用")
    text = (proof_text or "").strip()
    if not text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写完成说明")
    if len(text) > 500:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "完成说明不能超过 500 字")
    user = quota_service.lock_user_for_quota(db, user.id) or user
    row = _find_row(db, task, user.id)
    if task.repeat_type == "unlimited":
        if row is not None and row.status == "pending":
            raise HTTPException(status.HTTP_409_CONFLICT, "已有一条提交在等待管理员审核")
        if row is None or row.status in {"completed", "rejected"}:
            row = _new_row(db, task, user.id, _period_key(task))
        row.status = "pending"
    else:
        if row is not None and row.status == "completed":
            raise HTTPException(status.HTTP_409_CONFLICT, "这个任务已经完成了")
        if row is not None and row.status == "pending":
            raise HTTPException(status.HTTP_409_CONFLICT, "已提交过，正在等待管理员审核")
        if row is None:
            row = _new_row(db, task, user.id, _period_key(task))
        row.status = "pending"
        row.reply = None
        row.reviewed_by = None
        row.reviewed_at = None
        row.created_at = utcnow()
    row.proof_text = text
    row.progress = 0
    row.reviewed_by = None
    row.reviewed_at = None
    db.flush()
    notice_service.notify_admins(
        db,
        "task_submission",
        f"新的任务提交：{task.title}",
        f"{user.display_name or user.username}：{text[:100]}",
        "#/admin/tasks/submissions",
    )
    log_action(
        db,
        "task_submit",
        user.id,
        {"taskId": task.id, "title": task.title, "completionId": row.id},
    )
    return row, task, user


def record_event(
    db: Session, user_id: int, event: str, *, count: int = 1, bytes: int = 0
) -> list[dict]:
    """推进所有匹配的自动检测任务（upload / share）。"""
    user = quota_service.lock_user_for_quota(db, user_id)
    if user is None:
        return []
    tasks = db.scalars(
        select(Task)
        .where(Task.enabled.is_(True), Task.task_type.in_(("upload", "share")))
        .order_by(Task.sort_order.asc(), Task.id.asc())
    ).all()
    completed: list[dict] = []
    for task in tasks:
        if not _active_now(task):
            continue
        cond = task.condition or {}
        if task.task_type == "upload":
            metric = str(cond.get("metric") or "count")
            delta = int(count or 0) if metric == "count" else int(bytes or 0)
            target = int(cond.get("target") or 0)
        else:
            action = str(cond.get("action") or "create")
            wanted = "share_create" if action == "create" else "share_save"
            if event != wanted:
                continue
            delta = int(count or 0)
            target = int(cond.get("target") or 0)
        if delta <= 0 or target <= 0:
            continue
        row = _find_row(db, task, user.id)
        if task.repeat_type == "unlimited":
            if row is not None and row.status == "pending":
                continue
            if row is None or row.status in {"completed", "rejected"}:
                row = _new_row(db, task, user.id, _period_key(task))
        else:
            if row is not None and row.status != "in_progress":
                continue
            if row is None:
                row = _new_row(db, task, user.id, _period_key(task))
        row.progress = int(row.progress or 0) + delta
        db.flush()
        if row.progress >= target:
            _complete_row(db, task, row, user)
            completed.append(
                {
                    "taskId": task.id,
                    "title": task.title,
                    "rewardBytes": int(task.reward_bytes or 0),
                }
            )
    db.flush()
    return completed


def review_submission(
    db: Session,
    completion_id: int,
    admin_id: int,
    *,
    approve: bool,
    reply: str = "",
) -> dict:
    initial = db.get(TaskCompletion, completion_id)
    if initial is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务提交不存在")
    task = db.get(Task, initial.task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在或已删除")
    if task.task_type != "manual" and initial.status != "pending":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "只有人工审核任务需要审核")
    user = quota_service.lock_user_for_quota(db, initial.user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "提交用户不存在")
    row = db.execute(
        select(TaskCompletion)
        .where(TaskCompletion.id == completion_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务提交不存在")
    if row.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, "这条提交已经处理过了")
    reply_text = (reply or "").strip()[:500]
    now = utcnow()
    new_status = "completed" if approve else "rejected"
    claimed = db.execute(
        update(TaskCompletion)
        .where(TaskCompletion.id == completion_id, TaskCompletion.status == "pending")
        .values(status=new_status, reviewed_by=int(admin_id), reviewed_at=now)
    )
    if int(claimed.rowcount or 0) != 1:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "这条提交已经处理过了")
    row.reviewed_by = int(admin_id)
    row.reviewed_at = now
    if approve:
        row.reply = reply_text or None
        _complete_row(db, task, row, user, reply=reply_text)
    else:
        row.status = "rejected"
        row.reply = reply_text or None
        body = (
            f"管理员回复：{reply_text}"
            if reply_text
            else "管理员未通过本次任务提交，可以修改说明后重新提交"
        )
        notice_service.notify(db, user.id, "task", f"任务审核未通过：{task.title}", body, "#/tasks")
    db.flush()
    return {"row": row, "task": task, "user": user}


def submission_payload(row: TaskCompletion, task: Task, user: User | None) -> dict:
    data = {
        "id": row.id,
        "taskId": task.id,
        "taskTitle": task.title,
        "taskType": task.task_type,
        "rewardBytes": int(row.reward_bytes) if row.reward_bytes is not None else int(task.reward_bytes or 0),
        "rewardExpireDays": int(row.reward_expire_days) if row.reward_expire_days is not None else int(task.reward_expire_days or 0),
        "userId": row.user_id,
        "status": row.status,
        "statusLabel": STATUS_LABELS.get(row.status, row.status),
        "proofText": row.proof_text or "",
        "reply": row.reply or "",
        "createdAt": _iso(row.created_at),
        "completedAt": _iso(row.completed_at),
        "reviewedAt": _iso(row.reviewed_at),
        "grantId": row.grant_id,
    }
    if user is not None:
        data["username"] = user.username
        data["displayName"] = user.display_name or user.username
    return data


def list_submissions(db: Session, *, status: str, page: int, page_size: int) -> dict:
    base_cond = or_(Task.task_type == "manual", TaskCompletion.status == "pending")
    stmt = (
        select(TaskCompletion, Task, User)
        .join(Task, Task.id == TaskCompletion.task_id)
        .join(User, User.id == TaskCompletion.user_id, isouter=True)
        .where(base_cond)
    )
    count_stmt = (
        select(func.count())
        .select_from(TaskCompletion)
        .join(Task, Task.id == TaskCompletion.task_id)
        .where(base_cond)
    )
    if status in {"pending", "completed", "rejected"}:
        stmt = stmt.where(TaskCompletion.status == status)
        count_stmt = count_stmt.where(TaskCompletion.status == status)
    total = int(db.scalar(count_stmt) or 0)
    rows = db.execute(
        stmt.order_by(TaskCompletion.created_at.desc(), TaskCompletion.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return {
        "items": [submission_payload(row, task, owner) for row, task, owner in rows],
        "total": total,
        "page": page,
        "pageSize": page_size,
    }
