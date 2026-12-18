# -*- coding: utf-8 -*-
"""云奈对话面板 UI：重命名 / 主题色 / 免责声明 / 全屏。

    ./.venv/Scripts/python.exe scripts/mascot_chat_ui.py
"""
from __future__ import annotations

import json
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
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-mchat-"))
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
from app.models import Node, User, UserSetting, utcnow  # noqa: E402
from app.security import create_token, hash_password  # noqa: E402

PASS = FAIL = 0


def check(label, ok, extra=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_up(base, proc, log_path):
    for _ in range(100):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/api/version", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.4)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-1500:])
    return False


def main():
    ensure_schema(engine)
    with SessionLocal() as db:
        user = User(
            username="mchatui",
            password_hash=hash_password("Passw0rd!2024"),
            display_name="云奈测试",
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        row = UserSetting(
            user_id=user.id,
            accent_color="#ff0000",
            accent_style=json.dumps({"mode": "solid", "colors": ["#ff0000"]}),
            accent_custom=True,
            show_mascot=True,
        )
        db.add(row)
        db.commit()
        # 定位卡片要跳到真实文件夹并高亮：准备两个同名文件，模拟「多处匹配」
        folder_a = Node(user_id=user.id, parent_id=None, type="folder", name="工作", created_at=utcnow(), updated_at=utcnow())
        folder_b = Node(user_id=user.id, parent_id=None, type="folder", name="归档", created_at=utcnow(), updated_at=utcnow())
        db.add_all([folder_a, folder_b])
        db.flush()
        file_a = Node(
            user_id=user.id, parent_id=folder_a.id, type="file", name="报告.docx", size=12, mime="application/msword",
            created_at=utcnow(), updated_at=utcnow(),
        )
        file_b = Node(
            user_id=user.id, parent_id=folder_b.id, type="file", name="报告.docx", size=34, mime="application/msword",
            created_at=utcnow(), updated_at=utcnow(),
        )
        db.add_all([file_a, file_b])
        db.commit()
        ids = {
            "folder_a": folder_a.id,
            "folder_b": folder_b.id,
            "file_a": file_a.id,
            "file_b": file_b.id,
        }
        uid, ver = user.id, user.token_version
    token = create_token(uid, ver)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PORT": str(port),
        "HOST": "127.0.0.1",
        "RELOAD": "false",
        "DB_FALLBACK_ENABLED": "0",
        "DB_PROBE_INTERVAL": "0",
        "DB_MIRROR_INTERVAL": "0",
        "SECRET_KEY": settings.SECRET_KEY,
    }
    log_path = TMP / "server.log"
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen([str(PY), "run.py"], cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        if not wait_up(base, proc, log_path):
            return 1
        from playwright.sync_api import sync_playwright

        errors = []
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": token, "url": base}])
            page = ctx.new_page()
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{base}/#/files", wait_until="domcontentloaded")
            # 真实入口：悬停看板娘 → 点操作条上的「对话」
            page.wait_for_selector("#mascot-actions", timeout=30000)
            page.hover("#mascot")
            page.locator('[data-mascot-act="chat"]').click()
            page.wait_for_selector(".mchat.is-open", timeout=15000)
            page.wait_for_timeout(600)
            check("操作条「对话」能打开面板", page.locator(".mchat.is-open").count() == 1)
            head = page.locator(".mchat__head").inner_text()
            check("名称已改为云奈", "云奈" in head and "CDP娘" not in head, head[:80])
            accent = page.evaluate(
                "() => getComputedStyle(document.documentElement).getPropertyValue('--accent-user').trim()"
            )
            check("主题色已应用", accent.lower() == "#ff0000", accent)
            send_bg = page.evaluate(
                "() => getComputedStyle(document.querySelector('.mchat__send')).backgroundImage"
            )
            check("发送按钮跟随主题色", "255, 0, 0" in send_bg, send_bg[:80])

            disclaimer = page.locator("[data-mchat-disclaimer]")
            check("免责声明可见", disclaimer.is_visible())
            page.locator("[data-mchat-disclaimer-close]").click()
            page.wait_for_timeout(250)
            check("免责声明可关闭", not disclaimer.is_visible())
            stored = page.evaluate("() => localStorage.getItem('mchat.disclaimer.off')")
            check("关闭状态已记住", stored == "1", stored)

            page.locator("[data-mchat-fullscreen]").click()
            page.wait_for_timeout(350)
            check("全屏按钮生效", page.locator(".mchat.is-fullscreen").count() == 1)
            page.locator("[data-mchat-fullscreen]").click()
            page.wait_for_timeout(350)
            check("可退出全屏", page.locator(".mchat.is-fullscreen").count() == 0)

            # 云奈页：内联时面板头是隐藏的，页面右上角也要有全屏
            page.goto(f"{base}/#/mascot", wait_until="domcontentloaded")
            page.wait_for_selector(".mchat.is-embedded", timeout=30000)
            page.locator('[data-act="fullscreen"]').click()
            page.wait_for_timeout(350)
            check("云奈页全屏按钮生效", page.locator(".mchat.is-fullscreen").count() == 1)
            check("全屏后头部可见（有退出入口）", page.locator(".mchat__head").is_visible())
            page.locator("[data-mchat-fullscreen]").click()
            page.wait_for_timeout(350)
            check("云奈页可退出全屏", page.locator(".mchat.is-fullscreen").count() == 0)

            # 工具卡片：多结果可逐个定位；单结果自动跳转并高亮
            page.goto(f"{base}/#/files", wait_until="domcontentloaded")
            page.wait_for_selector("#view-root .file-grid, #view-root .frow", timeout=30000)
            page.route(
                "**/api/ai/config",
                lambda route: route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(
                        {
                            "config": {
                                "ready": True, "aiEnabled": True, "model": "ui-mock", "source": "user",
                                "showTokens": False, "maxInput": 32000, "saveHistory": False, "memory": False,
                            },
                            "isAdmin": False,
                            "systemPrompt": "",
                        }
                    ),
                ),
            )

            def card_sse(cards):
                tool = json.dumps(
                    {
                        "id": "ui-tool-1", "name": "locate_item", "label": "定位文件",
                        "status": "done", "result": "找到 2 个同名文件", "cards": cards,
                    },
                    ensure_ascii=False,
                )
                return (
                    "event: meta\ndata: {\"model\":\"ui-mock\",\"usage\":false}\n\n"
                    f"event: tool\ndata: {tool}\n\n"
                    "event: delta\ndata: {\"text\":\"帮你找到了\"}\n\n"
                    "event: done\ndata: {\"usage\":null}\n\n"
                )

            cards = [
                {
                    "kind": "item", "nodeId": ids["file_a"], "parentId": ids["folder_a"],
                    "type": "file", "name": "报告.docx", "path": "工作/报告.docx", "size": 12,
                    "updatedAt": "2026-12-16T00:50:00Z",
                },
                {
                    "kind": "item", "nodeId": ids["file_b"], "parentId": ids["folder_b"],
                    "type": "file", "name": "报告.docx", "path": "归档/报告.docx", "size": 34,
                    "updatedAt": "2026-12-16T00:50:00Z",
                },
            ]
            sse = {"body": card_sse(cards)}
            page.route(
                "**/api/ai/chat",
                lambda route: route.fulfill(
                    status=200,
                    headers={"content-type": "text/event-stream; charset=utf-8", "cache-control": "no-cache"},
                    body=sse["body"],
                ),
            )
            page.evaluate("async () => { const m = await import('/static/js/ui/mascot-chat.js'); m.openMascotChat(); }")
            page.wait_for_selector(".mchat.is-open", timeout=15000)
            page.fill("[data-mchat-input]", "帮我找 报告.docx")
            page.click("[data-mchat-send]")
            page.wait_for_selector(".mchat__cards .mchat__card", timeout=15000)
            check("多结果渲染两张卡片", page.locator(".mchat__card").count() == 2, str(page.locator(".mchat__card").count()))
            check("文件卡片带下载按钮", page.locator(".mchat__card [data-card-download]").count() == 2)
            card_text = page.locator(".mchat__card").first.inner_text()
            check("卡片上的按钮带文字", "打开" in card_text and "下载" in card_text, card_text.replace("\n", " ")[:60])
            page.locator(".mchat__card [data-card-locate]").first.click()
            page.wait_for_selector(".tile.is-focus, .frow.is-focus", timeout=15000)
            check(
                "点定位跳进所在文件夹并高亮",
                f"parentId={ids['folder_a']}" in page.url and f"focus={ids['file_a']}" in page.url,
                page.url,
            )
            # 点「打开」只定位文件，不应把对话面板自己关掉
            check("点卡片「打开」后对话面板保持打开", page.locator(".mchat.is-open").count() == 1)
            page.locator(".mchat__card [data-card-locate]").nth(1).click()
            page.wait_for_selector(
                f".tile[data-id='{ids['file_b']}'].is-focus, .frow[data-id='{ids['file_b']}'].is-focus",
                timeout=15000,
            )
            check("换一张卡片也能定位", f"parentId={ids['folder_b']}" in page.url, page.url)
            check("换卡片定位后面板仍打开", page.locator(".mchat.is-open").count() == 1)

            # 同一地址（hash 完全一致）再点「打开」：hashchange 不会触发，
            # 文件页也必须重新高亮目标节点
            page.goto(
                f"{base}/#/files?parentId={ids['folder_b']}&focus={ids['file_b']}",
                wait_until="domcontentloaded",
            )
            page.wait_for_selector(".tile.is-focus, .frow.is-focus", timeout=15000)
            # 手动清掉首次高亮，确保下面断言的是「再次点击后重新高亮」而不是残留 class
            page.evaluate("() => document.querySelectorAll('.is-focus').forEach((el) => el.classList.remove('is-focus'))")
            check("清掉首次高亮后当前没有 is-focus", page.locator(".is-focus").count() == 0)
            page.evaluate(
                "async () => { const m = await import('/static/js/ui/mascot-chat.js');"
                " m.openMascotChat(); }"
            )
            page.wait_for_selector(".mchat.is-open", timeout=15000)
            page.locator(".mchat__card [data-card-locate]").nth(1).click()
            page.wait_for_selector(
                f".tile[data-id='{ids['file_b']}'].is-focus, .frow[data-id='{ids['file_b']}'].is-focus",
                timeout=15000,
            )
            check("同一地址再点「打开」仍会高亮文件", True)

            page.evaluate(
                "async () => { const m = await import('/static/js/ui/mascot-chat.js');"
                " m.openMascotChat(); m.startNewMascotChat(); }"
            )
            page.wait_for_selector(".mchat.is-open", timeout=15000)
            sse["body"] = card_sse([dict(cards[1], auto="locate")])
            page.fill("[data-mchat-input]", "打开 归档/报告.docx")
            page.click("[data-mchat-send]")
            page.wait_for_selector(
                f".tile[data-id='{ids['file_b']}'].is-focus, .frow[data-id='{ids['file_b']}'].is-focus",
                timeout=15000,
            )
            check(
                "单结果自动跳转并高亮",
                f"parentId={ids['folder_b']}" in page.url and f"focus={ids['file_b']}" in page.url,
                page.url,
            )
            check("单结果自动定位后面板保持打开", page.locator(".mchat.is-open").count() == 1)

            # 回归：用户让云奈「把 X 移动到 Y」时，工具链通常是 locate_item（带 auto=locate）
            # 紧接 move_item。定位卡片不能在中途自动跳转 / 关面板——那会打断仍在进行的
            # 工具调用，用户看到的是「页面跳走 + 已停止，没收到回复」。
            page.goto(f"{base}/#/files?parentId={ids['folder_a']}&focus={ids['file_a']}", wait_until="domcontentloaded")
            page.wait_for_selector(".tile.is-focus, .frow.is-focus", timeout=15000)
            page.evaluate(
                "async () => { const m = await import('/static/js/ui/mascot-chat.js');"
                " m.openMascotChat(); m.startNewMascotChat(); }"
            )
            page.wait_for_selector(".mchat.is-open", timeout=15000)
            page.evaluate("() => { window.__beforeHash = location.hash; }")

            def move_sse():
                locate = json.dumps({
                    "id": "ui-loc-1", "name": "locate_item", "label": "定位文件",
                    "status": "done", "result": "找到了",
                    "cards": [dict(cards[0], auto="locate")],
                }, ensure_ascii=False)
                move = json.dumps({
                    "id": "ui-mov-1", "name": "move_item", "label": "移动",
                    "status": "done", "result": "已移动", "write": True,
                }, ensure_ascii=False)
                return (
                    "event: meta\ndata: {\"model\":\"ui-mock\",\"usage\":false}\n\n"
                    f"event: tool\ndata: {locate}\n\n"
                    f"event: tool\ndata: {move}\n\n"
                    "event: delta\ndata: {\"text\":\"已经帮你移动好啦\"}\n\n"
                    "event: done\ndata: {\"usage\":null}\n\n"
                )

            sse["body"] = move_sse()
            page.fill("[data-mchat-input]", "把 工作/报告.docx 移动到 归档/")
            page.click("[data-mchat-send]")
            page.wait_for_timeout(1800)
            move_state = page.evaluate(
                """() => ({
                  hash: location.hash,
                  before: window.__beforeHash,
                  open: !!document.querySelector('.mchat.is-open'),
                  reply: (document.querySelector('.mchat__bubble--bot:last-of-type, .mchat__msg.is-bot:last-of-type')?.innerText || ''),
                  notices: [...document.querySelectorAll('.mchat__notice')].map(n => n.innerText.trim()).filter(Boolean),
                  cards: document.querySelectorAll('.mchat__cards .mchat__card').length,
                })"""
            )
            check(
                "先定位再移动：不中途跳走",
                move_state["hash"] == move_state["before"],
                str(move_state),
            )
            check("先定位再移动：面板保持打开", move_state["open"], str(move_state))
            check(
                "先定位再移动：没有出现「已停止」",
                not any("已停止" in n for n in move_state["notices"]),
                str(move_state["notices"]),
            )
            check("移动结果仍拿到正文", "移动" in (move_state["reply"] or ""), move_state["reply"][:60])
            check("定位卡片仍然渲染", move_state["cards"] >= 1, str(move_state["cards"]))
            screenshot = TMP / "mascot_chat.png"
            page.screenshot(path=str(screenshot))
            browser.close()
        check("无 JS 异常", not errors, str(errors[:3]))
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
    raise SystemExit(main())
