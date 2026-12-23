# -*- coding: utf-8 -*-
"""0.6.81 多实例 / 任务队列 / 重置链接 / WebDAV 锁与同步 / 分页检索 回归。

全部在临时 SQLite 上直接调服务层，不碰真实库、不启端口：
  A. 共享运行态 DB 后端：原子弹取、计数、预算扣减、租约互斥、并发扣减
  B. 持久化后台任务队列：认领/完成/失败重试/租约回收/指标 + 大账号异步注销
  C. 忘记密码邮件重置链接（发送、限频、令牌改密后失效）
  D. WebDAV 真写锁（423/If 令牌）与 sync-collection（完整/增量/软删/非法令牌）
  E. 大目录分页（limit/offset/总数）与聊天历史关键词检索/分页/清空边界
  F. N+1 热点修复后的回收站过期清理（批量预取仍正确）

    ./.venv/Scripts/python.exe scripts/features_081_smoke.py
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-feat081-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'feat.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="feat081-smoke-secret",
    SHARED_STATE_BACKEND="db",
    ACCOUNT_DELETE_ASYNC_THRESHOLD="1",
)
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from fastapi.responses import Response  # noqa: E402
from sqlalchemy import select  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import (  # noqa: E402
    chat_service as cs,
    cleanup_service,
    dav_service as ds,
    job_queue,
    node_service as ns,
    security,
    settings_store,
    shared_state,
    storage,
)
from app.config import settings  # noqa: E402
from app.db import SessionLocal, ensure_schema  # noqa: E402
from app.models import (  # noqa: E402
    BackgroundJob,
    Blob,
    ChatMember,
    ChatMessage,
    Friendship,
    Node,
    NodeVersion,
    User,
    utcnow,
)
from app.routers import admin as admin_router  # noqa: E402
from app.routers import auth as auth_router  # noqa: E402
from app.routers import collab as collab_router  # noqa: E402
from app.routers import dav as dav_router  # noqa: E402
from app.schemas import AccountDeleteIn, CollabInviteIn, FolderIn, ForgotCheckIn, ResetPasswordIn  # noqa: E402

PASS = FAIL = 0


def check(name: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  ({extra})")


def expect_http(fn, code: int) -> tuple[bool, object]:
    try:
        fn()
    except HTTPException as exc:
        return exc.status_code == code, exc.detail
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)
    return False, "no exception"


def make_request(
    method: str = "POST",
    path: str = "/api/x",
    client: str = "9.9.9.9",
    body: bytes = b"",
    headers: dict | None = None,
) -> Request:
    hdrs = [
        (str(k).lower().encode("latin1"), str(v).encode("latin1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": hdrs,
        "client": (client, 12345),
        "server": ("testserver", 80),
        "root_path": "",
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def make_user(db, name: str, **kw) -> User:
    row = User(
        username=name,
        display_name=kw.pop("display_name", name),
        password_hash=kw.pop("password_hash", security.hash_password("Passw0rd!2024")),
        quota_bytes=kw.pop("quota_bytes", 10 * 1024 * 1024),
        created_at=utcnow(),
        **kw,
    )
    db.add(row)
    db.flush()
    return row


def make_file(db, user: User, name: str, size: int = 10, parent_id: int | None = None) -> Node:
    blob = make_blob_record(db, f"{user.username}-{name}".encode(), size)
    return ns.create_file(db, user, parent_id, name, blob, size, "text/plain")


def make_blob_record(db, content: bytes, logical_size: int | None = None) -> str:
    sha = hashlib.sha256(content).hexdigest()
    row = db.get(Blob, sha)
    if row is None:
        db.add(Blob(sha256=sha, size=logical_size or len(content), ref_count=0))
        db.flush()
    return sha


def make_blob_file(db, content: bytes):
    """写一份真实物理 blob（版本 diff/下载需要文件存在）。"""
    sha, size = make_blob_record(db, content, len(content)), len(content)
    path = storage.blob_path(sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return sha, size


def add_friends(db, a: User, b: User) -> None:
    db.add(
        Friendship(
            requester_id=a.id,
            addressee_id=b.id,
            status="accepted",
            message="",
            created_at=utcnow(),
            updated_at=utcnow(),
        )
    )
    db.flush()


def section_a() -> None:
    print("\n[A] 共享运行态 DB 后端")
    check("后端为 db", shared_state.backend() == "db", shared_state.backend())
    shared_state.set_json("t:j", {"v": 1}, 5)
    check("set/get JSON", shared_state.get_json("t:j") == {"v": 1})
    check("pop 第一次取到", shared_state.pop_json("t:j") == {"v": 1})
    check("pop 第二次为空", shared_state.pop_json("t:j") is None)
    check("add_json 首次成功", shared_state.add_json("t:b", 7, 5) is True)
    check("add_json 不覆盖已有", shared_state.add_json("t:b", 8, 5) is False)
    check("既有值保持", shared_state.get_json("t:b") == 7)
    check("incr 1", shared_state.incr("t:c", ttl=30) == 1)
    check("incr 2", shared_state.incr("t:c", ttl=30) == 2)
    check("take_int 足够", shared_state.take_int("t:c", 2) is True)
    check("take_int 不足", shared_state.take_int("t:c", 1) is False)

    check("租约 A 获得", shared_state.acquire_lease("t:lease", "A", 30) is True)
    check("租约 B 抢不到", shared_state.acquire_lease("t:lease", "B", 30) is False)
    check("租约 A 续租", shared_state.acquire_lease("t:lease", "A", 30) is True)
    check("B 不能释放 A", shared_state.release_lease("t:lease", "B") is False)
    check("A 释放", shared_state.release_lease("t:lease", "A") is True)
    check("释放后 B 获得", shared_state.acquire_lease("t:lease", "B", 30) is True)
    shared_state.release_lease("t:lease", "B")

    # 并发扣减：50 预算，每线程扣 5，只能成功 10 次
    shared_state.set_int("t:budget", 50, 60)
    results: list[bool] = []
    lock = threading.Lock()
    barrier = threading.Barrier(12)

    def worker():
        barrier.wait(timeout=5)
        ok = shared_state.take_int("t:budget", 5)
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    check("并发扣减最多 10 次成功", results.count(True) == 10 and results.count(False) == 2, str(results))
    check("余额扣到 0", shared_state.get_int("t:budget") == 0)

    # TTL 过期：写入 0.2s 过期后读不到
    shared_state.set_json("t:exp", {"x": 1}, 0.15)
    time.sleep(0.25)
    check("TTL 过期后取不到", shared_state.get_json("t:exp") is None)
    shared_state.clear_prefix("t:")


def section_b() -> None:
    print("\n[B] 后台任务队列 + 大账号异步注销")
    db = SessionLocal()
    try:
        user = make_user(db, "job_owner")
        node = make_file(db, user, "big.bin", 128)
        db.commit()
        uid, node_id, password = user.id, node.id, "Passw0rd!2024"
        req = make_request("POST", "/api/me/delete")
        response = Response()
        out = auth_router.delete_me(
            AccountDeleteIn(password=password), req, response, user, db
        )
        check("超过阈值转异步", out.get("queued") is True and out.get("deleted") is False, out)
        check("返回任务 id", isinstance(out.get("jobId"), int), out.get("jobId"))
        job_id = int(out["jobId"])
        db.expire_all()
        locked = db.get(User, uid)
        check("账号立即锁定", bool(locked and locked.banned and locked.token_version == 2))

        # 手动驱动一条 worker 处理（同进程线程不在本脚本启动）
        check("认领并执行成功", job_queue.process_one(db) is True)
        db.expire_all()
        check("用户已异步删除", db.get(User, uid) is None)
        check("节点已清理", db.get(Node, node_id) is None)
        job = db.get(BackgroundJob, job_id)
        check("任务状态 done", job is not None and job.status == "done", job.status if job else None)

        metrics = job_queue.metrics(db)
        check(
            "指标包含状态/类型",
            "status" in metrics and "kinds" in metrics and metrics["status"].get("done", 0) >= 1,
            metrics.get("status"),
        )
        check("最近任务列表可读", any(j["id"] == job_id for j in job_queue.list_jobs(db, 20)))

        # 失败任务达到 max_attempts 后标记 failed
        bad = job_queue.enqueue(db, "no_such_handler", {}, max_attempts=1)
        db.commit()
        check("未知任务被认领后失败", job_queue.process_one(db) is True)
        db.expire_all()
        bad_row = db.get(BackgroundJob, bad.id)
        check("未知任务状态 failed", bad_row is not None and bad_row.status == "failed", bad_row.status if bad_row else None)

        # 过期租约回收
        stale = job_queue.enqueue(db, "no_such_handler", {}, max_attempts=2)
        stale.status = "running"
        stale.lease_owner = "dead-worker"
        stale.lease_until = utcnow() - timedelta(seconds=60)
        stale.attempts = 1
        db.commit()
        recovered = job_queue.recover_stale(db)
        db.commit()
        db.expire_all()
        stale_row = db.get(BackgroundJob, stale.id)
        check("过期 running 任务回收", recovered >= 1 and stale_row is not None and stale_row.status == "pending", recovered)

        # 管理后台指标接口（直接调路由函数，不依赖登录依赖注入）
        admin_view = admin_router.jobs_overview(db, User(id=1, username="admin"), limit=10)
        check(
            "admin/jobs 返回指标与任务列表",
            "metrics" in admin_view and "jobs" in admin_view and admin_view["metrics"]["status"].get("pending", 0) >= 1,
            admin_view.get("metrics", {}).get("status"),
        )

        # 优先级：高优先级任务先被认领
        order: list[str] = []

        def prio_handler(_db, payload):
            order.append(str(payload.get("p")))
            return {"p": payload.get("p")}

        job_queue.register("test_priority", prio_handler)
        job_queue.enqueue(db, "test_priority", {"p": "low"}, priority=0, max_attempts=1)
        job_queue.enqueue(db, "test_priority", {"p": "high"}, priority=10, max_attempts=1)
        db.commit()
        drained = 0
        while job_queue.process_one(db) and drained < 20:
            drained += 1
        check("高优先级任务先执行", order == ["high", "low"], order)

        # 自动清理调度器只入队 high priority cleanup_auto，由队列 worker 执行
        cleanup_service._attach_purged_at = time.time()
        cleanup_service._uploads_gc_at = time.time()
        now_local = datetime.now()
        settings_store.set_value(db, "auto_cleanup_enabled", "1")
        settings_store.set_value(db, "auto_cleanup_hour", str(now_local.hour))
        settings_store.set_value(db, "auto_cleanup_orphans", "1")
        settings_store.set_value(db, "auto_cleanup_quick", "1")
        settings_store.set_value(db, "auto_cleanup_last_run", "")
        db.commit()
        cleanup_service.tick(enqueue=True)
        db.expire_all()
        active = job_queue.active_job(db, "cleanup_auto")
        check(
            "到点自动清理进入队列（高优先级）",
            active is not None and int(active.priority or 0) >= 20,
            (active.id, active.priority) if active else None,
        )
        while job_queue.process_one(db):
            pass
        db.expire_all()
        last_run = settings_store.get_value(db, "auto_cleanup_last_run")
        check("队列 worker 执行后写入 lastRun", bool(last_run), last_run)
        all_handlers = set(job_queue.HANDLERS)
        check(
            "清理/GC 处理器已注册",
            {"cleanup_auto", "orphan_gc", "quick_cleanup", "trash_purge", "upload_gc", "attach_gc"} <= all_handlers,
            sorted(all_handlers),
        )
    finally:
        db.close()


def section_c() -> None:
    print("\n[C] 忘记密码邮件重置链接")
    db = SessionLocal()
    sent: dict = {}
    orig_ready = auth_router.mail_config.ready
    orig_send = auth_router.mail_service.send
    try:
        user = make_user(
            db,
            "link_user",
            email="link@example.test",
            email_verified=True,
        )
        db.commit()
        uid = user.id
        auth_router.mail_config.ready = lambda *a, **k: True

        def fake_send(to, subject, html, text=None, **kw):
            sent.update({"to": to, "subject": subject, "html": html, "text": text})
            return {"ok": True}

        auth_router.mail_service.send = fake_send
        req = make_request("POST", "/api/auth/forgot/link")
        out = auth_router.forgot_by_link(
            ForgotCheckIn(account="link_user", email="link@example.test"), req, db
        )
        check("返回发送成功", out.get("sent") is True and out.get("expiresIn") == 900, out)
        check("邮件发给绑定邮箱", sent.get("to") == "link@example.test")
        body = sent.get("text") or ""
        check("邮件正文含重置链接", "#reset?token=" in body, body[:80])
        match = re.search(r"#reset\?token=([^\s]+)", body)
        token = unquote(match.group(1)) if match else ""
        check("令牌可验签且绑定当前密码", security.verify_reset(token, user.password_hash) == uid)

        ok, detail = expect_http(
            lambda: auth_router.forgot_by_link(
                ForgotCheckIn(account="link_user", email="link@example.test"), req, db
            ),
            429,
        )
        check("60 秒内重复发链接被限流", ok, detail)

        reset_req = make_request("POST", "/api/auth/reset")
        auth_router.reset_password(
            ResetPasswordIn(token=token, password="NewPass12345"), reset_req, db
        )
        db.expire_all()
        fresh = db.get(User, uid)
        check("通过链接令牌改密成功", bool(fresh and security.verify_password("NewPass12345", fresh.password_hash)))
        check("旧令牌改密后立即失效", security.verify_reset(token, fresh.password_hash) is None)
    finally:
        auth_router.mail_config.ready = orig_ready
        auth_router.mail_service.send = orig_send
        db.close()


def section_d() -> None:
    print("\n[D] WebDAV 写锁与 sync-collection")
    db = SessionLocal()
    try:
        user = make_user(db, "dav_user")
        folder = ns.create_folder(db, user, None, "sync")
        file_node = make_file(db, user, "a.txt", 32, parent_id=folder.id)
        db.commit()
        uid = user.id
        path = ["sync", "a.txt"]

        token = ds.acquire_lock(uid, path, token_hint="", depth="0")
        check("取得写锁令牌", token.startswith("opaquelocktoken:"), token)
        try:
            ds.acquire_lock(uid, path, token_hint="", depth="0")
            check("无令牌重复 LOCK 被拒", False)
        except ds.LockedError:
            check("无令牌重复 LOCK 被拒", True)
        check("带 If 令牌可续租", ds.acquire_lock(uid, path, token_hint=f"<{token}>") == token)
        blocked, _detail = expect_http(lambda: ds.assert_unlocked(uid, path, []), 423)
        check("未带令牌写入被 423 拦截", blocked)
        ds.assert_unlocked(uid, path, [f"<{token}>"])
        check("带正确令牌放行写入", True)
        check("错误令牌不能解锁", ds.release_lock(uid, path, "opaquelocktoken:wrong") is False)
        check("正确令牌解锁成功", ds.release_lock(uid, path, token) is True)

        xml = ds.sync_collection(db, uid, folder, ["sync"], None, None, "/dav")
        check("完整同步含子文件", "a.txt" in xml and "<D:sync-token>" in xml)
        m = re.search(r"<D:sync-token>([^<]+)</D:sync-token>", xml)
        token_text = m.group(1) if m else ""
        since = ds.parse_sync_token(token_text, uid)
        check("同步令牌可解析", since is not None)
        bad_user, _ = expect_http(lambda: ds.parse_sync_token(token_text, uid + 999), 403)
        check("令牌绑定用户不可跨账号使用", bad_user)
        bad_fmt, _ = expect_http(lambda: ds.parse_sync_token("garbage", uid), 403)
        check("伪造令牌返回 403", bad_fmt)

        file_node.name = "b.txt"
        file_node.updated_at = utcnow()
        db.commit()
        db.expire_all()
        file_node = db.get(Node, file_node.id)
        xml_changed = ds.sync_collection(db, uid, folder, ["sync"], since, None, "/dav")
        check("增量同步包含重命名后的新路径", "b.txt" in xml_changed, xml_changed[:120])
        m2 = re.search(r"<D:sync-token>([^<]+)</D:sync-token>", xml_changed)
        since2 = ds.parse_sync_token(m2.group(1), uid) if m2 else since

        ns.soft_delete(db, user, file_node)
        db.commit()
        xml_deleted = ds.sync_collection(db, uid, folder, ["sync"], since2, None, "/dav")
        check("软删除在增量里报 404", "404 Not Found" in xml_deleted and "b.txt" in xml_deleted, xml_deleted[:160])

        # 永久 purge 后没有 Node 行，靠 dav_tombstones 墓碑在增量里继续报 404
        victim = make_file(db, user, "gone.txt", 12, parent_id=folder.id)
        db.commit()
        m_full = re.search(
            r"<D:sync-token>([^<]+)</D:sync-token>",
            ds.sync_collection(db, uid, folder, ["sync"], None, None, "/dav"),
        )
        since_purge = ds.parse_sync_token(m_full.group(1), uid) if m_full else since2
        ns.purge_node(db, user, victim)
        db.commit()
        xml_purged = ds.sync_collection(db, uid, folder, ["sync"], since_purge, None, "/dav")
        check(
            "永久删除由 tombstone 在增量里报 404",
            "404 Not Found" in xml_purged and "gone.txt" in xml_purged,
            xml_purged[:200],
        )

        # REPORT 路由解析 sync-collection（含空令牌完整同步与伪造令牌 403）
        body = (
            b'<?xml version="1.0"?><D:sync-collection xmlns:D="DAV:">'
            b"<D:sync-token/><D:sync-level>infinite</D:sync-level><D:prop><D:getetag/></D:prop>"
            b"</D:sync-collection>"
        )
        req = make_request("REPORT", "/dav/sync", body=body)
        resp = asyncio.run(dav_router._report(req, db, user, ["sync"]))
        check(
            "REPORT 完整同步返回 207 + sync-token",
            resp.status_code == 207 and b"sync-token" in resp.body,
            resp.status_code,
        )
        bad_body = (
            b'<?xml version="1.0"?><D:sync-collection xmlns:D="DAV:">'
            b"<D:sync-token>bogus</D:sync-token></D:sync-collection>"
        )
        ok, _ = expect_http(
            lambda: asyncio.run(
                dav_router._report(make_request("REPORT", "/dav/sync", body=bad_body), db, user, ["sync"])
            ),
            403,
        )
        check("REPORT 伪造 sync-token 返回 403", ok)
    finally:
        db.close()


def section_e() -> None:
    print("\n[E] 分页与聊天检索")
    db = SessionLocal()
    try:
        owner = make_user(db, "page_owner")
        for i in range(12):
            make_file(db, owner, f"f{i:02d}.txt", 4)
        db.commit()
        total = ns.count_children(db, owner.id, None)
        check("目录总数 12", total == 12, total)
        first = ns.list_children(db, owner.id, None, limit=5, offset=0)
        last = ns.list_children(db, owner.id, None, limit=5, offset=10)
        check("第一页 5 条", len(first) == 5, len(first))
        check("尾页 2 条", len(last) == 2, len(last))

        alice = make_user(db, "chat_alice")
        bob = make_user(db, "chat_bob")
        add_friends(db, alice, bob)
        conv = cs.get_or_create_direct(db, alice, bob.id)
        for i in range(5):
            cs.send_message(db, alice, conv.id, body=f"hello unique{i}")
        cs.send_message(db, alice, conv.id, body="alpha beta")
        cs.send_message(db, bob, conv.id, body="alpha only")
        db.commit()

        found = cs.search_messages(db, alice, conv.id, "alpha")
        check("关键词搜到 2 条", len(found["items"]) == 2, len(found["items"]))
        found2 = cs.search_messages(db, alice, conv.id, "alpha beta")
        check("多关键词按 AND 匹配", len(found2["items"]) == 1 and "alpha beta" in found2["items"][0]["body"])
        page1 = cs.search_messages(db, alice, conv.id, "hello", limit=2)
        check("检索分页 hasMore", page1["hasMore"] is True and len(page1["items"]) == 2)
        page2 = cs.search_messages(
            db, alice, conv.id, "hello", limit=2, before_id=page1["nextBefore"]
        )
        check("检索翻页无重复", len(page2["items"]) == 2 and page2["items"][0]["id"] < page1["items"][0]["id"])

        member = db.scalar(
            select(ChatMember).where(
                ChatMember.conversation_id == conv.id, ChatMember.user_id == alice.id
            )
        )
        last_id = db.scalar(select(ChatMessage.id).where(ChatMessage.conversation_id == conv.id).order_by(ChatMessage.id.desc()).limit(1))
        member.cleared_id = int(last_id or 0)
        db.commit()
        cleared = cs.search_messages(db, alice, conv.id, "hello")
        check("清空边界之前不可检索", len(cleared["items"]) == 0, len(cleared["items"]))
    finally:
        db.close()


def section_f() -> None:
    print("\n[F] 回收站过期清理（批量预取）")
    db = SessionLocal()
    try:
        user = make_user(db, "gc_user")
        nodes = [make_file(db, user, f"old{i}.txt", 8) for i in range(3)]
        db.commit()
        node_ids = [n.id for n in nodes]
        ns.soft_delete(db, user, nodes[0])
        ns.soft_delete(db, user, nodes[1])
        ns.soft_delete(db, user, nodes[2])
        db.commit()
        old = utcnow() - timedelta(days=10)
        for n in nodes:
            row = db.get(Node, n.id)
            row.deleted_at = old
            row.updated_at = old
        db.commit()
        removed = ns.purge_expired(db, 7)
        db.commit()
        db.expire_all()
        left = list(db.scalars(select(Node.id).where(Node.id.in_(node_ids))).all())
        fresh = db.get(User, user.id)
        check("过期回收站节点全部清理", removed >= 3 and not left, f"removed={removed} left={left}")
        check("清理后配额归零", fresh is not None and int(fresh.used_bytes or 0) == 0, fresh.used_bytes if fresh else None)
    finally:
        db.close()


def section_g() -> None:
    print("\n[G] 文件历史版本（覆盖快照 / 恢复 / 引用计数 / 彻底删除释放）")
    db = SessionLocal()
    try:
        user = make_user(db, "ver_user")
        sha1 = make_blob_record(db, b"version-one-content", 19)
        node = ns.create_file(db, user, None, "doc.txt", sha1, 19, "text/plain")
        db.commit()
        sha2 = hashlib.sha256(b"version-two-content-longer").hexdigest()
        ds.make_file(db, user, None, node.name, sha2, 25, "text/plain", replace=node)
        db.commit()
        db.expire_all()
        node = db.get(Node, node.id)
        versions = list(
            db.scalars(
                select(NodeVersion)
                .where(NodeVersion.node_id == node.id)
                .order_by(NodeVersion.id.desc())
            ).all()
        )
        check("覆盖写生成旧内容版本", len(versions) == 1 and versions[0].sha256 == sha1, len(versions))
        check(
            "覆盖后新旧 blob 引用计数正确",
            db.get(Blob, sha1).ref_count == 1 and db.get(Blob, sha2).ref_count == 1,
            (db.get(Blob, sha1).ref_count, db.get(Blob, sha2).ref_count),
        )

        ns.restore_version(db, user, node, versions[0])
        db.commit()
        db.expire_all()
        node = db.get(Node, node.id)
        versions = list(
            db.scalars(
                select(NodeVersion).where(NodeVersion.node_id == node.id).order_by(NodeVersion.id)
            ).all()
        )
        check("恢复历史版本回到旧内容", node.blob_sha256 == sha1 and node.size == 19)
        check("恢复前当前内容也保留成版本", len(versions) == 2)
        check(
            "恢复后引用计数仍与节点/版本一致",
            db.get(Blob, sha1).ref_count == 2 and db.get(Blob, sha2).ref_count == 1,
            (db.get(Blob, sha1).ref_count, db.get(Blob, sha2).ref_count),
        )

        node_id = node.id
        ns.purge_node(db, user, db.get(Node, node_id))
        db.commit()
        db.expire_all()
        check("彻底删除后版本记录清空", db.get(Node, node_id) is None and db.scalar(select(NodeVersion.id).where(NodeVersion.node_id == node_id)) is None)
        check("删除后两个 blob 引用归零并删除", db.get(Blob, sha1) is None and db.get(Blob, sha2) is None)
    finally:
        db.close()


def section_h() -> None:
    print("\n[H] 协作共享文件夹（邀请 / 只读与读写 / 越权 / 上传下载）")
    db = SessionLocal()
    try:
        owner = make_user(db, "collab_owner")
        guest = make_user(db, "collab_guest")
        outsider = make_user(db, "collab_other")
        root = ns.create_folder(db, owner, None, "shared-root")
        make_file(db, owner, "inside.txt", 6, parent_id=root.id)
        db.commit()
        req = make_request("POST", "/api/collab/%d/members" % root.id)
        ok, _ = expect_http(
            lambda: collab_router.invite_member(
                root.id, CollabInviteIn(username="collab_guest", permission="read"), req, db, outsider
            ),
            403,
        )
        check("非所有者不能邀请成员", ok)
        member = collab_router.invite_member(
            root.id, CollabInviteIn(username="collab_guest", permission="read"), req, db, owner
        )
        db.commit()
        check("所有者邀请只读成员成功", member["member"]["permission"] == "read", member)
        found = collab_router.list_collab_folders(db, guest)
        check("被邀请者能看到协作文件夹", any(f["folderId"] == root.id for f in found["incoming"]), found)
        listing = collab_router.list_nodes(root.id, db, guest, parentId=None, sort="name", order="asc", limit=50, offset=0)
        check("只读成员可浏览目录", listing["folder"]["canWrite"] is False and any(i["name"] == "inside.txt" for i in listing["items"]))
        ok, _ = expect_http(
            lambda: collab_router.create_folder(
                root.id, FolderIn(parentId=None, name="denied"), req, db, guest
            ),
            403,
        )
        check("只读成员不能新建目录", ok)
        ok, _ = expect_http(
            lambda: collab_router.list_nodes(root.id, db, outsider, parentId=None, sort="name", order="asc", limit=50, offset=0),
            403,
        )
        check("未授权用户不能浏览", ok)

        # 升级为读写并创建目录 + 上传文件
        collab_router.invite_member(
            root.id, CollabInviteIn(username="collab_guest", permission="write"), req, db, owner
        )
        db.commit()
        folder_out = collab_router.create_folder(
            root.id, FolderIn(parentId=None, name="team"), req, db, guest
        )
        db.commit()
        check("读写成员可新建目录", folder_out["node"]["name"] == "team", folder_out)
        upload_req = make_request(
            "POST",
            f"/api/collab/{root.id}/nodes/upload",
            body=b"hello collab",
            headers={"content-length": str(len(b"hello collab"))},
        )
        up = asyncio.run(
            collab_router.upload_node(
                root.id, upload_req, db, guest, name="up.txt", parentId=folder_out["node"]["id"]
            )
        )
        check("读写成员可上传文件到所有者目录", up["node"]["name"] == "up.txt" and up["node"]["size"] == 12, up)
        db.expire_all()
        owner_row = db.get(User, owner.id)
        check("上传后所有者配额重算可见", int(owner_row.used_bytes or 0) >= 12, owner_row.used_bytes)

        dl = collab_router.download_node(root.id, up["node"]["id"], make_request("GET"), db, guest)
        check("协作下载返回文件流", getattr(dl, "status_code", 0) == 200)
        # 移除成员后立即失去权限
        collab_router.remove_member(root.id, guest.id, req, db, owner)
        db.commit()
        ok, _ = expect_http(
            lambda: collab_router.list_nodes(root.id, db, guest, parentId=None, sort="name", order="asc", limit=50, offset=0),
            403,
        )
        check("移除成员后权限立即失效", ok)

        # 单文件粒度权限 / 版本 diff / 实时协作锁
        reader = make_user(db, "collab_reader")
        c1 = b"line one\nold line\n"
        c2 = b"line one\nnew line\n"
        sha1, size1 = make_blob_file(db, c1)
        fnode = ns.create_file(db, owner, None, "note.txt", sha1, size1, "text/plain")
        db.commit()
        fid = fnode.id
        sha2, size2 = make_blob_file(db, c2)
        ds.make_file(db, owner, None, "note.txt", sha2, size2, "text/plain", replace=db.get(Node, fid))
        db.commit()
        db.expire_all()
        ver = db.scalar(select(NodeVersion).where(NodeVersion.node_id == fid).limit(1))
        check("覆盖写生成文件历史版本", ver is not None, ver.id if ver else None)

        granted = collab_router.grant_node_permission(
            fid, CollabInviteIn(username="collab_reader", permission="read"), req, db, owner
        )
        db.commit()
        check("单文件只读授权成功", granted["member"]["permission"] == "read", granted)
        files_view = collab_router.list_collab_files(db, reader)
        check("收到单文件协作邀请可见", any(f["nodeId"] == fid for f in files_view["incoming"]))
        dl_single = collab_router.download_shared_file(fid, make_request("GET"), db, reader)
        check("单文件授权可下载", getattr(dl_single, "status_code", 0) == 200)
        diff = collab_router.diff_shared_versions(
            fid, db, reader, from_version=str(ver.id) if ver else "current", to_version="current"
        )
        check(
            "版本 diff 返回增减行",
            "-old line" in diff["unified"] and "+new line" in diff["unified"] and diff["added"] >= 1 and diff["removed"] >= 1,
            diff.get("unified", "")[:120],
        )
        ok, _ = expect_http(
            lambda: collab_router.acquire_shared_lock(fid, req, db, reader), 403
        )
        check("只读授权不能加编辑锁", ok)
        collab_router.grant_node_permission(
            fid, CollabInviteIn(username="collab_reader", permission="write"), req, db, owner
        )
        db.commit()
        lock = collab_router.acquire_shared_lock(fid, req, db, reader)
        check("读写授权者可获取协作锁", bool(lock.get("token")), lock)
        ok, detail = expect_http(
            lambda: collab_router.acquire_shared_lock(fid, req, db, owner), 423
        )
        check("锁被他人持有时返回 423", ok, detail)
        status = collab_router.shared_lock_status(fid, db, owner)
        check("锁状态显示被占用", status["locked"] is True and status["mine"] is False, status)
        rel = collab_router.release_shared_lock(
            fid, req, db, reader, token=str(lock.get("token"))
        )
        check("持锁者可释放协作锁", rel["released"] is True)
        collab_router.revoke_node_permission(fid, reader.id, req, db, owner)
        db.commit()
        ok, _ = expect_http(
            lambda: collab_router.download_shared_file(fid, make_request("GET"), db, reader),
            403,
        )
        check("撤销单文件授权后立即失效", ok)
    finally:
        db.close()


def section_i() -> None:
    print("\n[I] 容灾镜像/回迁的唯一约束冲突")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session as OrmSession

    from app import db_failover
    from app.db import Base
    from app.models import Friendship, User

    src = create_engine(f"sqlite:///{(TMP / 'mirror_src.db').as_posix()}", future=True)
    dst = create_engine(f"sqlite:///{(TMP / 'mirror_dst.db').as_posix()}", future=True)
    dst_ro = create_engine(f"sqlite:///{(TMP / 'mirror_dst2.db').as_posix()}", future=True)
    for eng in (src, dst, dst_ro):
        Base.metadata.create_all(eng)

    now = utcnow()
    with OrmSession(src) as db:
        db.add_all(
            [
                User(id=1, username="mirror_a", password_hash="h", created_at=now),
                User(id=2, username="mirror_b", password_hash="h", created_at=now),
                Friendship(
                    id=10,
                    requester_id=1,
                    addressee_id=2,
                    status="accepted",
                    message="",
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        db.commit()
    # 目标库已有同样自然键（requester_id,addressee_id）但主键不同的旧行
    for target in (dst, dst_ro):
        with OrmSession(target) as db:
            db.add_all(
                [
                    User(id=1, username="mirror_a", password_hash="h", created_at=now),
                    User(id=2, username="mirror_b", password_hash="h", created_at=now),
                    Friendship(
                        id=5,
                        requester_id=1,
                        addressee_id=2,
                        status="accepted",
                        message="",
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )
            db.commit()

    # 主库 → 次库：主库为准，删除冲突旧行后写入源行，不抛 UNIQUE 错误
    try:
        db_failover.mirror_data(src, dst)
        ok = True
        err = ""
    except Exception as exc:  # noqa: BLE001
        ok = False
        err = repr(exc)
    with OrmSession(dst) as db:
        rows = list(db.query(Friendship).all())
    check(
        "镜像遇到自然键冲突可自动替换旧行",
        ok and len(rows) == 1 and rows[0].id == 10 and rows[0].requester_id == 1,
        f"{err} rows={[(r.id, r.requester_id, r.addressee_id) for r in rows]}",
    )

    # 回迁且不可信副本（insert_only）：保留目标已有行，不覆盖也不报错
    try:
        db_failover.promote_data(src, dst_ro, insert_only=True)
        ok2 = True
        err2 = ""
    except Exception as exc:  # noqa: BLE001
        ok2 = False
        err2 = repr(exc)
    with OrmSession(dst_ro) as db:
        rows2 = list(db.query(Friendship).all())
    check(
        "insert_only 遇到冲突跳过而不是覆盖目标",
        ok2 and len(rows2) == 1 and rows2[0].id == 5,
        f"{err2} rows={[(r.id, r.requester_id, r.addressee_id) for r in rows2]}",
    )
    src.dispose()
    dst.dispose()
    dst_ro.dispose()


def main() -> int:
    ensure_schema(engine_from_db())
    section_a()
    section_b()
    section_c()
    section_d()
    section_e()
    section_f()
    section_g()
    section_h()
    section_i()
    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


def engine_from_db():
    # 延迟取 db.engine，避免顶部导入时配置尚未被测试环境替换
    from app.db import engine

    return engine


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(code)
