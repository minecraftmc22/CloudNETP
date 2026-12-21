# -*- coding: utf-8 -*-
"""0.6.80 安全审计批次回归（全部跑在临时 SQLite 上，不碰真实库）。

  A. 聊天文件下载/转发拦截快传暂存节点（SQLite 主键复用场景）
  B. 分享文本预览不被 Range 冒充续传绕过下载次数
  C. WebDAV PUT 配额计入直传预留/未完成会话；上传父目录被删不留无 Blob 行的物理孤儿
  D. 群文件 commit 原子复查配额，并发超限被 413 拦住
  E. 旧申诉批准不会清掉之后的新封禁
  F. OAuth 未验证邮箱也不能建出重复邮箱账号；入群 last_read_id 不把历史算未读
  G. 目录深度限制覆盖复制/转存/DAV 复制
  H. 被封禁用户分享页头像 404；重新分享保住 3650 天内长时长
  I. 分享提取码/取件码/举报限流原子化；AI 记忆/取色有 1 秒冷却
  J. 清空聊天记录后引用原文不回流；save_chunk 首片计数正确
  K. 非 ASCII 签名 token 不 500；Unicode isdigit 不 500
  L. 自助注销清理对方待接收快传暂存副本

    ./.venv/Scripts/python.exe scripts/audit_fix_080_smoke.py
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit080-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'audit.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit080-smoke-secret",
)
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from fastapi.responses import Response  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import account_service, admin_service  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app import (  # noqa: E402
    ai_defaults,
    ai_memory,
    ban_service,
    chat_service as cs,
    dav_auth,
    dav_service as ds,
    group_service as gs,
    node_service as ns,
    oauth_service,
    quick_service as qs,
    security,
    settings_store,
    share_service as ss,
    storage,
    upload_reserve,
    upload_service as us,
)
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import (  # noqa: E402
    BanAppeal,
    Blob,
    ChatBlock,
    ChatConversation,
    ChatMember,
    ChatMessage,
    Friendship,
    GroupFile,
    Node,
    QuickTransfer,
    Share,
    ShareReport,
    User,
    UserSetting,
    utcnow,
)
from app.routers import ai as ai_router  # noqa: E402
from app.routers import chat as chat_router  # noqa: E402
from app.routers import dav as dav_router  # noqa: E402
from app.routers import nodes as nodes_router  # noqa: E402
from app.routers import oauth as oauth_router  # noqa: E402
from app.routers import shares as shares_router  # noqa: E402
from app.schemas import AiAccentIn, AiChatIn, AiMessageIn  # noqa: E402
from app.security import hash_password, sign_ban_ticket, sign_pending, sign_reset, sign_resource  # noqa: E402

PASS = FAIL = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def make_request(
    method: str = "GET",
    path: str = "/",
    headers: dict | None = None,
    client: str = "9.9.9.9",
    chunks: list[bytes] | None = None,
    query: str = "",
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
        "query_string": query.encode(),
        "headers": hdrs,
        "client": (client, 12345),
        "server": ("testserver", 80),
        "root_path": "",
    }
    if chunks is not None:
        state = {"i": 0}

        async def receive():
            i = state["i"]
            if i >= len(chunks):
                return {"type": "http.disconnect"}
            state["i"] = i + 1
            return {"type": "http.request", "body": chunks[i], "more_body": i + 1 < len(chunks)}

        return Request(scope, receive)
    return Request(scope)


def expect_http(fn, status: int):
    try:
        fn()
    except HTTPException as exc:
        return exc.status_code == status, exc.status_code, exc.detail
    return False, None, None


def make_user(db, name: str, **kw) -> User:
    row = User(
        username=name,
        display_name=name,
        password_hash=hash_password("Passw0rd!2024"),
        quota_bytes=kw.pop("quota_bytes", 10 * 1024 * 1024),
        created_at=utcnow(),
        **kw,
    )
    db.add(row)
    db.flush()
    return row


def make_file(db, user: User, name: str, size: int = 10, parent_id: int | None = None) -> Node:
    blob = make_blob_record(db, b"x" * max(1, min(size, 1024)), size)
    return ns.create_file(db, user, parent_id, name, blob, size, "text/plain")


def make_blob_record(db, content: bytes, logical_size: int | None = None) -> str:
    sha = hashlib.sha256(content).hexdigest()
    if db.get(Blob, sha) is None:
        db.add(Blob(sha256=sha, size=logical_size or len(content), ref_count=0))
        db.flush()
    return sha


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
    print("\n[A] 聊天文件下载/转发拦截快传暂存节点")
    db = SessionLocal()
    try:
        a = make_user(db, "aa_sender")
        b = make_user(db, "aa_member")
        c = make_user(db, "aa_other")
        add_friends(db, a, b)
        add_friends(db, a, c)
        qs.accept_terms(db, c)
        qs.accept_terms(db, a)
        conv = cs.get_or_create_direct(db, a, b.id)
        # C 的源文件先建（node id 较低），A 的文件最后建（id 最大，删掉后 SQLite 会复用这个 id）
        c_src = make_file(db, c, "secret.txt", 20)
        a_file = make_file(db, a, "old.txt", 10)
        target_id = a_file.id
        msg = cs.send_message(db, a, conv.id, kind="file", payload={"nodeIds": [a_file.id]})
        db.commit()
        ns.purge_node(db, a, a_file)
        db.commit()
        qt = qs.send_files(db, c, [c_src], to_username="aa_sender", message="")
        db.commit()
        staged = qs._send_staging(db, qt)
        reused = staged[0] if staged else None
        check("SQLite 复用旧节点 id 生成待接收暂存节点", reused is not None and reused.id == target_id, f"old={target_id} new={getattr(reused,'id',None)}")
        if reused is not None:
            ok, status, detail = expect_http(
                lambda: chat_router.message_file(
                    msg.id, 0, make_request(), db, b
                ),
                404,
            )
            check("旧消息下载接口拒绝 quick_owned 暂存节点", ok, f"{status} {detail}")
            target = cs.get_or_create_direct(db, a, c.id)
            ok, status, detail = expect_http(
                lambda: cs.forward(db, a, msg.id, [target.id]), 400
            )
            check("单条转发拒绝 quick_owned 暂存节点", ok, f"{status} {detail}")
            ok, status, detail = expect_http(
                lambda: cs.forward_messages(db, a, [msg.id], [target.id], merge=False), 400
            )
            check("批量转发拒绝 quick_owned 暂存节点", ok, f"{status} {detail}")
    finally:
        db.close()


def section_b() -> None:
    print("\n[B] 分享文本预览 Range 续传绕过")
    db = SessionLocal()
    try:
        owner = make_user(db, "bb_share", quota_bytes=200 * 1024 * 1024)
        raw = (b"a" * 1000 + b"\n") * 2000  # 2,002,000 bytes 文本
        sha = hashlib.sha256(raw).hexdigest()
        path = storage.blob_path(sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        db.add(Blob(sha256=sha, size=len(raw), ref_count=1))
        db.flush()
        node = Node(
            user_id=owner.id,
            parent_id=None,
            type="file",
            name="big.txt",
            blob_sha256=sha,
            size=len(raw),
            mime="text/plain",
            created_at=utcnow(),
        )
        db.add(node)
        db.flush()
        share = ss.create_share(db, owner, node, days=7, max_downloads=1)
        db.commit()
        resp1 = Response()
        payload1 = shares_router.public_text(
            share.token, make_request(), resp1, db, code=None, node_id=None, max_bytes=1024
        )
        db.refresh(share)
        cookie = ""
        sc = resp1.headers.get("set-cookie", "")
        if sc:
            cookie = sc.split(";")[0]
        check("文本预览首次计次 1/1", share.download_count == 1 and len(payload1.get("content", "")) == 1024, f"count={share.download_count} len={len(payload1.get('content',''))}")
        ok, status, detail = expect_http(
            lambda: shares_router.public_text(
                share.token,
                make_request(headers={"cookie": cookie, "range": "bytes=1-1024"}),
                Response(),
                db,
                code=None,
                node_id=None,
                max_bytes=1000000,
            ),
            410,
        )
        check("带 Range+续传票据再取 /text 被计次上限拦住（410）", ok, f"cookie={bool(cookie)} {status} {detail}")
        db.refresh(share)
        check("失败请求没有把下载次数继续算超", share.download_count == 1, str(share.download_count))
    finally:
        db.close()


def section_c() -> None:
    print("\n[C] WebDAV 配额 / 上传孤儿 blob / WebDAV 协议")
    db = SessionLocal()
    try:
        # --- WebDAV PUT 计入直接上传预留 ---
        du = make_user(db, "cc_dav", quota_bytes=1_000_000)
        db.commit()
        token, allowed = upload_reserve.reserve(db, du, 600_000)
        check("先占一笔 600KB 直传预留", bool(token) and allowed == 600_000, f"{token} {allowed}")
        body = b"x" * 600_000

        async def run_put():
            req = make_request(
                "PUT",
                "/dav/file.bin",
                headers={"content-length": str(len(body)), "content-type": "text/plain"},
                chunks=[body],
            )
            return await dav_router._put(req, db, du, ["file.bin"])

        ok, status, detail = expect_http(lambda: asyncio.run(run_put()), 507)
        check("WebDAV PUT 看不到剩余配额被 507 拦住", ok, f"{status} {detail}")
        upload_reserve.release(db, token)
        db.expire_all()

        # --- 分片 complete 在父目录被删后不落物理孤儿 blob ---
        u = make_user(db, "cc_upload", quota_bytes=20 * 1024 * 1024)
        db.commit()
        folder = ns.create_folder(db, u, None, "toBeDeleted")
        db.commit()
        content = b"z" * 307_200
        init = us.init_upload(
            db, u, name="orphan.bin", size=len(content), parent_id=folder.id,
            sha256=None, mime="application/octet-stream", chunk_size=307_200,
        )
        db.commit()
        chunk_resp = us.save_chunk(db, u.id, init["sessionId"], 0, content)
        check("首次上传分片 uploadedCount 不在少 1", chunk_resp["uploadedCount"] == 1, str(chunk_resp))
        db.commit()
        ns.soft_delete(db, u, folder)
        db.commit()
        ok, status, detail = expect_http(
            lambda: us.complete_upload(db, u, init["sessionId"]), 404
        )
        real_sha = hashlib.sha256(content).hexdigest()
        check("complete 时父目录已删返回 404", ok, f"{status} {detail}")
        check(
            "complete 失败后不留下无 Blob 行的物理 blob",
            not storage.blob_path(real_sha).exists() and db.get(Blob, real_sha) is None,
        )

        # --- 直传 upload 在流式期间父目录被删 ---
        u2 = make_user(db, "cc_direct", quota_bytes=20 * 1024 * 1024)
        db.commit()
        folder2 = ns.create_folder(db, u2, None, "directParent")
        db.commit()
        chunks = [b"a" * 128, b"b" * 128]
        deleted = {"done": False}

        async def receive():
            if not chunks and not deleted["done"]:
                return {"type": "http.disconnect"}
            if chunks:
                part = chunks.pop(0)
                if not chunks and not deleted["done"]:
                    deleted["done"] = True
                    # 模拟流式上传期间另一请求删掉了父目录
                    row = db.get(Node, folder2.id)
                    if row is not None:
                        ns.soft_delete(db, u2, row)
                    db.commit()
                return {"type": "http.request", "body": part, "more_body": bool(chunks)}
            return {"type": "http.disconnect"}

        req2 = make_request(
            "PUT",
            "/api/nodes/upload",
            headers={"content-length": "256", "x-file-mime": "application/octet-stream"},
            chunks=[],  # 使用下面自定义 receive 前先构造 Request
        )
        req2._receive = receive  # Starlette Request 内部属性
        direct_sha = hashlib.sha256(b"a" * 128 + b"b" * 128).hexdigest()

        async def run_direct():
            return await nodes_router.upload(req2, db, u2, name="direct.bin", parentId=folder2.id)

        ok, status, detail = expect_http(lambda: asyncio.run(run_direct()), 404)
        check("直传流式期间父目录被删返回 404", ok, f"{status} {detail}")
        db.expire_all()
        check(
            "直传失败后不留下无 Blob 行的物理 blob / 预留",
            not storage.blob_path(direct_sha).exists()
            and db.get(Blob, direct_sha) is None
            and upload_reserve.reserved_bytes(db, u2.id) == 0,
        )

        # --- WebDAV LOCK 根目录下不存在资源 → 200 ---
        lock_req = make_request("LOCK", "/dav/newfile.txt", headers={"content-length": "0"}, chunks=[b""])

        async def run_lock():
            return await dav_router._lock(lock_req, db, u, ["newfile.txt"])

        try:
            lock_resp = asyncio.run(run_lock())
            check("根目录下不存在资源的 LOCK 返回 200", getattr(lock_resp, "status_code", None) == 200, str(getattr(lock_resp, "status_code", None)))
        except HTTPException as exc:
            check("根目录下不存在资源的 LOCK 返回 200", False, f"{exc.status_code} {exc.detail}")

        # --- WebDAV COPY 大小写差异同目标拒绝 ---
        case_dir = ns.create_folder(db, u, None, "CaseDir")
        make_file(db, u, "inside.txt", 4, case_dir.id)
        db.commit()
        copy_req = make_request(
            "COPY",
            "/dav/CaseDir",
            headers={"destination": "http://testserver/dav/casedir", "overwrite": "T"},
        )

        async def run_copy():
            return await dav_router._copy(copy_req, db, u, ["CaseDir"])

        ok, status, detail = expect_http(lambda: asyncio.run(run_copy()), 403)
        roots = [n for n in db.scalars(select(Node).where(Node.user_id == u.id, Node.parent_id.is_(None))).all() if n.name.lower() == "casedir"]
        check("COPY CaseDir → casedir 被 403 拒绝且不产生重名节点", ok and len(roots) == 1, f"{status} roots={len(roots)}")

        # --- split_path 不做二次 unquote ---
        check("split_path 路径单次解码", ds.split_path("p%20q") == ["p%20q"], str(ds.split_path("p%20q")))
        check("Destination 单次解码", ds.split_path("p%2520q", encoded=True) == ["p%20q"], str(ds.split_path("p%2520q", encoded=True)))
        dest_req = make_request("COPY", "/dav/x", headers={"destination": "http://testserver/dav/p%2520q"})
        check("_destination 得到字面名 p%20q", dav_router._destination(dest_req, u, db) == ["p%20q"], str(dav_router._destination(dest_req, u, db)))
    finally:
        db.close()


def section_d() -> None:
    print("\n[D] 群文件配额并发 TOCTOU")
    db = SessionLocal()
    try:
        g1 = make_user(db, "dd_owner")
        g2 = make_user(db, "dd_member")
        add_friends(db, g1, g2)
        db.commit()
        settings_store.set_value(db, "group_file_quota_gb", "1")
        db.commit()
        conv = cs.create_group(db, g1, "quota group", [g2.id])
        db.commit()
        quota = gs.file_quota_bytes(db)
        check("群文件配额设为 1GB", quota == 1024**3, str(quota))
        size = quota * 3 // 5
        first = gs.commit_file(db, conv, g1, "one.bin", "a" * 16, size)
        ok, status, detail = expect_http(
            lambda: gs.commit_file(db, conv, g1, "two.bin", "b" * 16, size), 413
        )
        fresh = db.get(ChatConversation, conv.id)
        rows = db.scalars(select(GroupFile).where(GroupFile.conversation_id == conv.id)).all()
        check("第二个并发大文件 commit 被 413 拦住", ok, f"{status} {detail}")
        check("群 file_bytes 不超配额且只入库一个文件", int(fresh.file_bytes or 0) <= quota and len(rows) == 1, f"{fresh.file_bytes}/{quota} rows={len(rows)}")
        db.rollback()
    finally:
        db.close()


def section_e() -> None:
    print("\n[E] 旧申诉批准不清新封禁")
    db = SessionLocal()
    try:
        u = make_user(db, "ee_appeal")
        ban_service.apply_ban(db, u, reason="old reason", until=None, by_id=1)
        db.flush()
        old_at = u.banned_at
        appeal = BanAppeal(
            user_id=u.id, message="old appeal", status="pending",
            ban_reason="old reason", ban_until=None, created_at=old_at,
        )
        db.add(appeal)
        db.commit()
        # 管理员解封后以新原因重新封禁
        ban_service.clear_ban(db, u)
        db.flush()
        time.sleep(0.01)
        ban_service.apply_ban(db, u, reason="new reason", until=utcnow() + timedelta(days=7), by_id=1)
        db.commit()
        ban_service.review_appeal(db, appeal, u, approve=True, reply="ok", actor_id=1)
        db.commit()
        db.refresh(u)
        check("旧申诉通过后新封禁仍然存在", u.banned is True and u.ban_reason == "new reason", f"banned={u.banned} reason={u.ban_reason}")
        # 同一封禁的申诉通过仍能正常解封
        u2 = make_user(db, "ee_appeal2")
        ban_service.apply_ban(db, u2, reason="same", until=None, by_id=1)
        db.flush()
        ap2 = BanAppeal(
            user_id=u2.id, message="appeal", status="pending",
            ban_reason="same", ban_until=None, created_at=u2.banned_at,
        )
        db.add(ap2)
        db.commit()
        ban_service.review_appeal(db, ap2, u2, approve=True, reply="ok", actor_id=1)
        db.commit()
        db.refresh(u2)
        check("当前封禁与申诉一致时仍正常解封", u2.banned is False)
    finally:
        db.close()


def section_f() -> None:
    print("\n[F] OAuth 邮箱唯一 / 入群 last_read_id")
    db = SessionLocal()
    try:
        victim = make_user(db, "ff_victim", email="shared@example.test", email_verified=True)
        db.commit()
        before = int(db.scalar(select(func.count()).select_from(User).where(func.lower(User.email) == "shared@example.test")) or 0)
        resp = oauth_router._login(
            "google",
            {
                "subject": "g-attacker-1",
                "email": "shared@example.test",
                "emailVerified": False,
                "login": "attacker",
                "name": "Attacker",
            },
            "/",
            make_request(),
            db,
        )
        loc = resp.headers.get("location", "")
        after = int(db.scalar(select(func.count()).select_from(User).where(func.lower(User.email) == "shared@example.test")) or 0)
        check("未验证第三方邮箱与本地邮箱相同时拒绝自动建号", "email_taken" in loc and after == before == 1, f"{loc} {before}->{after}")

        # 入群 last_read_id 初始化到当前最新消息
        g1 = make_user(db, "ff_owner")
        g2 = make_user(db, "ff_member")
        g3 = make_user(db, "ff_joiner")
        add_friends(db, g1, g2)
        add_friends(db, g1, g3)
        db.commit()
        conv = cs.create_group(db, g1, "history group", [g2.id])
        db.commit()
        for i in range(3):
            cs.send_message(db, g1, conv.id, body=f"history-{i}")
        db.commit()
        latest = cs.latest_message_id(db, conv.id)
        res = gs.join(db, g3, conv, via="link")
        db.commit()
        row = db.scalar(select(ChatMember).where(ChatMember.conversation_id == conv.id, ChatMember.user_id == g3.id))
        db.refresh(row)
        unread = cs.unread_map(db, g3).get(conv.id, 0)
        check("入群后 last_read_id 指向入群前最新消息", int(row.last_read_id) == latest and res.get("joined") is True, f"{row.last_read_id} vs {latest}")
        check("新成员未读不包含入群前历史", unread == 0, str(unread))
    finally:
        db.close()


def section_g() -> None:
    print("\n[G] 目录深度限制覆盖复制/转存/DAV 复制")
    db = SessionLocal()
    try:
        u = make_user(db, "gg_depth")
        db.commit()
        # 目标链 63 层（末节点 node_depth=62），源子树高度 3
        parent = None
        for i in range(63):
            parent = ns.create_folder(db, u, parent.id if parent else None, f"t{i}")
        s0 = ns.create_folder(db, u, None, "s0")
        s1 = ns.create_folder(db, u, s0.id, "s1")
        s2 = ns.create_folder(db, u, s1.id, "s2")
        ns.create_file(db, u, s2.id, "leaf.txt", make_blob_record(db, b"leaf"), 4, "text/plain")
        db.commit()
        ok, status, detail = expect_http(
            lambda: ns.copy_subtree(db, u, s0, parent.id), 400
        )
        check("ns.copy_subtree 目标深度+子树高度超限 400", ok, f"{status} {detail}")
        db.rollback()
        ok, status, detail = expect_http(
            lambda: ds.copy_subtree(db, u, s0, parent.id, "s0-copy"), 400
        )
        check("DAV copy_subtree 超限 400", ok, f"{status} {detail}")
        db.rollback()
    finally:
        db.close()


def section_h() -> None:
    print("\n[H] 分享头像封禁 / 重新分享 3650 天")
    db = SessionLocal()
    try:
        banned = make_user(db, "hh_banned", banned=True, ban_reason="x", banned_at=utcnow())
        n = make_file(db, banned, "x.txt", 10)
        shared = ss.create_share(db, banned, n, days=7)
        db.commit()
        ok, status, detail = expect_http(
            lambda: shares_router.public_avatar(shared.token, db), 404
        )
        check("被封禁用户的分享页头像 404", ok, f"{status} {detail}")

        owner = make_user(db, "hh_long")
        n2 = make_file(db, owner, "long.txt", 10)
        share_long = ss.create_share(db, owner, n2, days=3000)
        db.commit()
        fresh, _ = ss.renew(db, owner, share_long)
        db.commit()
        span_days = (fresh.expires_at - fresh.created_at).total_seconds() / 86400 if fresh.expires_at and fresh.created_at else 0
        check("重新分享保留 3000 天（不再截成 365）", span_days > 2900, f"{span_days:.1f}")
    finally:
        db.close()


def section_i() -> None:
    print("\n[I] 限流原子化 / AI 冷却")
    # 分享提取码并发预占
    fake_share = type("S", (), {"id": 99991, "token": "tok" + "x" * 40, "extract_code": "hash"})()
    ss._unlock_failures.pop("9.9.9.91|99991", None)
    orig_verify = ss.verify_password
    results: list[str] = []

    def slow_false(pw, stored):
        time.sleep(0.05)
        return False

    ss.verify_password = slow_false
    try:
        barrier = threading.Barrier(20)

        def guess():
            req = make_request(client="9.9.9.91")
            barrier.wait(timeout=5)
            try:
                ss.check_access(req, fake_share, "wrong")
                results.append("ok")
            except HTTPException as exc:
                results.append(str(exc.status_code))

        threads = [threading.Thread(target=guess) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
    finally:
        ss.verify_password = orig_verify
    check("并发 20 次错误提取码最多 8 次进入验码", results.count("401") <= 8 and results.count("429") >= 12, str(sorted(results)))
    ss._unlock_failures.pop("9.9.9.91|99991", None)

    # 举报限流原子记录
    ss._report_failures.pop("9.9.9.92|rtok", None)
    ss._report_global.clear()
    rep_results: list[str] = []

    def report_call():
        try:
            ss.report_guard("9.9.9.92", "rtok")
            rep_results.append("ok")
        except HTTPException as exc:
            rep_results.append(str(exc.status_code))

    threads = [threading.Thread(target=report_call) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    check("并发 10 次举报只有 1 次通过限流", rep_results.count("ok") == 1 and rep_results.count("429") == 9, str(rep_results))

    # 取件码限流：inflight 也计入上限
    qs._pickup_tries.pop("9.9.9.93", None)
    qs._pickup_inflight.pop("9.9.9.93", None)
    passed_guards = 0
    blocked = 0
    for _ in range(20):
        try:
            qs.pickup_guard("9.9.9.93")
            passed_guards += 1
        except HTTPException:
            blocked += 1
    check("未结算的取件码尝试计入并发上限（最多 12）", passed_guards == qs._PICKUP_LIMIT and blocked == 8, f"{passed_guards}/{blocked}")
    for _ in range(passed_guards):
        qs.pickup_hit("9.9.9.93")

    # AI 记忆生成 / 取色冷却
    db = SessionLocal()
    try:
        u = make_user(db, "ii_ai")
        db.commit()
        orig = {
            "enabled": ai_defaults.ai_enabled,
            "effective": ai_router.ai.effective_config,
            "load": ai_router.ai.load_config,
            "generate": ai_memory.generate_from_messages,
            "norm": ai_router.ai.normalize_accent_image,
            "accent": ai_router.ai.suggest_accent,
        }
        ai_defaults.ai_enabled = lambda: True
        cfg = {"baseUrl": "https://example.com/v1", "key": "k", "model": "m"}
        ai_router.ai.effective_config = lambda db, uid: (cfg, "default")
        ai_router.ai.load_config = lambda db, uid: {"memory": True}
        ai_memory.generate_from_messages = lambda *a, **k: ([], 1)
        ai_router.ai.normalize_accent_image = lambda s: s
        ai_router.ai.suggest_accent = lambda *a, **k: {"mode": "solid", "colors": ["#ffffff"]}
        ai_router._cooldown.clear()
        try:
            payload = AiChatIn(messages=[AiMessageIn(role="user", content="hello")])
            r1 = ai_router.generate_memories(payload, make_request("POST"), db, u)
            ok, status, detail = expect_http(
                lambda: ai_router.generate_memories(payload, make_request("POST"), db, u), 429
            )
            check("memories/generate 连续调用有 1 秒冷却", r1.get("added") == 1 and ok, f"{status} {detail}")
            ai_router._cooldown.clear()
            apayload = AiAccentIn(mode="solid", image="data:image/png;base64,AAAA")
            ai_router.pick_accent(apayload, make_request("POST"), db, u)
            ok, status, detail = expect_http(
                lambda: ai_router.pick_accent(apayload, make_request("POST"), db, u), 429
            )
            check("ai/accent 连续调用有 1 秒冷却", ok, f"{status} {detail}")
        finally:
            ai_defaults.ai_enabled = orig["enabled"]
            ai_router.ai.effective_config = orig["effective"]
            ai_router.ai.load_config = orig["load"]
            ai_memory.generate_from_messages = orig["generate"]
            ai_router.ai.normalize_accent_image = orig["norm"]
            ai_router.ai.suggest_accent = orig["accent"]
            ai_router._cooldown.clear()
    finally:
        db.close()


def section_j() -> None:
    print("\n[J] 清空聊天记录引用边界")
    db = SessionLocal()
    try:
        owner = make_user(db, "jj_owner")
        alice = make_user(db, "jj_alice")
        bob = make_user(db, "jj_bob")
        add_friends(db, owner, alice)
        add_friends(db, owner, bob)
        db.commit()
        conv = cs.create_group(db, owner, "clear group", [alice.id, bob.id])
        old = cs.send_message(db, alice, conv.id, body="SECRET-BEFORE-CLEAR")
        db.commit()
        # owner 清空聊天记录
        cs.clear_history(db, owner, conv.id)
        db.commit()
        # bob 引用清空前的消息
        quoted = cs.send_message(db, bob, conv.id, body="still talking", reply_to=old.id)
        db.commit()
        data = cs.list_messages(db, owner, conv.id)
        msg = next((m for m in data["items"] if m["id"] == quoted.id), None)
        text = json.dumps(msg or {}, ensure_ascii=False)
        check("清空后引用原消息不再把原文带回", msg is not None and "SECRET-BEFORE-CLEAR" not in text, str(msg.get("reply") if msg else None))
    finally:
        db.close()


def section_k() -> None:
    print("\n[K] 非 ASCII 签名 / Unicode 数字")
    uid = 1
    bad = "é"
    tok = security.create_token(uid, 1)
    check("decode_token 非 ASCII 签名段返回 None", security.decode_token(tok + bad) is None)
    check("verify_resource 非 ASCII 签名返回 False", security.verify_resource("x", 1, f"9999999999.{bad}") is False)
    check("verify_reset 非 ASCII 签名返回 None", security.verify_reset(f"{uid}.9999999999.{bad}", "hash") is None)
    check("verify_ban_ticket 非 ASCII 签名返回 None", security.verify_ban_ticket(f"{uid}.9999999999.x.{bad}") is None)
    check("verify_pending 非 ASCII 签名返回 None", security.verify_pending(f"{uid}.9999999999.n.{bad}", uid, 1) is None)
    check("verify_oauth_state 非 ASCII 签名返回 None", security.verify_oauth_state(f"google.login.1.9999999999.n.bbbb.{bad}") is None)
    nonce = base64.b64encode("²:é".encode()).decode()
    check("dav nonce 非 ASCII 不 500", dav_auth._nonce_ok(nonce) is False)
    check("dav safe_eq 非 ASCII 不 500", dav_auth._safe_eq("é", "x") is False)

    db = SessionLocal()
    try:
        u = make_user(db, "kk_admin", role=1, is_super=True)
        db.commit()
        try:
            res = admin_service.list_users(db, query="²")
            check("admin list_users query=² 不 500", isinstance(res.get("items"), list))
        except Exception as exc:
            check("admin list_users query=² 不 500", False, repr(exc))

        async def call_read_body():
            req = make_request("POST", headers={"content-length": "²"}, chunks=[b""])
            return await security.read_body_limited(req, 10)

        try:
            out = asyncio.run(call_read_body())
            check("read_body_limited 非 ASCII content-length 不 500", out == b"")
        except Exception as exc:
            check("read_body_limited 非 ASCII content-length 不 500", False, repr(exc))
    finally:
        db.close()


def section_l() -> None:
    print("\n[L] 自助注销清理待接收快传暂存")
    db = SessionLocal()
    try:
        sender = make_user(db, "ll_sender", quota_bytes=10 * 1024 * 1024)
        receiver = make_user(db, "ll_receiver", quota_bytes=10 * 1024 * 1024)
        qs.accept_terms(db, sender)
        qs.accept_terms(db, receiver)
        src = make_file(db, sender, "pending.txt", 16)
        sha = src.blob_sha256
        db.commit()
        qt = qs.send_files(db, sender, [src], to_username="ll_receiver", message="")
        db.commit()
        staged = qs._send_staging(db, qt)
        check("自助注销前接收方有暂存副本", len(staged) == 1)
        account_service.purge_account(db, sender)
        db.commit()
        db.expire_all()
        left = db.scalars(
            select(Node).where(Node.user_id == receiver.id, Node.pending_send_id.is_not(None))
        ).all()
        qt_left = db.get(QuickTransfer, qt.id)
        blob = db.get(Blob, sha)
        check(
            "自助注销后不残留待接收暂存节点与 QuickTransfer",
            not left and qt_left is None,
            f"nodes={len(left)} qt={qt_left}",
        )
        check("共享 blob 引用归零/记录清理", blob is None or int(blob.ref_count or 0) == 0, str(getattr(blob, "ref_count", None)))
    finally:
        db.close()


def main() -> int:
    ensure_schema(engine)
    section_a()
    section_b()
    section_c()
    section_d()
    section_e()
    section_f()
    section_g()
    section_h()
    section_i()
    section_j()
    section_k()
    section_l()
    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        import shutil

        shutil.rmtree(TMP, ignore_errors=True)
    raise SystemExit(code)
