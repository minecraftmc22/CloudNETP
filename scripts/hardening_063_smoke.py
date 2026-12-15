# -*- coding: utf-8 -*-
"""0.6.64 审计修复的离线回归（不启端口，直接调服务层）。

覆盖审计 16–18、20–26：
  16  SVG 封面不再作为图片 MIME 下发，封面响应带 CSP/nosniff
  17  自动更新「已是最新」也记 last_run，不会每 60 秒重复 fetch
  18  /api/version/check 并发只打一次上游（单飞）
  20  通行密钥登录遇到 2FA 账号只发待验证票据，绝不直接建会话
  21  匿名邮箱核验只允许发码来源 IP，别人试错不销毁验证码
  22  用户名 / 邮箱登录共用同一个限流桶
  23  SSE 工具参数 / 文本缓冲有上限；没开工具时根本不累积
  24  AI 路径看不到 quick 节点，write_file 把快传暂存算进配额
  25  申诉驳回不会再封已经解封/到期的账号
  26  聊天收件目录不会落到快传暂存文件夹；清暂存时会重算配额

    ./.venv/Scripts/python.exe scripts/hardening_063_smoke.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-hardening-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'test.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="hardening-smoke-secret",
)
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import Response  # noqa: E402

from app import ai_audit_service  # noqa: E402
from app import ai_service as ai  # noqa: E402
from app import ban_service  # noqa: E402
from app import chat_service as cs  # noqa: E402
from app import db_failover  # noqa: E402
from app import email_code  # noqa: E402
from app import lyrics_service  # noqa: E402
from app import node_service as ns  # noqa: E402
from app import quick_service as qs  # noqa: E402
from app import twofa  # noqa: E402
from app import update_service as us  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import BanAppeal, Blob, Node, Passkey, QuickTransfer, User, utcnow  # noqa: E402
from app.routers import auth as auth_router  # noqa: E402
from app.routers import nodes as nodes_router  # noqa: E402
from app.schemas import PasskeyLoginVerifyIn  # noqa: E402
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


def fake_request(ip: str = "9.9.9.9") -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "client": (ip, 12345),
            "server": ("testserver", 80),
        }
    )


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        alice = make_user(db, "hard-alice", quota_bytes=10 * 1024**2)
        bob = make_user(db, "hard-bob", quota_bytes=10 * 1024**2)
        carol = make_user(db, "hard-carol")
        dave = make_user(db, "hard-dave")
        pass_user = make_user(
            db,
            "hard-passkey",
            email="passkey@example.test",
            email_verified=True,
            two_factor_enabled=True,
        )
        db.add(
            Passkey(
                user_id=pass_user.id,
                credential_id="cred-hardening",
                public_key=b"fake-cose-key",
                sign_count=1,
            )
        )
        db.commit()
        alice_id, bob_id = alice.id, bob.id
        carol_id, dave_id = carol.id, dave.id
        pass_id = pass_user.id

    print("[16] SVG 封面")
    for mime in ("image/svg+xml", "IMAGE/SVG+XML", "image/svg", "text/xml"):
        got = lyrics_service._norm_image_mime(mime, b"<svg onload=alert(1)>")
        check(f"{mime} 不按 SVG 下发", got not in {"image/svg+xml", "image/svg"}, got)
    check(
        "正常 PNG 保留",
        lyrics_service._norm_image_mime("image/png", b"\x89PNG\r\n\x1a\n") == "image/png",
    )
    with SessionLocal() as db:
        user = db.get(User, alice_id)
        db.add(Blob(sha256="a" * 64, size=1, ref_count=1))
        db.flush()
        node = Node(
            user_id=user.id,
            parent_id=None,
            type="file",
            name="song.mp3",
            blob_sha256="a" * 64,
            size=1,
            mime="audio/mpeg",
            created_at=utcnow(),
        )
        db.add(node)
        db.commit()
        orig_meta = lyrics_service.audio_meta
        lyrics_service.audio_meta = lambda *a, **k: {
            "cover": b"<svg onload=alert(1)>",
            "coverMime": "image/svg+xml",
            "title": "",
            "artist": "",
            "album": "",
            "duration": 0,
        }
        try:
            resp = nodes_router.audio_cover(node.id, db=db, user=user)
        finally:
            lyrics_service.audio_meta = orig_meta
        headers = {k.lower(): v for k, v in resp.headers.items()}
        check("封面响应带 CSP sandbox", "sandbox" in headers.get("content-security-policy", ""), headers.get("content-security-policy"))
        check("封面响应带 nosniff", headers.get("x-content-type-options") == "nosniff", headers.get("x-content-type-options"))

    print("\n[17] 自动更新 last_run")
    calls: list[dict] = []
    orig_sched, orig_apply = us._schedule_config, us.apply_update
    orig_sm = db_failover.current_sessionmaker
    db_failover.current_sessionmaker = lambda: SessionLocal
    us._schedule_config = lambda db: (True, 1, None)
    us.apply_update = lambda **kw: calls.append(kw) or {"ok": True, "updated": False}
    try:
        first = us._auto_once(0.0)
        second = us._auto_once(first)
    finally:
        us._schedule_config, us.apply_update = orig_sched, orig_apply
        db_failover.current_sessionmaker = orig_sm
    check("「已是最新」也返回新的 last_run", first > 0 and second == first, f"{first} -> {second}")
    check("同一间隔内不重复执行", len(calls) == 1, len(calls))

    print("\n[18] 版本检查单飞")
    orig_remote = us._check_remote
    counter = {"n": 0}
    counter_lock = threading.Lock()

    def fake_remote():
        time.sleep(0.25)
        with counter_lock:
            counter["n"] += 1
        return {
            "ok": True,
            "current": "0.0.0",
            "latest": "9.9.9",
            "hasUpdate": True,
            "commit": None,
            "cached": False,
        }

    us._check_remote = fake_remote
    us._cache.update({"at": 0, "ttl": 0, "payload": None})
    us._last_force = 0
    results: list[dict] = []

    def worker():
        results.append(us.check())

    try:
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        us._check_remote = orig_remote
    check("6 个并发只打一次上游", counter["n"] == 1, counter["n"])
    check("所有调用都拿到结果", len(results) == 6 and all(r.get("ok") for r in results), len(results))

    print("\n[20] 通行密钥登录 + 2FA")
    orig = {
        "handshake": auth_router._passkey_handshake,
        "pop": auth_router.webauthn_chal.pop_key,
        "verify": auth_router.passkey_service.verify_authentication,
        "allowed": auth_router._check_login_allowed,
        "finish": auth_router._finish_login,
        "session": auth_router._set_session,
        "email_ready": twofa.email_factor_ready,
    }
    sessions: list[int] = []
    auth_router._passkey_handshake = lambda request: ("localhost", "http://localhost")
    auth_router.webauthn_chal.pop_key = lambda *a, **k: b"x" * 32
    auth_router.passkey_service.verify_authentication = lambda *a, **k: {
        "sign_count": 2,
        "clone": False,
    }
    auth_router._check_login_allowed = lambda *a, **k: None
    auth_router._finish_login = lambda *a, **k: None
    auth_router._set_session = lambda db, resp, user, request: sessions.append(user.id)
    twofa.email_factor_ready = lambda user: True
    try:
        with SessionLocal() as db:
            payload = PasskeyLoginVerifyIn(
                nonce="nonce-1234567890",
                credential={"id": "cred-hardening"},
                username="hard-passkey",
            )
            result = auth_router.passkey_login_verify(payload, fake_request(), Response(), db)
            check(
                "2FA 账号只拿到待验证票据",
                bool((result.get("twoFactor") or {}).get("required"))
                and "ticket" in (result.get("twoFactor") or {})
                and not sessions,
                result,
            )
    finally:
        twofa.email_factor_ready = lambda user: False
        try:
            with SessionLocal() as db:
                payload = PasskeyLoginVerifyIn(
                    nonce="nonce-1234567891",
                    credential={"id": "cred-hardening"},
                    username="hard-passkey",
                )
                try:
                    auth_router.passkey_login_verify(payload, fake_request(), Response(), db)
                    blocked = False
                    detail = ""
                except HTTPException as exc:
                    blocked = exc.status_code == 403
                    detail = exc.detail
                check("没有邮箱因子时 fail closed", blocked and not sessions, detail)
        finally:
            auth_router._passkey_handshake = orig["handshake"]
            auth_router.webauthn_chal.pop_key = orig["pop"]
            auth_router.passkey_service.verify_authentication = orig["verify"]
            auth_router._check_login_allowed = orig["allowed"]
            auth_router._finish_login = orig["finish"]
            auth_router._set_session = orig["session"]
            twofa.email_factor_ready = orig["email_ready"]

    print("\n[21] 匿名邮箱核验")
    orig_deliver = email_code.deliver
    email_code.deliver = lambda *a, **k: None
    email_code._codes.clear()
    email_code._last_sent.clear()
    email_code._device_log.clear()
    email_code._ip_log.clear()
    try:
        email_code.issue("reset", "victim@example.test", "", ip="1.1.1.1")
        key = email_code._key("reset", "victim@example.test")
        code = email_code._codes[key].code
        for _ in range(4):
            email_code.verify("reset", "victim@example.test", "000000", requester="1.1.1.1")
        ok, msg = email_code.verify("reset", "victim@example.test", "000000", requester="2.2.2.2")
        check("别的 IP 试错只得到「已失效」", not ok and "失效" in msg, msg)
        after = email_code._codes[key].attempts
        check("别的 IP 不消耗尝试次数", after == 4, after)
        ok, msg = email_code.verify("reset", "victim@example.test", code, requester="1.1.1.1")
        check("发码 IP 仍能正常核验", ok, msg)
    finally:
        email_code.deliver = orig_deliver
        email_code._codes.clear()
        email_code._last_sent.clear()

    print("\n[22] 登录限流桶")
    with SessionLocal() as db:
        user = db.get(User, alice_id)
        req = fake_request("7.7.7.7")
        key_name = auth_router._login_rate_key(req, user, "hard-alice")
        key_mail = auth_router._login_rate_key(req, user, "alice@example.test")
        check("用户名 / 邮箱登录共用一个桶", key_name == key_mail, key_name)
        key_other = auth_router._login_rate_key(req, None, "HARD-ALICE")
        check("不存在账号按规范化账号名分桶", key_other.endswith("|hard-alice"), key_other)

    print("\n[23] AI SSE 缓冲上限")
    class FakeResp:
        def __init__(self, lines):
            self.lines = lines

        def __enter__(self):
            return self.lines

        def __exit__(self, *exc):
            return False

    cfg = {
        "baseUrl": "http://upstream.test",
        "model": "fake",
        "maxOutput": 0,
        "maxInput": 1000,
        "maxRounds": 1,
        "thinking": False,
        "vision": False,
        "readContent": False,
        "writeFiles": False,
        "moveFiles": False,
        "quickTransfer": False,
        "deleteFiles": False,
        "themeColor": False,
        "key": "k",
        "protocol": "openai",
    }
    orig_ai = {
        "endpoints": ai.endpoints,
        "headers": ai.headers_for,
        "trim": ai.trim_history,
        "openai_msgs": ai.to_openai_messages,
        "specs": ai.tool_specs,
        "budget": ai._round_budget,
        "response": ai._response,
        "arg_cap": ai.MAX_TOOL_ARGS_CHARS,
        "arg_total": ai.MAX_TOOL_ARGS_TOTAL_CHARS,
    }
    ai.endpoints = lambda base, proto: ("", "http://upstream.test", "")
    ai.headers_for = lambda cfg, proto: {}
    ai.trim_history = lambda messages, system, max_input: messages
    ai.to_openai_messages = lambda system, history, vision: list(history)
    ai._round_budget = lambda cfg: (False, 1)
    ai.MAX_TOOL_ARGS_CHARS = 1000
    ai.MAX_TOOL_ARGS_TOTAL_CHARS = 1000
    line = b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"' + b"a" * 2000 + b'"}}]}}]}\n'
    try:
        ai.tool_specs = lambda cfg: [{"type": "function", "function": {"name": "x"}}]
        ai._response = lambda *a, **k: FakeResp([line])
        with SessionLocal() as db:
            user = db.get(User, alice_id)
            try:
                list(ai._stream_openai(user, cfg, [], "sys", want_usage=False))
                raised = False
                detail = ""
            except ai.AiError as exc:
                raised = True
                detail = exc.message
        check("工具参数超限会中止", raised and "参数过大" in detail, detail)

        ai.tool_specs = lambda cfg: []
        ai._response = lambda *a, **k: FakeResp([line * 3])
        with SessionLocal() as db:
            user = db.get(User, alice_id)
            events = list(ai._stream_openai(user, cfg, [], "sys", want_usage=False))
        check("没开工具时不累积工具参数", bool(events) and events[-1][0] == "done", events[-1][0] if events else "")
    finally:
        ai.endpoints = orig_ai["endpoints"]
        ai.headers_for = orig_ai["headers"]
        ai.trim_history = orig_ai["trim"]
        ai.to_openai_messages = orig_ai["openai_msgs"]
        ai.tool_specs = orig_ai["specs"]
        ai._round_budget = orig_ai["budget"]
        ai._response = orig_ai["response"]
        ai.MAX_TOOL_ARGS_CHARS = orig_ai["arg_cap"]
        ai.MAX_TOOL_ARGS_TOTAL_CHARS = orig_ai["arg_total"]

    print("\n[24] AI 快传节点 / 写配额")
    with SessionLocal() as db:
        user = db.get(User, alice_id)
        quick = Node(
            user_id=user.id,
            parent_id=None,
            type="file",
            name="quick-hidden.bin",
            size=25 * 1024,
            quick_owned=True,
            created_at=utcnow(),
        )
        db.add(quick)
        db.commit()
        check("路径解析看不到 quick 节点", ai._find_child(db, user.id, None, "quick-hidden.bin") is None)
        try:
            ai._resolve_path(db, user.id, "quick-hidden.bin")
            invisible = False
        except ai.ToolError:
            invisible = True
        check("resolve 路径也看不到 quick 节点", invisible)

        user.quota_bytes = 30 * 1024
        user.used_bytes = 0
        db.commit()
        try:
            ai._run_tool(
                db,
                user,
                "write_file",
                {"path": "over.txt", "content": "a" * 10000},
                {"write": True},
            )
            blocked = False
            detail = ""
        except ai.ToolError as exc:
            blocked = True
            detail = str(exc)
        check("quick 暂存算进 write_file 配额", blocked and "空间不够" in detail, detail)

        user.quota_bytes = 10 * 1024**2
        db.commit()
        ai._run_tool(
            db,
            user,
            "write_file",
            {"path": "quick-hidden.bin", "content": "hello"},
            {"write": True},
        )
        db.expire_all()
        normal = db.query(Node).filter(
            Node.user_id == user.id,
            Node.name == "quick-hidden.bin",
            Node.quick_owned.is_(False),
        ).first()
        quick = db.query(Node).filter(
            Node.user_id == user.id,
            Node.name == "quick-hidden.bin",
            Node.quick_owned.is_(True),
        ).first()
        check("同名写入落到普通节点", normal is not None and normal.size == 5, normal.size if normal else None)
        check("quick 节点没被覆盖", quick is not None and quick.size == 25 * 1024, quick.size if quick else None)

        quick_folder = Node(
            user_id=user.id,
            parent_id=None,
            type="folder",
            name="quick-folder",
            size=0,
            quick_owned=True,
        )
        db.add(quick_folder)
        db.commit()
        try:
            ns.require_parent(db, user.id, quick_folder.id)
            rejected = False
        except HTTPException as exc:
            rejected = exc.status_code in (400, 404)
        check("quick 文件夹不能当上传目标", rejected)

    print("\n[25] 申诉驳回不再封已解封账号")
    with SessionLocal() as db:
        for uid, expired in ((carol_id, True), (dave_id, False)):
            user = db.get(User, uid)
            user.banned = True
            user.ban_reason = "回归"
            user.banned_at = utcnow()
            user.ban_until = (
                utcnow() - timedelta(days=1) if expired else utcnow() + timedelta(days=7)
            )
            db.commit()
        carol = db.get(User, carol_id)
        carol.banned = False
        carol.ban_until = utcnow() - timedelta(days=1)
        db.commit()
        appeal = BanAppeal(user_id=carol_id, message="我好了", status="pending")
        db.add(appeal)
        db.commit()
        admin = SimpleNamespace(id=1, is_super=True)
        ai_audit_service._apply_appeal(db, appeal.id, False, admin, "维持原判", False, 0)
        db.commit()
        db.refresh(carol)
        check("已解封账号不会被 AI 驳回重新永封", carol.banned is False, carol.banned)

        dave = db.get(User, dave_id)
        appeal2 = BanAppeal(user_id=dave_id, message="再申诉", status="pending")
        db.add(appeal2)
        db.commit()
        ai_audit_service._apply_appeal(db, appeal2.id, False, admin, "维持原判", False, 0)
        db.commit()
        db.refresh(dave)
        check("仍在封禁的账号可以改判永久", dave.banned is True and dave.ban_until is None, dave.ban_until)

    print("\n[26] 聊天收件目录 / 快传暂存")
    with SessionLocal() as db:
        bob = db.get(User, bob_id)
        qt = QuickTransfer(
            kind="send",
            owner_id=alice_id,
            peer_id=bob_id,
            token="t" * 32,
            name="聊天文件",
            size=0,
            count=1,
            send_status="pending",
            result_seen=True,
            created_at=utcnow(),
        )
        db.add(qt)
        db.flush()
        staged = Node(
            user_id=bob_id,
            parent_id=None,
            type="folder",
            name="聊天文件",
            size=0,
            quick_owned=True,
            pending_send_id=qt.id,
        )
        db.add(staged)
        db.flush()
        saved = Node(
            user_id=bob_id,
            parent_id=staged.id,
            type="file",
            name="saved.txt",
            size=100,
            blob_sha256=None,
        )
        db.add(saved)
        bob.used_bytes = 100
        qt.node_ids = json.dumps([staged.id])
        staged_id, inbox_probe = staged.id, None
        db.commit()

        inbox = cs._inbox_folder(db, bob)
        inbox_id = inbox.id
        check("聊天收件目录不是暂存副本", inbox.quick_owned is False, inbox_id)
        check("暂存副本仍在，收件目录另建", inbox_id != staged_id, f"{inbox_id}/{staged_id}")

        deleted = qs._purge_staging(db, qt)
        db.commit()
        db.expire_all()
        check("清理暂存时连带删除子树", deleted >= 2, deleted)
        check("清理后配额重算为 0", db.get(User, bob_id).used_bytes == 0, db.get(User, bob_id).used_bytes)
        check("暂存文件夹已删除", db.get(Node, staged_id) is None)
        check("正常收件目录还在", db.get(Node, inbox_id) is not None)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())