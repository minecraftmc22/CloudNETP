"""持久化后台任务队列：多实例原子认领、租约回收、重试与指标。

以前清理/GC/删号这类重活不是绑在请求事务里同步做，就是每个实例各起一个
定时线程各做一遍。这里用 `background_jobs` 表做统一队列：

- ``enqueue`` 写一行 pending（可与业务修改同一事务提交）；
- ``claim`` 用条件 UPDATE ``status='pending' -> 'running'`` 原子抢占，多实例
  并发也只有一个 worker 拿到同一个任务；
- worker 定期续租/完成；进程崩溃后 ``lease_until`` 过期，``recover_stale``
  自动放回队列重试（达到 max_attempts 进 failed）；
- ``metrics`` 给管理后台展示各状态/各类型数量与 worker 心跳。
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import uuid
from datetime import timedelta
from typing import Any, Callable

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from . import shared_state
from .config import settings
from .models import BackgroundJob, utcnow

log = logging.getLogger("uvicorn.error").getChild("cloudnetp.jobs")

LEASE_SECONDS = 300
HEARTBEAT_KEY = "jobs:worker:heartbeat"
_started = False
_lock = threading.Lock()
HANDLERS: dict[str, Callable[[Session, dict], dict]] = {}


def register(kind: str, fn: Callable[[Session, dict], dict]) -> None:
    HANDLERS[kind] = fn


def _encode(payload: Any) -> str:
    return json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":"))


def enqueue(
    db: Session,
    kind: str,
    payload: dict | None = None,
    *,
    max_attempts: int = 3,
    run_after=None,
    priority: int = 0,
) -> BackgroundJob:
    """写一条待执行任务（不 commit，由调用方与业务修改一起提交）。

    ``priority`` 数值越大越先被 worker 认领；高优先级任务会抢占排队中的
    低优先级任务（运行中的任务遵守事务原子性，不做半途强杀）。
    """
    now = utcnow()
    job = BackgroundJob(
        kind=kind,
        payload=_encode(payload),
        status="pending",
        priority=int(priority),
        attempts=0,
        max_attempts=max(1, int(max_attempts)),
        run_after=run_after or now,
        lease_owner="",
        lease_until=None,
        result=None,
        last_error="",
        created_at=now,
        updated_at=now,
        finished_at=None,
    )
    db.add(job)
    db.flush()
    return job


def active_job(db: Session, kind: str) -> BackgroundJob | None:
    return db.scalar(
        select(BackgroundJob)
        .where(BackgroundJob.kind == kind, BackgroundJob.status.in_(("pending", "running")))
        .order_by(BackgroundJob.id.desc())
        .limit(1)
    )


def enqueue_unique(
    db: Session,
    kind: str,
    payload: dict | None = None,
    *,
    max_attempts: int = 3,
    run_after=None,
    priority: int = 0,
) -> BackgroundJob | None:
    """同类型已有 pending/running 时不重复入队；返回新任务或 None。"""
    if active_job(db, kind) is not None:
        return None
    return enqueue(
        db, kind, payload, max_attempts=max_attempts, run_after=run_after, priority=priority
    )


def _json_loads(raw: str | None) -> dict:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def claim(db: Session, owner: str, lease_seconds: int = LEASE_SECONDS) -> BackgroundJob | None:
    """原子认领一条到期任务；没任务返回 None。"""
    now = utcnow()
    lease_until = now + timedelta(seconds=max(5, int(lease_seconds)))
    for _ in range(5):
        cand = db.scalar(
            select(BackgroundJob)
            .where(BackgroundJob.status == "pending", BackgroundJob.run_after <= now)
            .order_by(
                BackgroundJob.priority.desc(),
                BackgroundJob.run_after.asc(),
                BackgroundJob.id.asc(),
            )
            .limit(1)
        )
        if cand is None:
            db.rollback()
            return None
        result = db.execute(
            update(BackgroundJob)
            .where(BackgroundJob.id == cand.id, BackgroundJob.status == "pending")
            .values(
                status="running",
                lease_owner=owner,
                lease_until=lease_until,
                attempts=BackgroundJob.attempts + 1,
                updated_at=now,
                last_error="",
            )
        )
        db.commit()
        if result.rowcount == 1:
            # 清掉 identity map 里的旧快照，确保 attempts/status/lease 都是刚写入的值
            db.expire_all()
            return db.get(BackgroundJob, cand.id)
        # 被别的 worker 抢走了，继续找下一条
    return None


def renew_lease(db: Session, job_id: int, owner: str, lease_seconds: int = LEASE_SECONDS) -> bool:
    """续租：只有仍持有该任务租约的 worker 才能续，返回是否成功。"""
    now = utcnow()
    lease_until = now + timedelta(seconds=max(5, int(lease_seconds)))
    result = db.execute(
        update(BackgroundJob)
        .where(
            BackgroundJob.id == job_id,
            BackgroundJob.status == "running",
            BackgroundJob.lease_owner == owner,
        )
        .values(lease_until=lease_until, updated_at=now)
    )
    return result.rowcount == 1


def complete(db: Session, job_id: int, result: dict | None = None, owner: str | None = None) -> int:
    now = utcnow()
    stmt = update(BackgroundJob).where(BackgroundJob.id == job_id)
    if owner is not None:
        # 租约已被回收/转手时，旧 worker 不能把新 worker 的状态覆盖成 done
        stmt = stmt.where(
            BackgroundJob.status == "running", BackgroundJob.lease_owner == owner
        )
    res = db.execute(
        stmt.values(
            status="done",
            result=_encode(result or {}),
            lease_owner="",
            lease_until=None,
            finished_at=now,
            updated_at=now,
            last_error="",
        )
    )
    return int(res.rowcount or 0)


def fail(db: Session, job_id: int, error: str, owner: str | None = None) -> None:
    """记失败：未达上限放回队列（带退避），否则标记 failed。"""
    job = db.get(BackgroundJob, job_id)
    if job is None:
        return
    if owner is not None and str(job.lease_owner or "") != owner:
        return
    now = utcnow()
    message = str(error or "任务执行失败")[:500]
    if int(job.attempts or 0) >= int(job.max_attempts or 1):
        job.status = "failed"
        job.finished_at = now
        job.last_error = message
        job.lease_owner = ""
        job.lease_until = None
        job.updated_at = now
    else:
        backoff = min(600, 15 * max(1, int(job.attempts or 1)))
        job.status = "pending"
        job.run_after = now + timedelta(seconds=backoff)
        job.last_error = message
        job.lease_owner = ""
        job.lease_until = None
        job.updated_at = now


def recover_stale(db: Session) -> int:
    """把租约过期仍在 running 的任务放回队列/标失败，返回处理条数。"""
    now = utcnow()
    rows = list(
        db.scalars(
            select(BackgroundJob).where(
                BackgroundJob.status == "running",
                or_(
                    BackgroundJob.lease_until.is_(None),
                    BackgroundJob.lease_until < now,
                ),
            )
        ).all()
    )
    for job in rows:
        if int(job.attempts or 0) >= int(job.max_attempts or 1):
            job.status = "failed"
            job.finished_at = now
            job.last_error = job.last_error or "worker 租约过期"
        else:
            job.status = "pending"
            job.run_after = now
            job.last_error = "worker 租约过期，重新排队"
        job.lease_owner = ""
        job.lease_until = None
        job.updated_at = now
    return len(rows)


# --------------------------------------------------------------------------- #
# 内置处理器
# --------------------------------------------------------------------------- #
def _handle_account_delete(db: Session, payload: dict) -> dict:
    from . import account_service
    from .models import AuditLog, User

    try:
        uid = int(payload.get("user_id"))
    except (TypeError, ValueError):
        return {"deleted": False, "reason": "invalid_user_id"}
    user = db.get(User, uid)
    if user is None:
        return {"deleted": False, "reason": "already_gone"}
    name = user.username
    result = account_service.purge_account(db, user)
    db.add(
        AuditLog(
            user_id=None,
            action="account_delete",
            detail=json.dumps(
                {"target": name, "id": uid, "async": True, **result},
                ensure_ascii=False,
                separators=(",", ":"),
            )[:2000],
            ip="",
            created_at=utcnow(),
        )
    )
    return {"deleted": True, "username": name, **result}


def _handle_cleanup_auto(db: Session, payload: dict) -> dict:
    from . import cleanup_service as cleanup

    return cleanup.run(
        db,
        orphans=payload.get("orphans"),
        quick=payload.get("quick"),
    )


def _handle_orphan_gc(db: Session, payload: dict) -> dict:
    from . import cleanup_service as cleanup

    try:
        keep = int(payload.get("keep_hours", cleanup.AUTO_KEEP_HOURS))
    except (TypeError, ValueError):
        keep = cleanup.AUTO_KEEP_HOURS
    return cleanup.scan_unreferenced(db, apply=True, keep_hours=max(0, keep))


def _handle_quick_cleanup(db: Session, payload: dict) -> dict:
    from . import quick_service as quick

    return quick.cleanup_expired(db)


def _handle_trash_purge(db: Session, payload: dict) -> dict:
    from . import node_service as nodes

    try:
        days = int(payload.get("days") or 0)
    except (TypeError, ValueError):
        days = 0
    return {"removed": nodes.purge_expired(db, days)}


def _handle_upload_gc(db: Session, payload: dict) -> dict:
    from . import upload_reserve, upload_service

    sessions = upload_service.gc_stale_sessions(db)
    reservations = upload_reserve.purge_expired(db)
    return {"sessions": int(sessions or 0), "reservations": int(reservations or 0)}


def _handle_attach_gc(db: Session, payload: dict) -> dict:
    from . import appeal_attach_service

    return {"dropped": int(appeal_attach_service.purge_expired(db) or 0)}


def _handle_quota_grant_expire(db: Session, payload: dict) -> dict:
    from . import quota_service
    from .user_service import log_action

    expired_bytes = int(quota_service.expire_due_grants(db) or 0)
    if expired_bytes:
        log_action(db, "quota_grant_expire", None, {"bytes": expired_bytes})
    return {"expiredBytes": expired_bytes}


register("account_delete", _handle_account_delete)
register("cleanup_auto", _handle_cleanup_auto)
register("orphan_gc", _handle_orphan_gc)
register("quick_cleanup", _handle_quick_cleanup)
register("trash_purge", _handle_trash_purge)
register("upload_gc", _handle_upload_gc)
register("attach_gc", _handle_attach_gc)
register("quota_grant_expire", _handle_quota_grant_expire)


def account_delete_workload(db: Session, user_id: int) -> int:
    """估算删号工作量：节点 + 分享 + 聊天消息，用于决定同步还是异步。"""
    from .models import ChatMessage, Node, Share

    nodes = int(
        db.scalar(select(func.count()).select_from(Node).where(Node.user_id == user_id)) or 0
    )
    shares = int(
        db.scalar(select(func.count()).select_from(Share).where(Share.user_id == user_id)) or 0
    )
    messages = int(
        db.scalar(
            select(func.count())
            .select_from(ChatMessage)
            .where(ChatMessage.sender_id == user_id)
        )
        or 0
    )
    return nodes + shares + messages


def _start_lease_heartbeat(job_id: int, owner: str) -> threading.Event:
    """任务执行期间定期续租，避免跑超过 LEASE_SECONDS 被别的 worker 回收重跑。"""
    stop = threading.Event()
    if job_id is None or not owner:
        return stop
    interval = max(5.0, min(60.0, float(LEASE_SECONDS) / 3.0))

    def beat() -> None:
        while not stop.wait(interval):
            try:
                from . import db_failover

                with db_failover.current_sessionmaker()() as hb:
                    if renew_lease(hb, job_id, owner):
                        hb.commit()
                    else:
                        hb.rollback()
            except Exception:  # noqa: BLE001 - 续租失败不能带崩任务本身
                pass

    threading.Thread(target=beat, name=f"job-lease-{job_id}", daemon=True).start()
    return stop


def execute(db: Session, job: BackgroundJob) -> None:
    """执行单个已认领任务，直接提交状态更新。"""
    kind = job.kind
    handler = HANDLERS.get(kind)
    owner = str(job.lease_owner or "")
    stop_beat = _start_lease_heartbeat(job.id, owner)
    try:
        if handler is None:
            raise RuntimeError(f"未知任务类型：{kind}")
        payload = _json_loads(job.payload)
        result = handler(db, payload) or {}
        # 业务改动与任务完成状态同事务提交：不会出现「删号已提交但任务仍 running
        # 被回收后重跑」或反过来「任务 done 但业务回滚」的中间态。
        # 完成状态按租约 owner 条件更新：租约若已被回收给别的 worker，本次不覆盖。
        done = complete(db, job.id, result, owner=owner or None)
        if done:
            db.commit()
        else:
            db.rollback()
        return
    except Exception as exc:  # noqa: BLE001 - 单个任务失败不能带崩 worker
        db.rollback()
        log.exception("后台任务失败 #%s %s", job.id, kind)
        try:
            fail(db, job.id, str(exc), owner=owner or None)
            db.commit()
        except Exception:  # pragma: no cover
            db.rollback()
            log.exception("记录后台任务失败状态出错 #%s", job.id)
    finally:
        stop_beat.set()


def process_one(db: Session, owner: str | None = None) -> bool:
    """认领并执行一条任务；拆出来方便回归脚本同步驱动。返回是否处理了任务。"""
    owner = owner or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    job = claim(db, owner)
    if job is None:
        return False
    execute(db, job)
    return True


def metrics(db: Session) -> dict:
    """队列指标：各状态/各类型计数、最老待处理、最近失败、worker 心跳。"""
    now = utcnow()
    by_status: dict[str, int] = {}
    for status, count in db.execute(
        select(BackgroundJob.status, func.count()).group_by(BackgroundJob.status)
    ).all():
        by_status[str(status)] = int(count or 0)
    by_kind: dict[str, dict[str, int]] = {}
    for kind, status, count in db.execute(
        select(BackgroundJob.kind, BackgroundJob.status, func.count()).group_by(
            BackgroundJob.kind, BackgroundJob.status
        )
    ).all():
        by_kind.setdefault(str(kind), {})[str(status)] = int(count or 0)
    oldest = db.scalar(
        select(func.min(BackgroundJob.run_after)).where(BackgroundJob.status == "pending")
    )
    latest_failed = db.scalar(
        select(BackgroundJob)
        .where(BackgroundJob.status == "failed")
        .order_by(BackgroundJob.finished_at.desc(), BackgroundJob.id.desc())
        .limit(1)
    )
    heartbeat = shared_state.get_json(HEARTBEAT_KEY)
    return {
        "status": by_status,
        "kinds": by_kind,
        "pending": by_status.get("pending", 0),
        "running": by_status.get("running", 0),
        "done": by_status.get("done", 0),
        "failed": by_status.get("failed", 0),
        "oldestPendingAt": oldest.isoformat() + "Z" if oldest else None,
        "latestFailed": (
            {
                "id": latest_failed.id,
                "kind": latest_failed.kind,
                "error": latest_failed.last_error,
                "finishedAt": (
                    latest_failed.finished_at.isoformat() + "Z"
                    if latest_failed.finished_at
                    else None
                ),
            }
            if latest_failed is not None
            else None
        ),
        "worker": heartbeat if isinstance(heartbeat, dict) else None,
        "now": now.isoformat() + "Z",
    }


def list_jobs(db: Session, limit: int = 50) -> list[dict]:
    """最近任务摘要（默认不把完整 payload/result 吐给前端）。"""
    limit = max(1, min(200, int(limit)))
    rows = db.scalars(
        select(BackgroundJob).order_by(BackgroundJob.id.desc()).limit(limit)
    ).all()
    out: list[dict] = []
    for job in rows:
        out.append(
            {
                "id": job.id,
                "kind": job.kind,
                "priority": int(job.priority or 0),
                "status": job.status,
                "attempts": job.attempts,
                "maxAttempts": job.max_attempts,
                "runAfter": job.run_after.isoformat() + "Z" if job.run_after else None,
                "createdAt": job.created_at.isoformat() + "Z" if job.created_at else None,
                "finishedAt": (
                    job.finished_at.isoformat() + "Z" if job.finished_at else None
                ),
                "lastError": job.last_error,
                "result": _json_loads(job.result) if job.result else None,
            }
        )
    return out


# --------------------------------------------------------------------------- #
# Worker 线程
# --------------------------------------------------------------------------- #
def _loop() -> None:  # pragma: no cover - 后台线程
    from . import db_failover

    owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    last_recover = 0.0
    last_beat = 0.0
    while True:
        processed = False
        try:
            with db_failover.current_sessionmaker()() as db:
                now = time.time()
                if now - last_recover >= 60:
                    last_recover = now
                    if recover_stale(db):
                        db.commit()
                    else:
                        db.rollback()
                job = claim(db, owner)
                if job is not None:
                    execute(db, job)
                    processed = True
            if not processed:
                time.sleep(2)
        except Exception:  # noqa: BLE001 - worker 不能把服务带崩
            log.exception("后台任务 worker 异常")
            time.sleep(5)
        if time.time() - last_beat >= 15:
            last_beat = time.time()
            try:
                shared_state.set_json(
                    HEARTBEAT_KEY,
                    {
                        "owner": owner,
                        "at": utcnow().isoformat() + "Z",
                        "pid": os.getpid(),
                    },
                    ttl=45,
                )
            except Exception:
                pass


def start_worker() -> None:
    """幂等启动 worker 线程。多实例各自启动也没关系：claim 是原子抢占。"""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, name="cloudnetp-jobs", daemon=True).start()
    log.info("后台任务 worker 已启动")
