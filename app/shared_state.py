"""跨实例共享的短时运行态存储。

支持三种后端（通过 ``SHARED_STATE_BACKEND`` 选择）：
- ``memory``：进程内存（SQLite 单实例默认，零外部依赖）；
- ``db``：``runtime_state`` 数据库表（MySQL 默认自动启用，或显式 ``db``）；
- ``redis``：Redis（配置 ``REDIS_URL`` 后 ``auto`` 自动优先启用，或显式 ``redis``）。

这里只做最基础的原子操作，不缓存业务对象：
- 字符串/JSON 值：get_json / set_json / delete / pop_json / add_json
- 计数器：incr / get_int / set_int / take_int
- 租约：acquire_lease / release_lease / lease_owner / distributed_lock / LeaderLease
- 前缀统计与清理：count_prefix / limit_prefix / clear_prefix

内存后端供回归脚本直接使用；DB 后端用唯一主键 + 条件 UPDATE/DELETE；
Redis 后端用 SET NX PX 与 Lua 脚本保证多线程/多进程下「一次性取用」「预算扣减」「租约抢占」原子性。
"""

from __future__ import annotations

import functools
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import select as sa_select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import OperationalError

from .config import settings

_mem_lock = threading.RLock()
# name -> (序列化/原始文本, 过期时间戳；0 表示永不过期)
_mem_json: dict[str, tuple[str, float]] = {}
_mem_num: dict[str, tuple[int, float]] = {}

_redis_lock = threading.RLock()
_redis_client: Any = None
_redis_cfg_sig: tuple[str, float, float] | None = None

# Lua 脚本：保证 Redis 跨版本（含 < 6.2）下的严格原子操作
_LUA_POP = """
local val = redis.call('GET', KEYS[1])
if val ~= false then
  redis.call('DEL', KEYS[1])
end
return val
"""

_LUA_INCR = """
local existed = redis.call('EXISTS', KEYS[1])
local val = redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
local ttl_ms = tonumber(ARGV[2])
if existed == 0 and ttl_ms and ttl_ms > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl_ms)
end
return val
"""

_LUA_TAKE_INT = """
local raw = redis.call('GET', KEYS[1])
if raw == false then
  return 0
end
local cur = tonumber(raw)
local amt = tonumber(ARGV[1])
if cur == nil or amt == nil or cur < amt then
  return 0
end
redis.call('DECRBY', KEYS[1], amt)
return 1
"""

_LUA_ACQUIRE_LEASE = """
local cur = redis.call('GET', KEYS[1])
local owner = ARGV[1]
local ttl_ms = tonumber(ARGV[2])
if cur == false then
  redis.call('SET', KEYS[1], owner, 'PX', ttl_ms)
  return 1
end
if cur == owner then
  redis.call('PEXPIRE', KEYS[1], ttl_ms)
  return 1
end
return 0
"""

_LUA_RELEASE_LEASE = """
local cur = redis.call('GET', KEYS[1])
if cur == ARGV[1] then
  redis.call('DEL', KEYS[1])
  return 1
end
return 0
"""


def backend() -> str:
    """当前配置的后端：redis、db 或 memory。每次读取配置，后台刷新也能感知。"""
    mode = (settings.SHARED_STATE_BACKEND or "auto").lower()
    if mode in ("memory", "local"):
        return "memory"
    if mode in ("db", "database"):
        return "db"
    if mode == "redis":
        return "redis"
    # auto：配了 REDIS_URL 优先 Redis；否则共享 MySQL 库落库；本地 SQLite 默认内存
    if (settings.REDIS_URL or "").strip():
        return "redis"
    try:
        return "db" if settings.primary_role == "mysql" else "memory"
    except Exception:
        return "memory"


# Redis 健康熔断：操作抛异常后 5 秒内不再尝试 Redis，自动走 db / memory 兜底，
# 避免一次连接抖动让所有验证码、限流、租约、锁请求直接 500。
_redis_down_until = 0.0


def _mark_redis_down() -> None:
    global _redis_down_until
    _redis_down_until = time.time() + 5.0


def _redis_usable() -> bool:
    return time.time() >= _redis_down_until


def _effective_backend() -> str:
    b = backend()
    if b == "redis" and not _redis_usable():
        try:
            return "db" if settings.primary_role == "mysql" else "memory"
        except Exception:
            return "memory"
    return b


def _db_enabled() -> bool:
    return _effective_backend() == "db"


def _redis_enabled() -> bool:
    return _effective_backend() == "redis"


def _redis_fallback(fn):
    """Redis 操作失败时标记熔断，并用同一套 db / memory 逻辑重试一次。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if not _redis_enabled():
            return fn(*args, **kwargs)
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - Redis 连接/超时等全部降级处理
            _mark_redis_down()
            try:
                logging.getLogger("uvicorn.error").getChild("cloudnetp.shared_state").warning(
                    "shared_state: Redis 操作失败，临时降级到 %s：%s",
                    _effective_backend(),
                    exc,
                )
            except Exception:
                pass
            return fn(*args, **kwargs)

    return wrapper


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _ttl_ms(ttl: float | None) -> int | None:
    if not ttl:
        return None
    return max(1, int(float(ttl) * 1000))


# --------------------------------------------------------------------------- #
# Redis 连接与键名辅助
# --------------------------------------------------------------------------- #
def _rprefix() -> str:
    return (settings.REDIS_KEY_PREFIX or "cloudnetp:").strip() or "cloudnetp:"


def _rkey(name: str) -> str:
    return f"{_rprefix()}{name}"


def _rpattern(prefix: str) -> str:
    """把普通前缀转义成 Redis SCAN MATCH 可用的 glob 模式。"""
    escaped = (
        prefix.replace("\\", "\\\\")
        .replace("*", "\\*")
        .replace("?", "\\?")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )
    return f"{_rprefix()}{escaped}*"


def _get_redis():
    global _redis_client, _redis_cfg_sig
    url = (settings.REDIS_URL or "").strip()
    if not url:
        raise RuntimeError("shared_state: 已启用 Redis 后端，但未配置 REDIS_URL")
    sig = (
        url,
        max(0.5, float(settings.REDIS_CONNECT_TIMEOUT or 3.0)),
        max(0.5, float(settings.REDIS_SOCKET_TIMEOUT or 3.0)),
    )
    with _redis_lock:
        if _redis_client is not None and _redis_cfg_sig == sig:
            return _redis_client
        try:
            import redis  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "shared_state: 缺少 redis 依赖，请执行 pip install redis>=5.0"
            ) from exc
        if _redis_client is not None:
            try:
                _redis_client.close()
            except Exception:
                pass
        _redis_client = redis.Redis.from_url(
            sig[0],
            decode_responses=True,
            socket_connect_timeout=sig[1],
            socket_timeout=sig[2],
            retry_on_timeout=True,
        )
        _redis_cfg_sig = sig
        return _redis_client


def reset_redis_client() -> None:
    """关闭并清空缓存的 Redis 客户端（配置热刷新或测试切换时调用）。"""
    global _redis_client, _redis_cfg_sig, _redis_down_until
    with _redis_lock:
        if _redis_client is not None:
            try:
                _redis_client.close()
            except Exception:
                pass
        _redis_client = None
        _redis_cfg_sig = None
        _redis_down_until = 0.0


def ping() -> bool:
    """探测当前 Redis 连通性；非 Redis 后端返回 True。"""
    if backend() != "redis":
        return True
    try:
        ok = bool(_get_redis().ping())
    except Exception:
        ok = False
    if not ok:
        _mark_redis_down()
    return ok


def _scan_keys(client, prefix: str) -> list[str]:
    pattern = _rpattern(prefix)
    return list(client.scan_iter(match=pattern, count=200))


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
    if _redis_enabled():
        raw = _get_redis().get(_rkey(name))
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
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
    if _redis_enabled():
        raw = _dump(value)
        ms = _ttl_ms(ttl)
        if ms is not None:
            _get_redis().set(_rkey(name), raw, px=ms)
        else:
            _get_redis().set(_rkey(name), raw)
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
    if _redis_enabled():
        _get_redis().delete(_rkey(name))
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
    if _redis_enabled():
        raw = _get_redis().eval(_LUA_POP, 1, _rkey(name))
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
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
    raw = _dump(value)
    if _redis_enabled():
        ms = _ttl_ms(ttl)
        if ms is not None:
            ok = _get_redis().set(_rkey(name), raw, nx=True, px=ms)
        else:
            ok = _get_redis().set(_rkey(name), raw, nx=True)
        return bool(ok)
    now = time.time()
    exp = now + float(ttl) if ttl else 0.0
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
    if _redis_enabled():
        return len(_scan_keys(_get_redis(), prefix))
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
    if _redis_enabled():
        client = _get_redis()
        keys = _scan_keys(client, prefix)
        if len(keys) <= limit:
            return 0
        pipe = client.pipeline(transaction=False)
        for key in keys:
            pipe.pttl(key)
        ttls = pipe.execute()
        # -2 表示已过期消失；-1 表示永不过期（排最后）；其余按最早到期优先淘汰
        live: list[tuple[int, int, str]] = []
        for key, pttl in zip(keys, ttls):
            pttl_int = int(pttl) if pttl is not None else -2
            if pttl_int == -2:
                continue
            no_exp = 1 if pttl_int < 0 else 0
            live.append((no_exp, pttl_int if pttl_int >= 0 else 0, key))
        excess = len(live) - limit
        if excess <= 0:
            return 0
        live.sort()
        dead = [item[2] for item in live[:excess]]
        if not dead:
            return 0
        return int(client.delete(*dead) or 0)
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
    if _redis_enabled():
        client = _get_redis()
        keys = _scan_keys(client, prefix)
        if not keys:
            return 0
        removed = 0
        for i in range(0, len(keys), 500):
            removed += int(client.delete(*keys[i : i + 500]) or 0)
        return removed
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
    if _redis_enabled():
        ms = _ttl_ms(ttl) or 0
        return int(_get_redis().eval(_LUA_INCR, 1, _rkey(name), int(delta), ms))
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
    if _redis_enabled():
        raw = _get_redis().get(_rkey(name))
        if raw is None:
            return default
        try:
            return int(raw)
        except (TypeError, ValueError):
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
        return int(row.num) if row is not None else None

    found = _db_retry(op)
    return default if found is None else int(found)


def set_int(name: str, value: int, ttl: float | None = None) -> None:
    if not name:
        return
    if _redis_enabled():
        ms = _ttl_ms(ttl)
        if ms is not None:
            _get_redis().set(_rkey(name), int(value), px=ms)
        else:
            _get_redis().set(_rkey(name), int(value))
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
    if _redis_enabled():
        return bool(_get_redis().eval(_LUA_TAKE_INT, 1, _rkey(name), amount))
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
    ttl_sec = max(1.0, float(ttl))
    if _redis_enabled():
        ms = max(1000, int(ttl_sec * 1000))
        return bool(_get_redis().eval(_LUA_ACQUIRE_LEASE, 1, _rkey(name), owner, ms))
    now = time.time()
    exp = now + ttl_sec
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
    if _redis_enabled():
        return bool(_get_redis().eval(_LUA_RELEASE_LEASE, 1, _rkey(name), owner))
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
    if _redis_enabled():
        raw = _get_redis().get(_rkey(name))
        return str(raw) if raw is not None else None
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


# 所有读写 Redis 的公开操作统一套上熔断降级：Redis 报错时自动退回 db / memory。
# ping 自带异常处理，不套；reset_redis_client / _get_redis 也不套。
for _redis_fn_name in (
    "get_json",
    "set_json",
    "delete",
    "pop_json",
    "add_json",
    "count_prefix",
    "limit_prefix",
    "clear_prefix",
    "incr",
    "get_int",
    "set_int",
    "take_int",
    "acquire_lease",
    "release_lease",
    "lease_owner",
):
    globals()[_redis_fn_name] = _redis_fallback(globals()[_redis_fn_name])


@contextmanager
def distributed_lock(name: str, ttl: float = 30.0, timeout: float = 5.0):
    """跨实例短锁：给「读-改-写多步状态」用（如验证码尝试次数、限流窗口）。

    单实例内存模式只是进程内租约；多实例使用 Redis 或 runtime_state 唯一主键，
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
