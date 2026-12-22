"""跨实例共享的短时运行态存储。

单实例（SQLite 默认，或 ``SHARED_STATE_BACKEND=memory``）使用进程内存，
与旧实现行为一致；多实例部署（主库为 MySQL 自动启用，或显式
``SHARED_STATE_BACKEND=db``）把验证码 / challenge / 限流 / 锁 / 租约 /
续传票据预算写进 ``runtime_state`` 表，所有实例看到同一份状态。

这里只做最基础的原子操作，不缓存业务对象：
- 字符串/JSON 值：get_json / set_json / delete / pop_json / add_json
- 计数器：incr / take_int / set_int
- 租约：acquire_lease / renew_lease / release_lease
- 测试清理：clear_prefix

内存后端供回归脚本直接使用；DB 后端用唯一主键 + 条件 UPDATE/DELETE
保证多线程/多进程下「一次性取用」「预算扣减」「租约抢占」只有一个赢家。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import select as sa_select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError, OperationalError

from .config import settings

_mem_lock = threading.RLock()
# name -> (序列化/原始文本, 过期时间戳；0 表示永不过期)
_mem_json: dict[str, tuple[str, float]] = {}
_mem_num: dict[str, tuple[int, float]] = {}


def backend() -> str:
    """当前生效的后端：db 或 memory。每次读取配置，后台刷新也能感知。"""
    mode = (settings.SHARED_STATE_BACKEND or "auto").lower()
    if mode in ("memory", "local"):
        return "memory"
    if mode in ("db", "database"):
        return "db"
    # auto：共享 MySQL 库自动落库；本地 SQLite 单文件默认内存（省掉每次状态读写）
    try:
        return "db" if settings.primary_role == "mysql" else "memory"
    except Exception:
        return "memory"


def _db_enabled() -> bool:
    return backend() == "db"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# DB 连接与重试
# --------------------------------------------------------------------------- #
def _session():
    from . import db_failover

    return db_failover.current_sessionmaker()()


def _db_retry(fn, attempts: int = 4):
    """短事务失败重试：SQLite BUSY / MySQL 死锁都是瞬时的。"""
    last: Exception | None = None
    for i in range(attempts):
        db = _session()
        try:
            result = fn(db)
            db.commit()
            return result
        except OperationalError as exc:
            db.rollback()
            last = exc
            time.sleep(0.02 * (i + 1))
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    raise last or RuntimeError("shared_state: 数据库不可用")


def _upsert_row(db, name: str, value: str, num: int, expires_at: float) -> None:
    """跨方言 upsert 一行。SQLite/MySQL 走各自的 ON CONFLICT / ON DUPLICATE。"""
    from .models import RuntimeState

    dialect = db.bind.dialect.name if db.bind is not None else ""
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert

        stmt = dialect_insert(RuntimeState).values(
            name=name, value=value, num=num, expires_at=expires_at
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["name"],
            set_={"value": stmt.excluded.value, "num": stmt.excluded.num, "expires_at": stmt.excluded.expires_at},
        )
        db.execute(stmt)
        return
    if dialect in ("mysql", "mariadb"):
        from sqlalchemy.dialects.mysql import insert as dialect_insert

        stmt = dialect_insert(RuntimeState).values(
            name=name, value=value, num=num, expires_at=expires_at
        )
        stmt = stmt.on_duplicate_key_update(
            value=stmt.inserted.value, num=stmt.inserted.num, expires_at=stmt.inserted.expires_at
        )
        db.execute(stmt)
        return
    row = db.get(RuntimeState, name)
    if row is None:
        db.add(RuntimeState(name=name, value=value, num=num, expires_at=expires_at))
    else:
        row.value, row.num, row.expires_at = value, num, expires_at


def _insert_ignore(db, name: str, value: str, num: int, expires_at: float) -> bool:
    """插入一行；已存在则什么也不做。返回是否真的插入了（跨方言）。"""
    from .models import RuntimeState

    dialect = db.bind.dialect.name if db.bind is not None else ""
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert

        stmt = dialect_insert(RuntimeState).values(
            name=name, value=value, num=num, expires_at=expires_at
        )
        stmt = stmt.on_conflict_do_nothing(index_elements=["name"])
        return db.execute(stmt).rowcount > 0
    if dialect in ("mysql", "mariadb"):
        from sqlalchemy.dialects.mysql import insert as dialect_insert

        # INSERT IGNORE 在 MySQL 上对重复主键返回 rowcount=0
        stmt = dialect_insert(RuntimeState).values(
            name=name, value=value, num=num, expires_at=expires_at
        )
        stmt = stmt.prefix_with("IGNORE")
        return db.execute(stmt).rowcount > 0
    row = db.get(RuntimeState, name)
    if row is not None:
        return False
    db.add(RuntimeState(name=name, value=value, num=num, expires_at=expires_at))
    return True


def _delete_expired(db, name: str, now: float) -> None:
    from .models import RuntimeState

    db.execute(
        sa_delete(RuntimeState).where(
            RuntimeState.name == name,
            RuntimeState.expires_at > 0,
            RuntimeState.expires_at <= now,
        )
    )


def _live_row(db, name: str, now: float):
    from .models import RuntimeState

    row = db.execute(
        sa_select(RuntimeState.value, RuntimeState.num, RuntimeState.expires_at).where(
            RuntimeState.name == name
        )
    ).first()
    if row is None:
        return None
    if row.expires_at and float(row.expires_at) <= now:
        db.execute(
            sa_delete(RuntimeState).where(
                RuntimeState.name == name, RuntimeState.expires_at == row.expires_at
            )
        )
        return None
    return row


# --------------------------------------------------------------------------- #
# JSON 值
# --------------------------------------------------------------------------- #
def get_json(name: str, default: Any = None) -> Any:
    if not name:
        return default
    now = time.time()
    if not _db_enabled():
        with _mem_lock:
            item = _mem_json.get(name)
            if item is None:
                return default
            raw, exp = item
            if exp and exp <= now:
                _mem_json.pop(name, None)
                return default
            try:
                return json.loads(raw)
            except (TypeError, ValueError):
                return default

    def op(db):
        row = _live_row(db, name, now)
        if row is None:
            return default
        try:
            return json.loads(row.value)
        except (TypeError, ValueError):
            return default

    return _db_retry(op)


def set_json(name: str, value: Any, ttl: float | None = None) -> None:
    if not name:
        return
    now = time.time()
    exp = now + float(ttl) if ttl else 0.0
    if not _db_enabled():
        with _mem_lock:
            _mem_json.pop(name, None)
            _mem_json[name] = (_dump(value), exp)
            _mem_num.pop(name, None)
        return
    raw = _dump(value)
    _db_retry(lambda db: _upsert_row(db, name, raw, 0, exp))


def delete(name: str) -> None:
    if not name:
        return
    if not _db_enabled():
        with _mem_lock:
            _mem_json.pop(name, None)
            _mem_num.pop(name, None)
        return
    from .models import RuntimeState

    _db_retry(lambda db: db.execute(sa_delete(RuntimeState).where(RuntimeState.name == name)))


def pop_json(name: str, default: Any = None) -> Any:
    """取出并删除（一次性）。并发下只有一个调用方拿得到值。"""
    if not name:
        return default
    now = time.time()
    if not _db_enabled():
        with _mem_lock:
            item = _mem_json.pop(name, None)
        if item is None:
            return default
        raw, exp = item
        if exp and exp <= now:
            return default
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return default
    from .models import RuntimeState

    def op(db):
        row = _live_row(db, name, now)
        if row is None:
            return default
        # 带原值的条件删除：并发事务都读到同一行时，只有一个 DELETE rowcount=1
        result = db.execute(
            sa_delete(RuntimeState).where(
                RuntimeState.name == name,
                RuntimeState.value == row.value,
                RuntimeState.expires_at == row.expires_at,
            )
        )
        if result.rowcount != 1:
            return default
        try:
            return json.loads(row.value)
        except (TypeError, ValueError):
            return default

    return _db_retry(op)


def add_json(name: str, value: Any, ttl: float | None = None) -> bool:
    """仅当不存在（或已过期）时写入；返回是否由本次调用写入。"""
    if not name:
        return False
    now = time.time()
    exp = now + float(ttl) if ttl else 0.0
    raw = _dump(value)
    if not _db_enabled():
        with _mem_lock:
            item = _mem_json.get(name)
            if item is not None and (not item[1] or item[1] > now):
                return False
            _mem_json[name] = (raw, exp)
            return True

    def op(db):
        _delete_expired(db, name, now)
        return _insert_ignore(db, name, raw, 0, exp)

    return bool(_db_retry(op))


def count_prefix(prefix: str) -> int:
    """统计某前缀下仍然有效的键数。"""
    if not prefix:
        return 0
    now = time.time()
    if not _db_enabled():
        with _mem_lock:
            count = 0
            for store in (_mem_json, _mem_num):
                for key, item in list(store.items()):
                    if not key.startswith(prefix):
                        continue
                    exp = item[1]
                    if exp and exp <= now:
                        store.pop(key, None)
                    else:
                        count += 1
            return count
    from .models import RuntimeState
    from sqlalchemy import func

    pattern = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    def op(db):
        return int(
            db.execute(
                sa_select(func.count())
                .select_from(RuntimeState)
                .where(
                    RuntimeState.name.like(pattern, escape="\\"),
                    (RuntimeState.expires_at == 0) | (RuntimeState.expires_at > now),
                )
            ).scalar()
            or 0
        )

    return int(_db_retry(op) or 0)


def limit_prefix(prefix: str, limit: int) -> int:
    """限制前缀下有效键数量：先清过期，再按到期时间/插入顺序淘汰最旧，返回删除数。"""
    limit = max(0, int(limit))
    if not prefix:
        return 0
    now = time.time()
    if not _db_enabled():
        removed = 0
        with _mem_lock:
            for store in (_mem_json, _mem_num):
                for key, item in list(store.items()):
                    if key.startswith(prefix) and item[1] and item[1] <= now:
                        store.pop(key, None)
                        removed += 1
            while True:
                keys = [k for k in _mem_json if k.startswith(prefix)]
                num_keys = [k for k in _mem_num if k.startswith(prefix)]
                if len(keys) + len(num_keys) <= limit:
                    break
                if keys:
                    _mem_json.pop(keys[0], None)
                else:
                    _mem_num.pop(num_keys[0], None)
                removed += 1
        return removed
    from .models import RuntimeState
    from sqlalchemy import func

    pattern = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    def op(db):
        expired = db.execute(
            sa_delete(RuntimeState).where(
                RuntimeState.name.like(pattern, escape="\\"),
                RuntimeState.expires_at > 0,
                RuntimeState.expires_at <= now,
            )
        ).rowcount or 0
        total = int(
            db.execute(
                sa_select(func.count())
                .select_from(RuntimeState)
                .where(RuntimeState.name.like(pattern, escape="\\"))
            ).scalar()
            or 0
        )
        excess = total - limit
        if excess <= 0:
            return int(expired)
        dead = db.scalars(
            sa_select(RuntimeState.name)
            .where(RuntimeState.name.like(pattern, escape="\\"))
            .order_by(
                # 永不过期的排最后；其余按最早到期（最早写入）先淘汰
                (RuntimeState.expires_at == 0).asc(),
                RuntimeState.expires_at.asc(),
                RuntimeState.name.asc(),
            )
            .limit(excess)
        ).all()
        if dead:
            db.execute(sa_delete(RuntimeState).where(RuntimeState.name.in_(dead)))
        return int(expired) + len(dead)

    return int(_db_retry(op) or 0)


def clear_prefix(prefix: str) -> int:
    """删除某前缀下的全部键（测试 / 运维清理用）。"""
    if not _db_enabled():
        with _mem_lock:
            gone = [k for k in _mem_json if k.startswith(prefix)]
            for k in gone:
                _mem_json.pop(k, None)
            gone_num = [k for k in _mem_num if k.startswith(prefix)]
            for k in gone_num:
                _mem_num.pop(k, None)
        return len(gone) + len(gone_num)
    from .models import RuntimeState
    from sqlalchemy import or_

    pattern = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    def op(db):
        result = db.execute(
            sa_delete(RuntimeState).where(RuntimeState.name.like(pattern, escape="\\"))
        )
        return int(result.rowcount or 0)

    return int(_db_retry(op) or 0)


# --------------------------------------------------------------------------- #
# 计数器
# --------------------------------------------------------------------------- #
def incr(name: str, ttl: float | None = None, delta: int = 1) -> int:
    if not name:
        return 0
    now = time.time()
    if not _db_enabled():
        with _mem_lock:
            item = _mem_num.get(name)
            if item is None or (item[1] and item[1] <= now):
                exp = now + float(ttl) if ttl else 0.0
                _mem_num[name] = (int(delta), exp)
                return int(delta)
            num, exp = item
            num += int(delta)
            _mem_num.pop(name, None)
            _mem_num[name] = (num, exp)
            return num
    from .models import RuntimeState

    exp = now + float(ttl) if ttl else 0.0

    def op(db):
        _delete_expired(db, name, now)
        inserted = _insert_ignore(db, name, "", 0, exp)
        if inserted:
            db.execute(
                sa_update(RuntimeState)
                .where(RuntimeState.name == name)
                .values(num=RuntimeState.num + int(delta))
            )
        else:
            db.execute(
                sa_update(RuntimeState)
                .where(RuntimeState.name == name)
                .values(num=RuntimeState.num + int(delta))
            )
        return int(
            db.execute(sa_select(RuntimeState.num).where(RuntimeState.name == name)).scalar() or 0
        )

    return int(_db_retry(op) or 0)


def get_int(name: str, default: int = 0) -> int:
    if not name:
        return default
    now = time.time()
    if not _db_enabled():
        with _mem_lock:
            item = _mem_num.get(name)
            if item is None:
                return default
            num, exp = item
            if exp and exp <= now:
                _mem_num.pop(name, None)
                return default
            return num

    def op(db):
        row = _live_row(db, name, now)
        return int(row.num) if row is not None else default

    return int(_db_retry(op) or default)


def set_int(name: str, value: int, ttl: float | None = None) -> None:
    if not name:
        return
    now = time.time()
    exp = now + float(ttl) if ttl else 0.0
    if not _db_enabled():
        with _mem_lock:
            _mem_num.pop(name, None)
            _mem_num[name] = (int(value), exp)
            _mem_json.pop(name, None)
        return
    _db_retry(lambda db: _upsert_row(db, name, "", int(value), exp))


def take_int(name: str, amount: int) -> bool:
    """从整数余额里扣减；余额不足/不存在/过期返回 False。原子操作。"""
    name = name or ""
    amount = max(0, int(amount))
    if not name:
        return False
    now = time.time()
    if not _db_enabled():
        with _mem_lock:
            item = _mem_num.get(name)
            if item is None:
                return False
            num, exp = item
            if exp and exp <= now:
                _mem_num.pop(name, None)
                return False
            if num < amount:
                return False
            _mem_num[name] = (num - amount, exp)
            return True
    from .models import RuntimeState

    def op(db):
        result = db.execute(
            sa_update(RuntimeState)
            .where(
                RuntimeState.name == name,
                RuntimeState.num >= amount,
                (RuntimeState.expires_at == 0) | (RuntimeState.expires_at > now),
            )
            .values(num=RuntimeState.num - amount)
        )
        return result.rowcount == 1

    return bool(_db_retry(op))


# --------------------------------------------------------------------------- #
# 分布式租约 / 锁
# --------------------------------------------------------------------------- #
def acquire_lease(name: str, owner: str, ttl: float = 60.0) -> bool:
    """获取或续租（只有当前持有者能续）；被其他 owner 持有且未过期返回 False。"""
    now = time.time()
    exp = now + max(1.0, float(ttl))
    if not _db_enabled():
        with _mem_lock:
            item = _mem_json.get(name)
            if item is not None and item[1] > now:
                try:
                    if json.loads(item[0]).get("owner") != owner:
                        return False
                except (TypeError, ValueError):
                    return False
                _mem_json[name] = (_dump({"owner": owner}), exp)
                return True
            _mem_json[name] = (_dump({"owner": owner}), exp)
            return True
    from .models import RuntimeState

    def op(db):
        _delete_expired(db, name, now)
        result = db.execute(
            sa_update(RuntimeState)
            .where(RuntimeState.name == name, RuntimeState.value == owner)
            .values(expires_at=exp)
        )
        if result.rowcount == 1:
            return True
        # 已存在但不是自己的（且未过期）→ 插入冲突，返回 False
        return _insert_ignore(db, name, owner, 0, exp)

    return bool(_db_retry(op))


def release_lease(name: str, owner: str) -> bool:
    if not _db_enabled():
        with _mem_lock:
            item = _mem_json.get(name)
            if item is None:
                return False
            try:
                current = json.loads(item[0]).get("owner")
            except (TypeError, ValueError):
                current = None
            if current != owner:
                return False
            _mem_json.pop(name, None)
            return True
    from .models import RuntimeState

    def op(db):
        result = db.execute(
            sa_delete(RuntimeState).where(
                RuntimeState.name == name, RuntimeState.value == owner
            )
        )
        return result.rowcount == 1

    return bool(_db_retry(op))


def lease_owner(name: str) -> str | None:
    now = time.time()
    if not _db_enabled():
        with _mem_lock:
            item = _mem_json.get(name)
            if item is None:
                return None
            if item[1] and item[1] <= now:
                _mem_json.pop(name, None)
                return None
            try:
                return str(json.loads(item[0]).get("owner") or "")
            except (TypeError, ValueError):
                return None

    def op(db):
        row = _live_row(db, name, now)
        return str(row.value) if row is not None else None

    return _db_retry(op)


@contextmanager
def distributed_lock(name: str, ttl: float = 30.0, timeout: float = 5.0):
    """跨实例短锁：给「读-改-写多步状态」用（如验证码尝试次数、限流窗口）。

    单实例内存模式只是进程内租约；多实例落库后依赖 runtime_state 唯一主键，
    抢不到就 10ms 重试，timeout 秒后抛 TimeoutError。锁进程异常退出会等 TTL 过期。
    """
    token = f"lock:{uuid.uuid4().hex}"
    deadline = time.time() + max(0.1, float(timeout))
    while not acquire_lease(name, token, ttl):
        if time.time() >= deadline:
            raise TimeoutError(f"获取共享锁超时：{name}")
        time.sleep(0.01)
    try:
        yield
    finally:
        try:
            release_lease(name, token)
        except Exception:
            pass


class LeaderLease:
    """后台循环用：每轮 acquire_lease 续租，只有持有租约的实例才执行业务。

    实例宕机后租约自然过期，其它实例在下一个周期自动接管；不抢跑、
    不需要人工清理死锁。
    """

    def __init__(self, name: str, ttl: float = 90.0) -> None:
        import uuid

        self.name = name
        self.ttl = max(5.0, float(ttl))
        self.owner = f"{uuid.uuid4().hex}"

    def try_acquire(self) -> bool:
        try:
            return acquire_lease(self.name, self.owner, self.ttl)
        except Exception:
            return False

    def release(self) -> None:
        try:
            release_lease(self.name, self.owner)
        except Exception:
            pass
