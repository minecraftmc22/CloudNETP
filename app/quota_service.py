"""配额并发一致性：当前读 + 用户行锁。

MySQL 默认 REPEATABLE READ：请求开头 ``get_current_user`` 的 ``db.get(User)`` 已经
建立了一致性读快照，后面普通的 ``SELECT`` 看不到别的连接刚提交的预留、上传会话或
节点。只靠 ``SELECT ... FOR UPDATE`` 重读 User 行也不够 —— 普通 SELECT 仍然读旧快照。

约定：

* 所有「查配额 + 写入」的入口先调用 ``lock_user_for_quota``：没有未落库的 ORM 改动时
  先结束当前只读事务（丢掉旧快照），再用当前读锁住 users 行，让同一用户的配额操作
  跨进程串行；SQLite 没有行锁，改用 ``BEGIN IMMEDIATE`` 拿写事务锁，效果等价；
* 调用方必须把 ``lock_user_for_quota`` 放在任何写操作之前（包括建目录、插入预留等）；
  如果事务里已经有写操作，不再 rollback，只做当前读刷新，避免把刚 flush 的改动回滚掉。
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import event, select, text, update
from sqlalchemy.orm import Session

from .models import QuotaGrant, User, utcnow

_WROTE_KEY = "_cloudnetp_tx_wrote"
_WRITE_EVENTS = {"flush", "execute"}


def _fmt_bytes(n: int) -> str:
    value = float(max(0, int(n or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TB"


fmt_bytes = _fmt_bytes


def limit_bytes(user: User) -> int:
    """有效配额 = 基础配额 + 生效中的任务奖励空间。"""
    return int(user.quota_bytes or 0) + int(getattr(user, "bonus_quota_bytes", 0) or 0)


def is_mysql(db: Session) -> bool:
    try:
        return db.get_bind().dialect.name == "mysql"
    except Exception:  # pragma: no cover - 极端情况下拿不到 bind
        return False


@event.listens_for(Session, "before_flush")
def _mark_flush(session: Session, _flush_context, _instances) -> None:  # pragma: no cover - 运行时副作用
    if session.new or session.dirty or session.deleted:
        session.info[_WROTE_KEY] = True


@event.listens_for(Session, "after_commit")
@event.listens_for(Session, "after_rollback")
def _clear_wrote(session: Session, *_: object) -> None:  # pragma: no cover - 运行时副作用
    session.info.pop(_WROTE_KEY, None)


def _lock_row(db: Session, user_id: int) -> User | None:
    dirty = bool(db.new or db.dirty or db.deleted or db.info.get(_WROTE_KEY))
    if not dirty:
        try:
            db.rollback()
        except Exception:  # pragma: no cover - 回滚失败时保持现有事务
            pass
    stmt = select(User).where(User.id == user_id)
    if is_mysql(db):
        stmt = stmt.with_for_update()
    elif not dirty:
        # SQLite 没有 SELECT ... FOR UPDATE：用 BEGIN IMMEDIATE 拿写事务锁，
        # 让同一数据库上的配额 / 任务 / 扩容写入跨连接、跨进程串行；之后普通
        # SELECT 才能读到别的连接刚提交的记录。
        try:
            db.execute(text("BEGIN IMMEDIATE"))
        except Exception:  # pragma: no cover - 已有事务时保持现状
            pass
    return db.execute(
        stmt.execution_options(populate_existing=True)
    ).scalar_one_or_none()


def lock_user_for_quota(db: Session, user_id: int) -> User | None:
    """锁住 users 行并返回刷新后的 User；MySQL 下先重置只读快照。

    只在会话里没有待提交的 ORM 新增 / 修改 / 删除（也没有本事务内刚 flush 过的写）时
    重置事务，避免把调用方刚做的写操作一起回滚。配额预检都应放在任何写操作之前。
    锁到用户后会顺手回收已到期的限时奖励空间，保证后面的配额检查看到最新上限。
    """
    row = _lock_row(db, user_id)
    if row is not None:
        expire_grants_for_user(db, row)
    return row


def expire_grants_for_user(db: Session, user: User) -> int:
    """回收该用户已到期的限时奖励空间并通知用户；返回回收的字节数。

    调用方必须已持有该用户的配额锁（lock_user_for_quota / _lock_row）。
    """
    now = utcnow()
    rows = list(
        db.scalars(
            select(QuotaGrant).where(
                QuotaGrant.user_id == user.id,
                QuotaGrant.status == "active",
                QuotaGrant.expires_at.is_not(None),
                QuotaGrant.expires_at <= now,
            )
        ).all()
    )
    if not rows:
        return 0
    total = 0
    claimed = 0
    for row in rows:
        # 条件更新：并发懒回收 / 后台任务同时跑到这里时，只有真正把
        # active 改成 expired 的那一方才扣 bonus 并发通知。
        result = db.execute(
            update(QuotaGrant)
            .where(QuotaGrant.id == row.id, QuotaGrant.status == "active")
            .values(status="expired", expired_at=now)
        )
        if int(result.rowcount or 0) != 1:
            continue
        row.status = "expired"
        row.expired_at = now
        claimed += 1
        total += int(row.bytes or 0)
    if claimed == 0:
        return 0
    if total > 0:
        user.bonus_quota_bytes = max(0, int(user.bonus_quota_bytes or 0) - total)
        from . import notice_service

        limit = limit_bytes(user)
        notice_service.notify(
            db,
            user.id,
            "task",
            "限时存储空间已到期",
            f"已回收 {_fmt_bytes(total)} 限时空间，当前可用配额 {_fmt_bytes(limit)}",
            "#/tasks",
        )
    return total


def expire_due_grants(db: Session, user_id: int | None = None) -> int:
    """扫描并回收所有（或指定用户）已到期的限时空间；返回回收的总字节数。"""
    now = utcnow()
    stmt = (
        select(QuotaGrant.user_id)
        .where(
            QuotaGrant.status == "active",
            QuotaGrant.expires_at.is_not(None),
            QuotaGrant.expires_at <= now,
        )
        .distinct()
    )
    if user_id is not None:
        stmt = stmt.where(QuotaGrant.user_id == user_id)
    total = 0
    for uid in [int(v) for v in db.scalars(stmt).all()]:
        row = _lock_row(db, uid)
        if row is None:
            continue
        total += expire_grants_for_user(db, row)
    return total


def grant_reward(
    db: Session,
    user_id: int,
    amount: int,
    expire_days: int = 0,
    *,
    source_type: str = "task",
    source_id: int | None = None,
    title: str = "",
    notify: bool = True,
) -> QuotaGrant | None:
    """给用户发放额外配额（永久或限时），通知用户；不 commit，由调用方提交。"""
    amount = int(amount or 0)
    if amount <= 0:
        return None
    row = lock_user_for_quota(db, user_id)
    if row is None:
        return None
    days = max(0, int(expire_days or 0))
    now = utcnow()
    grant = QuotaGrant(
        user_id=row.id,
        bytes=amount,
        expires_at=(now + timedelta(days=days)) if days > 0 else None,
        status="active",
        source_type=(source_type or "task")[:16],
        source_id=source_id,
        created_at=now,
    )
    db.add(grant)
    db.flush()
    row.bonus_quota_bytes = int(row.bonus_quota_bytes or 0) + amount
    if notify:
        from . import notice_service

        label = f"完成任务「{title}」" if title else "获得存储空间奖励"
        valid = (
            f"有效期 {days} 天，到期后自动回收" if days > 0 else "永久有效"
        )
        notice_service.notify(
            db,
            row.id,
            "task",
            label,
            f"获得 {_fmt_bytes(amount)} 存储空间（{valid}），当前可用配额 {_fmt_bytes(limit_bytes(row))}",
            "#/tasks",
        )
    return grant


def sum_locking(db: Session, stmt) -> int:
    """对 ``SELECT <int 列>`` 做当前读并求和。

    MySQL 下用行级当前读（FOR UPDATE）读取每行，保证看到其它连接已提交的值；
    不用 ``SELECT SUM(...) FOR UPDATE``，避免聚合 + 锁子句在旧版本上的兼容坑。
    """
    if is_mysql(db):
        stmt = stmt.with_for_update()
    return int(sum(int(value or 0) for value in db.scalars(stmt).all()))
