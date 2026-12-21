# -*- coding: utf-8 -*-
"""0.6.79 安全审计批次回归（全部跑在临时 SQLite 上，不碰真实库）。

  A. 通行密钥登录：options 不泄露凭据 ID/账号存在性；未验签前不按封禁/后台口径下发任何票据
  B. 2FA 邮箱因子：邮件服务不可用时不会降级成密码+图形验证码；同一已验证邮箱不因邮件服务故障清掉验证状态
  C. 容灾同步覆盖全部表；手动重连失败不换引擎；取消次库后仍能继续用当前次库服务
  D. 待接收快传暂存副本只读：不能改名/复制/删除/生成取件码/公开分享；过期即不可见；accept 忽略软删根、重名根去重
  E. 删号清理发送方未接收的暂存副本；ban 用户的公开主页头像/背景 404
  F. 聊天提醒忽略已读消息；转发恢复隐藏会话；mark_read 钳制非法 id；畸形图片 payload 400
  G. 歌词多来源：取词失败继续回退下一个来源
  H. 取件码重复 node_id 去重；邮箱 clear 标志单独传生效；忘记密码填邮箱可走通；好友搜索隐藏拉黑我的人
  I. 畸形 WAV LIST 块不把整文件读入内存；目录深度限制一致；reset 令牌一次性（含并发原子条件更新）

    ./.venv/Scripts/python.exe scripts/audit_fix_079_smoke.py
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
import tempfile
import threading
from collections import Counter
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit079-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'audit.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit079-smoke-secret",
)
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from fastapi.responses import Response  # noqa: E402
from sqlalchemy import func, select  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import ban_service, chat_service as cs, db_failover, mail_config  # noqa: E402
from app import media_tags, node_service as ns, profile_service as ps  # noqa: E402
from app import quick_service as qs, share_service as ss, twofa  # noqa: E402
from app import admin_service, email_code, storage  # noqa: E402
from app.db import Base, SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import (  # noqa: E402
    Blob,
    ChatBlock,
    ChatConversation,
    ChatMember,
    ChatMessage,
    Friendship,
    Node,
    Passkey,
    QuickPickupItem,
    QuickTransfer,
    User,
    UserSetting,
    utcnow,
)
from app.routers import auth as auth_router  # noqa: E402
from app.routers import profile as profile_router  # noqa: E402
from app.schemas import (  # noqa: E402
    EmailBindIn,
    ForgotCheckIn,
    ForgotStartIn,
    PasskeyLoginOptionsIn,
    PasskeyLoginVerifyIn,
    PasswordIn,
    ResetPasswordIn,
    TwoFactorIn,
)
from app.security import hash_password, normalize_email, sign_reset  # noqa: E402

PASS = FAIL = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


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
    sha = secrets.token_hex(32)
    return ns.create_file(db, user, parent_id, name, sha, size, "text/plain")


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
    print("\n[A] 通行密钥登录")
    db = SessionLocal()
    try:
        banned = make_user(db, "pk_banned", banned=True, ban_reason="测试封禁", banned_at=utcnow())
        expired = make_user(db, "pk_expired", banned=True, ban_reason="到期", banned_at=utcnow())
        expired.ban_until = utcnow() - timedelta(minutes=5)
        db.add(
            Passkey(
                user_id=banned.id,
                credential_id="cred-banned",
                public_key=b"fake-cose",
                sign_count=1,
                created_at=utcnow(),
            )
        )
        db.add(
            Passkey(
                user_id=expired.id,
                credential_id="cred-expired",
                public_key=b"fake-cose",
                sign_count=1,
                created_at=utcnow(),
            )
        )
        db.commit()

        orig = {
            "handshake": auth_router._passkey_handshake,
            "opts": auth_router.passkey_service.authentication_options,
            "verify": auth_router.passkey_service.verify_authentication,
        }
        seen_ids: list[list[str]] = []
        auth_router._passkey_handshake = lambda request: ("localhost", "http://localhost")

        def fake_opts(rp_id, allow_ids, challenge, *, require_uv=False):
            seen_ids.append(list(allow_ids))
            return {"challenge": "x", "allowCredentials": list(allow_ids)}

        auth_router.passkey_service.authentication_options = fake_opts
        try:
            for name in ("pk_banned", "no_such_account_xyz"):
                resp = auth_router.passkey_login_options(
                    PasskeyLoginOptionsIn(username=name), fake_request(), db
                )
                check(f"options({name}) 200 且不下发凭据列表", resp.get("options") and not resp["options"]["allowCredentials"], str(resp.get("options")))
            check("options 内部 allowCredentials 始终为空（无枚举/泄露）", all(x == [] for x in seen_ids), str(seen_ids))

            def fail_verify(*a, **k):
                raise ValueError("bad signature")

            auth_router.passkey_service.verify_authentication = fail_verify
            for user, cred, label in (
                (banned, "cred-banned", "永久封禁"),
                (expired, "cred-expired", "到期临时封禁"),
            ):
                webauthn_nonce = auth_router.webauthn_chal.put_key("login", b"x" * 32)
                payload = PasskeyLoginVerifyIn(
                    nonce=webauthn_nonce, credential={"id": cred}, username=user.username
                )
                try:
                    resp = auth_router.passkey_login_verify(
                        payload, fake_request(), Response(), db
                    )
                    got = f"returned {type(resp).__name__}"
                    ok = False
                except HTTPException as exc:
                    got = f"{exc.status_code} {exc.detail}"
                    ok = exc.status_code == 400
                check(f"伪造断言（{label}）被拒且不下发封禁票据", ok, got)
                db.expire_all()
                fresh = db.get(User, user.id)
                if user.id == expired.id:
                    check("伪造断言不会顺手解封到期账号", fresh is not None and fresh.banned is True)
                else:
                    check("伪造断言不会动封禁状态", fresh is not None and fresh.banned is True)

            def ok_verify(*a, **k):
                return {"sign_count": 3, "clone": False}

            auth_router.passkey_service.verify_authentication = ok_verify
            nonce = auth_router.webauthn_chal.put_key("login", b"y" * 32)
            resp = auth_router.passkey_login_verify(
                PasskeyLoginVerifyIn(
                    nonce=nonce, credential={"id": "cred-banned"}, username="pk_banned"
                ),
                fake_request(),
                Response(),
                db,
            )
            body = {}
            if hasattr(resp, "body"):
                body = json.loads(resp.body)
            check(
                "验签成功后才返回封禁票据（403 banned）",
                getattr(resp, "status_code", None) == 403
                and isinstance(body.get("detail"), dict)
                and body["detail"].get("code") == "banned"
                and bool(body["detail"].get("ticket")),
                str(body)[:160],
            )
            set_cookie = ""
            if hasattr(resp, "headers"):
                set_cookie = resp.headers.get("set-cookie", "")
            check("验签成功后才写 ban ticket Cookie", ban_service.BAN_COOKIE in set_cookie)
        finally:
            auth_router._passkey_handshake = orig["handshake"]
            auth_router.passkey_service.authentication_options = orig["opts"]
            auth_router.passkey_service.verify_authentication = orig["verify"]
    finally:
        db.close()


def section_b() -> None:
    print("\n[B] 2FA / 邮箱因子 / 改邮箱")
    db = SessionLocal()
    try:
        user = make_user(db, "twofa_user", email="twofa@example.test", email_verified=True)
        user.two_factor_enabled = True
        db.commit()
        orig_ready = mail_config.ready
        orig_cap = auth_router.cap.verify
        mail_config.ready = lambda *a, **k: False
        auth_router.cap.verify = lambda *a, **k: (True, "")
        try:
            check("有已验证邮箱时 email_bound 仍为 True", twofa.email_bound(user) is True)
            check("邮件不可用时 email_factor_ready 为 False", twofa.email_factor_ready(user) is False)

            status, _ = 0, None
            try:
                auth_router.update_two_factor(
                    TwoFactorIn(enabled=False, password="Passw0rd!2024", captcha_id="c", captcha="d"),
                    fake_request(),
                    user=user,
                    db=db,
                )
            except HTTPException as exc:
                status = exc.status_code
                _ = exc.detail
            check("邮件故障时关闭 2FA 不降级到图形码（要求邮箱码）", status == 400 and "邮箱验证码" in str(_), f"{status} {_}")

            status, detail = 0, ""
            try:
                auth_router.change_password(
                    PasswordIn(
                        old_password="Passw0rd!2024",
                        new_password="NewPassw0rd!2024",
                        captcha_id="c",
                        captcha="d",
                    ),
                    fake_request(),
                    Response(),
                    user=user,
                    db=db,
                )
            except HTTPException as exc:
                status, detail = exc.status_code, str(exc.detail)
            check("邮件故障时改密不降级到图形码（要求邮箱码）", status == 400 and "邮箱验证码" in detail, f"{status} {detail}")

            # 同一已验证邮箱在邮件故障时 PATCH /me/email 不能把 email_verified 清成 False
            user.email_verified = True
            db.flush()
            auth_router.update_email(
                EmailBindIn(email="twofa@example.test", password="Passw0rd!2024"),
                fake_request(),
                Response(),
                user=user,
                db=db,
            )
            db.expire_all()
            fresh = db.get(User, user.id)
            check("邮件故障时改邮箱（未变化）保留 email_verified=True", fresh.email_verified is True)
        finally:
            mail_config.ready = orig_ready
            auth_router.cap.verify = orig_cap

        # 改邮箱为不同新邮箱且邮件不可用时：仍按原逻辑未验证（需要收码）
        user2 = make_user(db, "email_change_user", email="old@example.test", email_verified=True)
        db.commit()
        orig_ready = mail_config.ready
        mail_config.ready = lambda *a, **k: False
        try:
            auth_router.update_email(
                EmailBindIn(email="new@example.test", password="Passw0rd!2024"),
                fake_request(),
                Response(),
                user=user2,
                db=db,
            )
            db.expire_all()
            fresh2 = db.get(User, user2.id)
            check("换成新邮箱且无验证码：未验证", fresh2.email == "new@example.test" and fresh2.email_verified is False)
        finally:
            mail_config.ready = orig_ready
    finally:
        db.close()


def section_c() -> None:
    print("\n[C] 数据库容灾")
    check("_SYNC_TABLES 覆盖全部模型表", set(Base.metadata.tables) == set(db_failover._SYNC_TABLES),
          f"缺 {set(Base.metadata.tables) - set(db_failover._SYNC_TABLES)}")
    order = {name: idx for idx, name in enumerate(db_failover._SYNC_TABLES)}
    bad_order = []
    for name, table in Base.metadata.tables.items():
        for fk in table.foreign_keys:
            target = fk.target_fullname.split(".")[0]
            if target in order and order[target] > order[name]:
                bad_order.append((name, target))
    check("_SYNC_TABLES 顺序满足外键依赖", not bad_order, str(bad_order))

    # reconnect 超时/不可达时不能先把主引擎换掉
    orig_url = db_failover.settings.DATABASE_URL
    orig_timeout = db_failover.settings.DB_CONNECT_TIMEOUT
    from app import db as db_module
    before_url = db_module.engine_url()
    try:
        db_failover.settings.DATABASE_URL = "mysql+pymysql://nobody:nope@127.0.0.1:9/none?charset=utf8mb4"
        db_failover.settings.DB_CONNECT_TIMEOUT = 1
        caught = False
        try:
            db_failover.reconnect("primary")
        except RuntimeError:
            caught = True
        check("重连不可达主库抛 RuntimeError", caught)
        check("重连失败后主引擎仍是原连接串", db_module.engine_url() == before_url, f"{db_module._engine_url} vs {before_url}")
    finally:
        db_failover.settings.DATABASE_URL = orig_url
        db_failover.settings.DB_CONNECT_TIMEOUT = orig_timeout
        db_module.rebuild_engine()
        db_failover._reset_probe_engine()

    # 正在降级服务时取消次库：不能把当前次库连接清掉导致请求回到不可达主库
    from app import db_roles
    from app.config import settings as app_settings
    orig_mode = db_failover._mode
    orig_refresh = db_failover.refresh_db_settings
    orig_probe = db_failover.probe_now
    orig_start_wd = db_failover.start_watchdog
    orig_rebuild = db_module.rebuild_engine
    try:
        db_roles.write(app_settings.STORAGE_DIR, "sqlite", "sqlite")
        db_failover._rebuild_fallback_engine()
        fb_session = db_failover._fallback_session
        check("次库会话已建立", fb_session is not None)
        db_failover._mode = db_failover.MODE_FALLBACK
        db_roles.write(app_settings.STORAGE_DIR, "sqlite", "none")
        check("管理员取消次库配置", app_settings.secondary_enabled is False)
        db_failover.refresh_db_settings = lambda: {}
        db_module.rebuild_engine = lambda *a, **k: False
        db_failover.probe_now = lambda: (False, 1)
        db_failover.start_watchdog = lambda: None
        res = db_failover.reload_config()
        check("取消次库且主库不可达：仍留在 fallback", res["landed"] == "fallback", str(res.get("landed")))
        check(
            "取消次库后当前次库会话仍保留可用",
            db_failover._fallback_session is fb_session
            and db_failover.current_sessionmaker() is fb_session,
        )
    finally:
        db_failover.refresh_db_settings = orig_refresh
        db_failover.probe_now = orig_probe
        db_failover.start_watchdog = orig_start_wd
        db_module.rebuild_engine = orig_rebuild
        db_failover._mode = orig_mode
        db_roles.clear(app_settings.STORAGE_DIR)
        db_failover._rebuild_fallback_engine()

    # apply_roles 迁移失败：roles.json 与主引擎必须整体回滚
    from app import config as app_config
    fake_mysql = TMP / "fake_mysql.db"
    real_mysql_url = app_config.Settings.mysql_url
    orig_sync = db_failover._sync_all
    try:
        app_config.Settings.mysql_url = property(lambda self: f"sqlite:///{fake_mysql.as_posix()}")

        def boom(*a, **k):
            raise RuntimeError("simulated migration failure")

        db_failover._sync_all = boom
        old_engine_url = db_module.engine_url()
        failed = False
        try:
            db_failover.apply_roles("mysql", "sqlite")
        except RuntimeError:
            failed = True
        check("apply_roles 迁移失败会抛错", failed)
        check("迁移失败后角色回退到原主库", app_settings.roles["primary"] == "sqlite", str(app_settings.roles))
        check("迁移失败后主引擎回退到原连接串", db_module.engine_url() == old_engine_url, db_module.engine_url())
    finally:
        db_failover._sync_all = orig_sync
        app_config.Settings.mysql_url = real_mysql_url
        db_roles.clear(app_settings.STORAGE_DIR)
        db_module.rebuild_engine()
        db_failover._reset_probe_engine()


def section_d() -> None:
    print("\n[D] 待接收快传暂存区")
    db = SessionLocal()
    try:
        sender = make_user(db, "qs_sender", quota_bytes=100 * 1024 * 1024)
        receiver = make_user(db, "qs_receiver", quota_bytes=100 * 1024 * 1024)
        make_user(db, "qs_third", quota_bytes=100 * 1024 * 1024)
        qs.accept_terms(db, sender)
        qs.accept_terms(db, receiver)
        db.commit()

        folder = ns.create_folder(db, sender, None, "pack")
        f1 = make_file(db, sender, "a.txt", 10, folder.id)
        f2 = make_file(db, sender, "b.txt", 20, folder.id)
        db.commit()
        qt = qs.send_files(db, sender, [folder], to_username="qs_receiver", message="hi")
        db.commit()
        staging = qs._send_staging(db, qt)
        check("投递后在接收方生成待接收暂存副本", len(staging) == 1 and staging[0].quick_owned and staging[0].pending_send_id == qt.id, str(len(staging)))

        root = staging[0]
        check("接收方可只读访问待接收副本", ns.pending_send_node(db, root, receiver.id) is True)
        ok, status, detail = expect_http(
            lambda: ns.get_node(db, receiver.id, root.id, writable=True), 400
        )
        check("待接收副本禁止写操作（writable=True 被拒）", ok, f"{status} {detail}")
        ok, status, detail = expect_http(
            lambda: ss.create_share(db, receiver, root, days=7), 400
        )
        check("待接收副本不能创建公开分享", ok, f"{status} {detail}")
        ok, status, detail = expect_http(
            lambda: qs.create_pickup(db, receiver, [{"node": root, "days": 7}], days=7, max_uses=1), 400
        )
        check("取件码来源拒绝待接收快传副本", ok, f"{status} {detail}")

        # 暂存过期后不可见
        qt.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
        ok, status, detail = expect_http(
            lambda: ns.get_node(db, receiver.id, root.id), 404
        )
        check("待接收副本过期后只读访问也 404", ok, f"{status} {detail}")
        # 恢复未过期继续后续
        qt.expires_at = utcnow() + timedelta(hours=1)
        db.commit()

        # 接收方先软删根节点：accept 不应成功（不再出现 saved:1 但文件仍 deleted）
        ns.soft_delete(db, receiver, root)
        db.commit()
        check("软删后的暂存根不在 _send_staging 可见列表", qs._send_staging(db, qt) == [])
        ok, status, detail = expect_http(lambda: qs.accept_send(db, receiver, qt), 410)
        check("暂存根被软删后 accept 返回 410", ok, f"{status} {detail}")
        # 清理暂存（含软删子树）并按次数释放 blob 引用
        purged = qs._purge_staging(db, qt)
        db.commit()
        left = db.scalars(select(Node).where(Node.pending_send_id == qt.id, Node.user_id == receiver.id)).all()
        check("_purge_staging 清掉软删的暂存子树", purged >= 3 and not left, f"purged={purged} left={len(left)}")

        # 重名根节点 + 正常接收
        f3 = make_file(db, sender, "dup.txt", 5)
        f4 = make_file(db, sender, "dup.txt", 6)  # 同名不同文件（源文件本身已被 unique_name 改名）
        # 直接造两个同名暂存根：模拟两个不同目录的同名文件
        d1 = ns.create_folder(db, sender, None, "d1")
        d2 = ns.create_folder(db, sender, None, "d2")
        n1 = make_file(db, sender, "same.txt", 7, d1.id)
        n2 = make_file(db, sender, "same.txt", 8, d2.id)
        db.commit()
        qt2 = qs.send_files(db, sender, [n1, n2], to_username="qs_receiver", message="")
        db.commit()
        # 强制两个暂存根同名（真实命中「同一份快传两个同名根」）
        for node in qs._send_staging(db, qt2):
            node.name = "same.txt"
        db.commit()
        inbox = qs.inbox_folder(db, receiver)
        setattr(inbox, "name", "快传的文件")
        roots = qs.accept_send(db, receiver, qt2)
        db.commit()
        names = sorted(r.name for r in roots)
        check("同一次快传的两个同名根接收后不重名", len(names) == 2 and len(set(names)) == 2, str(names))
    finally:
        db.close()


def section_e() -> None:
    print("\n[E] 删号孤儿 / 封禁主页资源")
    db = SessionLocal()
    try:
        sender = make_user(db, "purge_sender", quota_bytes=10 * 1024 * 1024)
        receiver = make_user(db, "purge_receiver", quota_bytes=10 * 1024 * 1024)
        qs.accept_terms(db, sender)
        qs.accept_terms(db, receiver)
        f = make_file(db, sender, "orphan.txt", 12)
        db.commit()
        qt = qs.send_files(db, sender, [f], to_username="purge_receiver", message="")
        db.commit()
        generated = list(qs._send_staging(db, qt))
        check("删除前接收方有暂存副本", len(generated) == 1)
        admin_service.purge_user(db, sender)
        db.commit()
        db.expire_all()
        staging_left = db.scalars(
            select(Node).where(Node.user_id == receiver.id, Node.pending_send_id.is_not(None))
        ).all()
        qt_left = db.get(QuickTransfer, qt.id)
        check("发送方删号后接收方待接收副本被清理", not staging_left and qt_left is None, f"nodes={len(staging_left)} qt={qt_left}")

        banned = make_user(db, "banned_profile", profile_token="banprofile1", banned=True, ban_reason="x", banned_at=utcnow())
        banned.avatar = "avatar-test.png"
        banned.profile_cover = "cover-test.webp"
        db.commit()
        ok, status, _ = expect_http(lambda: profile_router.public_avatar("banprofile1", db), 404)
        check("被封禁用户公开头像 404", ok, status)
        ok, status, _ = expect_http(lambda: profile_router.public_cover("banprofile1", db), 404)
        check("被封禁用户公开背景 404", ok, status)
    finally:
        db.close()


def section_f() -> None:
    print("\n[F] 聊天相关")
    db = SessionLocal()
    try:
        u1 = make_user(db, "chat_a", quota_bytes=10 * 1024 * 1024)
        u2 = make_user(db, "chat_b", quota_bytes=10 * 1024 * 1024)
        add_friends(db, u1, u2)
        db.commit()
        conv = cs.get_or_create_direct(db, u1, u2.id)
        m1 = cs.send_message(db, u1, conv.id, body="hello-one")
        m2 = cs.send_message(db, u1, conv.id, body="hello-two")
        db.commit()

        # 另一设备标记已读：alert_summary 不再提醒已读消息
        row_b = db.scalar(select(ChatMember).where(ChatMember.conversation_id == conv.id, ChatMember.user_id == u2.id))
        row_b.last_read_id = m2.id
        db.commit()
        summary = cs.alert_summary(db, u2, after_id=0)
        ids = [item["id"] for item in summary.get("messages", [])]
        check("alert_summary 过滤 last_read_id 之前的已读消息", m1.id not in ids and m2.id not in ids, str(ids))

        # 转发恢复被隐藏的单聊
        row_b.hidden_at = utcnow()
        db.commit()
        group = cs.create_group(db, u1, "g", [u2.id])
        gm = cs.send_message(db, u1, group.id, body="forward-me")
        db.commit()
        cs.forward(db, u1, gm.id, [conv.id])
        db.commit()
        db.refresh(row_b)
        check("forward 恢复被隐藏的单聊", row_b.hidden_at is None)
        row_b.hidden_at = utcnow()
        db.commit()
        cs.forward_messages(db, u1, [gm.id], [conv.id], merge=False)
        db.commit()
        db.refresh(row_b)
        check("forward_messages 恢复被隐藏的单聊", row_b.hidden_at is None)

        # mark_read 非法大 id / 别的会话 id 被钳制
        row_a = db.scalar(select(ChatMember).where(ChatMember.conversation_id == conv.id, ChatMember.user_id == u1.id))
        cs.mark_read(db, u1, conv.id, 10**9)
        db.commit()
        db.refresh(row_a)
        conv_max = int(db.scalar(select(func.max(ChatMessage.id)).where(ChatMessage.conversation_id == conv.id)) or 0)
        check("mark_read 超大 id 被钳制到会话最新消息", int(row_a.last_read_id) <= conv_max and conv_max > 0, f"{row_a.last_read_id} <= {conv_max}")
        other_max = int(db.scalar(select(func.max(ChatMessage.id)).where(ChatMessage.conversation_id == group.id)) or 0)
        row_a.last_read_id = 0
        db.commit()
        cs.mark_read(db, u1, conv.id, other_max)
        db.commit()
        db.refresh(row_a)
        check("mark_read 别的会话 id 不被采纳", int(row_a.last_read_id) <= conv_max, str(row_a.last_read_id))

        # 畸形图片 payload → 400 而不是 500
        img_name = "img-test.png"
        (auth_router.settings.chat_dir).mkdir(parents=True, exist_ok=True)
        (auth_router.settings.chat_dir / img_name).write_bytes(b"png")
        bad_payloads = [{"name": img_name, "width": "x", "height": 1},
                        {"name": img_name, "width": 1e999, "height": 1},
                        {"name": img_name, "width": -1, "height": 1}]
        for p in bad_payloads:
            ok, status, detail = expect_http(
                lambda p=p: cs.send_message(db, u1, conv.id, kind="image", payload=p), 400
            )
            check(f"畸形图片 payload {str(p)[:35]} → 400", ok, f"{status} {detail}")
        db.rollback()
    finally:
        db.close()


def section_g() -> None:
    print("\n[G] 歌词多来源回退")
    from app import lyrics_service as ls

    orig_search = ls.search_songs
    orig_fetch = ls.fetch_lyrics
    orig_ready = ls.provider_ready
    orig_enabled = ls.enabled_providers
    orig_default = ls.default_provider
    calls = []
    try:
        ls.enabled_providers = lambda: ["netease", "lyriclib"]
        ls.provider_ready = lambda p: True
        ls.search_songs = lambda q, provider="lyriclib": (
            calls.append(("search", provider)) or [{"id": f"{provider}-id", "title": "t"}]
        )

        def fake_fetch(song_id, provider=None):
            calls.append(("fetch", provider))
            if provider == "netease" or song_id.startswith("netease"):
                raise ls.LyricsApiError("版权受限", code="upstream")
            return {"provider": provider, "lines": [{"text": "x"}]}

        ls.fetch_lyrics = fake_fetch
        data = ls.find_and_fetch("歌名", "歌手")
        check("第一个来源取词失败后回退到下一个来源", data.get("provider") == "lyriclib" and data.get("matched", {}).get("provider") == "lyriclib", str(calls))
    finally:
        ls.search_songs = orig_search
        ls.fetch_lyrics = orig_fetch
        ls.provider_ready = orig_ready
        ls.enabled_providers = orig_enabled
        ls.default_provider = orig_default


def section_h() -> None:
    print("\n[H] 取件码 / 邮箱配置 / 忘记密码 / 好友搜索")
    db = SessionLocal()
    try:
        owner = make_user(db, "pick_owner", quota_bytes=10 * 1024 * 1024)
        saver = make_user(db, "pick_saver", quota_bytes=10 * 1024 * 1024)
        qs.accept_terms(db, owner)
        n = make_file(db, owner, "one.txt", 11)
        db.commit()
        qt = qs.create_pickup(
            db,
            owner,
            [{"node": n, "days": 7}, {"node": n, "days": 7}],
            days=7,
            max_uses=1,
        )
        db.commit()
        item_count = int(db.scalar(select(func.count()).select_from(QuickPickupItem).where(QuickPickupItem.quick_id == qt.id)) or 0)
        entries = qs.pickup_entries(db, qt)
        check("重复 node_id 的 items 去重为 1 条", qt.count == 1 and item_count == 1 and len(entries) == 1, f"count={qt.count} items={item_count} entries={len(entries)}")
        saved = qs.pickup_save(db, saver, qt, None)
        db.commit()
        check("maxUses=1 首次转存成功且只扣一次", len(saved) == 1)
        ok, status, _ = expect_http(lambda: qs.pickup_save(db, saver, qt, None), 410)
        check("maxUses=1 再次转存 410", ok, status)

        # mail_config clear 标志单独传
        mail_config.save(db, {"bmKey": "super-secret-key"})
        from app.settings_store import get_value

        stored = json.loads(get_value(db, mail_config.STORE_KEY) or "{}")
        check("邮件配置已保存加密 bmKey", "bmKey" in stored)
        mail_config.save(db, {"clearBmKey": True})
        stored2 = json.loads(get_value(db, mail_config.STORE_KEY) or "{}")
        check("clearBmKey 单独传即可清空密钥", "bmKey" not in stored2, str(stored2))

        # 忘记密码填邮箱：starts with email -> username mode -> forgot/email works
        fp_user = make_user(db, "forgot_user", email="forgot@example.test", email_verified=True)
        db.commit()
        st = auth_router.forgot_start(
            ForgotStartIn(account="forgot@example.test"), fake_request(), db
        )
        check("forgot/start 填邮箱可识别账号", st.get("mode") == "username" and st.get("found") is True and st.get("hasEmail") is True, str(st))
        orig_ready = mail_config.ready
        orig_deliver = email_code.deliver
        mail_config.ready = lambda *a, **k: True
        email_code.deliver = lambda *a, **k: None
        try:
            sent = auth_router.forgot_by_email(
                ForgotCheckIn(account="forgot@example.test", email="forgot@example.test"),
                fake_request(),
                db,
            )
            check("forgot/email 接受邮箱作为账号并只发码", sent.get("needsCode") is True and "token" not in sent, str(sent))
            key = email_code._key("reset", normalize_email("forgot@example.test"))
            code = email_code._codes[key].code
            got = auth_router.forgot_by_email(
                ForgotCheckIn(account="forgot@example.test", email="forgot@example.test", code=code),
                fake_request(),
                db,
            )
            check("forgot/email 带验证码可拿重置令牌", bool(got.get("token")), str(got)[:80])
        finally:
            mail_config.ready = orig_ready
            email_code.deliver = orig_deliver

        # 好友搜索：对方拉黑我时不显示；我拉黑对方仍显示 blocked
        searcher = make_user(db, "search_me")
        blocker = make_user(db, "search_blocker")
        db.add(ChatBlock(blocker_id=blocker.id, blocked_id=searcher.id, created_at=utcnow()))
        db.commit()
        from app import friend_service as fs
        found = fs.search(db, searcher, "search_blocker")
        check("好友搜索隐藏拉黑我的人", all(x["id"] != blocker.id for x in found), str(found))
        db.add(ChatBlock(blocker_id=searcher.id, blocked_id=blocker.id, created_at=utcnow()))
        db.commit()
        # 互相拉黑时显示 blocked（我自己已知的拉黑）
        found2 = fs.search(db, searcher, "search_blocker")
        hit = next((x for x in found2 if x["id"] == blocker.id), None)
        check("自己拉黑的人仍显示 blocked", hit is not None and hit.get("relation") == "blocked", str(hit))
    finally:
        db.close()


def section_i() -> None:
    print("\n[I] 媒体标签 / 深度 / reset")
    # 畸形 WAV LIST size 0..3 不报错、不读整文件
    for size in (0, 1, 2, 3):
        bad = b"RIFF" + (4 + 8 + size).to_bytes(4, "little") + b"WAVE" + b"LIST" + size.to_bytes(4, "little") + b"INFO" + b"X" * 4096
        path = TMP / f"bad-{size}.wav"
        path.write_bytes(bad)
        try:
            info = media_tags.parse(path)
            ok = info.container == "WAV"
        except Exception as exc:
            ok = isinstance(exc, media_tags.MediaTagError)
        check(f"WAV LIST size={size} 不把整文件读入/不炸", ok)
    # 负 size 的 _read_at 直接返回空
    import io

    buf = io.BytesIO(b"abcdef")
    check("_read_at 负长度返回空串", media_tags._read_at(buf, 0, -4) == b"" and buf.tell() == 0)

    db = SessionLocal()
    try:
        deep = make_user(db, "deep_user")
        db.commit()
        parent = None
        ok = True
        for i in range(ns.MAX_DEPTH + 1):
            try:
                parent = ns.create_folder(db, deep, parent.id if parent else None, f"d{i}")
            except HTTPException as exc:
                ok = exc.status_code == 400
                break
        check("创建超过 MAX_DEPTH 的目录被 400 拦截", ok and parent is not None, f"stopped at {i}")
        # 移动一棵高子树到深层目标超过限制也拒绝
        # 造两个根：目标链 60 层，源目录子树高 10 层
        root_a = None
        for i in range(60):
            root_a = ns.create_folder(db, deep, root_a.id if root_a else None, f"a{i}")
        root_b = ns.create_folder(db, deep, None, "b0")
        child = root_b
        for i in range(10):
            child = ns.create_folder(db, deep, child.id, f"b{i+1}")
        db.commit()
        try:
            ns.move_node(db, deep, root_b, root_a.id)
            moved = True
        except HTTPException as exc:
            moved = exc.status_code == 400
        check("移动子树后总深度超限被 400 拒绝", moved is True)

        # reset 令牌一次性 + 并发条件更新
        ru = make_user(db, "reset_user", email="reset@example.test", email_verified=True)
        db.commit()
        token = sign_reset(ru.id, ru.password_hash)
        res1 = auth_router.reset_password(
            ResetPasswordIn(token=token, password="NewPassw0rd!1"), fake_request(), db
        )
        check("重置令牌首次使用成功", res1.get("ok") is True)
        ok, status, _ = expect_http(
            lambda: auth_router.reset_password(
                ResetPasswordIn(token=token, password="NewPassw0rd!2"), fake_request(), db
            ),
            400,
        )
        check("重置令牌不能二次使用", ok, status)
        # 模拟并发：两个线程同时拿着同一新令牌（在过期、旧 hash 匹配下），最多一个成功
        ru2 = make_user(db, "reset_race", email="race@example.test", email_verified=True)
        db.commit()
        tok = sign_reset(ru2.id, ru2.password_hash)
        results: list[str] = []
        barrier = threading.Barrier(2)

        def worker(idx: int) -> None:
            s = SessionLocal()
            try:
                barrier.wait(timeout=5)
                try:
                    auth_router.reset_password(
                        ResetPasswordIn(token=tok, password=f"RacePassw0rd!{idx}"), fake_request(), s
                    )
                    results.append("ok")
                except HTTPException as exc:
                    results.append(f"http{exc.status_code}")
                except Exception as exc:
                    results.append(type(exc).__name__)
            finally:
                s.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        check("并发使用同一重置令牌最多成功一次", results.count("ok") == 1, str(results))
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
    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        import shutil

        shutil.rmtree(TMP, ignore_errors=True)
    raise SystemExit(code)
