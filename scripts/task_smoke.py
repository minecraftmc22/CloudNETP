# -*- coding: utf-8 -*-
"""任务得存储空间：管理员 CRUD、各类任务完成、限时回收、有效配额与权限。

    ./.venv/Scripts/python.exe scripts/task_smoke.py
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
GB = 1024 ** 3
PW = "Test123456"
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-tasks-")).resolve()
DB_PATH = TMP / "smoke.db"

os.environ.update(
    {
        "DATABASE_URL": f"sqlite:///{DB_PATH.as_posix()}",
        "STORAGE_DIR": str(TMP / "storage"),
        "DB_FALLBACK_ENABLED": "0",
        "DB_PROBE_INTERVAL": "0",
        "DB_MIRROR_INTERVAL": "0",
        "SECRET_KEY": "smoke-tasks-secret",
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
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2500:])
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
        with urllib.request.urlopen(req, timeout=20) as resp:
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


def upload_direct(base: str, cookie: str, name: str, content: bytes):
    q = urllib.parse.urlencode({"name": name})
    req = urllib.request.Request(f"{base}/api/nodes/upload?{q}", data=content, method="PUT")
    req.add_header("Cookie", cookie)
    req.add_header("Content-Type", "application/octet-stream")
    req.add_header("Origin", base)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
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
        carol = User(
            username="carol",
            password_hash=hash_password(PW),
            quota_bytes=1,
            bonus_quota_bytes=100,
            token_version=1,
            created_at=utcnow(),
        )
        db.add_all([alice, bob, carol])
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
            permission_overrides={"tasks.manage": False},
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add_all([boss, deny])
        db.commit()
        alice_id, bob_id, carol_id = alice.id, bob.id, carol.id
        alice_cookie = f"cloudnetp_session={create_token(alice.id, alice.token_version)}"
        bob_cookie = f"cloudnetp_session={create_token(bob.id, bob.token_version)}"
        carol_cookie = f"cloudnetp_session={create_token(carol.id, carol.token_version)}"
        admin_cookie = f"cloudnetp_admin_session={create_admin_token(boss.id, boss.token_version)}"
        deny_cookie = f"cloudnetp_admin_session={create_admin_token(deny.id, deny.token_version)}"

    def db_row(sql: str, args: tuple = ()):
        con = sqlite3.connect(str(DB_PATH))
        try:
            return con.execute(sql, args).fetchone()
        finally:
            con.close()

    def db_exec(sql: str, args: tuple = ()):
        con = sqlite3.connect(str(DB_PATH))
        try:
            con.execute(sql, args)
            con.commit()
        finally:
            con.close()

    def alice_bonus() -> int:
        row = db_row("select bonus_quota_bytes from users where id=?", (alice_id,))
        return int(row[0] if row else 0)

    expected_bonus = 0

    def create_task(payload: dict):
        st, data = call(base, "POST", "/api/admin/tasks", admin_cookie, payload)
        return st, (data.get("item") if isinstance(data, dict) else None), data

    def task_lookup(cookie: str, task_id: int):
        st, data = call(base, "GET", "/api/tasks", cookie)
        for item in (data.get("items") or []) if isinstance(data, dict) else []:
            if item.get("id") == task_id:
                return item, data
        return None, data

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

        print("\n[A] 管理员任务 CRUD 与校验")
        st, data = call(base, "GET", "/api/admin/tasks", admin_cookie)
        check("初始任务列表为空", st == 200 and data.get("items") == [], str(data)[:80])
        st, t1, raw = create_task(
            {
                "title": "每日签到",
                "description": "每天来签到一次",
                "taskType": "checkin",
                "condition": {},
                "rewardBytes": 1 * GB,
                "rewardExpireDays": 0,
                "repeatType": "daily",
                "enabled": True,
                "sortOrder": 1,
            }
        )
        check("创建签到任务 201", st == 201 and t1 is not None, str(st))
        t1_id = t1["id"]
        st, t1bdata = call(
            base, "PATCH", f"/api/admin/tasks/{t1_id}", admin_cookie, {"rewardBytes": 2 * GB, "title": "每日签到领空间"}
        )
        t1b = t1bdata.get("item") if isinstance(t1bdata, dict) else {}
        check("编辑任务奖励 200", st == 200 and (t1b or {}).get("rewardBytes") == 2 * GB, str(st))
        st, _ = call(base, "POST", "/api/admin/tasks", admin_cookie, {
            "title": "坏的资料任务", "taskType": "profile", "condition": {"items": ["email"]},
            "rewardBytes": GB, "repeatType": "unlimited",
        })
        check("资料任务不支持无限重复 400", st == 400, str(st))
        st, _ = call(base, "POST", "/api/admin/tasks", admin_cookie, {
            "title": "坏的上传任务", "taskType": "upload", "condition": {"metric": "count", "target": 0},
            "rewardBytes": GB, "repeatType": "once",
        })
        check("上传目标为 0 被拒 400", st == 400, str(st))
        st, _ = call(base, "POST", "/api/admin/tasks", admin_cookie, {
            "title": "坏的分享任务", "taskType": "share", "condition": {"action": "create"},
            "rewardBytes": GB, "repeatType": "once",
        })
        check("分享缺目标次数 400", st == 400, str(st))
        st, _ = call(base, "POST", "/api/admin/tasks", admin_cookie, {
            "title": "时间倒置", "taskType": "manual", "condition": {},
            "rewardBytes": GB, "repeatType": "once",
            "startsAt": "2027-01-02T00:00:00Z", "endsAt": "2027-01-01T00:00:00Z",
        })
        check("结束早于开始 400", st == 400, str(st))
        st, _ = call(base, "GET", "/api/admin/tasks", deny_cookie)
        check("有 tasks.view 的普通管理员可看列表 200", st == 200, str(st))
        st, _ = call(base, "POST", "/api/admin/tasks", deny_cookie, {
            "title": "越权任务", "taskType": "simple", "condition": {}, "rewardBytes": GB,
        })
        check("无 tasks.manage 不能新建 403", st == 403, str(st))
        row = db_row("select count(*) from audit_logs where action='admin_task_create'")
        check("创建审计日志已写", bool(row and row[0] >= 1), str(row))
        row = db_row("select count(*) from audit_logs where action='admin_task_update'")
        check("修改审计日志已写", bool(row and row[0] >= 1), str(row))

        print("\n[B] 签到任务：永久奖励 + 周期防重复")
        item, data = task_lookup(alice_cookie, t1_id)
        check("用户看到签到任务", item is not None and item.get("status") == "available", str(item)[:100])
        check("可完成标记", bool(item and item.get("canComplete")))
        check("初始配额 5GB", data.get("quotaBytes") == 5 * GB and data.get("bonusQuotaBytes") == 0)
        st, data = call(base, "POST", f"/api/tasks/{t1_id}/complete", alice_cookie, {})
        check("签到完成 200", st == 200 and data.get("item", {}).get("status") == "completed", str(st))
        expected_bonus += 2 * GB
        check("奖励空间 +2GB（基础不变）", alice_bonus() == expected_bonus, str(alice_bonus()))
        row = db_row("select quota_bytes from users where id=?", (alice_id,))
        check("users.quota_bytes 基础仍为 5GB", row == (5 * GB,), str(row))
        row = db_row("select status, expires_at from quota_grants order by id desc limit 1")
        check("永久奖励 grant 无到期时间", bool(row and row[0] == "active" and row[1] is None), str(row))
        row = db_row("select kind, title from notices where user_id=? order by id desc limit 1", (alice_id,))
        check("用户收到任务奖励通知", bool(row and row[0] == "task" and "每日签到" in row[1]), str(row))
        st, _ = call(base, "POST", f"/api/tasks/{t1_id}/complete", alice_cookie, {})
        check("同一天重复签到 409", st == 409, str(st))
        st, me = call(base, "GET", "/api/me", alice_cookie)
        u = me.get("user", {})
        check("/api/me 有效配额=基础+奖励", u.get("quotaBytes") == 7 * GB and u.get("baseQuotaBytes") == 5 * GB and u.get("bonusQuotaBytes") == 2 * GB, str(u.get("quotaBytes")))
        check("/api/me 无到期时间", u.get("bonusExpiresAt") is None, str(u.get("bonusExpiresAt")))

        print("\n[C] 限时奖励与到期回收")
        st, t2, _ = create_task({
            "title": "限时体验任务", "description": "完成即可获得 1 天体验空间", "taskType": "simple",
            "condition": {}, "rewardBytes": 1 * GB, "rewardExpireDays": 1, "repeatType": "once",
        })
        check("创建限时任务 201", st == 201, str(st))
        t2_id = t2["id"]
        st, data = call(base, "POST", f"/api/tasks/{t2_id}/complete", alice_cookie, {})
        check("完成限时任务 200", st == 200, str(st))
        expected_bonus += 1 * GB
        check("限时奖励先计入 bonus", alice_bonus() == expected_bonus, str(alice_bonus()))
        row = db_row("select id, expires_at from quota_grants order by id desc limit 1")
        check("限时 grant 有到期时间", bool(row and row[1] is not None), str(row))
        db_exec("update quota_grants set expires_at='2000-01-01 00:00:00' where id=?", (row[0],))
        st, me = call(base, "GET", "/api/me", alice_cookie)
        expected_bonus -= 1 * GB
        check("访问 /api/me 懒回收到期限时空间", me.get("user", {}).get("quotaBytes") == 5 * GB + expected_bonus, str(me.get("user", {}).get("quotaBytes")))
        check("bonus 同步扣回", me.get("user", {}).get("bonusQuotaBytes") == expected_bonus, str(me.get("user", {}).get("bonusQuotaBytes")))
        row = db_row("select status from quota_grants where id=?", (row[0],))
        check("grant 标记 expired", row == ("expired",), str(row))
        row = db_row("select kind, title from notices where user_id=? order by id desc limit 1", (alice_id,))
        check("用户收到到期回收通知", bool(row and row[0] == "task" and "到期" in row[1]), str(row))

        st, t3, _ = create_task({
            "title": "限时回收任务二", "description": "测试后台任务回收", "taskType": "simple",
            "condition": {}, "rewardBytes": 1 * GB, "rewardExpireDays": 1, "repeatType": "once",
        })
        t3_id = t3["id"]
        call(base, "POST", f"/api/tasks/{t3_id}/complete", alice_cookie, {})
        expected_bonus += 1 * GB
        db_exec("update quota_grants set expires_at='2000-01-01 00:00:00' where id=(select max(id) from quota_grants)")
        from app import job_queue, quota_service
        from app.db import SessionLocal

        check("后台任务已注册 quota_grant_expire", "quota_grant_expire" in job_queue.HANDLERS)
        with SessionLocal() as s:
            res = job_queue.HANDLERS["quota_grant_expire"](s, {})
            s.commit()
        expected_bonus -= 1 * GB
        check("后台 handler 回收到期空间", int(res.get("expiredBytes", 0)) == GB and alice_bonus() == expected_bonus, str(res))
        row = db_row("select count(*) from audit_logs where action='quota_grant_expire'")
        check("回收审计日志已写", bool(row and row[0] >= 1), str(row))

        print("\n[D] 阅读任务 / 可重复任务")
        st, t4, _ = create_task({
            "title": "阅读使用规范", "description": "阅读并确认已了解规范", "taskType": "reading",
            "condition": {}, "rewardBytes": 1 * GB, "rewardExpireDays": 0, "repeatType": "once",
        })
        st, _ = call(base, "POST", f"/api/tasks/{t4['id']}/complete", alice_cookie, {})
        expected_bonus += GB
        check("阅读确认完成", st == 200 and alice_bonus() == expected_bonus, str(st))
        st, t5, _ = create_task({
            "title": "可重复小任务", "description": "可重复完成", "taskType": "simple",
            "condition": {}, "rewardBytes": 1 * GB, "rewardExpireDays": 0, "repeatType": "unlimited",
        })
        st1, _ = call(base, "POST", f"/api/tasks/{t5['id']}/complete", alice_cookie, {})
        st2, _ = call(base, "POST", f"/api/tasks/{t5['id']}/complete", alice_cookie, {})
        expected_bonus += 2 * GB
        check("可重复任务连续完成两次", st1 == 200 and st2 == 200 and alice_bonus() == expected_bonus, f"{st1},{st2},{alice_bonus()}")
        row = db_row("select count(*) from task_completions where task_id=? and status='completed'", (t5["id"],))
        check("保留两条完成记录", row == (2,), str(row))

        print("\n[E] 资料任务自动检测")
        st, t6, _ = create_task({
            "title": "完善资料", "description": "补全邮箱和简介即可领取", "taskType": "profile",
            "condition": {"items": ["email", "bio"]}, "rewardBytes": 1 * GB, "rewardExpireDays": 0,
            "repeatType": "once",
        })
        t6_id = t6["id"]
        st, data = call(base, "GET", "/api/tasks", alice_cookie)
        item = next((x for x in data.get("items", []) if x.get("id") == t6_id), None)
        check("资料未完善时显示清单", bool(item and item.get("profileSatisfied") is False and len(item.get("profileItems", [])) == 2), str(item)[:120])
        before = alice_bonus()
        db_exec("update users set email=?, bio=? where id=?", ("alice@example.test", "测试简介", alice_id))
        st, data = call(base, "GET", "/api/tasks", alice_cookie)
        item = next((x for x in data.get("items", []) if x.get("id") == t6_id), None)
        expected_bonus += GB
        check("完善资料后自动完成", bool(item and item.get("status") == "completed" and alice_bonus() == before + GB), str(item and item.get("status")))

        print("\n[F] 人工审核任务")
        st, t7, _ = create_task({
            "title": "提交个人介绍", "description": "填写说明后等待管理员审核", "taskType": "manual",
            "condition": {}, "rewardBytes": 1 * GB, "rewardExpireDays": 0, "repeatType": "once",
        })
        t7_id = t7["id"]
        st, data = call(base, "POST", f"/api/tasks/{t7_id}/submit", alice_cookie, {"proofText": "我是 Alice，平时主要存照片"})
        check("提交审核 201", st == 201 and data.get("item", {}).get("status") == "pending", str(st))
        st, _ = call(base, "POST", f"/api/tasks/{t7_id}/submit", alice_cookie, {"proofText": "重复提交"})
        check("重复提交 409", st == 409, str(st))
        st, subs = call(base, "GET", "/api/admin/task-submissions?status=pending", admin_cookie)
        check("后台待审核列表有 1 条", st == 200 and subs.get("total") == 1, str(subs)[:120])
        sub_id = subs["items"][0]["id"]
        st, _ = call(base, "POST", f"/api/admin/task-submissions/{sub_id}/review", deny_cookie, {"approve": False})
        check("无 tasks.manage 不能审核 403", st == 403, str(st))
        st, data = call(base, "POST", f"/api/admin/task-submissions/{sub_id}/review", admin_cookie, {"approve": False, "reply": "说明太简短，请补充"})
        check("驳回提交 200", st == 200 and data.get("item", {}).get("status") == "rejected", str(st))
        item, _ = task_lookup(alice_cookie, t7_id)
        check("用户看到驳回与重新提交入口", bool(item and item.get("status") == "rejected" and item.get("canSubmit")), str(item and item.get("status")))
        st, _ = call(base, "POST", f"/api/tasks/{t7_id}/submit", alice_cookie, {"proofText": "补充：我是一名设计师，常用网盘备份作品"})
        check("驳回后可重新提交 201", st == 201, str(st))
        st, subs = call(base, "GET", "/api/admin/task-submissions?status=pending", admin_cookie)
        sub_id = subs["items"][0]["id"]
        before = alice_bonus()
        st, data = call(base, "POST", f"/api/admin/task-submissions/{sub_id}/review", admin_cookie, {"approve": True, "reply": "通过"})
        expected_bonus += GB
        check("审核通过并发放奖励", st == 200 and data.get("item", {}).get("status") == "completed" and alice_bonus() == before + GB, str(st))
        st, _ = call(base, "POST", f"/api/admin/task-submissions/{sub_id}/review", admin_cookie, {"approve": True})
        check("重复审核 409", st == 409, str(st))
        row = db_row("select count(*) from audit_logs where action='admin_task_review_approve'")
        check("审核审计日志已写", bool(row and row[0] == 1), str(row))
        row = db_row("select kind, title from notices where user_id=? order by id desc limit 1", (alice_id,))
        check("用户收到审核通过通知", bool(row and row[0] == "task" and "审核通过" in row[1]), str(row))

        print("\n[G] 上传任务自动检测与有效配额")
        st, t8, _ = create_task({
            "title": "上传两个文件", "description": "上传任意两个文件", "taskType": "upload",
            "condition": {"metric": "count", "target": 2}, "rewardBytes": 1 * GB,
            "rewardExpireDays": 0, "repeatType": "once",
        })
        t8_id = t8["id"]
        before = alice_bonus()
        st, up1 = upload_direct(base, alice_cookie, "任务文件1.txt", b"task-upload-one")
        check("第一个文件上传成功", st == 201, str(st))
        node1_id = up1.get("node", {}).get("id")
        item, _ = task_lookup(alice_cookie, t8_id)
        check("进度 1/2 进行中", bool(item and item.get("progress") == 1 and item.get("status") == "in_progress"), str(item)[:100])
        st, up2 = upload_direct(base, alice_cookie, "任务文件2.txt", b"task-upload-two")
        check("第二个文件上传成功", st == 201, str(st))
        item, _ = task_lookup(alice_cookie, t8_id)
        expected_bonus += GB
        check("上传两个文件自动完成任务", bool(item and item.get("status") == "completed" and alice_bonus() == before + GB), str(item and item.get("status")))

        st, t9, _ = create_task({
            "title": "累计上传 5 字节", "description": "累计大小任务", "taskType": "upload",
            "condition": {"metric": "bytes", "target": 5}, "rewardBytes": 1 * GB,
            "rewardExpireDays": 0, "repeatType": "once",
        })
        t9_id = t9["id"]
        before = alice_bonus()
        st, _ = upload_direct(base, alice_cookie, "字节任务.txt", b"123456")
        item, _ = task_lookup(alice_cookie, t9_id)
        expected_bonus += GB
        check("按字节累计自动完成", bool(st == 201 and item and item.get("status") == "completed" and alice_bonus() == before + GB), str(st))

        # carol：基础配额 1 字节 + 限时 100 字节，能上传 50 字节；bonus 清零后不能上传
        st, _ = upload_direct(base, carol_cookie, "carol-1.bin", b"x" * 50)
        check("有效配额=基础+奖励允许上传", st == 201, str(st))
        db_exec("update users set bonus_quota_bytes=0 where id=?", (carol_id,))
        st, _ = upload_direct(base, carol_cookie, "carol-2.bin", b"y" * 10)
        check("bonus 清零后超出有效配额 413", st == 413, str(st))

        print("\n[H] 分享任务自动检测")
        st, t10, _ = create_task({
            "title": "创建一次分享", "description": "把文件分享给别人", "taskType": "share",
            "condition": {"action": "create", "target": 1}, "rewardBytes": 1 * GB,
            "rewardExpireDays": 0, "repeatType": "once",
        })
        t10_id = t10["id"]
        before = alice_bonus()
        st, share_data = call(base, "POST", "/api/shares", alice_cookie, {"nodeId": node1_id})
        check("创建分享成功", st == 200, str(st))
        item, _ = task_lookup(alice_cookie, t10_id)
        expected_bonus += GB
        check("创建分享自动完成分享任务", bool(item and item.get("status") == "completed" and alice_bonus() == before + GB), str(item and item.get("status")))
        row = db_row("select token from shares order by id desc limit 1")
        token = row[0] if row else ""
        st, t11, _ = create_task({
            "title": "转存一次分享", "description": "转存别人的分享", "taskType": "share",
            "condition": {"action": "save", "target": 1}, "rewardBytes": 1 * GB,
            "rewardExpireDays": 0, "repeatType": "once",
        })
        t11_id = t11["id"]
        bob_before = int(db_row("select bonus_quota_bytes from users where id=?", (bob_id,))[0])
        st, saved = call(base, "POST", f"/api/public/shares/{token}/save", bob_cookie, {})
        check("转存分享成功", st == 200, str(st)[:120])
        item, _ = task_lookup(bob_cookie, t11_id)
        bob_after = int(db_row("select bonus_quota_bytes from users where id=?", (bob_id,))[0])
        check("转存自动完成分享任务", bool(item and item.get("status") == "completed" and bob_after == bob_before + GB), str(item and item.get("status")))

        print("\n[I] 停用任务隐藏 / 删除任务不影响已发奖励")
        st, t12, _ = create_task({
            "title": "停用任务", "description": "不应展示", "taskType": "simple",
            "condition": {}, "rewardBytes": 1 * GB, "rewardExpireDays": 0, "repeatType": "once",
            "enabled": False,
        })
        st, data = call(base, "GET", "/api/tasks", alice_cookie)
        ids = [x.get("id") for x in data.get("items") or []]
        check("停用任务不对用户展示", t12["id"] not in ids, str(t12["id"]))
        st, data = call(base, "GET", "/api/admin/tasks", admin_cookie)
        admin_ids = [x.get("id") for x in data.get("items") or []]
        check("后台仍可见停用任务", t12["id"] in admin_ids)
        st, t13, _ = create_task({
            "title": "删除前完成的任务", "description": "删除任务保留奖励", "taskType": "simple",
            "condition": {}, "rewardBytes": 1 * GB, "rewardExpireDays": 0, "repeatType": "once",
        })
        t13_id = t13["id"]
        before = alice_bonus()
        st, _ = call(base, "POST", f"/api/tasks/{t13_id}/complete", alice_cookie, {})
        expected_bonus += GB
        check("删除前完成任务", st == 200 and alice_bonus() == before + GB, str(st))
        grants_before = db_row("select count(*) from quota_grants where user_id=?", (alice_id,))[0]
        st, _ = call(base, "DELETE", f"/api/admin/tasks/{t13_id}", admin_cookie)
        check("删除任务 200", st == 200, str(st))
        check("删除任务后奖励仍保留", alice_bonus() == expected_bonus and db_row("select count(*) from quota_grants where user_id=?", (alice_id,))[0] == grants_before, str(alice_bonus()))
        row = db_row("select count(*) from task_completions where task_id=?", (t13_id,))
        check("任务完成记录随任务删除", row == (0,), str(row))
        row = db_row("select count(*) from audit_logs where action='admin_task_delete'")
        check("删除审计日志已写", bool(row and row[0] == 1), str(row))
        st, _ = call(base, "DELETE", f"/api/admin/tasks/{t13_id}", admin_cookie)
        check("重复删除 404", st == 404, str(st))

        st, data = call(base, "GET", "/api/tasks", alice_cookie)
        check("任务中心返回汇总", bool(data.get("quotaBytes") == 5 * GB + expected_bonus and data.get("bonusQuotaBytes") == expected_bonus), str(data.get("quotaBytes")))
        check("最近记录非空", len(data.get("recent") or []) > 0)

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
