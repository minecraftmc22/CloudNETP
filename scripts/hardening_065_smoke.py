# -*- coding: utf-8 -*-
"""0.6.65 审计修复的离线回归。

覆盖：
  A. WebDAV MOVE/COPY 目标名非法时，400 发生在删盘之前（目标节点与 blob 都还在）
  B. WebDAV UNLOCK 必须匹配 token（错 token / 空 token 不放行）
  C. force 版本检查不再吃缓存
  D. 回收站按 UTC 计算保留期（UTC+8 时不会提前 8 小时清理）
  E. 续传票据预算表有硬上限，超过就淘汰最旧项
  F. 群文件 file_bytes 并发累加不丢更新
  G. 聊天畸形 payload 不再抛 500（预览 / 保存 / 转发）
  H. 表情 IDOR：不能发别人的表情，自己的可以
  I. 分享 /save 消耗下载次数（在 share_download_smoke 里另测）

    ./.venv/Scripts/python.exe scripts/hardening_065_smoke.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-hardening65-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'test.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="hardening-065-secret",
)
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import chat_service as cs  # noqa: E402
from app import dav_service as ds  # noqa: E402
from app import dl_ticket as dt  # noqa: E402
from app import group_service as gs  # noqa: E402
from app import node_service as ns  # noqa: E402
from app import storage  # noqa: E402
from app import update_service as us  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import (  # noqa: E402
    ChatConversation,
    ChatMember,
    ChatMessage,
    Node,
    Sticker,
    User,
    utcnow,
)
from app.routers import dav as dav_router  # noqa: E402
from app.security import hash_password  # noqa: E402

PASS = FAIL = 0


def check(label: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label}  ({extra})")


def mk_blob(data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    tmp = storage.new_tmp_path()
    tmp.write_bytes(data)
    storage.commit_tmp(tmp, sha)
    return sha


def make_user(db, name: str, **kw) -> User:
    user = User(
        username=name,
        password_hash=hash_password("Passw0rd!2024"),
        created_at=utcnow(),
        **kw,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def dav_request(method: str, dest: str) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": "/dav/a.txt",
            "raw_path": b"/dav/a.txt",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"destination", dest.encode()),
                (b"overwrite", b"T"),
            ],
            "client": ("1.2.3.4", 1234),
            "server": ("testserver", 80),
        }
    )


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        alice = make_user(db, "h65-alice", quota_bytes=64 * 1024**2)
        bob = make_user(db, "h65-bob", quota_bytes=64 * 1024**2)
        alice_id, bob_id = alice.id, bob.id

    print("[A] WebDAV 覆盖前先校验目标名")
    with SessionLocal() as db:
        alice = db.get(User, alice_id)
        src_sha = mk_blob(b"source-body")
        tgt_sha = mk_blob(b"target-body")
        src = ns.create_file(db, alice, None, "a.txt", src_sha, 11, "text/plain")
        tgt = ns.create_file(db, alice, None, "b.txt", tgt_sha, 11, "text/plain")
        db.commit()
        tgt_id = tgt.id
        try:
            asyncio.run(
                dav_router._move(
                    dav_request("MOVE", "http://testserver/dav/b%3Ac"),
                    db,
                    alice,
                    ["a.txt"],
                )
            )
            raised = False
            detail = ""
        except HTTPException as exc:
            raised = exc.status_code == 400
            detail = exc.detail
        db.expire_all()
        check("非法目标名返回 400", raised, detail)
        check("目标节点没有被删", db.get(Node, tgt_id) is not None)
        check("目标物理 blob 还在", storage.blob_path(tgt_sha).is_file())

    print("\n[B] WebDAV UNLOCK token")
    lock_path = ["h65-lock.txt"]
    token = ds.acquire_lock(alice_id, lock_path)
    check("错误 token 不放行", ds.release_lock(alice_id, lock_path, "opaquelocktoken:wrong") is False)
    check("空 token 不放行", ds.release_lock(alice_id, lock_path, "") is False)
    check("正确 token 才能释放", ds.release_lock(alice_id, lock_path, token) is True)

    print("\n[C] force 检查不吃缓存")
    orig_remote = us._check_remote
    calls: list[int] = []

    def fake_remote():
        calls.append(1)
        return {
            "ok": True,
            "current": "0.0.0",
            "latest": "9.9.9",
            "hasUpdate": True,
            "commit": None,
            "cached": False,
        }

    us._check_remote = fake_remote
    us._cache.update(
        {
            "at": time.time(),
            "ttl": us.CACHE_TTL,
            "payload": {
                "ok": True,
                "current": "0.0.0",
                "latest": "0.0.1",
                "hasUpdate": False,
                "commit": None,
                "cached": True,
            },
        }
    )
    us._last_force = 0
    try:
        result = us.check(force=True)
    finally:
        us._check_remote = orig_remote
        us._cache.update({"at": 0, "ttl": 0, "payload": None})
        us._last_force = 0
    check("force 真的回源", result.get("latest") == "9.9.9" and len(calls) == 1, result.get("latest"))

    print("\n[D] 回收站保留期按 UTC")
    with SessionLocal() as db:
        alice = db.get(User, alice_id)
        node = ns.create_file(
            db, alice, None, "trash-probe.txt", mk_blob(b"trash-probe"), 11, "text/plain"
        )
        node.deleted_at = utcnow() - timedelta(days=6, hours=20)
        db.commit()
        node_id = node.id
        ns.purge_expired(db, 7)
        db.commit()
        db.expire_all()
        check("6 天 20 小时仍在保留期内", db.get(Node, node_id) is not None)

    print("\n[E] 续传票据预算表硬上限")
    orig_max = dt.MAX_ENTRIES
    dt.MAX_ENTRIES = 5
    dt._budgets.clear()
    try:
        for index in range(20):
            dt.grant(f"ticket-{index}", 100, 0, 3600)
        check("票据表不超过硬上限", len(dt._budgets) <= 5, len(dt._budgets))
        check("最新票据仍能续传", dt.claim("ticket-19", 1) is True)
    finally:
        dt.MAX_ENTRIES = orig_max
        dt._budgets.clear()

    print("\n[F] 群文件 file_bytes 并发累加")
    with SessionLocal() as db:
        conv = ChatConversation(
            kind="group",
            title="h65-race",
            owner_id=alice_id,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(conv)
        db.commit()
        conv_id = conv.id
    with SessionLocal() as a, SessionLocal() as b:
        ca = a.get(ChatConversation, conv_id)
        cb = b.get(ChatConversation, conv_id)
        gs.commit_file(a, ca, a.get(User, alice_id), "one.bin", "a" * 16, 10)
        a.commit()
        # 第二个会话读到的是旧 file_bytes=0；原子 UPDATE 应该加到 30
        gs.commit_file(b, cb, b.get(User, alice_id), "two.bin", "b" * 16, 20)
        b.commit()
    with SessionLocal() as db:
        check("file_bytes = 10 + 20", int(db.get(ChatConversation, conv_id).file_bytes) == 30)

        # 聊天畸形 payload / 表情 IDOR 复用这个群
        db.add_all(
            [
                ChatMember(conversation_id=conv_id, user_id=alice_id),
                ChatMember(conversation_id=conv_id, user_id=bob_id),
            ]
        )
        db.commit()

        def file_msg(payload: str) -> int:
            msg = ChatMessage(
                conversation_id=conv_id,
                sender_id=alice_id,
                kind="file",
                body="",
                payload=payload,
                created_at=utcnow(),
            )
            db.add(msg)
            db.commit()
            return msg.id

        print("\n[G] 聊天畸形 payload")
        msg_list = file_msg("[]")
        try:
            cs.save_files(db, db.get(User, bob_id), msg_list)
            save_rejected = False
            save_detail = ""
        except HTTPException as exc:
            save_rejected = exc.status_code == 400
            save_detail = exc.detail
        check("save 非对象 payload → 400", save_rejected, save_detail)

        msg_obj = file_msg('{"nodes": {}}')
        try:
            cs.save_files(db, db.get(User, bob_id), msg_obj)
            obj_rejected = False
        except HTTPException as exc:
            obj_rejected = exc.status_code == 400
        check("save nodes 非数组 → 400", obj_rejected)

        try:
            cs.forward(db, db.get(User, bob_id), msg_list, [conv_id])
            forward_rejected = False
        except HTTPException as exc:
            forward_rejected = exc.status_code == 400
        check("forward 畸形文件消息 → 400", forward_rejected)

        preview = cs._preview(db.get(ChatMessage, msg_list))
        check("预览畸形文件消息不崩", preview == "[文件]", preview)

        print("\n[H] 表情 IDOR")
        other = Sticker(
            user_id=alice_id, name="alice-only", file="stk-" + "a" * 12 + ".webp", size=1
        )
        mine = Sticker(user_id=bob_id, name="bob-own", file="stk-" + "b" * 12 + ".webp", size=1)
        db.add_all([other, mine])
        db.commit()
        try:
            cs.send_message(
                db,
                db.get(User, bob_id),
                conv_id,
                kind="sticker",
                payload={"stickerId": other.id},
            )
            idor_blocked = False
            idor_detail = ""
        except HTTPException as exc:
            idor_blocked = exc.status_code == 404
            idor_detail = exc.detail
        check("不能发别人的表情", idor_blocked, idor_detail)
        sent = cs.send_message(
            db,
            db.get(User, bob_id),
            conv_id,
            kind="sticker",
            payload={"stickerId": mine.id},
        )
        check("自己的表情可以发", sent.kind == "sticker" and json.loads(sent.payload)["stickerId"] == mine.id)

    print("\n[I] 匿名验证码核验带来源 IP")
    auth_src = (ROOT / "app" / "routers" / "auth.py").read_text(encoding="utf-8")
    check(
        "register 核验传 requester",
        re.search(
            r'email_code\.verify\(\s*"register"[^)]*requester=client_ip\(request\)',
            auth_src,
            re.S,
        )
        is not None,
    )
    check(
        "reset 核验传 requester",
        re.search(
            r'email_code\.verify\(\s*"reset"[^)]*requester=client_ip\(request\)',
            auth_src,
            re.S,
        )
        is not None,
    )

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())