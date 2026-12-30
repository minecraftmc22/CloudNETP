# -*- coding: utf-8 -*-
"""0.8.9 安全 / 一致性修复回归（隔离临时实例）。

覆盖：
  A. 后台头像接口权限映射：普通管理员可读用户头像；普通用户 / 未登录被拒
  B. 旧版关联站长账号保护：普通管理员不能重置密码 / 改邮箱 / 删除
  C. 恢复历史版本配额检查与 used_bytes 重算
  D. 公开分享合集根节点归属过滤（不泄露他人节点）
  E. 申诉附件鉴权：管理员会话 + audit.appeals；普通用户旧版 role/is_super 标记不再放行
  F. AI 审核细粒度权限：无 audit.reports 的普通管理员不能查看 / 应用 report
  G. 后台个人设置非法类型返回 400 而不是 500
  H. 重置链接基座不接受伪造 Host
  I. 后台任务租约：错误 owner 不能续租 / 完成
  J. Redis 不可用时 shared_state 自动降级到内存 / db
  K. 首次初始化 bootstrap token：自动生成落盘 / 校验 / 清理 / .env 优先

    ./.venv/Scripts/python.exe scripts/audit_fix_089_smoke.py
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit089-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'audit.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit089-smoke-secret",
    MAIL_ENABLED="false",
    RELOAD="false",
)
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

PW = "Audit089#Pass"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
PASS = FAIL = 0


def check(label: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label}  ({extra})")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(150):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.3)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def call(base: str, method: str, path: str, cookie: str = "", payload=None, headers=None):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(base + path, data=data, method=method)
    if cookie:
        req.add_header("Cookie", cookie)
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("Origin", base)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            try:
                body = json.loads(raw.decode() or "{}")
            except Exception:
                body = {"_raw": raw[:80]}
            return resp.status, body
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode() or "{}")
        except Exception:
            return exc.code, {"_raw": raw[:80]}


def main() -> int:
    from app import admin_auth, job_queue, profile_service as ps, seo, shared_state, storage
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import (
        AdminAccount,
        AppealAttachment,
        BackgroundJob,
        Blob,
        Node,
        NodeVersion,
        QuotaRequest,
        Share,
        User,
        UserSetting,
        utcnow,
    )
    from app.security import create_admin_token, create_token, hash_password
    from app.user_service import ensure_settings
    from fastapi import HTTPException

    ensure_schema(engine)
    with SessionLocal() as db:
        def mk_user(name: str, **kw) -> User:
            u = User(
                username=name,
                display_name=kw.pop("display_name", name),
                password_hash=hash_password(PW),
                quota_bytes=kw.pop("quota_bytes", 5 * 1024**3),
                used_bytes=kw.pop("used_bytes", 0),
                token_version=1,
                created_at=utcnow(),
                **kw,
            )
            db.add(u)
            db.flush()
            ensure_settings(db, u.id)
            return u

        plain = mk_user("plain_user")
        legacy_user = mk_user("legacy_boss_user")
        avatar_user = mk_user("avatar_user")
        avatar_name = ps.save_avatar(avatar_user.id, PNG)
        avatar_user.avatar = avatar_name
        quota_user = mk_user("quota_user", quota_bytes=1000, used_bytes=100)
        share_owner = mk_user("share_owner")
        share_other = mk_user("share_other")
        appeal_owner = mk_user("appeal_owner")
        evil = mk_user("evil_user", display_name='<img src=x onerror="window.__admin_xss=1">')

        def mk_admin(name: str, **kw) -> AdminAccount:
            a = AdminAccount(
                username=name,
                display_name=kw.pop("display_name", name),
                password_hash=hash_password(PW),
                is_super=kw.pop("is_super", False),
                permission_overrides=kw.pop("permission_overrides", {}),
                legacy_user_id=kw.pop("legacy_user_id", None),
                token_version=1,
                created_at=utcnow(),
                updated_at=utcnow(),
                **kw,
            )
            db.add(a)
            db.flush()
            return a

        normal_admin = mk_admin("normal_admin")
        limited_audit = mk_admin("limited_audit", permission_overrides={"audit.reports": False})
        legacy_super = mk_admin("legacy_super", is_super=True, legacy_user_id=legacy_user.id)

        # C: restore_version quota setup
        sha_cur = "1" * 64
        sha_ver = "2" * 64
        db.add_all(
            [
                Blob(sha256=sha_cur, size=100, ref_count=1),
                Blob(sha256=sha_ver, size=2000, ref_count=1),
            ]
        )
        db.flush()
        qnode = Node(
            user_id=quota_user.id,
            parent_id=None,
            type="file",
            name="big.bin",
            blob_sha256=sha_cur,
            size=100,
            mime="application/octet-stream",
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(qnode)
        db.flush()
        qver = NodeVersion(
            node_id=qnode.id,
            user_id=quota_user.id,
            sha256=sha_ver,
            size=2000,
            name="big.bin",
            created_at=utcnow(),
        )
        db.add(qver)

        # D: multi-root share with stale / foreign root id
        snode = Node(
            user_id=share_owner.id,
            parent_id=None,
            type="file",
            name="OWNER-OK.txt",
            size=10,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        onode = Node(
            user_id=share_other.id,
            parent_id=None,
            type="file",
            name="SECRET-OTHER.txt",
            size=99,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add_all([snode, onode])
        db.flush()
        share = Share(
            user_id=share_owner.id,
            node_id=snode.id,
            node_ids=json.dumps([snode.id, onode.id]),
            token=secrets.token_urlsafe(32),
            download_count=0,
            created_at=utcnow(),
        )
        db.add(share)

        # E: appeal attachment evidence
        evidence = b"appeal-evidence-bytes"
        ev_sha = hashlib.sha256(evidence).hexdigest()
        ev_path = storage.blob_path(ev_sha)
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        ev_path.write_bytes(evidence)
        db.add(Blob(sha256=ev_sha, size=len(evidence), ref_count=1))
        db.flush()
        attachment = AppealAttachment(
            user_id=appeal_owner.id,
            appeal_id=None,
            sha256=ev_sha,
            name="evidence.txt",
            size=len(evidence),
            kind="file",
            created_at=utcnow(),
        )
        db.add(attachment)
        db.flush()

        # F/G: quota request for evil user (used only in UI test, harmless here)
        qr = QuotaRequest(
            user_id=evil.id,
            requested_bytes=1024**3,
            reason="测试申请",
            status="pending",
            created_at=utcnow(),
        )
        db.add(qr)
        db.commit()

        ids = {
            "plain": plain.id,
            "legacy": legacy_user.id,
            "avatar_user": avatar_user.id,
            "avatar_name": avatar_name,
            "quota_user": quota_user.id,
            "qnode": qnode.id,
            "qver": qver.id,
            "share_token": share.token,
            "attachment": attachment.id,
            "appeal_owner": appeal_owner.id,
            "evil": evil.id,
        }
        user_tokens = {
            "plain": create_token(plain.id, 1),
            "quota": create_token(quota_user.id, 1),
            "appeal_owner": create_token(appeal_owner.id, 1),
            "evil": create_token(evil.id, 1),
        }
        admin_tokens = {
            "normal": create_admin_token(normal_admin.id, 1),
            "limited": create_admin_token(limited_audit.id, 1),
            "legacy_super": create_admin_token(legacy_super.id, 1),
        }

    # ---------------- in-process tests ----------------
    print("\n[H] 重置链接基座（Host 头防投毒）")
    from starlette.requests import Request
    from app.routers import auth as auth_router

    def fake_request(host: str | None = None) -> Request:
        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/auth/forgot/link",
            "raw_path": b"/api/auth/forgot/link",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", host.encode())] if host else [],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }
        return Request(scope)

    with SessionLocal() as s:
        try:
            auth_router._link_base(s, fake_request("attacker.example"))
            host_ok = False
            host_err = ""
        except HTTPException as exc:
            host_ok = exc.status_code == 400
            host_err = f"{exc.status_code}"
        check("H1 伪造 Host 不能拼重置链接", host_ok, host_err)
        base_no_host = auth_router._link_base(s, fake_request(None))
        check("H2 无 Host 时退回公开地址", base_no_host.startswith("http"), base_no_host)
        base_local = auth_router._link_base(s, fake_request("127.0.0.1:8000"))
        check("H3 本机 Host 允许", base_local.startswith("http://127.0.0.1"), base_local)

    print("\n[I] 后台任务租约所有权")
    with SessionLocal() as s:
        job = job_queue.enqueue(s, "probe_job", {"x": 1}, run_after=utcnow() - timedelta(seconds=5))
        s.commit()
        jid = job.id
    with SessionLocal() as s:
        claimed = job_queue.claim(s, "worker-A")
        check("I1 claim 认领并写入租约", bool(claimed) and claimed.id == jid and claimed.lease_owner == "worker-A", claimed and claimed.id)
        check("I2 错误 owner 不能续租", job_queue.renew_lease(s, jid, "worker-B") is False)
        check("I3 正确 owner 可以续租", job_queue.renew_lease(s, jid, "worker-A") is True)
        check("I4 错误 owner 不能完成", job_queue.complete(s, jid, {"ok": 1}, owner="worker-B") == 0)
        s.rollback()
    with SessionLocal() as s:
        row = s.get(BackgroundJob, jid)
        check("I5 错误 owner 完成后任务仍 running", row.status == "running", row.status)
        n = job_queue.complete(s, jid, {"ok": 1}, owner="worker-A")
        s.commit()
        row = s.get(BackgroundJob, jid)
        check("I6 正确 owner 完成成功", n == 1 and row.status == "done", (n, row.status))

    print("\n[J] Redis 不可用时 shared_state 降级")
    old_url, old_backend = settings.REDIS_URL, settings.SHARED_STATE_BACKEND
    try:
        settings.REDIS_URL = "redis://127.0.0.1:1/0"
        settings.SHARED_STATE_BACKEND = "redis"
        shared_state.reset_redis_client()
        import unittest.mock as mock

        with mock.patch.object(shared_state, "_get_redis", side_effect=RuntimeError("redis down")):
            shared_state.set_json("probe:redis:fallback", {"a": 1})
            got = shared_state.get_json("probe:redis:fallback")
        check("J1 Redis 异常时自动降级到内存/db", got == {"a": 1}, got)
    finally:
        settings.REDIS_URL, settings.SHARED_STATE_BACKEND = old_url, old_backend
        shared_state.reset_redis_client()
        try:
            shared_state.delete("probe:redis:fallback")
        except Exception:
            pass

    print("[K] 首次初始化令牌（bootstrap token）")
    from app import admin_migration

    old_boot = settings.ADMIN_BOOTSTRAP_TOKEN
    try:
        settings.ADMIN_BOOTSTRAP_TOKEN = ""
        path_boot = admin_migration.bootstrap_token_path()
        try:
            path_boot.unlink(missing_ok=True)
        except OSError:
            pass
        tok = admin_migration.bootstrap_token()
        check("K1 未配置时自动生成并落盘", bool(tok) and path_boot.is_file(), tok[:8])
        check("K2 正确令牌通过校验、错误令牌被拒", admin_migration.verify_bootstrap_token(tok) and not admin_migration.verify_bootstrap_token("wrong-token"))
        admin_migration.clear_bootstrap_token()
        check("K3 初始化完成后清理令牌文件", not path_boot.exists())
        settings.ADMIN_BOOTSTRAP_TOKEN = "env-bootstrap-token"
        check(
            "K4 .env 令牌优先且不依赖文件",
            admin_migration.bootstrap_token() == "env-bootstrap-token"
            and admin_migration.verify_bootstrap_token("env-bootstrap-token")
            and not path_boot.exists(),
        )
    finally:
        settings.ADMIN_BOOTSTRAP_TOKEN = old_boot
        admin_migration.clear_bootstrap_token()

    # ---------------- HTTP tests ----------------
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = dict(
        os.environ,
        HOST="127.0.0.1",
        PORT=str(port),
        ADMIN_PORT=str(port),
        RELOAD="false",
        PYTHONUTF8="1",
    )
    log_path = TMP / "server.log"
    log_fh = log_path.open("w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(ROOT), env=env, stdout=log_fh, stderr=subprocess.STDOUT)
    admin_cookie = f"{admin_auth.ADMIN_COOKIE_NAME}={admin_tokens['normal']}"
    limited_cookie = f"{admin_auth.ADMIN_COOKIE_NAME}={admin_tokens['limited']}"
    plain_cookie = f"{settings.COOKIE_NAME}={user_tokens['plain']}"
    quota_cookie = f"{settings.COOKIE_NAME}={user_tokens['quota']}"
    owner_cookie = f"{settings.COOKIE_NAME}={user_tokens['appeal_owner']}"
    evil_cookie = f"{settings.COOKIE_NAME}={user_tokens['evil']}"

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")

        print("\n[A] 后台头像接口权限映射")
        st, body = call(base, "GET", "/api/admin/users?page=1&pageSize=100", admin_cookie)
        row = next((x for x in (body.get("items") or []) if x.get("id") == ids["avatar_user"]), {})
        av_url = row.get("avatarUrl") or ""
        check("A1 普通管理员可读用户列表头像地址", st == 200 and av_url.startswith("/api/admin/avatar/"), (st, av_url))
        if av_url:
            req = urllib.request.Request(base + av_url, headers={"Cookie": admin_cookie})
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    st_av, ct = resp.status, resp.headers.get("Content-Type", "")
            except urllib.error.HTTPError as exc:
                st_av, ct = exc.code, ""
            check("A2 普通管理员可读用户头像", st_av == 200 and ct.startswith("image/"), (st_av, ct))
        st, _ = call(base, "GET", av_url, plain_cookie)
        check("A3 普通用户不能调后台头像接口", st in (401, 403), st)
        st, _ = call(base, "GET", av_url)
        check("A4 未登录不能读用户头像", st in (401, 403), st)

        print("\n[B] 旧版关联站长账号保护")
        st, body = call(base, "PATCH", f"/api/admin/users/{ids['legacy']}", admin_cookie, {"email": "hijack@example.test"})
        check("B1 普通管理员不能改关联站长资料", st == 403, (st, str(body)[:120]))
        st, body = call(base, "POST", f"/api/admin/users/{ids['legacy']}/password", admin_cookie, {})
        check("B2 普通管理员不能重置关联站长密码", st == 403, (st, str(body)[:120]))
        st, body = call(base, "DELETE", f"/api/admin/users/{ids['legacy']}", admin_cookie)
        check("B3 普通管理员不能删除关联站长账号", st == 403, (st, str(body)[:120]))
        st, body = call(base, "POST", f"/api/admin/users/{ids['plain']}/password", admin_cookie, {})
        check("B4 普通用户重置密码不受影响", st == 200 and bool(body.get("password")), (st, str(body)[:80]))

        print("\n[C] 恢复历史版本配额")
        st, body = call(base, "POST", f"/api/nodes/{ids['qnode']}/versions/{ids['qver']}/restore", quota_cookie, {})
        check("C1 配额不足恢复旧版本被拒 400", st == 400, (st, str(body)[:120]))
        with SessionLocal() as s:
            s.get(User, ids["quota_user"]).quota_bytes = 5000
            s.commit()
        st, body = call(base, "POST", f"/api/nodes/{ids['qnode']}/versions/{ids['qver']}/restore", quota_cookie, {})
        check("C2 配额足够时恢复成功", st == 200, (st, str(body)[:120]))
        with SessionLocal() as s:
            n = s.get(Node, ids["qnode"])
            u = s.get(User, ids["quota_user"])
            check("C3 节点大小与 used_bytes 同步更新", int(n.size or 0) == 2000 and int(u.used_bytes or 0) == 2000, (n.size, u.used_bytes))

        print("\n[D] 分享合集根节点归属过滤")
        st, body = call(base, "GET", f"/api/public/shares/{ids['share_token']}")
        share_payload = body.get("share") if isinstance(body, dict) else {}
        items = share_payload.get("items") or []
        names = [x.get("name") for x in items]
        check("D1 只返回分享者自己的根节点", st == 200 and names == ["OWNER-OK.txt"], (st, names))
        check("D2 不泄露他人节点名", "SECRET-OTHER.txt" not in json.dumps(body, ensure_ascii=False))

        print("\n[E] 申诉附件鉴权")
        st, _ = call(base, "GET", f"/api/appeal/attachment/{ids['attachment']}", owner_cookie)
        check("E1 附件主人可读", st == 200, st)
        with SessionLocal() as s:
            evil_row = s.get(User, ids["evil"])
            evil_row.role = 1
            evil_row.is_super = True
            s.commit()
        try:
            st, _ = call(base, "GET", f"/api/appeal/attachment/{ids['attachment']}", evil_cookie)
            check("E2 普通用户旧版 role/is_super 标记不能越权读申诉附件", st == 403, st)
        finally:
            with SessionLocal() as s:
                evil_row = s.get(User, ids["evil"])
                evil_row.role = 0
                evil_row.is_super = False
                s.commit()
        st, raw = None, None
        req = urllib.request.Request(base + f"/api/appeal/attachment/{ids['attachment']}", headers={"Cookie": admin_cookie})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                st, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            st = exc.code
        check("E3 管理员后台会话可按 audit.appeals 读附件", st == 200 and raw == evidence, (st, raw[:20] if raw else raw))

        print("\n[F] AI 审核细粒度权限")
        st, body = call(base, "GET", "/api/admin/ai-audit/config", limited_cookie)
        check("F1 普通管理员可读 AI 审核配置（掩码）", st == 200, (st, str(body)[:80]))
        st, body = call(base, "GET", "/api/admin/ai-audit/queue?kind=report", limited_cookie)
        detail = (body or {}).get("detail") if isinstance(body, dict) else None
        perm = detail.get("permission") if isinstance(detail, dict) else None
        check("F2 无 audit.reports 不能查看 report 队列", st == 403 and perm == "audit.reports", (st, perm))
        st, body = call(base, "GET", "/api/admin/ai-audit/queue?kind=all", limited_cookie)
        check("F3 kind=all 只返回有权限的类别", st == 200 and int((body.get("counts") or {}).get("report", -1)) == 0, (st, body.get("counts") if isinstance(body, dict) else ""))
        st, body = call(base, "POST", "/api/admin/ai-audit/apply", limited_cookie, {"kind": "report", "id": 1, "reply": ""})
        check("F4 无 audit.reports 不能应用 report 结论", st == 403, (st, str(body)[:120]))

        print("\n[G] 后台个人设置非法值")
        st, body = call(base, "PATCH", "/api/admin/me/settings", admin_cookie, {"themeMode": "x"})
        check("G1 themeMode 非法类型返回 400", st == 400, (st, str(body)[:100]))
        st, body = call(base, "PATCH", "/api/admin/me/settings", admin_cookie, {"fontScale": "x"})
        check("G2 fontScale 非法类型返回 400", st == 400, (st, str(body)[:100]))
        st, body = call(base, "PATCH", "/api/admin/me/settings", admin_cookie, {"themeMode": 1})
        check("G3 合法设置仍可保存", st == 200, (st, str(body)[:80]))

    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        log_fh.close()
        if FAIL or os.environ.get("AUDIT089_KEEP") == "1":
            print("---- server log ----")
            print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
        if os.environ.get("AUDIT089_KEEP") != "1":
            shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
