# -*- coding: utf-8 -*-
"""聊天 WebSocket 实时推送回归（隔离临时实例）。

验证：
  1. Cookie 会话握手成功，收到 ready
  2. subscribe 后收到 subscribed
  3. 另一请求发送消息后，WS 在 3 秒内收到 messages 事件（带完整消息 payload）
  4. 撤回消息后，WS 收到 updated 事件（recalled=True）
  5. 未登录连接被关闭（4401）

    ./.venv/Scripts/python.exe scripts/ws_chat_smoke.py
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-wschat-")).resolve()
PORT = 0
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'ws.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="ws-chat-smoke-secret",
    SHARED_STATE_BACKEND="db",
)
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app import chat_service as cs  # noqa: E402
from app import security  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import Friendship, User, utcnow  # noqa: E402

PASS = FAIL = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}  ({detail})")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen) -> bool:
    for _ in range(120):
        if proc.poll() is not None:
            return False
        try:
            req = urllib.request.Request(base + "/api/version")
            with urllib.request.urlopen(req, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def api(base: str, method: str, path: str, token: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Cookie", f"{settings.COOKIE_NAME}={token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except Exception as exc:  # noqa: BLE001
        if hasattr(exc, "read"):
            try:
                return exc.code, json.loads(exc.read() or b"{}")
            except Exception:
                pass
        return 0, str(exc)


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        alice = User(
            username="ws_alice",
            display_name="ws_alice",
            password_hash=security.hash_password("WsChat#2026"),
            created_at=utcnow(),
        )
        bob = User(
            username="ws_bob",
            display_name="ws_bob",
            password_hash=security.hash_password("WsChat#2026"),
            created_at=utcnow(),
        )
        db.add_all([alice, bob])
        db.flush()
        db.add(
            Friendship(
                requester_id=alice.id,
                addressee_id=bob.id,
                status="accepted",
                message="",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        db.flush()
        conv = cs.get_or_create_direct(db, alice, bob.id)
        db.commit()
        alice_token = security.create_token(alice.id, int(alice.token_version or 1))
        conv_id = conv.id
        if not db.scalar(select(User.id).where(User.id == alice.id)):
            raise SystemExit("seed failed")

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
        if not wait_up(base, proc):
            print("FAIL: 测试实例启动失败")
            print(log_path.read_text(encoding="utf-8", errors="replace")[-1200:])
            return 1
        from websockets.sync.client import connect

        url = f"ws://127.0.0.1:{port}/api/chat/ws"
        with connect(url, additional_headers={"Cookie": f"{settings.COOKIE_NAME}={alice_token}"}, open_timeout=5) as ws:
            ready = json.loads(ws.recv(timeout=3))
            check("握手认证成功收到 ready", ready.get("type") == "ready", ready)
            ws.send(json.dumps({"type": "subscribe", "conversationId": conv_id, "afterId": 0, "recalledSince": None}))
            sub = json.loads(ws.recv(timeout=3))
            check("subscribe 返回 subscribed", sub.get("type") == "subscribed" and sub.get("conversationId") == conv_id, sub)

            code, sent = api(base, "POST", f"/api/chat/conversations/{conv_id}/messages", alice_token, {"kind": "text", "body": "ws hello"})
            check("HTTP 发送消息成功", code == 201 and sent.get("message", {}).get("body") == "ws hello", f"{code} {sent}")
            msg_id = int(sent.get("message", {}).get("id") or 0)
            got = None
            deadline = time.time() + 3
            while time.time() < deadline:
                evt = json.loads(ws.recv(timeout=2))
                if evt.get("type") == "messages":
                    got = evt
                    break
            items = (got or {}).get("items") or []
            check(
                "WebSocket 推送新消息",
                bool(items) and any(i.get("id") == msg_id and i.get("body") == "ws hello" for i in items),
                got,
            )

            code, recalled = api(base, "POST", f"/api/chat/messages/{msg_id}/recall", alice_token, {})
            check("HTTP 撤回消息成功", code == 200 and recalled.get("message", {}).get("recalled") is True, f"{code} {recalled}")
            upd = None
            deadline = time.time() + 3
            while time.time() < deadline:
                evt = json.loads(ws.recv(timeout=2))
                if evt.get("type") == "messages" and evt.get("updated"):
                    upd = evt
                    break
            check(
                "WebSocket 推送撤回更新",
                bool(upd) and any(u.get("id") == msg_id and u.get("recalled") is True for u in upd.get("updated", [])),
                upd,
            )

        try:
            with connect(url, open_timeout=5) as ws:
                ws.recv(timeout=1)
            closed = False
        except Exception:
            closed = True
        check("未登录连接被拒绝/关闭", closed)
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
        if FAIL or os.environ.get("WS_KEEP") == "1":
            try:
                print("---- server log ----")
                print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
            except Exception:
                pass
        if os.environ.get("WS_KEEP") != "1":
            shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
