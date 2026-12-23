# -*- coding: utf-8 -*-
"""旧版管理员升级适配回归（隔离临时 SQLite）。

  A. 旧库状态检测 / 候选快照 / 迁移完成前业务接口统一 428；普通用户云盘不受影响
  B. 仅旧站长可进入适配；旧普通管理员与普通用户被拒
  C. 自动备份落盘并可校验 sha256
  D. 决策校验失败时事务回滚、不产生半成品管理员
  E. 迁移成功：保留账号迁入独立管理员表并重设密码；旧用户都保留普通身份与网盘文件
  F. 幂等完成状态、候选记录、审计 admin_id
  G. 完成后新管理员登录、旧密码仍可登录普通云盘、站长 handoff 可用

    ./.venv/Scripts/python.exe scripts/admin_migration_smoke.py
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-admin-mig-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'legacy.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="admin-mig-smoke-secret",
)
sys.path.insert(0, str(ROOT))

PASS = FAIL = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Client:
    def __init__(self, base: str):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
            urllib.request.ProxyHandler({}),
        )

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Origin", self.base)
        try:
            with self.opener.open(req, timeout=15) as resp:
                raw = resp.read().decode()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                return exc.code, json.loads(raw) if raw else None
            except json.JSONDecodeError:
                return exc.code, raw

    def has_cookie(self, name: str) -> bool:
        return any(c.name == name and c.value for c in self.jar)


RUNNER = r"""
import os, sys
sys.path.insert(0, os.environ["ROOT"])
from app import captcha
captcha.verify = lambda *a, **k: (True, "")
import app.main as m, uvicorn
uvicorn.run(m.app, host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")
"""


def main() -> int:
    from sqlalchemy import func, select
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import (
        AdminAccount,
        AdminMigrationCandidate,
        AdminMigrationState,
        AdminSettings,
        AuditLog,
        Node,
        User,
        utcnow,
    )
    from app.security import hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        boss = User(
            username="oldboss",
            password_hash=hash_password("OldBoss123"),
            role=1,
            is_super=True,
            quota_bytes=1024 * 1024,
            created_at=utcnow(),
        )
        admin2 = User(
            username="oldadmin",
            password_hash=hash_password("OldAdmin123"),
            role=1,
            is_super=False,
            quota_bytes=1024 * 1024,
            created_at=utcnow(),
        )
        admin3 = User(
            username="olddrop",
            password_hash=hash_password("OldDrop123"),
            role=1,
            is_super=False,
            quota_bytes=1024 * 1024,
            created_at=utcnow(),
        )
        normal = User(
            username="normal",
            password_hash=hash_password("Normal123"),
            role=0,
            is_super=False,
            quota_bytes=1024 * 1024,
            created_at=utcnow(),
        )
        db.add_all([boss, admin2, admin3, normal])
        db.flush()
        folder = Node(
            user_id=boss.id,
            parent_id=None,
            type="folder",
            name="legacy-folder",
            size=0,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(folder)
        db.commit()
        ids = {
            "boss": boss.id,
            "admin2": admin2.id,
            "admin3": admin3.id,
            "normal": normal.id,
        }

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    runner = TMP / "runner.py"
    runner.write_text(RUNNER, encoding="utf-8")
    env = {**os.environ, "ROOT": str(ROOT), "PORT": str(port)}
    log_path = TMP / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, str(runner)], env=env, stdout=log_file, stderr=subprocess.STDOUT
    )
    try:
        for _ in range(120):
            if proc.poll() is not None:
                print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
                return 1
            try:
                urllib.request.urlopen(base + "/api/version", timeout=1)
                break
            except Exception:
                time.sleep(0.2)

        print("\n[A] 旧库状态检测 / 接口阻塞")
        anon = Client(base)
        code, body = anon.call("GET", "/api/admin/migration/status")
        check("旧库提示 required", code == 200 and body.get("required") is True, str(body))
        check("候选数量为 3", body.get("candidateCount") == 3, str(body.get("candidateCount")))
        code, body = anon.call("GET", "/api/admin/overview")
        check(
            "迁移前业务接口统一 428",
            code == 428 and body.get("detail", {}).get("code") == "admin_migration_required",
            f"{code} {body}",
        )
        cloud = Client(base)
        code, body = cloud.call("POST", "/api/auth/login", {"username": "normal", "password": "Normal123"})
        check("迁移前普通用户云盘登录正常", code == 200, f"{code} {body}")
        code, body = cloud.call("GET", "/api/admin/overview")
        check("普通用户云盘会话仍不能进后台", code == 428, f"{code} {body}")
        code, body = anon.call("POST", "/api/admin/migration/login",
                               {"username": "normal", "password": "Normal123"})
        check("普通用户不能验证为适配站长", code == 401, f"{code} {body}")
        code, body = anon.call("POST", "/api/admin/migration/login",
                               {"username": "oldadmin", "password": "OldAdmin123"})
        check("旧普通管理员不能替代站长完成适配", code == 403, f"{code} {body}")
        code, body = anon.call("GET", "/api/admin/migration/candidates")
        check("未验证站长不能读取候选列表", code == 401, f"{code} {body}")

        print("\n[B] 旧站长验证")
        mig = Client(base)
        code, body = mig.call("POST", "/api/admin/migration/login",
                              {"username": "oldboss", "password": "wrong"})
        check("旧站长密码错误 401", code == 401, str(code))
        code, body = mig.call("POST", "/api/admin/migration/login",
                              {"username": "oldboss", "password": "OldBoss123"})
        check("旧站长验证成功并下发迁移 Cookie",
              code == 200 and body.get("migrationRequired") is True and mig.has_cookie("cloudnetp_admin_migration"),
              str(code))
        code, body = mig.call("GET", "/api/admin/migration/candidates")
        cands = body.get("candidates", []) if isinstance(body, dict) else []
        check("读取旧管理员候选快照", code == 200 and len(cands) == 3, f"{code} {str(body)[:120]}")
        check("候选带默认保留方式",
              {c["username"]: c["defaultDecision"] for c in cands} ==
              {"oldboss": "super", "oldadmin": "admin", "olddrop": "admin"},
              str({c["username"]: c["defaultDecision"] for c in cands}))

        print("\n[C] 自动备份")
        code, body = mig.call("POST", "/api/admin/migration/backup")
        check("备份接口返回 sha256", code == 200 and bool(body.get("sha256")), str(body))
        with SessionLocal() as db:
            state = db.get(AdminMigrationState, 1)
            backup_path = Path(state.backup_path or "")
            check("备份文件存在", backup_path.is_file(), str(backup_path))
            digest = hashlib.sha256(backup_path.read_bytes()).hexdigest() if backup_path.is_file() else ""
            check("备份 sha256 与状态一致", digest == state.backup_sha256 and digest == body.get("sha256"))

        print("\n[D] 决策校验 / 事务回滚")
        code, body = mig.call("POST", "/api/admin/migration/complete", {"decisions": []})
        check("缺少决策被拒", code == 400, f"{code} {body}")
        code, body = mig.call("POST", "/api/admin/migration/complete", {
            "decisions": [
                {"sourceUserId": ids["boss"], "decision": "drop"},
                {"sourceUserId": ids["admin2"], "decision": "admin", "password": "NewAdmin123"},
                {"sourceUserId": ids["admin3"], "decision": "drop"},
            ]
        })
        check("没有保留超级管理员被拒", code == 400, f"{code} {body}")
        code, body = mig.call("POST", "/api/admin/migration/complete", {
            "decisions": [
                {"sourceUserId": ids["boss"], "decision": "super", "password": "123"},
                {"sourceUserId": ids["admin2"], "decision": "admin", "password": "NewAdmin123"},
                {"sourceUserId": ids["admin3"], "decision": "drop"},
            ]
        })
        check("弱密码被拒", code == 400, f"{code} {body}")
        code, body = mig.call("POST", "/api/admin/migration/complete", {
            "decisions": [
                {"sourceUserId": ids["boss"], "decision": "super", "password": "NewBoss123"},
                {"sourceUserId": ids["admin2"], "decision": "admin", "password": "NewAdmin123"},
                {"sourceUserId": 9999, "decision": "drop"},
            ]
        })
        check("未知旧用户被拒", code == 400, f"{code} {body}")
        with SessionLocal() as db:
            check("失败后没有半成品管理员", db.scalar(select(func.count()).select_from(AdminAccount)) == 0)
            old_boss = db.get(User, ids["boss"])
            check("失败后旧账号未被改动",
                  old_boss.role == 1 and old_boss.is_super is True)
            state = db.get(AdminMigrationState, 1)
            check("失败后状态仍为 pending 并记录错误",
                  state.status == "pending" and bool(state.last_error), str(state.last_error))

        print("\n[E] 迁移成功")
        payload = {
            "decisions": [
                {"sourceUserId": ids["boss"], "decision": "super", "password": "NewBoss123"},
                {"sourceUserId": ids["admin2"], "decision": "admin", "password": "NewAdmin123"},
                {"sourceUserId": ids["admin3"], "decision": "drop"},
            ]
        }
        code, body = mig.call("POST", "/api/admin/migration/complete", payload)
        check("迁移提交成功", code == 200 and body.get("status") == "completed", f"{code} {str(body)[:150]}")
        check("迁移后清除迁移 Cookie", not mig.has_cookie("cloudnetp_admin_migration"))
        with SessionLocal() as db:
            admins = db.scalars(select(AdminAccount).order_by(AdminAccount.id)).all()
            check("保留账号迁入独立管理员表", len(admins) == 2, str([(a.username, a.is_super) for a in admins]))
            by_name = {a.username: a for a in admins}
            check("角色按决策落库",
                  by_name["oldboss"].is_super is True and by_name["oldadmin"].is_super is False)
            check("保留账号关联 legacy_user_id",
                  by_name["oldboss"].legacy_user_id == ids["boss"]
                  and by_name["oldadmin"].legacy_user_id == ids["admin2"])
            check("每个管理员有独立 admin_settings",
                  db.scalar(select(func.count()).select_from(AdminSettings)) == 2)
            check("密码已重设且不是旧密码",
                  by_name["oldboss"].password_hash != "OldBoss123"
                  and not db.get(User, ids["boss"]).password_hash == by_name["oldboss"].password_hash)
            for key in ("boss", "admin2", "admin3", "normal"):
                u = db.get(User, ids[key])
                check(f"旧用户 {u.username} 保留普通身份",
                      u is not None and u.role == 0 and u.is_super is False)
            check("旧用户网盘文件仍保留",
                  db.scalar(select(func.count()).select_from(Node).where(
                      Node.user_id == ids["boss"], Node.name == "legacy-folder")) == 1)
            cands_db = db.scalars(select(AdminMigrationCandidate).order_by(AdminMigrationCandidate.id)).all()
            decisions = {c.source_user_id: c.final_decision for c in cands_db}
            check("候选记录最终决策",
                  decisions == {ids["boss"]: "super", ids["admin2"]: "admin", ids["admin3"]: "drop"},
                  str(decisions))
            state = db.get(AdminMigrationState, 1)
            check("迁移状态 completed 且记录完成人/备份",
                  state.status == "completed" and state.completed_by_admin_id == by_name["oldboss"].id
                  and bool(state.backup_path) and bool(state.completed_at))
            log_row = db.scalar(select(AuditLog).where(AuditLog.action == "admin_migration_complete"))
            check("迁移完成写入管理员审计", log_row is not None and log_row.admin_id == by_name["oldboss"].id)

        print("\n[F] 幂等与状态")
        code, body = mig.call("POST", "/api/admin/migration/complete", payload)
        check("重复提交返回 alreadyCompleted", code == 200 and body.get("alreadyCompleted") is True,
              f"{code} {body}")
        code, body = anon.call("GET", "/api/admin/migration/status")
        check("状态显示 completed 不再强制适配",
              code == 200 and body.get("required") is False and body.get("setupRequired") is False,
              str(body))
        with SessionLocal() as db:
            check("重复提交不会新增管理员", db.scalar(select(func.count()).select_from(AdminAccount)) == 2)

        print("\n[G] 完成后登录 / 站长 handoff")
        admin_client = Client(base)
        code, body = admin_client.call("POST", "/api/admin/auth/login",
                                       {"username": "oldboss", "password": "OldBoss123"})
        check("旧云盘密码不能登录后台", code == 401, f"{code} {body}")
        code, body = admin_client.call("POST", "/api/admin/auth/login",
                                       {"username": "oldboss", "password": "NewBoss123"})
        check("新后台密码可登录站长", code == 200 and body.get("admin", {}).get("isSuper") is True, str(code))
        code, body = admin_client.call("GET", "/api/admin/overview")
        check("迁移后业务接口恢复 200", code == 200, str(code))
        admin2_client = Client(base)
        code, body = admin2_client.call("POST", "/api/admin/auth/login",
                                        {"username": "oldadmin", "password": "NewAdmin123"})
        check("新普通管理员可登录", code == 200 and body.get("admin", {}).get("isSuper") is False, str(code))
        code, body = admin2_client.call("GET", "/api/admin/db")
        check("迁移出的普通管理员不能看超管专属", code == 403, f"{code} {body}")

        cloud2 = Client(base)
        code, body = cloud2.call("POST", "/api/auth/login",
                                 {"username": "oldadmin", "password": "OldAdmin123"})
        check("旧普通管理员仍可用原密码登录普通云盘", code == 200, str(code))
        check("旧普通管理员的云盘载荷没有后台身份",
              body.get("user", {}).get("role") == 0
              and body.get("user", {}).get("adminHandoffAvailable") is False,
              str(body.get("user", {}).get("adminHandoffAvailable")))
        code, body = cloud2.call("POST", "/api/auth/admin-handoff")
        check("旧普通管理员不能从云盘提权后台", code == 403, f"{code} {body}")

        station = Client(base)
        code, body = station.call("POST", "/api/auth/login",
                                  {"username": "oldboss", "password": "OldBoss123"})
        check("旧站长仍可用原密码登录普通云盘", code == 200, str(code))
        check("站长云盘载荷带 handoff 标记",
              body.get("user", {}).get("adminHandoffAvailable") is True,
              str(body.get("user", {}).get("adminHandoffAvailable")))
        code, body = station.call("POST", "/api/auth/admin-handoff")
        check("站长可从普通云盘 handoff", code == 200 and bool(body.get("token")), f"{code} {body}")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        log_file.close()

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
