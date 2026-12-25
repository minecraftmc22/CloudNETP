# -*- coding: utf-8 -*-
"""存储扩容申请：用户提交 / 校验 / 管理员审批（可改额度）/ 权限 / 通知 / 审计。

    ./.venv/Scripts/python.exe scripts/quota_request_smoke.py
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
GB = 1024 ** 3
PW = "Test123456"
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-quota-")).resolve()
DB_PATH = TMP / "smoke.db"

os.environ.update(
    {
        "DATABASE_URL": f"sqlite:///{DB_PATH.as_posix()}",
        "STORAGE_DIR": str(TMP / "storage"),
        "DB_FALLBACK_ENABLED": "0",
        "DB_PROBE_INTERVAL": "0",
        "DB_MIRROR_INTERVAL": "0",
        "SECRET_KEY": "smoke-quota-secret",
        "MAIL_ENABLED": "false",
        "RELOAD": "false",
    }
)

PASSED = 0
FAILED = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"  OK   {label} {extra}")
    else:
        FAILED += 1
        print(f"  FAIL {label} {extra}")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(80):
        if proc.poll() is not None:
            break
        try:
            with urllib.request.urlopen(f"{base}/api/meta", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def call(base: str, method: str, path: str, cookie: str, body=None):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method=method)
    if cookie:
        req.add_header("Cookie", cookie)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("Origin", base)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw.decode("utf-8"))
            except Exception:
                return resp.status, raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            return err.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return err.code, raw.decode("utf-8", errors="replace")


def concurrent_call(method: str, base: str, path: str, cookie: str, body=None, n: int = 2):
    """n 个线程同时发同一请求（用于 SQLite 并发回归）。"""
    barrier = threading.Barrier(n)
    results = [None] * n

    def worker(i: int):
        barrier.wait()
        results[i] = call(base, method, path, cookie, body)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def main() -> int:
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import AdminAccount, User, utcnow
    from app.security import create_admin_token, create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        alice = User(
            username="alice",
            password_hash=hash_password(PW),
            quota_bytes=5 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        bob = User(
            username="bob",
            password_hash=hash_password(PW),
            quota_bytes=5 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        carl = User(
            username="carl",
            password_hash=hash_password(PW),
            quota_bytes=5 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        dana = User(
            username="dana",
            password_hash=hash_password(PW),
            quota_bytes=1024 ** 5 - GB,
            token_version=1,
            created_at=utcnow(),
        )
        db.add_all([alice, bob, carl, dana])
        db.flush()
        boss = AdminAccount(
            username="boss",
            password_hash=hash_password(PW),
            is_super=True,
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        deny = AdminAccount(
            username="denyadmin",
            password_hash=hash_password(PW),
            is_super=False,
            permission_overrides={"audit.quota_requests": False},
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        allow = AdminAccount(
            username="allowadmin",
            password_hash=hash_password(PW),
            is_super=False,
            permission_overrides={},
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add_all([boss, deny, allow])
        db.commit()
        alice_id = alice.id
        bob_id, carl_id, dana_id = bob.id, carl.id, dana.id
        user_cookie = f"cloudnetp_session={create_token(alice.id, alice.token_version)}"
        bob_cookie = f"cloudnetp_session={create_token(bob.id, bob.token_version)}"
        carl_cookie = f"cloudnetp_session={create_token(carl.id, carl.token_version)}"
        dana_cookie = f"cloudnetp_session={create_token(dana.id, dana.token_version)}"
        admin_cookie = f"cloudnetp_admin_session={create_admin_token(boss.id, boss.token_version)}"
        deny_cookie = f"cloudnetp_admin_session={create_admin_token(deny.id, deny.token_version)}"
        allow_cookie = f"cloudnetp_admin_session={create_admin_token(allow.id, allow.token_version)}"

    def db_row(sql: str, args: tuple = ()):
        con = sqlite3.connect(str(DB_PATH))
        try:
            return con.execute(sql, args).fetchone()
        finally:
            con.close()

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": f"sqlite:///{DB_PATH.as_posix()}",
            "STORAGE_DIR": str(TMP / "storage"),
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "RELOAD": "false",
            "DB_FALLBACK_ENABLED": "0",
            "DB_PROBE_INTERVAL": "0",
            "DB_MIRROR_INTERVAL": "0",
            "SECRET_KEY": settings.SECRET_KEY,
        }
    )
    log_path = TMP / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(VENV_PY), "main.py"],
        cwd=str(ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")

        print("\n[A] 配置与初始状态")
        st, data = call(base, "GET", "/api/admin/settings", admin_cookie)
        s = data.get("settings", {}) if isinstance(data, dict) else {}
        check("设置含扩容申请开关", st == 200 and s.get("quotaRequestEnabled") is True, str(s.get("quotaRequestEnabled")))
        check("默认单次上限 100GB", s.get("quotaRequestMaxGb") == 100, str(s.get("quotaRequestMaxGb")))
        check("默认每日 3 次", s.get("quotaRequestPerDay") == 3, str(s.get("quotaRequestPerDay")))
        st, data = call(base, "GET", "/api/quota/requests", user_cookie)
        check("用户查看状态 200", st == 200, str(st))
        check("初始为空且开放", data.get("items") == [] and data.get("enabled") is True, str(data)[:120])
        check("返回上限字节", data.get("maxIncreaseBytes") == 100 * GB, str(data.get("maxIncreaseBytes")))
        check("初始有效配额=基础 5GB", data.get("quotaBytes") == 5 * GB and data.get("baseQuotaBytes") == 5 * GB)

        print("\n[B] 提交校验")
        st, _ = call(base, "POST", "/api/quota/requests", user_cookie, {"increaseBytes": 10 * GB, "reason": "abc"})
        check("理由太短被拒", st == 422, str(st))
        st, _ = call(base, "POST", "/api/quota/requests", user_cookie, {"increaseBytes": 10 * GB, "reason": "     "})
        check("纯空格理由 400", st == 400, str(st))
        st, _ = call(base, "POST", "/api/quota/requests", user_cookie, {"increaseBytes": 1, "reason": "备份照片需要更多空间"})
        check("容量小于 1GB 被拒", st == 422, str(st))
        st, _ = call(base, "POST", "/api/quota/requests", user_cookie, {"increaseBytes": 200 * GB, "reason": "备份照片需要更多空间"})
        check("超过单次上限 400", st == 400, str(st))

        print("\n[C] 提交成功 + 通知管理员")
        st, data = call(
            base,
            "POST",
            "/api/quota/requests",
            user_cookie,
            {"increaseBytes": 10 * GB, "reason": "备份照片和视频需要更多空间"},
        )
        check("提交申请 201", st == 201, str(st))
        req_id = data.get("item", {}).get("id")
        check("返回 pending", data.get("item", {}).get("status") == "pending")
        st, mine = call(base, "GET", "/api/quota/requests", user_cookie)
        check("我的申请可见", st == 200 and len(mine.get("items") or []) == 1)
        st, _ = call(
            base,
            "POST",
            "/api/quota/requests",
            user_cookie,
            {"increaseBytes": 5 * GB, "reason": "还想再申请一条看看"},
        )
        check("已有 pending 再提交 409", st == 409, str(st))
        row = db_row("select count(*) from admin_notices where kind='quota_request'")
        check("管理员通知已生成", bool(row and row[0] == 3), str(row))
        row = db_row("select action, detail from audit_logs where user_id=? and action='quota_request_create'", (alice_id,))
        check("用户审计日志已写", bool(row), str(row))

        print("\n[D] 管理员查看与权限")
        st, data = call(base, "GET", "/api/admin/quota-requests?status=pending", admin_cookie)
        check("后台待审核列表 1 条", st == 200 and data.get("total") == 1, str(data)[:100])
        item = (data.get("items") or [{}])[0]
        check("列表带用户与当前配额", item.get("username") == "alice" and item.get("quotaBytes") == 5 * GB, str(item)[:120])
        st, _ = call(base, "GET", "/api/admin/quota-requests", deny_cookie)
        check("被收回权限的管理员 GET 403", st == 403, str(st))
        st, _ = call(base, "GET", "/api/admin/quota-requests", allow_cookie)
        check("普通管理员默认有权限 200", st == 200, str(st))
        st, _ = call(
            base,
            "POST",
            f"/api/admin/quota-requests/{req_id}/review",
            deny_cookie,
            {"approve": True, "approvedBytes": 7 * GB},
        )
        check("无权限管理员审批 403", st == 403, str(st))

        print("\n[E] 通过并修改批准额度")
        st, data = call(base, "POST", f"/api/admin/quota-requests/{req_id}/review", admin_cookie, {"approve": True})
        check("通过但不填额度 400", st == 400, str(st))
        st, data = call(
            base,
            "POST",
            f"/api/admin/quota-requests/{req_id}/review",
            admin_cookie,
            {"approve": True, "approvedBytes": 7 * GB, "reply": "批准 7GB"},
        )
        check("通过申请 200", st == 200 and data.get("item", {}).get("status") == "approved", str(st))
        check("批准额度为修改后的 7GB", data.get("item", {}).get("approvedBytes") == 7 * GB)
        row = db_row("select quota_bytes, bonus_quota_bytes from users where id=?", (alice_id,))
        check("基础配额永久 +7GB", row == (12 * GB, 0), str(row))
        st, me = call(base, "GET", "/api/me", user_cookie)
        check("/api/me 有效配额同步", me.get("user", {}).get("quotaBytes") == 12 * GB, str(me.get("user", {}).get("quotaBytes")))
        row = db_row("select kind, title from notices where user_id=? order by id desc limit 1", (alice_id,))
        check("用户收到通过通知", bool(row and row[0] == "quota" and "通过" in row[1]), str(row))
        row = db_row("select detail from audit_logs where action='admin_quota_request_approve' order by id desc limit 1")
        check("管理员审计日志已写", bool(row and "7" in (row[0] or "")), str(row)[:120])
        st, _ = call(
            base,
            "POST",
            f"/api/admin/quota-requests/{req_id}/review",
            admin_cookie,
            {"approve": True, "approvedBytes": 7 * GB},
        )
        check("重复审批 409", st == 409, str(st))
        row = db_row("select quota_bytes from users where id=?", (alice_id,))
        check("重复审批没有二次加配额", row == (12 * GB,), str(row))

        print("\n[F] 拒绝流程")
        st, data = call(
            base,
            "POST",
            "/api/quota/requests",
            user_cookie,
            {"increaseBytes": 3 * GB, "reason": "想存更多电影和资料"},
        )
        check("再次提交 201", st == 201, str(st))
        req2 = data.get("item", {}).get("id")
        st, data = call(
            base,
            "POST",
            f"/api/admin/quota-requests/{req2}/review",
            admin_cookie,
            {"approve": False, "reply": "服务器空间紧张，暂不通过"},
        )
        check("拒绝申请 200", st == 200 and data.get("item", {}).get("status") == "rejected", str(st))
        row = db_row("select quota_bytes from users where id=?", (alice_id,))
        check("拒绝不改配额", row == (12 * GB,), str(row))
        row = db_row("select kind, title, body from notices where user_id=? order by id desc limit 1", (alice_id,))
        check("用户收到拒绝通知带回复", bool(row and row[0] == "quota" and "未通过" in row[1] and "回复" in row[2]), str(row))
        row = db_row("select count(*) from audit_logs where action='admin_quota_request_reject'")
        check("拒绝审计日志已写", bool(row and row[0] == 1), str(row))
        st, mine = call(base, "GET", "/api/quota/requests", user_cookie)
        rejected = [x for x in mine.get("items") or [] if x.get("status") == "rejected"]
        check("我的申请显示拒绝与回复", len(rejected) == 1 and "暂不通过" in rejected[0].get("reply", ""), str(rejected)[:120])

        print("\n[G] 功能开关与限制")
        st, data = call(base, "PATCH", "/api/admin/settings", admin_cookie, {"quotaRequestEnabled": False})
        check("关闭入口保存 200", st == 200 and data.get("settings", {}).get("quotaRequestEnabled") is False, str(st))
        st, _ = call(
            base,
            "POST",
            "/api/quota/requests",
            user_cookie,
            {"increaseBytes": 2 * GB, "reason": "功能关闭时不应该能提交"},
        )
        check("关闭后提交 403", st == 403, str(st))
        call(base, "PATCH", "/api/admin/settings", admin_cookie, {"quotaRequestEnabled": True, "quotaRequestMaxGb": 1, "quotaRequestPerDay": 1})
        st, _ = call(
            base,
            "POST",
            "/api/quota/requests",
            user_cookie,
            {"increaseBytes": 2 * GB, "reason": "超过临时改小的单次上限"},
        )
        check("超过临时单次上限 400", st == 400, str(st))
        st, _ = call(
            base,
            "POST",
            "/api/quota/requests",
            user_cookie,
            {"increaseBytes": 1 * GB, "reason": "一天内提交次数超过限制"},
        )
        check("超过每日次数 429", st == 429, str(st))
        call(base, "PATCH", "/api/admin/settings", admin_cookie, {"quotaRequestEnabled": True, "quotaRequestMaxGb": 100, "quotaRequestPerDay": 3})
        st, meta = call(base, "GET", "/api/meta", "")
        check("/api/meta 下发开关", st == 200 and meta.get("quotaRequestEnabled") is True, str(meta.get("quotaRequestEnabled")))

        print("\n[H] 管理端口隔离")
        st, _ = call(base, "GET", "/api/quota/requests", user_cookie)
        check("前台接口仍正常", st == 200, str(st))

        print("\n[I] B2 并发提交扩容申请：只允许一条 pending")
        notices_before = int(db_row("select count(*) from admin_notices where kind='quota_request'")[0])
        results = concurrent_call(
            "POST", base, "/api/quota/requests", bob_cookie,
            {"increaseBytes": 2 * GB, "reason": "并发提交扩容申请测试理由"},
        )
        codes = sorted(code for code, _ in results)
        check("并发提交仅一个 201 一个 409", codes == [201, 409], str(codes))
        row = db_row("select count(*) from quota_requests where user_id=? and status='pending'", (bob_id,))
        check("并发提交只落一条 pending", row == (1,), str(row))
        notices_after = int(db_row("select count(*) from admin_notices where kind='quota_request'")[0])
        check("并发提交只发一组管理员通知", notices_after == notices_before + 3, f"{notices_before}->{notices_after}")

        print("\n[J] B2 并发下的 24 小时次数限制与配额上限")
        # carl 先有一条 24 小时内的被拒申请，再把每日次数收紧到 1
        st, data = call(
            base, "POST", "/api/quota/requests", carl_cookie,
            {"increaseBytes": GB, "reason": "用于测试 24 小时次数限制的申请"},
        )
        check("carl 初始申请 201", st == 201, str(st))
        carl_req = data.get("item", {}).get("id")
        st, _ = call(base, "POST", f"/api/admin/quota-requests/{carl_req}/review", admin_cookie, {"approve": False, "reply": "测试拒绝"})
        check("carl 申请被拒 200", st == 200, str(st))
        call(base, "PATCH", "/api/admin/settings", admin_cookie, {"quotaRequestPerDay": 1})
        results = concurrent_call(
            "POST", base, "/api/quota/requests", carl_cookie,
            {"increaseBytes": GB, "reason": "并发超过每日次数限制的申请"},
        )
        codes = sorted(code for code, _ in results)
        check("并发超过每日次数均被拒 429", codes == [429, 429], str(codes))
        row = db_row("select count(*) from quota_requests where user_id=?", (carl_id,))
        check("并发超限未新增申请", row == (1,), str(row))
        call(base, "PATCH", "/api/admin/settings", admin_cookie, {"quotaRequestPerDay": 3})

        results = concurrent_call(
            "POST", base, "/api/quota/requests", dana_cookie,
            {"increaseBytes": 2 * GB, "reason": "并发触发系统配额上限的申请"},
        )
        codes = sorted(code for code, _ in results)
        check("并发超过配额上限均被拒 400", codes == [400, 400], str(codes))
        row = db_row("select count(*) from quota_requests where user_id=?", (dana_id,))
        check("并发超过配额上限未落库", row == (0,), str(row))

    finally:
        proc.terminate()
        try:
            proc.wait(8)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()

    print(f"\n===== {PASSED} 通过 / {FAILED} 失败 =====")
    if FAILED == 0:
        try:
            import shutil

            shutil.rmtree(TMP, ignore_errors=True)
        except Exception:
            pass
    else:
        print("临时目录保留：" + str(TMP))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
