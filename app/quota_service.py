"""配额并发一致性：当前读 + 用户行锁。

MySQL 默认 REPEATABLE READ：请求开头 ``get_current_user`` 的 ``db.get(User)`` 已经
建立了一致性读快照，后面普通的 ``SELECT`` 看不到别的连接刚提交的预留、上传会话或
节点。只靠 ``SELECT ... FOR UPDATE`` 重读 User 行也不够 —— 普通 SELECT 仍然读旧快照。

约定：

* 所有「查配额 + 写入」的入口先调用 ``lock_user_for_quota``：没有未落库的 ORM 改动时
  先结束当前只读事务（丢掉旧快照），再用当前读锁住 users 行，让同一用户的配额操作
  跨进程串行；
* 调用方必须把 ``lock_user_for_quota`` 放在任何写操作之前（包括建目录、插入预留等）；
  如果事务里已经有写操作，不再 rollback，只做当前读刷新，避免把刚 flush 的改动回滚掉。
"""

from __future__ import annotations

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from .models import User

_WROTE_KEY = "_cloudnetp_tx_wrote"
_WRITE_EVENTS = {"flush", "execute"}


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


def lock_user_for_quota(db: Session, user_id: int) -> User | None:
    """锁住 users 行并返回刷新后的 User；MySQL 下先重置只读快照。

    只在会话里没有待提交的 ORM 新增 / 修改 / 删除（也没有本事务内刚 flush 过的写）时
    重置事务，避免把调用方刚做的写操作一起回滚。配额预检都应放在任何写操作之前。
    """
    dirty = bool(db.new or db.dirty or db.deleted or db.info.get(_WROTE_KEY))
    if not dirty:
        try:
            db.rollback()
        except Exception:  # pragma: no cover - 回滚失败时保持现有事务
            pass
    stmt = select(User).where(User.id == user_id)
    if is_mysql(db):
        stmt = stmt.with_for_update()
    return db.execute(
        stmt.execution_options(populate_existing=True)
    ).scalar_one_or_none()


def sum_locking(db: Session, stmt) -> int:
    """对 ``SELECT <int 列>`` 做当前读并求和。

    MySQL 下用行级当前读（FOR UPDATE）读取每行，保证看到其它连接已提交的值；
    不用 ``SELECT SUM(...) FOR UPDATE``，避免聚合 + 锁子句在旧版本上的兼容坑。
    """
    if is_mysql(db):
        stmt = stmt.with_for_update()
    return int(sum(int(value or 0) for value in db.scalars(stmt).all()))
