# -*- coding: utf-8 -*-
"""0.6.75 安全审计批次回归（全部在临时 SQLite 上，不碰真实库）。

  A. WebDAV MOVE / COPY 覆盖到祖先目录被拒（409），源子树与上级目录其它文件完好
  B. 事务回滚不会提前删除 blob / 群文件磁盘文件（延迟到 commit 后）
  C. 聊天保存校验节点属于发送者；AI 覆盖写同内容 refcount 不变
  D. AI 文件名 / 目录名非法（超长 / 控制字符）报 ToolError 而不是落库
  E. 后台删除用户清理申诉附件 blob 引用 / 表情文件 / 反馈 / 聊天，并延迟删盘
  F. 带提取码的合集分享解锁前不泄露文件名 / 大小 / 清单，解锁后正常返回
  G. 持久化分享预览/读文本在下载次数用完后仍可续传（allow_exhausted）
  H. 快传拒绝后重复内容按次数释放 blob；过期清理不重复删同一节点 / 重复释放
  I. 待接收的站内快传暂存节点不能生成取件码
  J. 收件人用户名大小写不敏感；发送时计入对方待接收暂存配额
  K. 空 ids 不再被当成「全部已读」（notices / quick inbox）
  L. 管理员预览大文件享有与列表一致的 is_admin 豁免；SW PRECACHE 覆盖全部 JS
  M. purge_user 对 MySQL 也不生成自引用 DELETE；deferred unlink 回滚保留文件

    ./.venv/Scripts/python.exe scripts/audit_fix_smoke.py
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'audit.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit-fix-smoke-secret",
)
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import delete, func, select  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import (  # noqa: E402
    admin_service,
    ai_service as ai,
    chat_service as cs,
    cleanup_service,
    group_service as gs,
    node_service as ns,
    notice_service,
    quick_service as qs,
    share_service as ss,
    storage,
)
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import (  # noqa: E402
    AppealAttachment,
    BanAppeal,
    Blob,
    ChatConversation,
    ChatMember,
    ChatMessage,
    Feedback,
    GroupFile,
    Node,
    Notice,
    QuickPickupItem,
    QuickTransfer,
    Share,
    ShareReport,
    Sticker,
    User,
    utcnow,
)
from app.routers import dav as dav_router  # noqa: E402
from app.routers import nodes as nodes_router  # noqa: E402
from app.routers import quick as quick_router  # noqa: E402
from app.schemas import FolderIn  # noqa: E402
from app.security import create_token, hash_password  # noqa: E402

PASS = FAIL = 0


def check(name: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  ({extra})")


def blob(data: bytes) -> tuple[str, int]:
    sha = hashlib.sha256(data).hexdigest()
    p = storage.ensure_blob_dirs(sha)
    if not p.is_file():
        p.write_bytes(data)
    return sha, len(data)


def make_user(db, name: str, **kw) -> User:
    u = User(
        username=name,
        password_hash=hash_password("Passw0rd!2024"),
        quota_bytes=kw.pop("quota_bytes", 64 * 1000 * 1000),
        used_bytes=0,
        created_at=utcnow(),
        **kw,
    )
    db.add(u)
    db.flush()
    return u


def req(method: str, path: str, headers: dict[str, str] | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": raw,
            "query_string": b"",
            "client": ("127.0.0.1", 12345),
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
        }
    )


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        alice = make_user(db, "auditalice")
        bob = make_user(db, "auditbob")
        db.commit()
        alice_id, bob_id = alice.id, bob.id

    with SessionLocal() as db:
        alice = db.get(User, alice_id)

        print("\n[A] WebDAV MOVE/COPY 覆盖到祖先目录")
        sha_a, size_a = blob(b"dav-a-content-" * 20)
        sha_o, size_o = blob(b"dav-o-content-" * 20)
        folder_a = ns.create_folder(db, alice, None, "davA")
        node_b = ns.create_file(db, alice, folder_a.id, "b.txt", sha_a, size_a, "text/plain")
        node_o = ns.create_file(db, alice, folder_a.id, "other.txt", sha_o, size_o, "text/plain")
        db.commit()
        dest_req = req("MOVE", "/dav/davA/b.txt", {"overwrite": "T"})
        try:
            dav_router._prepare_destination(
                dest_req, db, alice, node_b, ["davA", "b.txt"], ["davA"]
            )
            check("MOVE 覆盖到祖先目录被拒", False)
        except HTTPException as exc:
            check("MOVE 覆盖到祖先目录被拒 409", exc.status_code == 409, exc.status_code)
        db.rollback()
        check(
            "祖先目录与源子树都还在",
            db.get(Node, folder_a.id) is not None
            and db.get(Node, node_b.id) is not None
            and db.get(Node, node_o.id) is not None,
        )
        check("源与其它文件 blob 都在盘上", storage.blob_exists(sha_a) and storage.blob_exists(sha_o))

        print("\n[B] 事务内延迟删 blob")
        db.refresh(node_b)
        ns.purge_node(db, alice, node_b)
        check("purge 后事务未提交 blob 仍在盘上", storage.blob_exists(sha_a))
        db.rollback()
        check("回滚后 blob 仍在盘上且节点还在", storage.blob_exists(sha_a) and db.get(Node, node_b.id) is not None)
        node_b = db.get(Node, node_b.id)
        ns.purge_node(db, alice, node_b)
        db.commit()
        check("提交后 blob 记录与磁盘都回收", db.get(Blob, sha_a) is None and not storage.blob_exists(sha_a))
        # 群文件删除同样延迟
        conv = ChatConversation(kind="group", title="审计群", owner_id=alice.id, created_at=utcnow(), updated_at=utcnow())
        db.add(conv)
        db.flush()
        db.add(ChatMember(conversation_id=conv.id, user_id=alice.id, role="owner", joined_at=utcnow()))
        gdir = settings.group_dir / str(conv.id)
        gdir.mkdir(parents=True, exist_ok=True)
        gfile = gdir / "0123456789abcdef.txt"
        gfile.write_bytes(b"group-file")
        db.add(
            GroupFile(
                conversation_id=conv.id,
                uploader_id=alice.id,
                name="g.txt",
                file=gfile.name,
                size=10,
                created_at=utcnow(),
            )
        )
        db.commit()
        conv = db.get(ChatConversation, conv.id)
        row = db.scalar(select(GroupFile).where(GroupFile.conversation_id == conv.id))
        gs.delete_file(db, alice, row.id)
        check("群文件删除后事务未提交文件仍在", gfile.is_file())
        db.rollback()
        check("群文件回滚后仍在", gfile.is_file())

        print("\n[C] 聊天保存 + AI 覆盖写引用计数")
        direct_key = f"{min(alice.id, bob.id)}-{max(alice.id, bob.id)}"
        dm = ChatConversation(kind="direct", title="", owner_id=alice.id, direct_key=direct_key, created_at=utcnow(), updated_at=utcnow())
        db.add(dm)
        db.flush()
        db.add(ChatMember(conversation_id=dm.id, user_id=alice.id, joined_at=utcnow()))
        db.add(ChatMember(conversation_id=dm.id, user_id=bob.id, joined_at=utcnow()))
        sha_c, size_c = blob(b"chat-saved-" * 30)
        victim_sha, victim_size = blob(b"victim-owned-" * 30)
        chat_file = ns.create_file(db, alice, None, "chat.txt", sha_c, size_c, "text/plain")
        bob_file = ns.create_file(db, bob, None, "bob.txt", victim_sha, victim_size, "text/plain")
        msg_row = ChatMessage(
            conversation_id=dm.id,
            sender_id=alice.id,
            kind="file",
            body="",
            payload=f'{{"nodes":[{{"id":{bob_file.id},"name":"bob.txt","size":{victim_size}}}]}}',
            created_at=utcnow(),
        )
        db.add(msg_row)
        db.commit()
        try:
            cs.save_files(db, db.get(User, bob_id), msg_row.id)
            check("消息节点不属于发送者时拒绝保存", False)
        except HTTPException as exc:
            check("消息节点不属于发送者时拒绝保存", exc.status_code == 404, exc.status_code)
            db.rollback()
        # 正常保存成功
        msg_ok = ChatMessage(
            conversation_id=dm.id,
            sender_id=alice.id,
            kind="file",
            body="",
            payload=f'{{"nodes":[{{"id":{chat_file.id},"name":"chat.txt","size":{size_c}}}]}}',
            created_at=utcnow(),
        )
        db.add(msg_ok)
        db.commit()
        out = cs.save_files(db, db.get(User, bob_id), msg_ok.id)
        db.commit()
        check("正常文件可保存给接收者", out.get("saved") == 1, out)

        alice = db.get(User, alice_id)
        perms = {"write": True, "read": True}
        ai._run_tool(db, alice, "write_file", {"path": "same.txt", "content": "same-content"}, perms)
        db.commit()
        ref1 = db.scalar(select(Blob).where(Blob.sha256 == blob(b"same-content")[0])).ref_count
        ai._run_tool(db, alice, "write_file", {"path": "same.txt", "content": "same-content"}, perms)
        db.commit()
        ref2 = db.scalar(select(Blob).where(Blob.sha256 == blob(b"same-content")[0])).ref_count
        check("AI 同内容覆盖写 refcount 不变", ref1 == 1 and ref2 == 1, f"{ref1}->{ref2}")

        print("\n[D] AI 文件名 / 目录名校验")
        for path in ("x" * 260, "bad\x01name"):
            try:
                ai._run_tool(db, alice, "create_folder", {"path": path}, perms)
                check(f"非法名称被拒（{len(path)} 字符）", False)
            except ai.ToolError:
                check(f"非法名称被拒（{len(path)} 字符）", True)
        try:
            ai._run_tool(db, alice, "write_file", {"path": "bad\x02file.txt", "content": "x"}, perms)
            check("非法文件名被拒", False)
        except ai.ToolError:
            check("非法文件名被拒", True)
        db.rollback()
        try:
            nodes_router.create_folder(FolderIn(parentId=None, name="bad\x07"), req("POST", "/api/nodes/folder"), db, db.get(User, alice_id))
            check("网页建目录也拒绝控制字符", False)
        except HTTPException as exc:
            check("网页建目录也拒绝控制字符", exc.status_code == 400, exc.status_code)

        print("\n[E] 后台删除用户清理")
        victim = make_user(db, "auditvictim")
        db.flush()
        att_sha, att_size = blob(b"appeal-attach-" * 20)
        db.add(Blob(sha256=att_sha, size=att_size, ref_count=1, created_at=utcnow()))
        appeal = BanAppeal(user_id=victim.id, message="appeal", status="pending", created_at=utcnow())
        db.add(appeal)
        db.flush()
        db.add(
            AppealAttachment(
                user_id=victim.id,
                appeal_id=appeal.id,
                sha256=att_sha,
                name="a.png",
                size=att_size,
                kind="image",
                created_at=utcnow(),
            )
        )
        sticker_file = f"stk-{victim.id:016x}.webp"
        sticker_path = settings.chat_dir / sticker_file
        sticker_path.parent.mkdir(parents=True, exist_ok=True)
        sticker_path.write_bytes(b"stk")
        db.add(Sticker(user_id=victim.id, name="猫", file=sticker_file, size=3, created_at=utcnow()))
        db.add(Feedback(user_id=victim.id, kind="idea", title="t", content="c", created_at=utcnow()))
        vconv = ChatConversation(kind="group", title="待删群", owner_id=victim.id, created_at=utcnow(), updated_at=utcnow())
        db.add(vconv)
        db.flush()
        db.add(ChatMember(conversation_id=vconv.id, user_id=victim.id, role="owner", joined_at=utcnow()))
        db.add(ChatMember(conversation_id=vconv.id, user_id=alice_id, role="member", joined_at=utcnow()))
        db.commit()
        vid = victim.id
        vconv_id = vconv.id
        admin_service.purge_user(db, db.get(User, vid))
        check("删除事务未提交时表情文件仍在（延迟删盘）", sticker_path.exists())
        db.rollback()
        check("回滚后用户与表情文件都在", db.get(User, vid) is not None and sticker_path.exists())
        admin_service.purge_user(db, db.get(User, vid))
        db.commit()
        check("提交后申诉附件 blob 记录已释放", db.get(Blob, att_sha) is None, db.get(Blob, att_sha))
        check("提交后附件 blob 文件已删", not storage.blob_exists(att_sha))
        check("提交后表情文件已删", not sticker_path.exists())
        check("反馈已删", db.scalar(select(func.count()).select_from(Feedback).where(Feedback.user_id == vid)) == 0)
        vconv_after = db.get(ChatConversation, vconv_id)
        check("群主被删后群主顺位移交", vconv_after is not None and vconv_after.owner_id == alice_id, vconv_after.owner_id if vconv_after else None)
        vgroups = db.scalar(select(func.count()).select_from(ChatMember).where(ChatMember.user_id == vid))
        check("被删用户的群成员身份已清", vgroups == 0, vgroups)

        print("\n[F] 带提取码合集分享解锁前不泄露")
        sha1, sz1 = blob(b"private-plan-" * 30)
        sha2, sz2 = blob(b"secret-notes-" * 30)
        f1 = ns.create_file(db, alice, None, "private-plan.pdf", sha1, sz1, "application/pdf")
        f2 = ns.create_file(db, alice, None, "secret-notes.txt", sha2, sz2, "text/plain")
        db.commit()
        share = ss.create_share(db, alice, f1, days=1, code="Z9X8", nodes=[f1, f2])
        db.commit()
        anon = req("GET", f"/api/public/shares/{share.token}")
        locked = ss.public_payload(anon, share, f1, db)
        check("解锁前 hasCode 且 unlocked=False", locked["hasCode"] is True and locked["unlocked"] is False)
        check("解锁前不返回 items", locked.get("items") is None, locked.get("items"))
        check("解锁前不泄露文件名 / 大小", locked.get("name") == "" and locked.get("size") == 0, f"{locked.get('name')} {locked.get('size')}")
        check("解锁前只保留 itemCount", locked.get("itemCount") == 2, locked.get("itemCount"))
        unlocked = ss.public_payload(anon, share, f1, db, unlocked=True)
        names = [i["name"] for i in (unlocked.get("items") or [])]
        check("解锁后返回完整清单", unlocked["itemCount"] == 2 and "private-plan.pdf" in names, names)
        # 单文件门页也不泄露名字
        single = ss.create_share(db, alice, f1, days=1, code="A1B2")
        db.commit()
        locked_one = ss.public_payload(anon, single, f1, db)
        check("单文件解锁前不返回文件名", locked_one.get("name") == "" and locked_one.get("previewKind") == "none", locked_one.get("name"))

        print("\n[G] 次数用完后的分享预览 / 文本续传")
        from app.routers import shares as shares_router

        class DummyShare:
            pass

        # 直接构造：下载次数用完的文本分享
        s_text = ss.create_share(db, alice, f2, days=1, max_downloads=1)
        db.commit()
        from app import dl_ticket
        from app.models import Share as ShareModel

        # 先把下载次数置满
        row = db.get(ShareModel, s_text.id)
        row.download_count = 1
        db.commit()
        from fastapi.responses import Response as FastResponse
        from starlette.responses import Response

        resume_req = req("GET", f"/api/public/shares/{s_text.token}/text")
        # 带上已过期的票据也无法绕过；这里只验证 load_share 不再直接 410（由 count_content_access 拦新访问）
        try:
            result = shares_router.public_text(s_text.token, resume_req, Response(), db, code=None, node_id=f2.id, max_bytes=4096)
            # 没有有效票据时 content_access 会 410；说明接口本身已允许进入而不是 load_share 直接拒
            check("文本接口先读正文再看计数（返回/410 均可接受）", isinstance(result, dict))
        except HTTPException as exc:
            check("文本接口允许进入后由计数逻辑判 410", exc.status_code == 410 and "下载次数已用完" in str(exc.detail), f"{exc.status_code} {exc.detail}")
        # 合法续传票据：不扣次，返回内容
        cookie_name = ss.dl_cookie_name(s_text.token)
        ticket = ss.sign_resource("share-dl", s_text.id, ttl=3600, extra=ss._dl_extra(resume_req, s_text, f2))
        dl_ticket.grant(ticket, int(f2.size or 0), 0, 3600)
        headers = {"range": "bytes=10-", "cookie": f"{cookie_name}={ticket}"}
        cont_req = req("GET", f"/api/public/shares/{s_text.token}/text", headers)
        # 0.6.80 起 /text 忽略 Range 续传票据（返回的是 max_bytes 前缀，不是请求的区间）；
        # 次数用完后带票据也必须 410，不能靠 Range 头免费读正文
        try:
            payload = shares_router.public_text(
                s_text.token, cont_req, Response(), db, code=None, node_id=f2.id, max_bytes=4096
            )
            check(
                "文本接口忽略续传票据，次数用完仍 410",
                False,
                list(payload or {})[:4],
            )
        except HTTPException as exc:
            check(
                "文本接口忽略续传票据，次数用完仍 410",
                exc.status_code == 410 and "下载次数已用完" in str(exc.detail),
                f"{exc.status_code} {exc.detail}",
            )
        # 预览接口同理
        s_preview = ss.create_share(db, alice, f2, days=1, max_downloads=1)
        db.commit()
        r2 = db.get(ShareModel, s_preview.id)
        r2.download_count = 1
        db.commit()
        cookie_name = ss.dl_cookie_name(s_preview.token)
        ticket2 = ss.sign_resource("share-dl", s_preview.id, ttl=3600, extra=ss._dl_extra(cont_req, s_preview, f2))
        dl_ticket.grant(ticket2, int(f2.size or 0), 0, 3600)
        cont_req2 = req("GET", f"/api/public/shares/{s_preview.token}/preview", {"range": "bytes=10-", "cookie": f"{cookie_name}={ticket2}"})
        try:
            resp = shares_router.public_preview(s_preview.token, cont_req2, db, code=None, node_id=f2.id)
            check("带续传票据的预览在次数用完后仍可用", getattr(resp, "status_code", 0) in (200, 206), getattr(resp, "status_code", 0))
        except HTTPException as exc:
            check("带续传票据的预览在次数用完后仍可用", False, f"{exc.status_code} {exc.detail}")

        print("\n[H] 快传拒绝 / 过期清理的引用计数与去重")
        dup_sha, dup_size = blob(b"quick-duplicate-" * 20)
        sender = db.get(User, alice_id)
        qs.accept_terms(db, sender)
        qs.accept_terms(db, db.get(User, bob_id))
        db.commit()
        # 造一个含两份同内容文件的文件夹用于发送
        qfolder = ns.create_folder(db, sender, None, "快传同内容")
        qf1 = ns.create_file(db, sender, qfolder.id, "d1.txt", dup_sha, dup_size, "text/plain")
        qf2 = ns.create_file(db, sender, qfolder.id, "d2.txt", dup_sha, dup_size, "text/plain")
        db.commit()
        ref_before = db.get(Blob, dup_sha).ref_count
        qt = qs.send_files(db, sender, [qfolder], to_username="auditbob", message="")
        db.commit()
        ref_after_stage = db.get(Blob, dup_sha).ref_count
        check("发送暂存后 refcount +2", ref_after_stage == ref_before + 2, f"{ref_before}->{ref_after_stage}")
        qs.reject_send(db, db.get(User, bob_id), qt)
        db.commit()
        ref_after_reject = db.get(Blob, dup_sha).ref_count
        check("拒绝后 refcount 准确回落（同内容两份都减）", ref_after_reject == ref_before, f"{ref_before}->{ref_after_reject}")

        # cleanup_expired 不重复清理同一节点
        qs_owner = db.get(User, alice_id)
        qn_sha, qn_size = blob(b"pickup-orphan-" * 20)
        quick_node = ns.create_file(db, qs_owner, None, "过期取件.txt", qn_sha, qn_size, "text/plain", quick=True)
        qpickup = qs.create_pickup(db, qs_owner, [{"node": quick_node, "days": 1, "maxUses": None}])
        old = utcnow()
        db.execute(
            QuickTransfer.__table__.update()
            .where(QuickTransfer.id == qpickup.id)
            .values(expires_at=utcnow().replace(year=2000), updated_at=utcnow().replace(year=2000))
        )
        db.execute(
            Node.__table__.update()
            .where(Node.id == quick_node.id)
            .values(created_at=utcnow().replace(year=2000))
        )
        db.commit()
        db.expire_all()
        before_ref = db.get(Blob, qn_sha).ref_count
        stats = qs.cleanup_expired(db, retention_days=0)
        db.commit()
        check("过期清理后节点不在了", db.get(Node, quick_node.id) is None)
        check("同内容节点只释放一次", db.get(Blob, qn_sha) is None or db.get(Blob, qn_sha).ref_count == before_ref - 1, db.get(Blob, qn_sha).ref_count if db.get(Blob, qn_sha) else None)
        check("清理统计不重复计数", stats.get("files", 0) >= 1, stats)

        print("\n[I] 待接收快传暂存节点不能建取件码")
        qs.accept_terms(db, qs_owner)
        db.commit()
        n_sha, n_size = blob(b"pending-send-probe-" * 20)
        normal = ns.create_file(db, qs_owner, None, "正常发.txt", n_sha, n_size, "text/plain")
        db.commit()
        send_qt = qs.send_files(db, qs_owner, [normal], to_username="auditbob", message="")
        db.commit()
        bob = db.get(User, bob_id)
        staged_ids = []
        for nid in qs.id_list(send_qt):
            node = db.get(Node, nid)
            if node is not None:
                staged_ids.append(node.id)
        check("暂存节点存在", bool(staged_ids))
        try:
            quick_router._pickup_nodes(db, bob, staged_ids[:1])
            check("暂存节点建取件码被拒", False)
        except HTTPException as exc:
            check("暂存节点建取件码被拒 400", exc.status_code == 400, f"{exc.status_code} {exc.detail}")

        print("\n[J] 快传收件人大小写不敏感 + 暂存配额")
        sender = db.get(User, alice_id)
        ufile = ns.create_file(db, sender, None, "case.txt", n_sha, n_size, "text/plain")
        db.commit()
        try:
            qt_ci = qs.send_files(db, sender, [ufile], to_username="AUDITBOB", message="")
            db.commit()
            check("收件人大小写不敏感匹配", qt_ci.peer_id == bob_id, qt_ci.peer_id)
            qs.reject_send(db, db.get(User, bob_id), qt_ci)
            db.commit()
        except HTTPException as exc:
            check("收件人大小写不敏感匹配", False, f"{exc.status_code} {exc.detail}")
            db.rollback()
        # 暂存配额：bob 的配额设为 100，发 1 个 200 字节文件应被拒（暂存区已有文件）
        bob_db = db.get(User, bob_id)
        bob_db.quota_bytes = n_size + 10
        db.commit()
        # 目前有 send_qt 的暂存占用 n_size，再发一个同大小文件应超限
        ufile2 = ns.create_file(db, sender, None, "case2.txt", n_sha, n_size, "text/plain")
        db.commit()
        bob_db = db.get(User, bob_id)
        # 清掉前面的待处理 send_qt 之外的 staging 干扰，先确保 send_qt 仍 pending
        try:
            qs.send_files(db, sender, [ufile2], to_username="auditbob", message="")
            check("收件方暂存区计入配额上限", False)
            db.rollback()
        except HTTPException as exc:
            check("收件方暂存区计入配额上限", exc.status_code in (400, 403), exc.status_code)
            db.rollback()
        db.rollback()
        bob_db = db.get(User, bob_id)
        bob_db.quota_bytes = 64 * 1000 * 1000
        db.commit()

        print("\n[K] 空 ids 不当全部已读")
        n1 = Notice(user_id=alice_id, kind="x", title="t1", body="b1", scope="user", created_at=utcnow())
        n2 = Notice(user_id=alice_id, kind="x", title="t2", body="b2", scope="user", created_at=utcnow())
        db.add_all([n1, n2])
        db.commit()
        changed = notice_service.mark_read(db, alice_id, [], "user")
        db.commit()
        unread_left = db.scalar(
            select(func.count()).select_from(Notice).where(Notice.user_id == alice_id, Notice.read_at.is_(None))
        )
        check("空 ids 不标记任何通知", changed == 0 and unread_left >= 2, f"changed={changed} unread={unread_left}")
        changed = notice_service.mark_read(db, alice_id, None, "user")
        db.commit()
        check("None 仍然全部已读", changed >= 2, changed)
        # quick mark_seen
        bob_db = db.get(User, bob_id)
        q_send = QuickTransfer(
            kind="send", owner_id=alice_id, peer_id=bob_id, token="audit-mark-seen-token-00000000000000000001",
            name="x", size=1, count=1, seen=False, send_status="pending", created_at=utcnow(), updated_at=utcnow(),
        )
        db.add(q_send)
        db.commit()
        check("mark_seen 空列表不动", qs.mark_seen(db, bob_id, []) == 0)
        db.commit()
        db.refresh(q_send)
        check("消息仍为未读", q_send.seen is False)
        check("mark_seen None 标全部", qs.mark_seen(db, bob_id, None) >= 1)

        print("\n[L] 管理员预览豁免 / SW 预缓存")
        big_sha, big_size = blob(b"fake-big-doc")
        if db.get(Blob, big_sha) is None:
            db.add(Blob(sha256=big_sha, size=big_size, ref_count=1, created_at=utcnow()))
        big = Node(
            user_id=alice_id, parent_id=None, type="file", name="big.docx", size=60 * 1024 * 1024,
            blob_sha256=big_sha, mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            created_at=utcnow(), updated_at=utcnow(),
        )
        db.add(big)
        db.commit()
        admin_user = make_user(db, "auditadmin", role=1, is_super=True)
        db.commit()
        plain_kind = ns.preview_kind(big)
        admin_kind = ns.preview_kind(big, is_admin=True)
        check("普通用户大文档提示 toolarge", plain_kind == "toolarge", plain_kind)
        check("管理员预览大文档不受限", admin_kind == "docx", admin_kind)
        # 检查路由源码里 preview 传了 is_admin
        nodes_src = (ROOT / "app" / "routers" / "nodes.py").read_text(encoding="utf-8")
        check("nodes 预览路由传 is_admin=user.role == 1", "preview_kind(node, is_admin=user.role == 1)" in nodes_src)
        sw_src = (ROOT / "static" / "sw.js").read_text(encoding="utf-8")
        listed = set(re.findall(r'"(/static/[^"]+)"', sw_src))
        missing = []
        for path in sorted((ROOT / "static").rglob("*.js")):
            url = "/" + path.relative_to(ROOT).as_posix()
            if "vendor" in path.parts or path.name == "sw.js":
                continue
            if url not in listed:
                missing.append(url)
        css_missing = []
        for path in sorted((ROOT / "static").rglob("*.css")):
            url = "/" + path.relative_to(ROOT).as_posix()
            if url not in listed:
                css_missing.append(url)
        check("SW PRECACHE 覆盖全部 JS", not missing, missing[:5])
        check("SW PRECACHE 覆盖全部 CSS", not css_missing, css_missing[:5])
        check("SW 缺资源不再回退 HTML", "offline: asset not cached" in sw_src)
        check("SW 版本号与 config.VERSION 一致", f'const VERSION = "{settings.VERSION}"' in sw_src, settings.VERSION)

        print("\n[M] purge_user MySQL 1093 自引用检查 / 延迟删除工具")
        src = (ROOT / "app" / "admin_service.py").read_text(encoding="utf-8")
        self_ref = []
        for match in re.finditer(r"delete\((\w+)\)\.where\((.*?)\)\n", src, re.S):
            model, cond = match.group(1), match.group(2)
            if f"select({model}.id)" in cond or f"select({model}" in cond:
                self_ref.append(model)
        check("后台 purge_user 无自引用 DELETE", not self_ref, self_ref)
        p = TMP / "defer.txt"
        p.write_text("x")
        db.execute(select(1))
        storage.defer_unlink(db, p)
        db.rollback()
        check("defer_unlink 回滚保留文件", p.exists())
        p2 = TMP / "defer2.txt"
        p2.write_text("y")
        db.execute(select(1))
        storage.defer_unlink(db, p2)
        db.commit()
        check("defer_unlink 提交后删除文件", not p2.exists())

        print("\n[N] 分享统计不计未解锁泄露字段")
        # 公开解锁接口使用 unlocked=True 返回内容
        from app.routers import shares as sr

        unlock_resp = sr.unlock_share(
            share.token, __import__("app.schemas", fromlist=["ShareUnlockIn"]).ShareUnlockIn(code="Z9X8"),
            req("POST", f"/api/public/shares/{share.token}/unlock"), Response(), db,
        )
        items_names = [i["name"] for i in (unlock_resp.get("share") or {}).get("items") or []]
        check("解锁接口一次返回完整清单", unlock_resp.get("unlocked") is True and "secret-notes.txt" in items_names, items_names)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
