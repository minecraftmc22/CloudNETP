# -*- coding: utf-8 -*-
"""群简介存储型 XSS 回归：非管理员也必须按纯文本渲染。

审计发现：群主可以把群简介写成 ``<img src=x onerror=...>``，非管理员打开
「群信息」时旧代码直接把它拼进 innerHTML，脚本在全群成员浏览器里执行。

  A. 普通成员打开群信息面板：不执行脚本、payload 按文本显示
  B. 群主自己的编辑框里 payload 也只是一段文本（textarea value）

跑法：
    ./.venv/Scripts/python.exe scripts/group_xss_ui.py
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-gxss-"))

PAYLOAD = '<img src=x onerror="window.__xss=1">group-xss-smoke'

os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'ui.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
)
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import (  # noqa: E402
    ChatConversation,
    ChatMember,
    ChatMessage,
    GroupFile,
    Sticker,
    User,
    utcnow,
)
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


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(120):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.4)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-1500:])
    return False


def seed() -> tuple[int, int, int]:
    ensure_schema(engine)
    with SessionLocal() as db:
        owner = User(
            username="gxssowner",
            password_hash=hash_password("Smoke12345"),
            created_at=utcnow(),
        )
        member = User(
            username="gxssmember",
            password_hash=hash_password("Smoke12345"),
            created_at=utcnow(),
        )
        db.add_all([owner, member])
        db.commit()
        db.refresh(owner)
        db.refresh(member)
        conv = ChatConversation(
            kind="group",
            title=PAYLOAD,
            owner_id=owner.id,
            description=PAYLOAD,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(conv)
        db.flush()
        db.add_all(
            [
                ChatMember(conversation_id=conv.id, user_id=owner.id, role="owner", joined_at=utcnow()),
                ChatMember(conversation_id=conv.id, user_id=member.id, role="member", joined_at=utcnow()),
            ]
        )
        msg = ChatMessage(
            conversation_id=conv.id,
            sender_id=owner.id,
            kind="text",
            body="大家好",
            created_at=utcnow(),
        )
        db.add(msg)
        # 群文件名 / 表情名同样来自用户输入：删除确认框也不能把 payload 拼进 HTML
        db.add(
            GroupFile(
                conversation_id=conv.id,
                uploader_id=owner.id,
                name=PAYLOAD,
                file="0123456789abcdef.bin",
                size=1,
                mime="application/octet-stream",
                created_at=utcnow(),
            )
        )
        db.add(
            Sticker(
                user_id=member.id,
                name=PAYLOAD,
                file="stk-" + "c" * 12 + ".webp",
                size=1,
                created_at=utcnow(),
            )
        )
        db.commit()
        return conv.id, owner.id, member.id


def main() -> int:
    conv_id, owner_id, member_id = seed()
    with SessionLocal() as db:
        member = db.get(User, member_id)
        member_token = create_token(member.id, member.token_version)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        PORT=str(port),
        ADMIN_PORT="0",
        HOST="127.0.0.1",
        RELOAD="false",
        SECRET_KEY=settings.SECRET_KEY,
    )
    log_path = TMP / "server.log"
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen([str(PY), "run.py"], cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        if not wait_up(base, proc, log_path):
            print("服务没起来")
            return 1
        from playwright.sync_api import sync_playwright

        errors: list[str] = []
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            ctx.add_cookies(
                [{"name": settings.COOKIE_NAME, "value": member_token, "url": base}]
            )
            page = ctx.new_page()
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{base}/#/chat/{conv_id}", wait_until="domcontentloaded")
            page.wait_for_selector('[data-act="group-info"]', timeout=30000)

            print("\n[A] 普通成员打开群信息")
            page.click('[data-act="group-info"]')
            page.wait_for_selector(".picker--group .group-info", timeout=15000)
            page.wait_for_timeout(400)
            panel = page.locator(".picker--group .group-info")
            text = panel.inner_text()
            check("简介按文本显示", PAYLOAD in text, text[:80])
            check("没有执行脚本", page.evaluate("() => window.__xss === undefined"))
            check("没有注入 img 元素", panel.locator('img[src="x"]').count() == 0)
            page.screenshot(path=str(TMP / "group_description.png"))

            print("\n[B] 群主编辑框里也只是文本")
            owner_ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            with SessionLocal() as db:
                owner = db.get(User, owner_id)
                owner_token = create_token(owner.id, owner.token_version)
            owner_ctx.add_cookies(
                [{"name": settings.COOKIE_NAME, "value": owner_token, "url": base}]
            )
            opage = owner_ctx.new_page()
            opage.on("pageerror", lambda exc: errors.append(str(exc)))
            opage.goto(f"{base}/#/chat/{conv_id}", wait_until="domcontentloaded")
            opage.wait_for_selector('[data-act="group-info"]', timeout=30000)
            opage.click('[data-act="group-info"]')
            opage.wait_for_selector('.picker--group .group-info textarea', timeout=15000)
            value = opage.input_value('.picker--group .group-info textarea')
            check("编辑框里是原始文本", value == PAYLOAD, value[:60])
            check("群主侧也没执行脚本", opage.evaluate("() => window.__xss === undefined"))

            print("\n[C] 解散群聊确认框")
            opage.click('[data-act="dissolve"]')
            opage.wait_for_selector(".dialog__body", timeout=10000)
            dissolve_text = opage.locator(".dialog__body").inner_text()
            check("群名按文本显示", PAYLOAD in dissolve_text, dissolve_text[:80])
            check("没有注入 img 元素", opage.locator('.dialog img[src="x"]').count() == 0)
            check("没有执行脚本", opage.evaluate("() => window.__xss === undefined"))
            opage.click('[data-act="cancel"]')
            opage.wait_for_timeout(300)

            print("\n[D] 删除群文件确认框")
            opage.click('[data-gtab="files"]')
            opage.wait_for_selector('[data-act="delete-file"]', timeout=15000)
            opage.click('[data-act="delete-file"]')
            opage.wait_for_selector(".dialog__body", timeout=10000)
            file_text = opage.locator(".dialog__body").inner_text()
            check("文件名按文本显示", PAYLOAD in file_text, file_text[:80])
            check("没有注入 img 元素", opage.locator('.dialog img[src="x"]').count() == 0)
            check("没有执行脚本", opage.evaluate("() => window.__xss === undefined"))
            opage.click('[data-act="cancel"]')
            owner_ctx.close()

            print("\n[E] 删除表情确认框")
            page.locator('.picker--group [data-act="close"]').click()
            page.wait_for_timeout(300)
            page.click('[data-act="open-stickers"]')
            page.wait_for_selector('[data-sticker-id]', timeout=15000)
            sticker_item = page.locator("[data-sticker-id]").first
            sticker_item.hover()
            sticker_item.locator('[data-act="del-sticker"]').click()
            page.wait_for_selector(".dialog__body", timeout=10000)
            sticker_text = page.locator(".dialog__body").inner_text()
            check("表情名按文本显示", PAYLOAD in sticker_text, sticker_text[:80])
            check("没有注入 img 元素", page.locator('.dialog img[src="x"]').count() == 0)
            check("没有执行脚本", page.evaluate("() => window.__xss === undefined"))
            page.click('[data-act="cancel"]')
            ctx.close()
            browser.close()
        print("\n[C] 控制台")
        check("没有 JS 报错", not errors, str(errors[:3]))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())