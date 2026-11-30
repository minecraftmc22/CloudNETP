# -*- coding: utf-8 -*-
"""聊天撤回实时同步回归（0.6.19）。

背景：轮询只拉 `?after=<lastId>` 的新消息，撤回改的是旧消息 —— 撤回方本地
即时变成「已撤回」，接收方却要刷新页面才能看到。修法：轮询带 `recalledSince`
增量参数，服务端补发 since 之后被撤回的消息（含引用了它们的消息，引用气泡
里的摘要要跟着变「消息已撤回」），前端原位替换。

验证（双页面对策，全程不给 B 刷新）：
- A 撤回后，A 自己的页面立即显示「你撤回了一条消息」；
- B 的页面在轮询周期内（~3 秒）自动变成「对方撤回了一条消息」；
- B 页面里引用了该消息的气泡，摘要同步变成「消息已撤回」；
- 全程无 JS 报错。

    ./.venv/Scripts/python.exe scripts/chat_recall_sync_ui.py
"""
from __future__ import annotations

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
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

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


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(90):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-1200:])
    return False


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-recall-")).resolve()
    db_path = tmp / "ui.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    os.environ["STORAGE_DIR"] = str(tmp / "storage")
    os.environ["DB_FALLBACK_ENABLED"] = "0"
    os.environ["DB_PROBE_INTERVAL"] = "0"
    os.environ["DB_MIRROR_INTERVAL"] = "0"

    sys.path.insert(0, str(ROOT))
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import Friendship, User, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        rows = {}
        for name, display in (("rc_a", "小撤"), ("rc_b", "小看")):
            row = User(
                username=name,
                display_name=display,
                password_hash=hash_password("Passw0rd!2024"),
                email=f"{name}@example.com",
                email_verified=True,
                role=0,
                quota_bytes=1024**3,
                token_version=1,
                created_at=utcnow(),
            )
            db.add(row)
            rows[name] = row
        db.commit()
        db.add(Friendship(requester_id=rows["rc_a"].id, addressee_id=rows["rc_b"].id,
                          status="accepted", message="", created_at=utcnow(), updated_at=utcnow()))
        db.commit()
        ids = {k: v.id for k, v in rows.items()}
        tokens = {k: create_token(v.id, v.token_version) for k, v in rows.items()}

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
            "STORAGE_DIR": str(tmp / "storage"),
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "RELOAD": "false",
        }
    )
    log_path = tmp / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(VENV_PY), "-m", "uvicorn", "app.main:app", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    def call(path: str, token: str, method: str = "GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, method=method, data=data)
        req.add_header("Content-Type", "application/json")
        req.add_header("Cookie", f"{settings.COOKIE_NAME}={token}")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    from playwright.sync_api import sync_playwright

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")

        code, data = call("/api/chat/conversations/direct", tokens["rc_a"], "POST",
                          {"userId": ids["rc_b"]})
        assert code == 201, data
        direct_id = data["conversation"]["id"]
        code, data = call(f"/api/chat/conversations/{direct_id}/messages", tokens["rc_a"], "POST",
                          {"kind": "text", "body": "这条马上会被撤回"})
        assert code == 201, data
        target_id = data["message"]["id"]
        code, _ = call(f"/api/chat/conversations/{direct_id}/messages", tokens["rc_b"], "POST",
                       {"kind": "text", "body": "我先引用一下", "replyTo": target_id})
        assert code == 201

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            def open_page(token: str):
                ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": token, "url": base}])
                page = ctx.new_page()
                errors: list[str] = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(f"{base}/#/chat/{direct_id}", wait_until="domcontentloaded")
                page.wait_for_selector(".msg__text", timeout=20000)
                page.wait_for_timeout(900)
                return ctx, page, errors

            ctx_a, page_a, errors_a = open_page(tokens["rc_a"])
            ctx_b, page_b, errors_b = open_page(tokens["rc_b"])
            check("双方都看到原消息", "这条马上会被撤回" in page_b.content())

            # A 在页面上撤回自己的消息（⋯ → 撤回 → 确认），全程不刷新
            idx = page_a.evaluate(
                """() => {
                  const msgs = [...document.querySelectorAll('.chat-feed .msg')];
                  return msgs.findIndex((m) => m.classList.contains('msg--mine')
                                        && m.querySelector('.msg__text'));
                }"""
            )
            assert idx is not None and idx >= 0, "没找到 A 的文字消息"
            page_a.evaluate(
                f"document.querySelectorAll('.chat-feed .msg .msg__more')[{idx}].click()"
            )
            page_a.wait_for_selector(".popover", timeout=8000)
            page_a.evaluate(
                """() => [...document.querySelectorAll('.popover .menu-item')]
                      .find((b) => b.textContent.trim() === '撤回')?.click()"""
            )
            page_a.wait_for_selector(".dialog", timeout=8000)
            page_a.evaluate(
                """() => [...document.querySelectorAll('.dialog button')]
                      .find((b) => /撤回/.test(b.textContent))?.click()"""
            )

            # A 本地即时生效
            try:
                page_a.wait_for_selector(".msg__recalled", timeout=6000)
                check("A 撤回后自己页面立即显示「已撤回」", True)
            except Exception:
                check("A 撤回后自己页面立即显示「已撤回」", False)

            # B 不刷新，等轮询周期自动同步
            try:
                page_b.wait_for_selector(".msg__recalled", timeout=12000)
                text = page_b.evaluate(
                    "() => document.querySelector('.msg__recalled')?.textContent || ''"
                )
                check("B 不刷新也能看到撤回（≤12s 内）", True, f"文案：{text}")
                check("B 看到的是「对方撤回了一条消息」", "对方撤回" in text, text)
            except Exception:
                check("B 不刷新也能看到撤回（≤12s 内）", False)

            # B 页面里引用气泡的摘要同步变成「消息已撤回」
            quote_text = page_b.evaluate(
                """() => [...document.querySelectorAll('.msg__quote')]
                      .map((el) => el.textContent).join('|')"""
            )
            check("引用气泡摘要同步变成「消息已撤回」", "消息已撤回" in quote_text, quote_text[:60])

            check("A 页面无 JS 报错", not errors_a, "; ".join(errors_a[:2]))
            check("B 页面无 JS 报错", not errors_b, "; ".join(errors_b[:2]))
            ctx_a.close()
            ctx_b.close()
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log_file.close()

    print(f"\n结果: {PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
