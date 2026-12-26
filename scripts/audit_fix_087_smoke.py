# -*- coding: utf-8 -*-
"""0.8.7 权限 / 竞态修复回归（隔离临时实例）。

覆盖：
  A. 后台空 PATCH /api/admin/users/{id} 不能绕过 users.view 枚举用户资料
  B. 任务类型切换时 in_progress 记录也必须拦截
  C. 协作编辑锁并发获取只有一个赢家，释放后另一方可获取
  D. 聊天 WebSocket 订阅无效会话只报一次 error，连接保持可用，会话恢复可访问后自动续上

    ./.venv/Scripts/python.exe scripts/audit_fix_087_smoke.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit087-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'audit.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit087-smoke-secret",
    SHARED_STATE_BACKEND="db",
)
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

from fastapi import HTTPException  # noqa: E402

from app import task_service as ts  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import (  # noqa: E402
    AdminAccount,
    ChatConversation,
    ChatMember,
    ChatMessage,
    Node,
    NodePermission,
    TaskCompletion,
    User,
    UserSetting,
    utcnow,
)
from app.security import create_token, hash_password  # noqa: E402

PASS = FAIL = 0
GB = 1024**3
PW = "Audit087#2026"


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
    for _ in range(120):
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


def call(base: str, method: str, path: str, cookie: str = "", payload=None):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(base + path, data=data, method=method)
    if cookie:
        req.add_header("Cookie", cookie)
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("Origin", base)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            return exc.code, json.loads(raw or "{}")
        except Exception:
            return exc.code, {"raw": raw}


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        victim = User(
            username="audit_victim",
            display_name="被枚举用户",
            email="victim@example.test",
            password_hash=hash_password(PW),
            quota_bytes=7 * GB,
            used_bytes=GB,
            token_version=1,
            created_at=utcnow(),
        )
        db.add(victim)
        db.flush()
        db.add(UserSetting(user_id=victim.id))
        limited = AdminAccount(
            username="audit_limited",
            display_name="只有任务权限",
            password_hash=hash_password(PW),
            is_super=False,
            permission_overrides={
                "users.view": False,
                "users.edit": False,
                "users.ban": False,
                "users.password": False,
                "users.delete": False,
                "users.avatar": False,
                "tasks.view": True,
            },
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(limited)
        db.flush()

        task = ts.create_task(
            db,
            1,
            {
                "title": "上传 10 个文件",
                "description": "",
                "task_type": "upload",
                "condition": {"metric": "count", "target": 10},
                "reward_bytes": GB,
                "reward_expire_days": 0,
                "repeat_type": "once",
                "enabled": True,
                "sort_order": 1,
            },
        )
        db.flush()
        ts.record_event(db, victim.id, "upload", count=9)
        db.flush()
        db.commit()
        db.refresh(task)
        from sqlalchemy import select

        row = db.scalar(
            select(TaskCompletion).where(
                TaskCompletion.task_id == task.id,
                TaskCompletion.user_id == victim.id,
            )
        )
        check("准备：上传任务已有 in_progress 进度", row is not None and row.status == "in_progress" and row.progress == 9, f"{row and (row.status, row.progress)}")
        try:
            ts.update_task(
                db,
                task,
                {"task_type": "share", "condition": {"action": "create", "target": 1}},
            )
            type_changed = True
        except HTTPException as exc:
            type_changed = False
            check("B1 任务类型切换被拦截", exc.status_code == 400, exc.detail)
        check("B2 任务类型未被修改", task.task_type == "upload", task.task_type)

        owner = victim
        folder = Node(
            user_id=owner.id,
            parent_id=None,
            type="folder",
            name="协作文件夹",
            size=0,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(folder)
        db.flush()
        file_node = Node(
            user_id=owner.id,
            parent_id=folder.id,
            type="file",
            name="协作文档.txt",
            size=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(file_node)
        db.flush()
        peer = User(
            username="audit_peer",
            display_name="协作者",
            password_hash=hash_password(PW),
            quota_bytes=1 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        db.add(peer)
        db.flush()
        db.add(UserSetting(user_id=peer.id))
        db.add(
            NodePermission(
                node_id=file_node.id,
                owner_id=owner.id,
                user_id=peer.id,
                permission="write",
                created_at=utcnow(),
            )
        )
        db.commit()
        victim_id, peer_id, file_node_id = victim.id, peer.id, file_node.id
        victim_token = create_token(victim_id, 1)
        peer_token = create_token(peer_id, 1)
        task_id = task.id

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ, PORT=str(port), ADMIN_PORT=str(port), RELOAD="false", PYTHONUTF8="1")
    log_path = TMP / "server.log"
    log_fh = log_path.open("w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, "run.py"],
        cwd=str(ROOT),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")

        print("\n[A] 后台空 PATCH 权限")
        st, res = call(base, "POST", "/api/admin/auth/login", "", {"username": "audit_limited", "password": PW})
        admin_cookie = ""
        if st == 200:
            admin_cookie = f"{settings.COOKIE_NAME if hasattr(settings, 'COOKIE_NAME') else 'cloudnetp_session'}={res.get('admin', {}).get('username', '')}"
        # login response doesn't carry cookie; issue via Set-Cookie capture
        req = urllib.request.Request(
            base + "/api/admin/auth/login",
            data=json.dumps({"username": "audit_limited", "password": PW}).encode(),
            method="POST",
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("Origin", base)
        with urllib.request.urlopen(req, timeout=20) as resp:
            admin_cookie = resp.headers.get("Set-Cookie", "").split(";", 1)[0]
        check("A1 权限受限管理员登录", bool(admin_cookie), admin_cookie[:28])
        st, res = call(base, "PATCH", f"/api/admin/users/{victim_id}", admin_cookie, {})
        check(
            "A2 空 PATCH 返回 users.view 权限错误",
            st == 403 and res.get("detail", {}).get("permission") == "users.view",
            f"{st} {res}",
        )
        st, res = call(base, "PATCH", f"/api/admin/users/{victim_id}", admin_cookie, {"bio": "x"})
        check(
            "A3 编辑字段仍返回 users.edit 权限错误",
            st == 403 and res.get("detail", {}).get("permission") == "users.edit",
            f"{st} {res}",
        )

        print("\n[C] 协作锁并发")
        url = f"{base}/api/collab/nodes/{file_node_id}/lock"
        headers = [
            {"Cookie": f"{settings.COOKIE_NAME}={victim_token}", "Content-Type": "application/json", "Origin": base},
            {"Cookie": f"{settings.COOKIE_NAME}={peer_token}", "Content-Type": "application/json", "Origin": base},
        ]

        def acquire(index: int):
            req = urllib.request.Request(url, data=b"{}", method="POST")
            for key, value in headers[index].items():
                req.add_header(key, value)
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return resp.status, json.loads(resp.read().decode() or "{}")
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode() or "{}")

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(acquire, range(2)))
        statuses = sorted(code for code, _ in results)
        check("C1 并发获取锁只有一个赢家", statuses == [200, 423], str(statuses))
        holder_cookie = headers[0]["Cookie"] if results[0][0] == 200 else headers[1]["Cookie"]
        holder_index = 0 if results[0][0] == 200 else 1
        other_index = 1 - holder_index
        st, _ = call(base, "DELETE", f"/api/collab/nodes/{file_node_id}/lock", holder_cookie)
        check("C2 持锁者释放成功", st == 200, st)
        st, _ = acquire(other_index)
        check("C3 释放后另一方可获取", st == 200, st)
        st, _ = call(base, "DELETE", f"/api/collab/nodes/{file_node_id}/lock", headers[other_index]["Cookie"])
        check("C4 清理测试锁", st == 200, st)

        print("\n[D] 聊天 WebSocket 无效会话")
        from websockets.sync.client import connect

        ghost_id = 99_000_001
        ws_url = f"ws://127.0.0.1:{port}/api/chat/ws"
        with connect(ws_url, additional_headers={"Cookie": f"{settings.COOKIE_NAME}={victim_token}"}, open_timeout=5) as ws:
            ready = json.loads(ws.recv(timeout=3))
            check("D1 WebSocket 握手成功", ready.get("type") == "ready", ready)
            ws.send(json.dumps({"type": "subscribe", "conversationId": ghost_id, "afterId": 0, "recalledSince": None}))
            first = json.loads(ws.recv(timeout=3))
            if first.get("type") == "subscribed":
                first = json.loads(ws.recv(timeout=3))
            check("D2 无效会话收到 error", first.get("type") == "error", first)
            check("D3 error 文案是业务提示而非异常原文", first.get("message") == "会话不存在", first.get("message"))
            time.sleep(1.5)
            ws.send(json.dumps({"type": "ping"}))
            second = json.loads(ws.recv(timeout=3))
            check("D4 之后不再重复推 error，连接仍可用", second.get("type") == "pong", second)
            # 订阅没有被退掉：会话后来可访问了（比如主备切换后次库追上进度），不用重新 subscribe 就续上
            with SessionLocal() as s:
                s.add(ChatConversation(id=ghost_id, kind="group", title="迟到的群", owner_id=victim_id))
                s.flush()
                s.add(ChatMember(conversation_id=ghost_id, user_id=victim_id, role="owner"))
                s.add(ChatMessage(conversation_id=ghost_id, sender_id=victim_id, kind="text", body="resume"))
                s.commit()
            resumed = None
            try:
                for _ in range(4):
                    frame = json.loads(ws.recv(timeout=5))
                    if frame.get("type") == "messages":
                        resumed = frame
                        break
            except Exception:  # noqa: BLE001 - 超时 / 连接异常都按没续上处理
                resumed = None
            check(
                "D5 会话恢复可访问后自动续上同步",
                bool(resumed)
                and int(resumed.get("conversationId") or 0) == ghost_id
                and len(resumed.get("items") or []) == 1,
                resumed,
            )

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
        if FAIL or os.environ.get("AUDIT087_KEEP") == "1":
            print("---- server log ----")
            print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
        if os.environ.get("AUDIT087_KEEP") != "1":
            shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
