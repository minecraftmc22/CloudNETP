"""直传（``PUT /api/nodes/upload``）的配额预留。

分片上传有 ``UploadSession`` 可以按会话预占；单次 PUT 没有会话可挂，8 个并发
请求会各自读同一个旧 ``used_bytes``，全部通过检查后一起落盘，最终用量是配额的
好几倍。这里用一张很小的预留表 + 用户行锁把「正在写入」的字节数记下来：

- ``reserve`` 在同一个事务里锁住 users 行、清过期预留、统计已用/未完成会话/预留，
  配额够才插入一行；
- 写流结束（成功或失败）一定 ``release``；进程崩了由 TTL 与定时清理兜底；
- 所有配额检查（分片 init/complete）也会通过 ``reserved_bytes`` 看到这笔预留。
"""

from __future__ import annotations

import secrets
import threading
from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .models import UploadReservation, User, utcnow

TTL_SECONDS = 3600
MAX_PER_USER = 32

# 同一进程内串行化「查配额 + 插入预留」；MySQL 下再加 users 行锁跨进程串行。
_lock = threading.Lock()


def _expired_clause():
    return UploadReservation.expires_at <= utcnow()


def purge_expired(db: Session, user_id: int | None = None, *, commit: bool = True) -> int:
    """清掉过期预留；返回删除行数。"""
    stmt = delete(UploadReservation).where(_expired_clause())
    if user_id is not None:
        stmt = stmt.where(UploadReservation.user_id == user_id)
    result = db.execute(stmt)
    if commit:
        db.commit()
    return int(result.rowcount or 0)


def reserved_bytes(db: Session, user_id: int) -> int:
    """该用户当前仍在进行的直传预留字节数。"""
    return int(
        db.scalar(
            select(func.coalesce(func.sum(UploadReservation.size), 0)).where(
                UploadReservation.user_id == user_id,
                UploadReservation.expires_at > utcnow(),
            )
        )
        or 0
    )


def reserve(
    db: Session, user: User, size: int, *, allow_partial: bool = False
) -> tuple[str, int] | None:
    """预留配额，返回 (token, 实际允许写入的字节数)；配额不够返回 None。

    ``allow_partial`` 用于 chunked（没有 Content-Length）的请求：先按剩余配额
    尽量预留，超过的部分在写流时 413；否则必须完整预留。
    """
    size = max(0, int(size))
    with _lock:
        # MySQL 下锁住用户行，让两个进程的「查配额 + 插入」串行；SQLite 会忽略
        # FOR UPDATE，但同进程还有 _lock，且 SQLite 写事务本身就是串行的。
        #
        # 必须 populate_existing=True：当前会话刚通过 get_current_user 把 User 装进
        # identity map，with_for_update() 默认「不覆盖已加载对象」，拿回来的是请求
        # 开始时那条旧 used_bytes —— 另一个连接刚写入的用量看不见，配额校验形同虚设。
        row = db.execute(
            select(User)
            .where(User.id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if row is None:
            return None
        now = utcnow()
        db.execute(
            delete(UploadReservation).where(
                UploadReservation.user_id == user.id,
                UploadReservation.expires_at <= now,
            )
        )
        active = int(
            db.scalar(
                select(func.count())
                .select_from(UploadReservation)
                .where(
                    UploadReservation.user_id == user.id,
                    UploadReservation.expires_at > now,
                )
            )
            or 0
        )
        if active >= MAX_PER_USER:
            db.rollback()
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "同时进行的上传太多了，等其它文件传完或稍后再试",
            )

        # 放在这里延迟导入：upload_service 的配额检查也会反过来引用本模块
        from . import upload_service as us

        pending = us.pending_bytes(db, user.id, quick=False)
        reserved = int(
            db.scalar(
                select(func.coalesce(func.sum(UploadReservation.size), 0)).where(
                    UploadReservation.user_id == user.id,
                    UploadReservation.expires_at > now,
                )
            )
            or 0
        )
        free = int(row.quota_bytes or 0) - int(row.used_bytes or 0) - pending - reserved
        if size <= 0:
            amount = 0
        elif allow_partial:
            amount = max(0, min(size, free))
        elif free < size:
            db.rollback()
            return None
        else:
            amount = size

        token = secrets.token_hex(16)
        db.add(
            UploadReservation(
                token=token,
                user_id=user.id,
                size=amount,
                expires_at=now + timedelta(seconds=TTL_SECONDS),
            )
        )
        db.commit()
        return token, amount


def release(db: Session, token: str) -> None:
    """释放预留；失败也不要影响主流程，TTL 会兜底。"""
    if not token:
        return
    try:
        db.execute(delete(UploadReservation).where(UploadReservation.token == token))
        db.commit()
    except Exception:  # noqa: BLE001 - 预留清理失败不能把上传结果变成 500
        db.rollback()